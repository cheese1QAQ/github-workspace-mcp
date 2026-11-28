"""End-to-end ASGI tests for GitHub OAuth 2.1 flow and Streamable HTTP /mcp endpoint."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx

from github_workspace_mcp.config.registry import RepoConfig, RepoRegistry
from github_workspace_mcp.config.settings import Settings
from github_workspace_mcp.core.github_api import GitHubClient
from github_workspace_mcp.server.app import build_mcp_server


def _pkce_pair(verifier: str) -> tuple[str, str]:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


@pytest.mark.asyncio
async def test_github_oauth_allowlist_and_mcp_http_flow(tmp_path: Path) -> None:
    registry = RepoRegistry()
    registry.add("edge-mt-lab", RepoConfig(github="cheese1QAQ/edge-mt-lab", description="Lab"))

    settings = Settings(
        MCP_HOST="127.0.0.1",
        MCP_PORT=8080,
        MCP_PUBLIC_BASE_URL="https://mcp.example.com",
        MCP_DATA_DIR=tmp_path / "data",
        MCP_LOG_DIR=tmp_path / "logs",
        GITHUB_TOKEN="ghp-test",
        MCP_AUTH_MODE="github_oauth",
        GITHUB_OAUTH_CLIENT_ID="gh-client-123",
        GITHUB_OAUTH_CLIENT_SECRET="gh-secret-456",
        ALLOWED_GITHUB_USERS="cheese1QAQ",
        MCP_SESSION_SECRET="super-random-session-secret-32-chars!!",
    )

    oauth_http = httpx.AsyncClient()
    mcp_server, resources = build_mcp_server(
        settings,
        registry=registry,
        github=GitHubClient("ghp-test"),
        oauth_http_client=oauth_http,
    )
    app = mcp_server.streamable_http_app()

    transport = httpx.ASGITransport(app=app)
    headers = {"Host": "mcp.example.com"}

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="https://mcp.example.com") as client,
    ):
        # 1. Health check
        health = await client.get("/health", headers=headers)
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        # 2. OAuth metadata discovery
        as_meta = await client.get("/.well-known/oauth-authorization-server", headers=headers)
        assert as_meta.status_code == 200
        meta_json = as_meta.json()
        assert meta_json["issuer"].rstrip("/") == "https://mcp.example.com"
        assert meta_json["registration_endpoint"].endswith("/register")

        # 3. Unauthenticated /mcp must fail with 401
        unauth = await client.post(
            "/mcp",
            headers={**headers, "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert unauth.status_code == 401

        # 4. Dynamic client registration (RFC 7591)
        reg_resp = await client.post(
            "/register",
            headers=headers,
            json={
                "client_name": "Gemini Web Test",
                "redirect_uris": ["https://gemini.google.com/oauth/callback"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg_resp.status_code == 201
        client_id = reg_resp.json()["client_id"]

        verifier, challenge = _pkce_pair("test-pkce-verifier-string-longer-than-43-characters-0123456")

        # 5. Start authorize -> redirects to GitHub OAuth
        auth_resp = await client.get(
            "/authorize",
            headers=headers,
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "https://gemini.google.com/oauth/callback",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "workspace",
                "state": "client-state-xyz",
            },
            follow_redirects=False,
        )
        assert auth_resp.status_code == 302
        gh_loc = urlparse(auth_resp.headers["location"])
        assert gh_loc.netloc == "github.com"
        gh_state = parse_qs(gh_loc.query)["state"][0]

        # 6. Non-allowlisted GitHub user must be rejected with 403
        with respx.mock:
            respx.post("https://github.com/login/oauth/access_token").mock(
                return_value=httpx.Response(200, json={"access_token": "gho_intruder"})
            )
            respx.get("https://api.github.com/user").mock(
                return_value=httpx.Response(200, json={"login": "random_stranger"})
            )
            denied = await client.get(
                "/oauth/github/callback",
                headers=headers,
                params={"code": "gh-code-bad", "state": gh_state},
                follow_redirects=False,
            )
            assert denied.status_code == 403

        # 7. Retry authorize & complete with allowlisted user cheese1QAQ
        auth_resp2 = await client.get(
            "/authorize",
            headers=headers,
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "https://gemini.google.com/oauth/callback",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "workspace",
                "state": "client-state-ok",
            },
            follow_redirects=False,
        )
        gh_state2 = parse_qs(urlparse(auth_resp2.headers["location"]).query)["state"][0]

        with respx.mock:
            respx.post("https://github.com/login/oauth/access_token").mock(
                return_value=httpx.Response(200, json={"access_token": "gho_owner"})
            )
            respx.get("https://api.github.com/user").mock(
                return_value=httpx.Response(200, json={"login": "cheese1QAQ"})
            )
            cb = await client.get(
                "/oauth/github/callback",
                headers=headers,
                params={"code": "gh-code-good", "state": gh_state2},
                follow_redirects=False,
            )
            assert cb.status_code == 302
            cb_loc = urlparse(cb.headers["location"])
            assert cb_loc.netloc == "gemini.google.com"
            cb_params = parse_qs(cb_loc.query)
            mcp_code = cb_params["code"][0]
            assert cb_params["state"][0] == "client-state-ok"

        # 8. Exchange MCP auth code + PKCE verifier for access token
        tok_resp = await client.post(
            "/token",
            headers=headers,
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": mcp_code,
                "redirect_uri": "https://gemini.google.com/oauth/callback",
                "code_verifier": verifier,
            },
        )
        assert tok_resp.status_code == 200
        access_token = tok_resp.json()["access_token"]
        assert tok_resp.json()["refresh_token"]

        # 9. Invoke Streamable HTTP MCP tools/call list_repos with Bearer token
        mcp_headers = {
            **headers,
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
        }
        call_resp = await client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_repos", "arguments": {}},
            },
        )
        assert call_resp.status_code == 200
        body = call_resp.json()
        text_payload = body["result"]["content"][0]["text"]
        assert "edge-mt-lab" in text_payload

    await oauth_http.aclose()
    await resources.github.aclose()
    resources.store.close()
