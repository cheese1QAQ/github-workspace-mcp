"""Reading notes preset: progress table parsing/updates, templates, and arXiv metadata."""

from __future__ import annotations

import posixpath
import re
import xml.etree.ElementTree as ET
from typing import Any, Literal

import httpx

from github_workspace_mcp.config.registry import ReadingNotesPresetConfig, RepoConfig
from github_workspace_mcp.core.workspace import WorkspaceService

_ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5}(?:v\d+)?)")
_SLUG_SAFE_RE = re.compile(r"[^a-z0-9-]+")
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


def _clean_slug(raw: str) -> str:
    slug = _SLUG_SAFE_RE.sub("-", raw.strip().lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        raise ValueError(f"Invalid slug '{raw}'.")
    return slug


async def fetch_arxiv_metadata(
    arxiv_id: str, *, client: httpx.AsyncClient | None = None
) -> dict[str, Any] | None:
    """Fetch paper title, authors, year, and abstract from the public arXiv API."""
    match = _ARXIV_ID_RE.search(arxiv_id)
    if not match:
        return None
    clean_id = match.group(1)
    url = f"https://export.arxiv.org/api/query?id_list={clean_id}"
    owns = client is None
    http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(15.0))
    try:
        resp = await http_client.get(url, headers={"User-Agent": "github-workspace-mcp/0.1.0"})
        if resp.status_code != 200:
            return None
        root = ET.fromstring(resp.text)
        entry = root.find("atom:entry", _ATOM_NS)
        if entry is None:
            return None
        title_el = entry.find("atom:title", _ATOM_NS)
        summary_el = entry.find("atom:summary", _ATOM_NS)
        published_el = entry.find("atom:published", _ATOM_NS)
        authors = [
            " ".join((a.findtext("atom:name", default="", namespaces=_ATOM_NS)).split())
            for a in entry.findall("atom:author", _ATOM_NS)
        ]
        title = " ".join((title_el.text or "").split()) if title_el is not None else ""
        summary = " ".join((summary_el.text or "").split()) if summary_el is not None else ""
        published = (published_el.text or "").strip() if published_el is not None else ""
        year = published[:4] if len(published) >= 4 else ""
        return {
            "arxiv_id": clean_id,
            "title": title,
            "authors": [a for a in authors if a],
            "year": year,
            "url": f"https://arxiv.org/abs/{clean_id}",
            "abstract": summary,
        }
    except Exception:
        return None
    finally:
        if owns:
            await http_client.aclose()


def _parse_markdown_table_rows(markdown_text: str) -> list[dict[str, Any]]:
    """Parse reading progress markdown table rows (| col1 | col2 | ... |)."""
    rows: list[dict[str, Any]] = []
    lines = markdown_text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not (stripped.startswith("|") and stripped.endswith("|")):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 5:
            continue
        # Skip header and separator rows
        if all(set(c) <= {"-", ":", " "} for c in cells):
            continue
        if cells[0] in {"模块", "Module"} and cells[1] in {"论文", "Paper"}:
            continue

        module_val, paper_val, link_val, status_val, notes_val = cells[:5]
        arxiv_match = _ARXIV_ID_RE.search(link_val)
        done = "[x]" in status_val.lower() or "已读" in status_val
        rows.append(
            {
                "line_number": line_no,
                "module": module_val,
                "paper": paper_val,
                "link": link_val,
                "arxiv_id": arxiv_match.group(1) if arxiv_match else None,
                "status": "done" if done else "todo",
                "status_raw": status_val,
                "notes": notes_val,
            }
        )
    return rows


class ReadingNotesService:
    """High-level paper reading note workflow bound to reading_notes preset."""

    def __init__(
        self,
        workspace: WorkspaceService,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.workspace = workspace
        self._http_client = http_client

    def _require_preset(self, repo_alias: str) -> tuple[RepoConfig, ReadingNotesPresetConfig]:
        repo = self.workspace.get_repo_config(repo_alias)
        preset = repo.reading_notes_preset
        if preset is None:
            raise ValueError(
                f"Repository '{repo.alias}' does not have the 'reading_notes' preset enabled."
            )
        return repo, preset

    async def get_reading_progress(
        self,
        repo_alias: str,
        *,
        status: Literal["all", "todo", "done"] = "all",
        module: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any]:
        repo, preset = self._require_preset(repo_alias)
        table_data = await self.workspace.read_file(
            repo.alias, path=preset.progress_table, branch=branch
        )
        all_rows = _parse_markdown_table_rows(str(table_data["content"]))

        filtered = all_rows
        if status != "all":
            filtered = [r for r in filtered if r["status"] == status]
        if module is not None:
            mod_str = str(module).strip()
            filtered = [r for r in filtered if r["module"].lstrip("0") == mod_str.lstrip("0") or r["module"] == mod_str]

        done_count = sum(1 for r in all_rows if r["status"] == "done")
        return {
            "repo": repo.alias,
            "branch": table_data["branch"],
            "progress_table": preset.progress_table,
            "summary": {
                "total": len(all_rows),
                "done": done_count,
                "todo": len(all_rows) - done_count,
            },
            "papers": filtered,
        }

    async def scaffold_paper_note(
        self,
        repo_alias: str,
        *,
        slug: str,
        title: str | None = None,
        module: str | None = None,
        arxiv_id: str | None = None,
        branch: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        repo, preset = self._require_preset(repo_alias)
        clean_slug = _clean_slug(slug)
        target_branch = branch or f"{preset.default_branch_prefix}{clean_slug}"

        branch_result = await self.workspace.manage_branch(
            repo.alias,
            action="create",
            branch=target_branch,
            from_branch=repo.default_branch,
            actor=actor,
        )

        arxiv_meta: dict[str, Any] | None = None
        if arxiv_id:
            arxiv_meta = await fetch_arxiv_metadata(arxiv_id, client=self._http_client)

        try:
            tpl_res = await self.workspace.read_file(
                repo.alias, path=preset.note_template, branch=target_branch
            )
            content = str(tpl_res["content"])
        except FileNotFoundError:
            content = (
                "# [论文简称] 论文完整标题\n\n"
                "- **年份 / 会议**：YYYY / Venue\n"
                "- **链接**：`arXiv:XXXX.XXXXX`\n"
                "- **代码仓库**：\n\n"
                "## 1. 核心问题\n\n## 2. 方法与直觉\n\n## 3. 实验与结论\n"
            )

        resolved_title = title or (arxiv_meta["title"] if arxiv_meta else clean_slug)
        short_label = clean_slug.upper()
        content = content.replace("[论文简称] 论文完整标题", f"[{short_label}] {resolved_title}")
        if arxiv_meta:
            if arxiv_meta.get("year"):
                content = content.replace("YYYY", str(arxiv_meta["year"]), 1)
            content = content.replace(
                "`arXiv:XXXX.XXXXX`",
                f"[arXiv:{arxiv_meta['arxiv_id']}]({arxiv_meta['url']})",
            )
        elif arxiv_id:
            content = content.replace("arXiv:XXXX.XXXXX", f"arXiv:{arxiv_id.strip()}")

        prefix = f"{module.zfill(2)}-" if module and module.isdigit() else (f"{module}-" if module else "")
        filename = f"{prefix}{clean_slug}.md"
        note_path = posixpath.join(preset.notes_dir.strip("/"), filename)

        write_res = await self.workspace.write_file(
            repo.alias,
            path=note_path,
            content=content,
            branch=target_branch,
            actor=actor,
        )

        return {
            "repo": repo.alias,
            "branch": branch_result["active_branch"],
            "note_path": note_path,
            "arxiv_metadata": arxiv_meta,
            "write_result": write_res,
        }

    async def update_reading_progress(
        self,
        repo_alias: str,
        *,
        match_query: str,
        status: Literal["done", "todo"] = "done",
        note_path: str | None = None,
        page_path: str | None = None,
        page_label: str = "交互脑图",
        branch: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        repo, preset = self._require_preset(repo_alias)
        target_branch, _ = self.workspace.resolve_branch(repo, branch, for_write=True)
        table_res = await self.workspace.read_file(
            repo.alias, path=preset.progress_table, branch=target_branch
        )
        original_text = str(table_res["content"])
        lines = original_text.splitlines()
        rows = _parse_markdown_table_rows(original_text)

        q = match_query.strip().lower()
        matches = [
            r
            for r in rows
            if (r["arxiv_id"] and q in r["arxiv_id"].lower())
            or q in r["paper"].lower()
            or q in r["link"].lower()
        ]
        if not matches:
            raise ValueError(
                f"No reading-progress row matched '{match_query}' in '{preset.progress_table}'."
            )
        if len(matches) > 1:
            candidates = ", ".join(m["paper"] for m in matches[:5])
            raise ValueError(
                f"Ambiguous match for '{match_query}' ({len(matches)} rows): {candidates}. "
                "Specify an arXiv ID or a more exact paper title."
            )

        row = matches[0]
        idx = int(row["line_number"]) - 1
        cells = [c.strip() for c in lines[idx].strip().strip("|").split("|")]

        cells[3] = "`[x]` 已读" if status == "done" else "`[ ]` 待读"

        table_dir = posixpath.dirname(preset.progress_table) or "."
        link_parts: list[str] = []
        if note_path:
            rel_note = posixpath.relpath(note_path.lstrip("/"), table_dir)
            link_parts.append(f"[{posixpath.basename(rel_note)}]({rel_note})")
        if page_path:
            rel_page = posixpath.relpath(page_path.lstrip("/"), table_dir)
            link_parts.append(f"[{page_label}]({rel_page})")

        if link_parts:
            cells[4] = " · ".join(link_parts)

        lines[idx] = "| " + " | ".join(cells) + " |"
        updated_text = "\n".join(lines) + ("\n" if original_text.endswith("\n") else "")

        await self.workspace.write_file(
            repo.alias,
            path=preset.progress_table,
            content=updated_text,
            branch=target_branch,
            actor=actor,
        )

        return {
            "repo": repo.alias,
            "branch": target_branch,
            "progress_table": preset.progress_table,
            "updated_paper": row["paper"],
            "new_status": cells[3],
            "new_notes_cell": cells[4],
        }
