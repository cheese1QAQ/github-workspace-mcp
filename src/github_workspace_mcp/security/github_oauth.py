"""OAuth 2.1 server provider delegating user login to GitHub OAuth with allowlist."""

from __future__ import annotations

import hmac
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenVerifier,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl

from github_workspace_mcp.config.settings import Settings
from github_workspace_mcp.security.audit import AuditLogger
from github_workspace_mcp.storage.store import StateStore

GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_API_URL = "https://api.github.com/user"


class StaticBearerTokenVerifier(TokenVerifier):
    """Constant-time static Bearer token verifier for local development only."""

    def __init__(self, expected_token: str) -> None:
        self._expected_token = expected_token

    async def verify_token(self, token: str) -> AccessToken | None:
        if not self._expected_token or not token:
            return None
        if hmac.compare_digest(token, self._expected_token):
            return AccessToken(
                token=token,
                client_id="dev-bearer",
                scopes=["workspace"],
                subject="dev-bearer",
            )
        return None


class GitHubOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """MCP OAuth 2.1 Authorization Server backed by GitHub OAuth + SQLite."""

    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        audit: AuditLogger,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.audit = audit
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=httpx.Timeout(20.0))

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    @property
    def callback_url(self) -> str:
        return f"{self.settings.mcp_public_base_url}/oauth/github/callback"

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.store.get_oauth_client(client_id)
        if raw is None:
            return None
        return OAuthClientInformationFull.model_validate(raw)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise ValueError("client_id is required during dynamic client registration.")
        self.store.save_oauth_client(
            client_info.client_id, client_info.model_dump(mode="json", exclude_none=True)
        )
        self.audit.record(
            action="oauth.register_client",
            status="ok",
            actor=client_info.client_id,
            detail={"client_name": client_info.client_name},
        )

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        gh_state = secrets.token_urlsafe(32)
        pending_payload: dict[str, Any] = {
            "client_id": client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "code_challenge": params.code_challenge,
            "scopes": list(params.scopes or ["workspace"]),
            "state": params.state,
            "resource": params.resource,
        }
        self.store.save_oauth_pending(gh_state, pending_payload, expires_at=time.time() + 600)

        query = urlencode(
            {
                "client_id": self.settings.github_oauth_client_id,
                "redirect_uri": self.callback_url,
                "scope": "read:user",
                "state": gh_state,
            }
        )
        return f"{GITHUB_AUTHORIZE_URL}?{query}"

    async def handle_github_callback(self, *, code: str, state: str) -> str:
        """Complete GitHub OAuth login, verify user allowlist, and mint an MCP auth code."""
        pending = self.store.pop_oauth_pending(state)
        if pending is None:
            self.audit.record(action="oauth.callback", status="error", detail={"reason": "invalid_state"})
            raise PermissionError("OAuth login state is invalid or expired. Please retry sign-in.")

        token_resp = await self._http.post(
            GITHUB_TOKEN_URL,
            data={
                "client_id": self.settings.github_oauth_client_id,
                "client_secret": self.settings.github_oauth_client_secret,
                "code": code,
                "redirect_uri": self.callback_url,
            },
            headers={"Accept": "application/json", "User-Agent": "github-workspace-mcp/0.1.0"},
        )
        if token_resp.status_code >= 400:
            raise PermissionError(f"GitHub token exchange failed ({token_resp.status_code}).")
        token_data = token_resp.json()
        gh_access_token = token_data.get("access_token")
        if not gh_access_token:
            err_desc = token_data.get("error_description") or token_data.get("error") or "no_token"
            raise PermissionError(f"GitHub OAuth failed: {err_desc}")

        user_resp = await self._http.get(
            GITHUB_USER_API_URL,
            headers={
                "Authorization": f"Bearer {gh_access_token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "github-workspace-mcp/0.1.0",
            },
        )
        if user_resp.status_code >= 400:
            raise PermissionError(f"Failed to verify GitHub user ({user_resp.status_code}).")
        user_data = user_resp.json()
        login = str(user_data.get("login", "")).strip()

        if not login or login.lower() not in self.settings.allowed_users_set:
            self.audit.record(
                action="oauth.denied",
                status="forbidden",
                actor=login or "unknown",
                detail={"client_id": pending.get("client_id")},
            )
            raise PermissionError(
                f"GitHub user '{login or 'unknown'}' is not in ALLOWED_GITHUB_USERS."
            )

        mcp_code = secrets.token_urlsafe(32)
        expires_at = time.time() + 300
        code_payload: dict[str, Any] = {
            "code": mcp_code,
            "client_id": pending["client_id"],
            "redirect_uri": pending["redirect_uri"],
            "redirect_uri_provided_explicitly": bool(pending["redirect_uri_provided_explicitly"]),
            "code_challenge": pending["code_challenge"],
            "scopes": list(pending.get("scopes") or ["workspace"]),
            "resource": pending.get("resource"),
            "subject": login,
            "expires_at": expires_at,
        }
        self.store.save_oauth_code(mcp_code, code_payload, expires_at=expires_at)
        self.audit.record(
            action="oauth.authorized",
            status="ok",
            actor=login,
            detail={"client_id": pending["client_id"]},
        )

        return construct_redirect_uri(
            str(pending["redirect_uri"]),
            code=mcp_code,
            state=pending.get("state"),
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        raw = self.store.get_oauth_code(authorization_code)
        if raw is None or raw.get("client_id") != client.client_id:
            return None
        return AuthorizationCode(
            code=str(raw["code"]),
            scopes=list(raw.get("scopes") or ["workspace"]),
            expires_at=float(raw["expires_at"]),
            client_id=str(raw["client_id"]),
            code_challenge=str(raw["code_challenge"]),
            redirect_uri=AnyUrl(str(raw["redirect_uri"])),
            redirect_uri_provided_explicitly=bool(raw["redirect_uri_provided_explicitly"]),
            resource=str(raw["resource"]) if raw.get("resource") else None,
            subject=str(raw["subject"]) if raw.get("subject") else None,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        self.store.delete_oauth_code(authorization_code.code)
        return self._issue_tokens(
            client_id=client.client_id or authorization_code.client_id,
            scopes=authorization_code.scopes or ["workspace"],
            subject=authorization_code.subject,
            resource=authorization_code.resource,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        raw = self.store.get_refresh_token(refresh_token)
        if raw is None or raw.get("client_id") != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=str(raw["client_id"]),
            scopes=list(raw.get("scopes") or ["workspace"]),
            expires_at=int(raw["expires_at"]) if raw.get("expires_at") is not None else None,
            resource=str(raw["resource"]) if raw.get("resource") else None,
            subject=str(raw["subject"]) if raw.get("subject") else None,
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        # Rotate refresh token on every exchange
        self.store.delete_refresh_token(refresh_token.token)
        granted_scopes = scopes or refresh_token.scopes or ["workspace"]
        return self._issue_tokens(
            client_id=client.client_id or refresh_token.client_id,
            scopes=granted_scopes,
            subject=refresh_token.subject,
            resource=refresh_token.resource,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        raw = self.store.get_access_token(token)
        if raw is None:
            return None
        return AccessToken(
            token=token,
            client_id=str(raw["client_id"]),
            scopes=list(raw.get("scopes") or ["workspace"]),
            expires_at=int(raw["expires_at"]) if raw.get("expires_at") is not None else None,
            resource=str(raw["resource"]) if raw.get("resource") else None,
            subject=str(raw["subject"]) if raw.get("subject") else None,
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if isinstance(token, AccessToken):
            self.store.delete_access_token(token.token)
        else:
            self.store.delete_refresh_token(token.token)

    def _issue_tokens(
        self,
        *,
        client_id: str,
        scopes: list[str],
        subject: str | None,
        resource: str | None,
    ) -> OAuthToken:
        now = int(time.time())
        access_ttl = self.settings.mcp_access_token_ttl_seconds
        refresh_ttl = self.settings.mcp_refresh_token_ttl_seconds
        access_token = secrets.token_urlsafe(36)
        refresh_token = secrets.token_urlsafe(36)

        access_payload = {
            "client_id": client_id,
            "scopes": scopes,
            "subject": subject,
            "resource": resource,
            "expires_at": now + access_ttl,
        }
        refresh_payload = {
            "client_id": client_id,
            "scopes": scopes,
            "subject": subject,
            "resource": resource,
            "expires_at": now + refresh_ttl,
        }
        self.store.save_access_token(access_token, access_payload, expires_at=float(now + access_ttl))
        self.store.save_refresh_token(
            refresh_token, refresh_payload, expires_at=float(now + refresh_ttl)
        )
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=access_ttl,
            scope=" ".join(scopes),
            refresh_token=refresh_token,
        )


def public_issuer_url(settings: Settings) -> AnyHttpUrl:
    return AnyHttpUrl(settings.mcp_public_base_url)
