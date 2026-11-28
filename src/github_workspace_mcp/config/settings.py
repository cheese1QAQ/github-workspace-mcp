"""Application settings loaded from environment / .env."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOCAL_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class Settings(BaseSettings):
    """Runtime configuration for github-workspace-mcp."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Network binding (localhost-only by default for zero exposed ports)
    mcp_host: str = Field(default="127.0.0.1", alias="MCP_HOST")
    mcp_port: int = Field(default=8080, ge=1, le=65535, alias="MCP_PORT")
    mcp_allow_non_local_bind: bool = Field(default=False, alias="MCP_ALLOW_NON_LOCAL_BIND")
    mcp_public_base_url: str = Field(default="http://127.0.0.1:8080", alias="MCP_PUBLIC_BASE_URL")

    # Paths & disk quotas (designed for 10GB VPS)
    mcp_repos_config_path: Path = Field(default=Path("./repos.yaml"), alias="MCP_REPOS_CONFIG_PATH")
    mcp_data_dir: Path = Field(default=Path("./data"), alias="MCP_DATA_DIR")
    mcp_log_dir: Path = Field(default=Path("./logs"), alias="MCP_LOG_DIR")
    mcp_draft_quota_mb: int = Field(default=30, ge=1, le=512, alias="MCP_DRAFT_QUOTA_MB")
    mcp_draft_ttl_hours: int = Field(default=72, ge=1, le=720, alias="MCP_DRAFT_TTL_HOURS")

    # GitHub API token (Fine-grained PAT scoped only to configured repos)
    github_token: str = Field(default="", alias="GITHUB_TOKEN")

    # OAuth 2.1 & Auth mode
    mcp_auth_mode: Literal["github_oauth", "bearer"] = Field(
        default="github_oauth", alias="MCP_AUTH_MODE"
    )
    github_oauth_client_id: str = Field(default="", alias="GITHUB_OAUTH_CLIENT_ID")
    github_oauth_client_secret: str = Field(default="", alias="GITHUB_OAUTH_CLIENT_SECRET")
    allowed_github_users: str = Field(default="", alias="ALLOWED_GITHUB_USERS")
    mcp_session_secret: str = Field(default="", alias="MCP_SESSION_SECRET")
    mcp_access_token_ttl_seconds: int = Field(
        default=3600, ge=300, le=86400, alias="MCP_ACCESS_TOKEN_TTL_SECONDS"
    )
    mcp_refresh_token_ttl_seconds: int = Field(
        default=2592000, ge=3600, le=7776000, alias="MCP_REFRESH_TOKEN_TTL_SECONDS"
    )
    mcp_dev_bearer_token: str = Field(default="", alias="MCP_DEV_BEARER_TOKEN")

    @field_validator("mcp_public_base_url")
    @classmethod
    def _strip_trailing_slash(cls, v: str) -> str:
        return v.strip().rstrip("/")

    @property
    def db_path(self) -> Path:
        return self.mcp_data_dir / "state.db"

    @property
    def audit_log_path(self) -> Path:
        return self.mcp_log_dir / "audit.jsonl"

    @property
    def draft_quota_bytes(self) -> int:
        return self.mcp_draft_quota_mb * 1024 * 1024

    @property
    def allowed_users_set(self) -> set[str]:
        return {u.strip().lower() for u in self.allowed_github_users.split(",") if u.strip()}

    def validate_network_binding(self) -> None:
        """Refuse non-localhost binding unless explicitly overridden."""
        if self.mcp_host not in LOCAL_BIND_HOSTS and not self.mcp_allow_non_local_bind:
            raise ValueError(
                f"Refusing to bind non-local host '{self.mcp_host}'. "
                "Keep MCP_HOST=127.0.0.1 behind Cloudflare Tunnel / 443 reverse proxy, "
                "or explicitly set MCP_ALLOW_NON_LOCAL_BIND=true if you know what you are doing."
            )

    def validate_auth_config(self) -> None:
        """Ensure required secrets exist for the chosen auth mode."""
        if self.mcp_auth_mode == "github_oauth":
            missing: list[str] = []
            if not self.github_oauth_client_id:
                missing.append("GITHUB_OAUTH_CLIENT_ID")
            if not self.github_oauth_client_secret:
                missing.append("GITHUB_OAUTH_CLIENT_SECRET")
            if not self.allowed_users_set:
                missing.append("ALLOWED_GITHUB_USERS")
            if len(self.mcp_session_secret) < 16:
                missing.append("MCP_SESSION_SECRET (>= 16 chars)")
            if missing:
                raise ValueError(
                    "Invalid github_oauth configuration; missing: " + ", ".join(missing)
                )
        elif self.mcp_auth_mode == "bearer" and len(self.mcp_dev_bearer_token) < 16:
            raise ValueError(
                "MCP_AUTH_MODE=bearer requires MCP_DEV_BEARER_TOKEN with at least 16 characters."
            )
