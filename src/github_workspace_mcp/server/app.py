"""Starlette/FastMCP ASGI server entrypoint with OAuth 2.1 and localhost guard."""

from __future__ import annotations

import html
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from github_workspace_mcp import __version__
from github_workspace_mcp.config.registry import RepoRegistry
from github_workspace_mcp.config.settings import Settings
from github_workspace_mcp.core.github_api import GitHubClient
from github_workspace_mcp.core.presets.reading_notes import ReadingNotesService
from github_workspace_mcp.core.workspace import WorkspaceService
from github_workspace_mcp.security.audit import AuditLogger
from github_workspace_mcp.security.github_oauth import (
    GitHubOAuthProvider,
    StaticBearerTokenVerifier,
)
from github_workspace_mcp.storage.store import StateStore


@dataclass
class AppResources:
    """Holds instantiated runtime services for testing or lifecycle cleanup."""

    settings: Settings
    registry: RepoRegistry
    store: StateStore
    github: GitHubClient
    audit: AuditLogger
    workspace: WorkspaceService
    reading_notes: ReadingNotesService
    oauth_provider: GitHubOAuthProvider | None


def _build_transport_security(settings: Settings) -> TransportSecuritySettings:
    allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*", "testserver"]
    allowed_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://testserver"]

    parsed = urlparse(settings.mcp_public_base_url)
    if parsed.netloc:
        allowed_hosts.append(parsed.netloc)
        if parsed.hostname and parsed.hostname not in allowed_hosts:
            allowed_hosts.append(parsed.hostname)
        if parsed.scheme:
            allowed_origins.append(f"{parsed.scheme}://{parsed.netloc}")

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def build_mcp_server(
    settings: Settings,
    *,
    registry: RepoRegistry | None = None,
    store: StateStore | None = None,
    github: GitHubClient | None = None,
    oauth_http_client: httpx.AsyncClient | None = None,
    notes_http_client: httpx.AsyncClient | None = None,
) -> tuple[FastMCP, AppResources]:
    """Assemble FastMCP with zero-clone workspace services and OAuth 2.1 auth."""
    settings.validate_network_binding()
    settings.validate_auth_config()

    loaded_registry = registry or RepoRegistry.load(settings.mcp_repos_config_path)
    state_store = store or StateStore(
        settings.db_path, draft_quota_bytes=settings.draft_quota_bytes
    )
    audit = AuditLogger(settings.audit_log_path)
    gh_client = github or GitHubClient(settings.github_token)
    workspace = WorkspaceService(loaded_registry, state_store, gh_client, audit)
    reading_notes = ReadingNotesService(workspace, http_client=notes_http_client)

    oauth_provider: GitHubOAuthProvider | None = None
    token_verifier: StaticBearerTokenVerifier | None = None
    auth_settings: AuthSettings | None = None

    if settings.mcp_auth_mode == "github_oauth":
        oauth_provider = GitHubOAuthProvider(
            settings, state_store, audit, http_client=oauth_http_client
        )
        auth_settings = AuthSettings(
            issuer_url=AnyHttpUrl(settings.mcp_public_base_url),
            resource_server_url=AnyHttpUrl(f"{settings.mcp_public_base_url}/mcp"),
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=["workspace"],
                default_scopes=["workspace"],
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=["workspace"],
            validate_token_resource=False,
        )
    else:
        token_verifier = StaticBearerTokenVerifier(settings.mcp_dev_bearer_token)
        auth_settings = AuthSettings(
            issuer_url=AnyHttpUrl(settings.mcp_public_base_url),
            resource_server_url=AnyHttpUrl(f"{settings.mcp_public_base_url}/mcp"),
            required_scopes=["workspace"],
            validate_token_resource=False,
        )

    mcp = FastMCP(
        name="github-workspace-mcp",
        instructions=(
            "Zero-clone multi-repository GitHub workspace server. "
            "Always call `list_repos` first, work on an allowed non-protected branch via "
            "`manage_branch` or `scaffold_paper_note`, edit files with `write_file` / "
            "`patch_file` / `append_file`, review with `draft_status_and_diff`, and submit via "
            "`commit_and_open_pr`."
        ),
        auth_server_provider=oauth_provider,
        token_verifier=token_verifier,
        auth=auth_settings,
        host=settings.mcp_host,
        port=settings.mcp_port,
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=_build_transport_security(settings),
    )

    from github_workspace_mcp.server.tools import register_tools

    register_tools(mcp, workspace, reading_notes)

    @mcp.custom_route("/health", methods=["GET"])  # type: ignore[untyped-decorator]
    async def health(_request: Request) -> Response:
        stats = state_store.stats()
        return JSONResponse(
            {
                "status": "ok",
                "version": __version__,
                "auth_mode": settings.mcp_auth_mode,
                "repos_configured": len(loaded_registry),
                "staged_drafts": stats.draft_count,
                "draft_bytes": stats.draft_bytes,
            }
        )

    if oauth_provider is not None:

        @mcp.custom_route("/oauth/github/callback", methods=["GET"])  # type: ignore[untyped-decorator]
        async def github_oauth_callback(request: Request) -> Response:
            err = request.query_params.get("error")
            if err:
                desc = request.query_params.get("error_description") or err
                return HTMLResponse(
                    f"<h1>GitHub OAuth Cancelled</h1><p>{html.escape(desc)}</p>",
                    status_code=400,
                )
            code = request.query_params.get("code", "")
            state = request.query_params.get("state", "")
            if not code or not state:
                return HTMLResponse(
                    "<h1>Invalid OAuth Callback</h1><p>Missing code or state parameter.</p>",
                    status_code=400,
                )
            try:
                redirect_target = await oauth_provider.handle_github_callback(
                    code=code, state=state
                )
                return RedirectResponse(url=redirect_target, status_code=302)
            except PermissionError as exc:
                return HTMLResponse(
                    f"<h1>Access Denied</h1><p>{html.escape(str(exc))}</p>",
                    status_code=403,
                )

    resources = AppResources(
        settings=settings,
        registry=loaded_registry,
        store=state_store,
        github=gh_client,
        audit=audit,
        workspace=workspace,
        reading_notes=reading_notes,
        oauth_provider=oauth_provider,
    )
    return mcp, resources


def create_asgi_app(
    settings: Settings | None = None,
    *,
    registry: RepoRegistry | None = None,
    store: StateStore | None = None,
    github: GitHubClient | None = None,
    oauth_http_client: httpx.AsyncClient | None = None,
    notes_http_client: httpx.AsyncClient | None = None,
) -> Starlette:
    cfg = settings or Settings()
    mcp, _ = build_mcp_server(
        cfg,
        registry=registry,
        store=store,
        github=github,
        oauth_http_client=oauth_http_client,
        notes_http_client=notes_http_client,
    )
    return mcp.streamable_http_app()


def run_cli_server() -> None:
    """Entrypoint for `github-workspace-mcp` and `gw-mcp serve`."""
    settings = Settings()
    app = create_asgi_app(settings)
    uvicorn.run(
        app,
        host=settings.mcp_host,
        port=settings.mcp_port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )
