"""MCP tool registrations delegating cleanly to WorkspaceService and presets."""

from __future__ import annotations

import json
from typing import Any, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP

from github_workspace_mcp.core.presets.reading_notes import ReadingNotesService
from github_workspace_mcp.core.workspace import WorkspaceService


def _actor() -> str:
    token = get_access_token()
    if token is None:
        return "anonymous"
    return token.subject or token.client_id or "authenticated"


def _fmt(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def register_tools(
    mcp: FastMCP,
    workspace: WorkspaceService,
    reading_notes: ReadingNotesService,
) -> None:
    """Register all multi-repo workspace tools and reading-notes preset tools."""

    # ------------------------------------------------------------------
    # Core Multi-Repo Tools (10)
    # ------------------------------------------------------------------

    @mcp.tool()
    async def list_repos() -> str:
        """List all configured GitHub repositories, active draft branches, pages providers, and enabled presets."""
        return _fmt({"repositories": workspace.list_repos()})

    @mcp.tool()
    async def manage_branch(
        repo: str,
        action: Literal["list", "select", "create"] = "list",
        branch: str | None = None,
        from_branch: str | None = None,
    ) -> str:
        """List remote/draft branches or select/create a safe working branch (never writes directly to main)."""
        result = await workspace.manage_branch(
            repo,
            action=action,
            branch=branch,
            from_branch=from_branch,
            actor=_actor(),
        )
        return _fmt(result)

    @mcp.tool()
    async def list_files(
        repo: str,
        path: str = "",
        glob_pattern: str | None = None,
        branch: str | None = None,
    ) -> str:
        """List repository files (merging remote GitHub tree with current staged drafts)."""
        result = await workspace.list_files(
            repo,
            path=path,
            glob_pattern=glob_pattern,
            branch=branch,
        )
        return _fmt(result)

    @mcp.tool()
    async def search_files(
        repo: str,
        query: str,
        path: str = "",
        branch: str | None = None,
    ) -> str:
        """Search text across staged drafts and the remote GitHub repository."""
        result = await workspace.search_files(
            repo,
            query=query,
            path=path,
            branch=branch,
        )
        return _fmt(result)

    @mcp.tool()
    async def read_file(
        repo: str,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
        branch: str | None = None,
    ) -> str:
        """Read a UTF-8 text file from staged drafts (if modified) or from GitHub."""
        result = await workspace.read_file(
            repo,
            path=path,
            start_line=start_line,
            end_line=end_line,
            branch=branch,
        )
        return _fmt(result)

    @mcp.tool()
    async def write_file(
        repo: str,
        path: str,
        content: str,
        branch: str | None = None,
    ) -> str:
        """Create or overwrite a Markdown, HTML, or text file in the active working branch draft."""
        result = await workspace.write_file(
            repo,
            path=path,
            content=content,
            branch=branch,
            actor=_actor(),
        )
        return _fmt(result)

    @mcp.tool()
    async def append_file(
        repo: str,
        path: str,
        content: str,
        branch: str | None = None,
    ) -> str:
        """Append content chunks to a draft file (useful for long interactive HTML pages or long notes)."""
        result = await workspace.append_file(
            repo,
            path=path,
            content=content,
            branch=branch,
            actor=_actor(),
        )
        return _fmt(result)

    @mcp.tool()
    async def patch_file(
        repo: str,
        path: str,
        target: str,
        replacement: str,
        branch: str | None = None,
    ) -> str:
        """Replace a single exact snippet in an existing file without rewriting the whole file."""
        result = await workspace.patch_file(
            repo,
            path=path,
            target=target,
            replacement=replacement,
            branch=branch,
            actor=_actor(),
        )
        return _fmt(result)

    @mcp.tool()
    async def draft_status_and_diff(
        repo: str,
        branch: str | None = None,
    ) -> str:
        """Inspect all staged draft changes and unified diffs before committing and opening a PR."""
        result = await workspace.draft_status_and_diff(repo, branch=branch)
        return _fmt(result)

    @mcp.tool()
    async def commit_and_open_pr(
        repo: str,
        commit_message: str,
        pr_title: str,
        pr_body: str | None = None,
        draft: bool = False,
        branch: str | None = None,
    ) -> str:
        """Atomically commit staged drafts via GitHub Git Data API, open/update a PR, and return PR + static preview URLs."""
        result = await workspace.commit_and_open_pr(
            repo,
            commit_message=commit_message,
            pr_title=pr_title,
            pr_body=pr_body,
            draft=draft,
            branch=branch,
            actor=_actor(),
        )
        return _fmt(result)

    # ------------------------------------------------------------------
    # Reading Notes Preset Tools (3)
    # ------------------------------------------------------------------

    @mcp.tool()
    async def get_reading_progress(
        repo: str,
        status: Literal["all", "todo", "done"] = "all",
        module: str | None = None,
        branch: str | None = None,
    ) -> str:
        """Read and filter the structured paper reading progress table (requires reading_notes preset)."""
        result = await reading_notes.get_reading_progress(
            repo,
            status=status,
            module=module,
            branch=branch,
        )
        return _fmt(result)

    @mcp.tool()
    async def scaffold_paper_note(
        repo: str,
        slug: str,
        title: str | None = None,
        module: str | None = None,
        arxiv_id: str | None = None,
        branch: str | None = None,
    ) -> str:
        """Create a notes/<slug> working branch and scaffold a Markdown note from the repo template (optionally fetching arXiv metadata)."""
        result = await reading_notes.scaffold_paper_note(
            repo,
            slug=slug,
            title=title,
            module=module,
            arxiv_id=arxiv_id,
            branch=branch,
            actor=_actor(),
        )
        return _fmt(result)

    @mcp.tool()
    async def update_reading_progress(
        repo: str,
        match_query: str,
        status: Literal["done", "todo"] = "done",
        note_path: str | None = None,
        page_path: str | None = None,
        page_label: str = "交互脑图",
        branch: str | None = None,
    ) -> str:
        """Update a paper's status and note/HTML links in the repository reading progress table."""
        result = await reading_notes.update_reading_progress(
            repo,
            match_query=match_query,
            status=status,
            note_path=note_path,
            page_path=page_path,
            page_label=page_label,
            branch=branch,
            actor=_actor(),
        )
        return _fmt(result)
