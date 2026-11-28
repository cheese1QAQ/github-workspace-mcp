"""Zero-clone multi-repository workspace orchestration service."""

from __future__ import annotations

import asyncio
import difflib
import fnmatch
import re
from typing import Any, Literal

from github_workspace_mcp.config.registry import RepoConfig, RepoRegistry
from github_workspace_mcp.core.github_api import GitHubAPIError, GitHubClient
from github_workspace_mcp.core.pages import build_page_urls
from github_workspace_mcp.security.audit import AuditLogger
from github_workspace_mcp.security.guards import (
    SecurityError,
    normalize_repo_path,
    validate_branch_name,
    validate_file_content,
)
from github_workspace_mcp.storage.store import DraftFile, StateStore

_CONVENTIONAL_COMMIT_RE = re.compile(
    r"^(feat|fix|docs|notes|research|style|refactor|perf|test|build|ci|chore|revert)(\([a-zA-Z0-9._/-]+\))?!?: .+"
)


class WorkspaceService:
    """Coordinates safe multi-repo drafting, diffs, atomic commits, and PRs."""

    def __init__(
        self,
        registry: RepoRegistry,
        store: StateStore,
        github: GitHubClient,
        audit: AuditLogger,
    ) -> None:
        self.registry = registry
        self.store = store
        self.github = github
        self.audit = audit
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, repo_alias: str) -> asyncio.Lock:
        lock = self._locks.get(repo_alias)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[repo_alias] = lock
        return lock

    def get_repo_config(self, repo_alias: str) -> RepoConfig:
        return self.registry.get(repo_alias)

    def resolve_branch(
        self,
        repo: RepoConfig,
        branch: str | None = None,
        *,
        for_write: bool = False,
    ) -> tuple[str, str]:
        """Resolve (target_branch, base_branch), enforcing write branch guards."""
        if branch is not None:
            cleaned = validate_branch_name(repo, branch, for_write=for_write)
            active = self.store.get_active_branch(repo.alias)
            base_branch = active[1] if active and active[0] == cleaned else repo.default_branch
            return cleaned, base_branch

        active = self.store.get_active_branch(repo.alias)
        if active is not None:
            active_branch, base_branch = active
            validate_branch_name(repo, active_branch, for_write=for_write)
            return active_branch, base_branch

        if for_write:
            raise SecurityError(
                f"No active working branch selected for '{repo.alias}'. "
                f"Call `manage_branch` (or `scaffold_paper_note`) first to create/select a branch "
                f"with an allowed prefix ({', '.join(repo.allowed_branch_prefixes)})."
            )
        return repo.default_branch, repo.default_branch

    async def _read_remote_file_with_fallback(
        self, repo: RepoConfig, path: str, branch: str, base_branch: str
    ) -> tuple[str, str] | None:
        """Read from branch on GitHub, falling back to base_branch if branch is local-draft only."""
        remote = await self.github.get_file(repo.owner, repo.name, path, ref=branch)
        if remote is not None:
            return remote
        if branch != base_branch:
            branch_sha = await self.github.get_branch_sha(repo.owner, repo.name, branch)
            if branch_sha is None:
                return await self.github.get_file(repo.owner, repo.name, path, ref=base_branch)
        return None

    async def _resolve_tree_ref(self, repo: RepoConfig, branch: str, base_branch: str) -> str:
        if branch != base_branch:
            sha = await self.github.get_branch_sha(repo.owner, repo.name, branch)
            if sha is None:
                return base_branch
        return branch

    # ------------------------------------------------------------------
    # Core Multi-Repo Operations
    # ------------------------------------------------------------------

    def list_repos(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for cfg in self.registry.list_all():
            active = self.store.get_active_branch(cfg.alias)
            drafts = self.store.list_drafts(cfg.alias)
            results.append(
                {
                    "alias": cfg.alias,
                    "github": cfg.github,
                    "description": cfg.description,
                    "default_branch": cfg.default_branch,
                    "allowed_branch_prefixes": cfg.allowed_branch_prefixes,
                    "active_branch": active[0] if active else None,
                    "staged_draft_count": len(drafts),
                    "pages_provider": cfg.pages.provider,
                    "presets": {
                        "reading_notes": bool(cfg.reading_notes_preset),
                    },
                }
            )
        return results

    async def manage_branch(
        self,
        repo_alias: str,
        *,
        action: Literal["list", "select", "create"],
        branch: str | None = None,
        from_branch: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        repo = self.get_repo_config(repo_alias)
        async with self._lock_for(repo.alias):
            if action == "list":
                remote_branches = await self.github.list_branches(repo.owner, repo.name)
                active = self.store.get_active_branch(repo.alias)
                draft_branches = sorted({d.branch for d in self.store.list_drafts(repo.alias)})
                return {
                    "repo": repo.alias,
                    "default_branch": repo.default_branch,
                    "active_branch": active[0] if active else None,
                    "remote_branches": [str(b["name"]) for b in remote_branches],
                    "branches_with_local_drafts": draft_branches,
                }

            if not branch:
                raise ValueError(f"'branch' is required for action='{action}'.")

            for_write = action == "create" or branch not in set(repo.protected_branches)
            cleaned_branch = validate_branch_name(repo, branch, for_write=for_write)
            base = validate_branch_name(repo, from_branch or repo.default_branch, for_write=False)

            exists_remote = (
                await self.github.get_branch_sha(repo.owner, repo.name, cleaned_branch) is not None
            )
            if action == "create" and not exists_remote:
                # We keep zero-clone branches lazy or create immediately if base exists.
                base_sha = await self.github.get_branch_sha(repo.owner, repo.name, base)
                if base_sha is None:
                    raise GitHubAPIError(404, f"Base branch '{base}' does not exist on GitHub.")

            self.store.set_active_branch(repo.alias, cleaned_branch, base)
            self.audit.record(
                action=f"branch.{action}",
                status="ok",
                actor=actor,
                repo=repo.alias,
                branch=cleaned_branch,
                detail={"base_branch": base, "exists_remote": exists_remote},
            )
            return {
                "repo": repo.alias,
                "active_branch": cleaned_branch,
                "base_branch": base,
                "exists_on_github": exists_remote,
                "note": (
                    "Branch will be created on GitHub automatically when you run commit_and_open_pr."
                    if not exists_remote
                    else "Switched to existing remote branch."
                ),
            }

    async def list_files(
        self,
        repo_alias: str,
        *,
        path: str = "",
        glob_pattern: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any]:
        repo = self.get_repo_config(repo_alias)
        target_branch, base_branch = self.resolve_branch(repo, branch, for_write=False)
        prefix = normalize_repo_path(path) if path.strip() else ""

        tree_ref = await self._resolve_tree_ref(repo, target_branch, base_branch)
        tree_items = await self.github.get_tree(repo.owner, repo.name, tree_ref)

        file_map: dict[str, dict[str, Any]] = {}
        for item in tree_items:
            if item.get("type") != "blob":
                continue
            item_path = str(item["path"])
            file_map[item_path] = {
                "path": item_path,
                "size": int(item.get("size", 0)),
                "state": "committed",
            }

        for draft in self.store.list_drafts(repo.alias, target_branch):
            if draft.action == "delete":
                file_map.pop(draft.path, None)
            else:
                file_map[draft.path] = {
                    "path": draft.path,
                    "size": draft.byte_size,
                    "state": "staged_draft",
                }

        filtered: list[dict[str, Any]] = []
        for item_path in sorted(file_map.keys()):
            if prefix and not (item_path == prefix or item_path.startswith(f"{prefix}/")):
                continue
            if glob_pattern and not fnmatch.fnmatch(item_path, glob_pattern):
                continue
            filtered.append(file_map[item_path])

        return {
            "repo": repo.alias,
            "branch": target_branch,
            "count": len(filtered),
            "files": filtered,
        }

    async def search_files(
        self,
        repo_alias: str,
        *,
        query: str,
        path: str = "",
        branch: str | None = None,
    ) -> dict[str, Any]:
        if not query.strip():
            raise ValueError("Search query cannot be empty.")
        repo = self.get_repo_config(repo_alias)
        target_branch, _ = self.resolve_branch(repo, branch, for_write=False)
        prefix = normalize_repo_path(path) if path.strip() else ""
        q_lower = query.lower()

        draft_matches: list[dict[str, Any]] = []
        for draft in self.store.list_drafts(repo.alias, target_branch):
            if draft.action != "upsert" or draft.content is None:
                continue
            if prefix and not (draft.path == prefix or draft.path.startswith(f"{prefix}/")):
                continue
            lines = draft.content.splitlines()
            matched_lines = [
                {"line": idx + 1, "text": line[:200]}
                for idx, line in enumerate(lines)
                if q_lower in line.lower()
            ]
            if matched_lines:
                draft_matches.append({"path": draft.path, "source": "draft", "matches": matched_lines[:10]})

        remote_matches: list[dict[str, Any]] = []
        warning: str | None = None
        try:
            search_q = f"{query} path:{prefix}" if prefix else query
            items = await self.github.search_code(repo.owner, repo.name, search_q, per_page=20)
            for item in items:
                remote_matches.append(
                    {
                        "path": str(item.get("path", "")),
                        "source": "github_default_branch",
                        "url": str(item.get("html_url", "")),
                    }
                )
        except GitHubAPIError as exc:
            warning = f"GitHub code search unavailable ({exc.status_code}): {exc.message}"

        return {
            "repo": repo.alias,
            "branch": target_branch,
            "query": query,
            "draft_matches": draft_matches,
            "remote_matches": remote_matches,
            "warning": warning,
        }

    async def read_file(
        self,
        repo_alias: str,
        *,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        branch: str | None = None,
    ) -> dict[str, Any]:
        repo = self.get_repo_config(repo_alias)
        normalized = normalize_repo_path(path)
        target_branch, base_branch = self.resolve_branch(repo, branch, for_write=False)

        draft = self.store.get_draft(repo.alias, target_branch, normalized)
        source = "staged_draft"
        sha: str | None = None
        if draft is not None:
            if draft.action == "delete":
                raise FileNotFoundError(
                    f"File '{normalized}' is marked for deletion in draft on branch '{target_branch}'."
                )
            content = draft.content or ""
            sha = draft.base_sha
        else:
            remote = await self._read_remote_file_with_fallback(
                repo, normalized, target_branch, base_branch
            )
            if remote is None:
                raise FileNotFoundError(
                    f"File '{normalized}' not found in '{repo.alias}' (branch '{target_branch}')."
                )
            content, sha = remote
            source = "github"

        lines = content.splitlines()
        total_lines = len(lines)
        if start_line is not None or end_line is not None:
            s_idx = max(1, start_line or 1)
            e_idx = min(total_lines, end_line or total_lines)
            selected = "\n".join(lines[s_idx - 1 : e_idx])
        else:
            s_idx = 1
            e_idx = total_lines
            selected = content

        return {
            "repo": repo.alias,
            "branch": target_branch,
            "path": normalized,
            "source": source,
            "sha": sha,
            "total_lines": total_lines,
            "start_line": s_idx,
            "end_line": e_idx,
            "content": selected,
        }

    async def write_file(
        self,
        repo_alias: str,
        *,
        path: str,
        content: str,
        branch: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        repo = self.get_repo_config(repo_alias)
        normalized = normalize_repo_path(path)
        async with self._lock_for(repo.alias):
            target_branch, base_branch = self.resolve_branch(repo, branch, for_write=True)
            byte_size = validate_file_content(repo, normalized, content)

            existing_draft = self.store.get_draft(repo.alias, target_branch, normalized)
            base_sha = existing_draft.base_sha if existing_draft else None
            if base_sha is None:
                remote = await self._read_remote_file_with_fallback(
                    repo, normalized, target_branch, base_branch
                )
                if remote is not None:
                    base_sha = remote[1]

            self.store.put_draft(
                repo_alias=repo.alias,
                branch=target_branch,
                path=normalized,
                content=content,
                base_sha=base_sha,
            )
            self.audit.record(
                action="file.write",
                status="ok",
                actor=actor,
                repo=repo.alias,
                branch=target_branch,
                detail={"path": normalized, "bytes": byte_size},
            )
            return {
                "repo": repo.alias,
                "branch": target_branch,
                "path": normalized,
                "bytes": byte_size,
                "lines": len(content.splitlines()),
                "status": "staged_in_draft",
                "pages": build_page_urls(repo, target_branch, normalized),
            }

    async def append_file(
        self,
        repo_alias: str,
        *,
        path: str,
        content: str,
        branch: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        repo = self.get_repo_config(repo_alias)
        normalized = normalize_repo_path(path)
        async with self._lock_for(repo.alias):
            target_branch, base_branch = self.resolve_branch(repo, branch, for_write=True)
            existing_draft = self.store.get_draft(repo.alias, target_branch, normalized)
            base_sha: str | None = None
            if existing_draft is not None and existing_draft.action == "upsert":
                current = existing_draft.content or ""
                base_sha = existing_draft.base_sha
            else:
                remote = await self._read_remote_file_with_fallback(
                    repo, normalized, target_branch, base_branch
                )
                if remote is not None:
                    current, base_sha = remote
                else:
                    current = ""

            combined = current + content
            byte_size = validate_file_content(repo, normalized, combined)
            self.store.put_draft(
                repo_alias=repo.alias,
                branch=target_branch,
                path=normalized,
                content=combined,
                base_sha=base_sha,
            )
            self.audit.record(
                action="file.append",
                status="ok",
                actor=actor,
                repo=repo.alias,
                branch=target_branch,
                detail={"path": normalized, "appended_bytes": len(content.encode("utf-8")), "total_bytes": byte_size},
            )
            return {
                "repo": repo.alias,
                "branch": target_branch,
                "path": normalized,
                "total_bytes": byte_size,
                "total_lines": len(combined.splitlines()),
                "status": "staged_in_draft",
            }

    async def patch_file(
        self,
        repo_alias: str,
        *,
        path: str,
        target: str,
        replacement: str,
        branch: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        if not target:
            raise ValueError("'target' text to replace cannot be empty.")
        repo = self.get_repo_config(repo_alias)
        normalized = normalize_repo_path(path)
        async with self._lock_for(repo.alias):
            target_branch, base_branch = self.resolve_branch(repo, branch, for_write=True)
            existing_draft = self.store.get_draft(repo.alias, target_branch, normalized)
            base_sha: str | None = None
            if existing_draft is not None:
                if existing_draft.action == "delete":
                    raise FileNotFoundError(f"File '{normalized}' is staged for deletion.")
                current = existing_draft.content or ""
                base_sha = existing_draft.base_sha
            else:
                remote = await self._read_remote_file_with_fallback(
                    repo, normalized, target_branch, base_branch
                )
                if remote is None:
                    raise FileNotFoundError(f"File '{normalized}' not found in '{repo.alias}'.")
                current, base_sha = remote

            occurrences = current.count(target)
            if occurrences == 0:
                raise ValueError(
                    f"Target snippet not found in '{normalized}'. Read the file first to verify exact text."
                )
            if occurrences > 1:
                raise ValueError(
                    f"Target snippet matched {occurrences} times in '{normalized}'. "
                    "Provide more surrounding context so the match is unique."
                )

            updated = current.replace(target, replacement, 1)
            byte_size = validate_file_content(repo, normalized, updated)
            self.store.put_draft(
                repo_alias=repo.alias,
                branch=target_branch,
                path=normalized,
                content=updated,
                base_sha=base_sha,
            )
            self.audit.record(
                action="file.patch",
                status="ok",
                actor=actor,
                repo=repo.alias,
                branch=target_branch,
                detail={"path": normalized, "bytes": byte_size},
            )
            return {
                "repo": repo.alias,
                "branch": target_branch,
                "path": normalized,
                "bytes": byte_size,
                "lines": len(updated.splitlines()),
                "status": "patched_in_draft",
            }

    async def draft_status_and_diff(
        self,
        repo_alias: str,
        *,
        branch: str | None = None,
    ) -> dict[str, Any]:
        repo = self.get_repo_config(repo_alias)
        target_branch, base_branch = self.resolve_branch(repo, branch, for_write=False)
        drafts = self.store.list_drafts(repo.alias, target_branch)

        files_summary: list[dict[str, Any]] = []
        diffs: list[str] = []
        for draft in drafts:
            remote = await self._read_remote_file_with_fallback(
                repo, draft.path, target_branch, base_branch
            )
            old_text = remote[0] if remote else ""
            new_text = "" if draft.action == "delete" else (draft.content or "")
            change_type = (
                "deleted" if draft.action == "delete" else ("added" if remote is None else "modified")
            )
            files_summary.append(
                {
                    "path": draft.path,
                    "change": change_type,
                    "bytes": draft.byte_size,
                    "pages": build_page_urls(repo, target_branch, draft.path),
                }
            )
            diff_lines = list(
                difflib.unified_diff(
                    old_text.splitlines(),
                    new_text.splitlines(),
                    fromfile=f"a/{draft.path}",
                    tofile=f"b/{draft.path}",
                    lineterm="",
                )
            )
            if diff_lines:
                # Cap individual diff output to keep LLM context compact
                if len(diff_lines) > 120:
                    diff_lines = [*diff_lines[:115], f"... ({len(diff_lines) - 115} lines truncated)"]
                diffs.append("\n".join(diff_lines))

        return {
            "repo": repo.alias,
            "branch": target_branch,
            "base_branch": base_branch,
            "staged_count": len(drafts),
            "files": files_summary,
            "diff": "\n\n".join(diffs),
        }

    async def commit_and_open_pr(
        self,
        repo_alias: str,
        *,
        commit_message: str,
        pr_title: str,
        pr_body: str | None = None,
        draft: bool = False,
        branch: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        repo = self.get_repo_config(repo_alias)
        async with self._lock_for(repo.alias):
            target_branch, base_branch = self.resolve_branch(repo, branch, for_write=True)
            drafts: list[DraftFile] = self.store.list_drafts(repo.alias, target_branch)
            if not drafts:
                raise ValueError(
                    f"No staged draft changes on branch '{target_branch}' for '{repo.alias}'."
                )

            cleaned_commit = commit_message.strip()
            if (
                repo.conventions.commit_style == "conventional"
                and not _CONVENTIONAL_COMMIT_RE.match(cleaned_commit)
            ):
                raise ValueError(
                    f"Commit message '{cleaned_commit}' does not follow Conventional Commits "
                    "(e.g. 'notes(quant): add reading notes for SpinQuant')."
                )

            commit_info = await self.github.commit_files_atomic(
                repo.owner,
                repo.name,
                branch=target_branch,
                base_branch=base_branch,
                files=drafts,
                commit_message=cleaned_commit,
            )

            body_text = pr_body
            if not body_text or not body_text.strip():
                body_text = await self._build_default_pr_body(
                    repo, target_branch, base_branch, drafts
                )

            pr_info = await self.github.create_or_update_pr(
                repo.owner,
                repo.name,
                title=pr_title.strip(),
                body=body_text,
                head_branch=target_branch,
                base_branch=base_branch,
                draft=draft,
            )

            self.store.clear_branch_drafts(repo.alias, target_branch)

            page_links = [
                {
                    "path": d.path,
                    **build_page_urls(repo, target_branch, d.path),
                }
                for d in drafts
                if d.action == "upsert" and d.path.lower().endswith((".html", ".htm", ".md"))
            ]

            self.audit.record(
                action="pr.submit",
                status="ok",
                actor=actor,
                repo=repo.alias,
                branch=target_branch,
                detail={
                    "commit_sha": commit_info["commit_sha"],
                    "pr_number": pr_info["number"],
                    "pr_url": pr_info["url"],
                    "files": [d.path for d in drafts],
                },
            )

            return {
                "repo": repo.alias,
                "commit": commit_info,
                "pull_request": pr_info,
                "page_links": page_links,
            }

    async def _build_default_pr_body(
        self,
        repo: RepoConfig,
        target_branch: str,
        base_branch: str,
        drafts: list[DraftFile],
    ) -> str:
        changed_list = "\n".join(f"- `{d.path}` ({d.action})" for d in drafts)
        preview_lines: list[str] = []
        for d in drafts:
            if d.action == "upsert" and d.path.lower().endswith((".html", ".htm")):
                urls = build_page_urls(repo, target_branch, d.path)
                if urls.get("preview_url"):
                    preview_lines.append(f"- [{d.path}]({urls['preview_url']})")

        template_remote = await self.github.get_file(
            repo.owner, repo.name, repo.conventions.pr_template, ref=base_branch
        )
        parts = [f"### 变更文件\n\n{changed_list}"]
        if preview_lines:
            parts.append("### 静态页面预览\n\n" + "\n".join(preview_lines))
        if template_remote is not None:
            parts.append("---\n\n" + template_remote[0])
        return "\n\n".join(parts)
