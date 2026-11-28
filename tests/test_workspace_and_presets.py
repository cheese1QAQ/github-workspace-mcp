"""End-to-end tests for zero-clone WorkspaceService and ReadingNotesService with mocked GitHub/arXiv APIs."""

from __future__ import annotations

import base64
from pathlib import Path

import httpx
import pytest
import respx

from github_workspace_mcp.config.registry import (
    PagesConfig,
    PresetsConfig,
    ReadingNotesPresetConfig,
    RepoConfig,
    RepoRegistry,
)
from github_workspace_mcp.core.github_api import GitHubClient
from github_workspace_mcp.core.presets.reading_notes import ReadingNotesService
from github_workspace_mcp.core.workspace import WorkspaceService
from github_workspace_mcp.security.audit import AuditLogger
from github_workspace_mcp.security.guards import SecurityError
from github_workspace_mcp.storage.store import StateStore

SAMPLE_README = """# 论文精读笔记库

| 模块 | 论文 | 链接 | 状态 | 笔记文件 |
| :---: | :--- | :--- | :---: | :--- |
| 0 | A Survey on Model Compression for LLMs | [arXiv:2308.07633](https://arxiv.org/abs/2308.07633) | `[x]` 已读 | [00-survey.md](00-survey.md) |
| 1 | Qwen3 Technical Report | [arXiv:2505.09388](https://arxiv.org/abs/2505.09388) | `[ ]` 待读 | - |
"""

SAMPLE_TEMPLATE = """# [论文简称] 论文完整标题

- **年份 / 会议**：YYYY / Venue
- **链接**：`arXiv:XXXX.XXXXX`

## 1. 核心问题
"""

SAMPLE_ARXIV_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>Qwen3 Technical Report</title>
    <summary>We introduce Qwen3, a family of language models.</summary>
    <published>2025-05-14T00:00:00Z</published>
    <author><name>Qwen Team</name></author>
  </entry>
</feed>
"""


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _build_services(tmp_path: Path) -> tuple[WorkspaceService, ReadingNotesService, StateStore]:
    registry = RepoRegistry()
    registry.add(
        "edge-mt-lab",
        RepoConfig(
            github="cheese1QAQ/edge-mt-lab",
            description="Edge MT Lab",
            pages=PagesConfig(
                provider="cloudflare_pages",
                preview_url_template="https://{branch_slug}.edge-mt-lab.pages.dev/{path}",
                published_url_template="https://edge-mt-lab.pages.dev/{path}",
            ),
            presets=PresetsConfig(reading_notes=ReadingNotesPresetConfig(enabled=True)),
        ),
    )
    store = StateStore(tmp_path / "state.db")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    gh = GitHubClient("test-pat-token")
    workspace = WorkspaceService(registry, store, gh, audit)
    notes = ReadingNotesService(workspace)
    return workspace, notes, store


@pytest.mark.asyncio
async def test_full_paper_reading_workflow_to_pr(tmp_path: Path) -> None:
    workspace, notes, store = _build_services(tmp_path)

    with respx.mock(assert_all_called=False) as router:
        # GitHub branch/ref checks
        router.get("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/git/ref/heads/notes/qwen3-2025").mock(
            side_effect=[
                httpx.Response(404),  # create branch check
                httpx.Response(404),  # fallback check on template read
                httpx.Response(404),  # fallback check on write_file
                httpx.Response(404),  # fallback check on html write
                httpx.Response(404),  # fallback check on README read
                httpx.Response(404),  # fallback check on README write
                httpx.Response(404),  # diff check 1
                httpx.Response(404),  # diff check 2
                httpx.Response(404),  # diff check 3
                httpx.Response(404),  # commit_files_atomic check -> creates branch
            ]
        )
        router.get("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/git/ref/heads/main").mock(
            return_value=httpx.Response(200, json={"object": {"sha": "main-sha-001"}})
        )
        router.post("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/git/refs").mock(
            return_value=httpx.Response(201, json={"ref": "refs/heads/notes/qwen3-2025"})
        )

        # Remote files
        router.get("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/contents/notes/templates/paper-note.md").mock(
            return_value=httpx.Response(
                200,
                json={"type": "file", "sha": "tpl-sha", "encoding": "base64", "content": _b64(SAMPLE_TEMPLATE)},
            )
        )
        router.get("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/contents/notes/README.md").mock(
            return_value=httpx.Response(
                200,
                json={"type": "file", "sha": "readme-sha", "encoding": "base64", "content": _b64(SAMPLE_README)},
            )
        )
        router.get("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/contents/notes/01-qwen3-2025.md").mock(
            return_value=httpx.Response(404)
        )
        router.get("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/contents/notes/01-qwen3-2025-mindmap.html").mock(
            return_value=httpx.Response(404)
        )
        router.get("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/contents/.github/pull_request_template.md").mock(
            return_value=httpx.Response(
                200,
                json={"type": "file", "sha": "pr-tpl", "encoding": "base64", "content": _b64("## PR Template")},
            )
        )

        # arXiv metadata
        router.get("https://export.arxiv.org/api/query").mock(
            return_value=httpx.Response(200, text=SAMPLE_ARXIV_ATOM)
        )

        # Atomic commit Git Data API
        router.get("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/git/commits/main-sha-001").mock(
            return_value=httpx.Response(200, json={"tree": {"sha": "base-tree-sha"}})
        )
        router.post("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/git/blobs").mock(
            return_value=httpx.Response(201, json={"sha": "blob-sha-123"})
        )
        router.post("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/git/trees").mock(
            return_value=httpx.Response(201, json={"sha": "new-tree-sha"})
        )
        router.post("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/git/commits").mock(
            return_value=httpx.Response(201, json={"sha": "new-commit-sha-999"})
        )
        router.patch("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/git/refs/heads/notes/qwen3-2025").mock(
            return_value=httpx.Response(200, json={"object": {"sha": "new-commit-sha-999"}})
        )

        # PR creation
        router.get("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/pulls").mock(
            return_value=httpx.Response(200, json=[])
        )
        router.post("https://api.github.com/repos/cheese1QAQ/edge-mt-lab/pulls").mock(
            return_value=httpx.Response(
                201,
                json={
                    "number": 7,
                    "html_url": "https://github.com/cheese1QAQ/edge-mt-lab/pull/7",
                    "title": "notes(qwen3): add Qwen3 reading note and mindmap",
                    "draft": False,
                },
            )
        )

        # 1. Check reading progress
        progress = await notes.get_reading_progress("edge-mt-lab", status="todo")
        assert progress["summary"] == {"total": 2, "done": 1, "todo": 1}
        assert progress["papers"][0]["arxiv_id"] == "2505.09388"

        # 2. Cannot write before selecting branch
        with pytest.raises(SecurityError):
            await workspace.write_file("edge-mt-lab", path="notes/x.md", content="hi")

        # 3. Scaffold note from template + arXiv metadata
        scaffold = await notes.scaffold_paper_note(
            "edge-mt-lab", slug="qwen3-2025", module="1", arxiv_id="2505.09388", actor="cheese1QAQ"
        )
        assert scaffold["branch"] == "notes/qwen3-2025"
        assert scaffold["note_path"] == "notes/01-qwen3-2025.md"

        # 4. Patch note and write + append interactive HTML mindmap
        await workspace.patch_file(
            "edge-mt-lab",
            path="notes/01-qwen3-2025.md",
            target="## 1. 核心问题",
            replacement="## 1. 核心问题\n\n探索思维模式融合与低显存部署。",
            actor="cheese1QAQ",
        )
        await workspace.write_file(
            "edge-mt-lab",
            path="notes/01-qwen3-2025-mindmap.html",
            content="<!DOCTYPE html><html><body><h1>Qwen3</h1>",
            actor="cheese1QAQ",
        )
        await workspace.append_file(
            "edge-mt-lab",
            path="notes/01-qwen3-2025-mindmap.html",
            content="</body></html>",
            actor="cheese1QAQ",
        )

        html_read = await workspace.read_file("edge-mt-lab", path="notes/01-qwen3-2025-mindmap.html")
        assert html_read["source"] == "staged_draft"
        assert html_read["content"].endswith("</body></html>")

        # 5. Update reading progress table
        upd = await notes.update_reading_progress(
            "edge-mt-lab",
            match_query="2505.09388",
            status="done",
            note_path="notes/01-qwen3-2025.md",
            page_path="notes/01-qwen3-2025-mindmap.html",
            actor="cheese1QAQ",
        )
        assert "`[x]` 已读" in upd["new_status"]
        assert "01-qwen3-2025-mindmap.html" in upd["new_notes_cell"]

        # 6. Diff check
        diff_res = await workspace.draft_status_and_diff("edge-mt-lab")
        assert diff_res["staged_count"] == 3
        assert "01-qwen3-2025-mindmap.html" in diff_res["diff"]

        # 7. Reject non-conventional commit message
        with pytest.raises(ValueError, match="Conventional Commits"):
            await workspace.commit_and_open_pr(
                "edge-mt-lab",
                commit_message="added notes",
                pr_title="notes(qwen3): add note",
            )

        # 8. Commit atomically & open PR
        pr_res = await workspace.commit_and_open_pr(
            "edge-mt-lab",
            commit_message="notes(qwen3): add Qwen3 reading notes and interactive mindmap",
            pr_title="notes(qwen3): add Qwen3 reading note and mindmap",
            actor="cheese1QAQ",
        )
        assert pr_res["commit"]["commit_sha"] == "new-commit-sha-999"
        assert pr_res["pull_request"]["number"] == 7
        assert any(
            p["preview_url"]
            == "https://notes-qwen3-2025.edge-mt-lab.pages.dev/notes/01-qwen3-2025-mindmap.html"
            for p in pr_res["page_links"]
        )
        # Drafts cleared after PR
        assert store.list_drafts("edge-mt-lab", "notes/qwen3-2025") == []

    await workspace.github.aclose()
    store.close()
