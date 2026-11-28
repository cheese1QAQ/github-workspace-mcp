"""Declarative multi-repository registry (repos.yaml)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

DEFAULT_BLOCKED_EXTENSIONS: list[str] = [
    ".gguf",
    ".safetensors",
    ".onnx",
    ".pt",
    ".pth",
    ".bin",
    ".ckpt",
    ".zip",
    ".tar",
    ".gz",
]

_ALIAS_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_GITHUB_REPO_RE = re.compile(r"^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$")


class PagesConfig(BaseModel):
    """Static site hosting metadata used to construct preview/published URLs."""

    provider: Literal["cloudflare_pages", "github_pages", "none"] = "none"
    preview_url_template: str | None = None
    published_url_template: str | None = None


class ConventionsConfig(BaseModel):
    """Repository commit and pull request conventions."""

    pr_template: str = ".github/pull_request_template.md"
    commit_style: Literal["conventional", "freeform"] = "conventional"


class ReadingNotesPresetConfig(BaseModel):
    """Optional preset for structured literature reading lists and paper notes."""

    enabled: bool = False
    reading_list: str = "docs/reading-list.md"
    progress_table: str = "notes/README.md"
    note_template: str = "notes/templates/paper-note.md"
    notes_dir: str = "notes"
    default_branch_prefix: str = "notes/"


class PresetsConfig(BaseModel):
    """Optional workflow presets attached to a repository."""

    reading_notes: ReadingNotesPresetConfig | None = None


class RepoConfig(BaseModel):
    """Single managed repository definition."""

    alias: str = ""
    github: str
    description: str = ""
    default_branch: str = "main"
    protected_branches: list[str] = Field(default_factory=lambda: ["main"])
    allowed_branch_prefixes: list[str] = Field(
        default_factory=lambda: ["notes/", "docs/", "feat/", "fix/", "research/"]
    )
    max_file_size_kb: int = Field(default=512, ge=16, le=4096)
    blocked_extensions: list[str] = Field(default_factory=lambda: list(DEFAULT_BLOCKED_EXTENSIONS))
    pages: PagesConfig = Field(default_factory=PagesConfig)
    conventions: ConventionsConfig = Field(default_factory=ConventionsConfig)
    presets: PresetsConfig = Field(default_factory=PresetsConfig)

    @field_validator("github")
    @classmethod
    def _validate_github_slug(cls, value: str) -> str:
        cleaned = value.strip()
        if not _GITHUB_REPO_RE.match(cleaned):
            raise ValueError(f"Invalid GitHub repository slug '{value}'; expected 'owner/repo'.")
        return cleaned

    @field_validator("blocked_extensions")
    @classmethod
    def _normalize_extensions(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for ext in value:
            cleaned = ext.strip().lower()
            if cleaned and not cleaned.startswith("."):
                cleaned = "." + cleaned
            if cleaned:
                normalized.append(cleaned)
        return normalized

    @property
    def owner(self) -> str:
        return self.github.split("/", 1)[0]

    @property
    def name(self) -> str:
        return self.github.split("/", 1)[1]

    @property
    def reading_notes_preset(self) -> ReadingNotesPresetConfig | None:
        if self.presets.reading_notes and self.presets.reading_notes.enabled:
            return self.presets.reading_notes
        return None

    def to_yaml_dict(self) -> dict[str, Any]:
        """Serialize to a clean dictionary omitting runtime-only alias key."""
        data = self.model_dump(exclude={"alias"}, exclude_none=True)
        if not data.get("presets"):
            data.pop("presets", None)
        return data


class RepoRegistry:
    """In-memory and YAML-backed registry of allowed repositories."""

    def __init__(self, repos: dict[str, RepoConfig] | None = None) -> None:
        self._repos: dict[str, RepoConfig] = {}
        if repos:
            for alias, cfg in repos.items():
                self.add(alias, cfg)

    @classmethod
    def load(cls, path: Path) -> RepoRegistry:
        if not path.exists():
            raise FileNotFoundError(
                f"Repository config not found at '{path}'. "
                "Run `gw-mcp init` or copy repos.example.yaml to repos.yaml."
            )
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError("repos.yaml must be a YAML mapping with top-level 'repos' key.")
        repos_map = raw.get("repos") or {}
        if not isinstance(repos_map, dict):
            raise ValueError("'repos' in repos.yaml must be a mapping of alias -> config.")
        registry = cls()
        for alias, entry in repos_map.items():
            if not isinstance(entry, dict):
                raise ValueError(f"Repository entry '{alias}' must be a mapping.")
            cfg = RepoConfig.model_validate({**entry, "alias": alias})
            registry.add(alias, cfg)
        return registry

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"repos": {alias: cfg.to_yaml_dict() for alias, cfg in self._repos.items()}}
        path.write_text(
            yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, indent=2),
            encoding="utf-8",
        )

    def add(self, alias: str, cfg: RepoConfig) -> None:
        if not _ALIAS_RE.match(alias):
            raise ValueError(
                f"Invalid repo alias '{alias}'. Use alphanumeric characters, '.', '_' or '-'."
            )
        self._repos[alias] = cfg.model_copy(update={"alias": alias})

    def remove(self, alias: str) -> bool:
        return self._repos.pop(alias, None) is not None

    def get(self, alias: str) -> RepoConfig:
        if alias not in self._repos:
            available = ", ".join(sorted(self._repos.keys())) or "(none)"
            raise KeyError(f"Unknown repository '{alias}'. Configured repos: {available}")
        return self._repos[alias]

    def list_all(self) -> list[RepoConfig]:
        return [self._repos[k] for k in sorted(self._repos.keys())]

    def __len__(self) -> int:
        return len(self._repos)
