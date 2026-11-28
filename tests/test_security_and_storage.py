"""Tests for security guards, settings binding guard, pages URLs, and SQLite storage."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from github_workspace_mcp.config.registry import PagesConfig, RepoConfig, RepoRegistry
from github_workspace_mcp.config.settings import Settings
from github_workspace_mcp.core.pages import build_page_urls, cloudflare_branch_slug
from github_workspace_mcp.security.guards import (
    SecurityError,
    normalize_repo_path,
    validate_branch_name,
    validate_file_content,
)
from github_workspace_mcp.storage.store import QuotaExceededError, StateStore


def _sample_repo() -> RepoConfig:
    return RepoConfig(
        alias="edge-mt-lab",
        github="cheese1QAQ/edge-mt-lab",
        pages=PagesConfig(
            provider="cloudflare_pages",
            preview_url_template="https://{branch_slug}.edge-mt-lab.pages.dev/{path}",
            published_url_template="https://edge-mt-lab.pages.dev/{path}",
        ),
    )


def test_network_binding_refuses_public_interface_by_default() -> None:
    safe = Settings(MCP_HOST="127.0.0.1", MCP_ALLOW_NON_LOCAL_BIND=False)
    safe.validate_network_binding()

    unsafe = Settings(MCP_HOST="0.0.0.0", MCP_ALLOW_NON_LOCAL_BIND=False)
    with pytest.raises(ValueError, match="Refusing to bind non-local host"):
        unsafe.validate_network_binding()

    explicit = Settings(MCP_HOST="0.0.0.0", MCP_ALLOW_NON_LOCAL_BIND=True)
    explicit.validate_network_binding()


def test_path_and_branch_and_content_guards() -> None:
    repo = _sample_repo()

    assert normalize_repo_path("notes/01-qwen3-2025.md") == "notes/01-qwen3-2025.md"
    assert normalize_repo_path("./notes//01-qwen3-2025.md") == "notes/01-qwen3-2025.md"

    for bad_path in ["", "/etc/passwd", "../secret.txt", "notes/../../x", ".git/config", "a\\b.md"]:
        with pytest.raises(SecurityError):
            normalize_repo_path(bad_path)

    assert validate_branch_name(repo, "notes/qwen3-2025", for_write=True) == "notes/qwen3-2025"
    with pytest.raises(SecurityError):
        validate_branch_name(repo, "main", for_write=True)
    with pytest.raises(SecurityError):
        validate_branch_name(repo, "random/branch", for_write=True)
    assert validate_branch_name(repo, "main", for_write=False) == "main"

    assert validate_file_content(repo, "notes/a.md", "# Hello") == 7
    with pytest.raises(SecurityError, match="blocked extension"):
        validate_file_content(repo, "models/qwen.gguf", "fake")
    with pytest.raises(SecurityError, match="NUL bytes"):
        validate_file_content(repo, "notes/a.md", "abc\x00def")
    with pytest.raises(SecurityError, match="exceeding limit"):
        validate_file_content(repo, "notes/big.md", "a" * (513 * 1024))


def test_pages_url_generation() -> None:
    repo = _sample_repo()
    assert cloudflare_branch_slug("notes/qwen3-2025") == "notes-qwen3-2025"
    assert len(cloudflare_branch_slug("notes/a-very-long-paper-title-2025-experiment")) <= 28

    urls = build_page_urls(repo, "notes/qwen3-2025", "notes/01-qwen3-2025-mindmap.html")
    assert urls["provider"] == "cloudflare_pages"
    assert urls["preview_url"] == "https://notes-qwen3-2025.edge-mt-lab.pages.dev/notes/01-qwen3-2025-mindmap.html"
    assert urls["published_url"] == "https://edge-mt-lab.pages.dev/notes/01-qwen3-2025-mindmap.html"

    gh_repo = RepoConfig(
        alias="blog",
        github="cheese1QAQ/my-blog",
        pages=PagesConfig(provider="github_pages"),
    )
    gh_urls = build_page_urls(gh_repo, "docs/post-1", "posts/hello.html")
    assert gh_urls["published_url"] == "https://cheese1QAQ.github.io/my-blog/posts/hello.html"


def test_state_store_quota_and_token_hashing(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    store = StateStore(db_path, draft_quota_bytes=100)

    store.put_draft(repo_alias="r1", branch="notes/a", path="notes/a.md", content="x" * 60)
    with pytest.raises(QuotaExceededError):
        store.put_draft(repo_alias="r1", branch="notes/a", path="notes/b.md", content="y" * 50)

    raw_token = "super-secret-access-token-123456"
    store.save_access_token(raw_token, {"client_id": "c1", "subject": "cheese1QAQ"}, expires_at=9_999_999_999.0)
    assert store.get_access_token(raw_token) is not None

    # Ensure raw token is NEVER persisted in plaintext in SQLite
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT token_hash, payload_json FROM oauth_access_tokens").fetchall()
    conn.close()
    assert len(rows) == 1
    assert raw_token not in rows[0][0]
    assert raw_token not in rows[0][1]

    store.close()


def test_registry_roundtrip(tmp_path: Path) -> None:
    reg = RepoRegistry()
    reg.add("edge-mt-lab", _sample_repo())
    yaml_path = tmp_path / "repos.yaml"
    reg.save(yaml_path)

    loaded = RepoRegistry.load(yaml_path)
    assert len(loaded) == 1
    cfg = loaded.get("edge-mt-lab")
    assert cfg.owner == "cheese1QAQ"
    assert cfg.name == "edge-mt-lab"
