"""Static page URL helpers for Cloudflare Pages and GitHub Pages."""

from __future__ import annotations

import re
from urllib.parse import quote

from github_workspace_mcp.config.registry import RepoConfig

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def cloudflare_branch_slug(branch: str) -> str:
    """Convert a git branch name into Cloudflare Pages preview subdomain format."""
    slug = _NON_ALNUM.sub("-", branch.strip().lower()).strip("-")
    # Cloudflare Pages truncates branch preview alias subdomains to 28 characters.
    slug = slug[:28].rstrip("-")
    return slug or "preview"


def _encode_path(path: str) -> str:
    cleaned = path.lstrip("/")
    return "/".join(quote(seg, safe="-_.~") for seg in cleaned.split("/"))


def build_page_urls(repo: RepoConfig, branch: str, path: str) -> dict[str, str | None]:
    """Compute static preview & published URLs for a repository file path."""
    if repo.pages.provider == "none":
        return {"provider": "none", "preview_url": None, "published_url": None}

    encoded_path = _encode_path(path)
    context = {
        "owner": repo.owner,
        "repo": repo.name,
        "branch": branch,
        "branch_slug": cloudflare_branch_slug(branch),
        "path": encoded_path,
    }

    preview_url: str | None = None
    if repo.pages.preview_url_template:
        preview_url = repo.pages.preview_url_template.format(**context)

    published_url: str | None = None
    if repo.pages.published_url_template:
        published_url = repo.pages.published_url_template.format(**context)
    elif repo.pages.provider == "github_pages":
        published_url = f"https://{repo.owner}.github.io/{repo.name}/{encoded_path}"

    return {
        "provider": repo.pages.provider,
        "preview_url": preview_url,
        "published_url": published_url,
    }
