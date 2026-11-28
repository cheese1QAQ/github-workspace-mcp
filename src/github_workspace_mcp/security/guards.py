"""Strict path, branch, and content safety guards."""

from __future__ import annotations

import posixpath
import re
from pathlib import PurePosixPath

from github_workspace_mcp.config.registry import RepoConfig

_INVALID_BRANCH_CHARS = re.compile(r"[\s~^:?*\[\\@\x00-\x1f\x7f]")


class SecurityError(ValueError):
    """Raised when an operation violates repository safety boundaries."""


def normalize_repo_path(raw_path: str) -> str:
    """Validate and normalize a repository-relative POSIX path."""
    if not raw_path or not raw_path.strip():
        raise SecurityError("File path cannot be empty.")
    if "\\" in raw_path:
        raise SecurityError(f"Backslashes are not allowed in repository paths: '{raw_path}'.")
    if "\x00" in raw_path:
        raise SecurityError("NUL bytes are not allowed in repository paths.")

    stripped = raw_path.strip()
    if stripped.startswith("/"):
        raise SecurityError(f"Absolute paths are not allowed: '{raw_path}'.")

    raw_parts = stripped.split("/")
    if any(part == ".." for part in raw_parts):
        raise SecurityError(f"Path traversal ('..') is forbidden: '{raw_path}'.")

    normalized = posixpath.normpath(stripped)
    if normalized in {".", ""}:
        raise SecurityError(f"Invalid repository path: '{raw_path}'.")
    if normalized.startswith("../") or normalized == "..":
        raise SecurityError(f"Path escapes repository root: '{raw_path}'.")

    parts = PurePosixPath(normalized).parts
    if any(part == ".git" for part in parts):
        raise SecurityError(f"Access to '.git' directory is forbidden: '{raw_path}'.")

    return normalized


def validate_branch_name(repo: RepoConfig, branch: str, *, for_write: bool = True) -> str:
    """Validate git branch name, protected branch rules, and allowed prefixes."""
    cleaned = branch.strip()
    if not cleaned:
        raise SecurityError("Branch name cannot be empty.")
    if len(cleaned) > 120:
        raise SecurityError("Branch name is too long (max 120 characters).")
    if _INVALID_BRANCH_CHARS.search(cleaned):
        raise SecurityError(f"Branch name contains invalid characters: '{cleaned}'.")
    if (
        cleaned.startswith("/")
        or cleaned.endswith("/")
        or cleaned.startswith(".")
        or cleaned.endswith(".")
        or cleaned.endswith(".lock")
        or ".." in cleaned
        or "//" in cleaned
    ):
        raise SecurityError(f"Invalid git branch reference format: '{cleaned}'.")

    if for_write:
        if cleaned in set(repo.protected_branches) or cleaned == repo.default_branch:
            raise SecurityError(
                f"Direct writes to protected branch '{cleaned}' are forbidden. "
                f"Create a working branch (allowed prefixes: {repo.allowed_branch_prefixes})."
            )
        if repo.allowed_branch_prefixes and not any(
            cleaned.startswith(prefix) for prefix in repo.allowed_branch_prefixes
        ):
            raise SecurityError(
                f"Branch '{cleaned}' must start with one of: "
                f"{', '.join(repo.allowed_branch_prefixes)}."
            )

    return cleaned


def validate_file_content(repo: RepoConfig, path: str, content: str) -> int:
    """Enforce extension blocklist, text-only integrity, and file size ceiling."""
    normalized = normalize_repo_path(path)
    lower_path = normalized.lower()

    for ext in repo.blocked_extensions:
        if lower_path.endswith(ext):
            raise SecurityError(
                f"Writing files with blocked extension '{ext}' is forbidden: '{normalized}'."
            )

    if "\x00" in content:
        raise SecurityError(
            f"Binary NUL bytes detected in '{normalized}'. Only UTF-8 text files are allowed."
        )

    encoded = content.encode("utf-8")
    max_bytes = repo.max_file_size_kb * 1024
    if len(encoded) > max_bytes:
        raise SecurityError(
            f"File '{normalized}' is {len(encoded)} bytes, exceeding limit of "
            f"{repo.max_file_size_kb} KB."
        )

    return len(encoded)
