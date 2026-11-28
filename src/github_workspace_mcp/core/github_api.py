"""Async GitHub REST & Git Data API client for zero-clone operations."""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

import httpx

from github_workspace_mcp.storage.store import DraftFile


class GitHubAPIError(RuntimeError):
    """Raised when a GitHub API request fails."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(f"GitHub API error ({status_code}): {message}")


class GitHubClient:
    """Thin async GitHub REST + Git Data API wrapper."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = "https://api.github.com",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(30.0),
            headers=self._default_headers(),
        )

    def _default_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "github-workspace-mcp/0.1.0",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        url = path if path.startswith("http") else f"{self._base_url}{path}"
        resp = await self._client.request(
            method,
            url,
            params=params,
            json=json_body,
            headers=self._default_headers(),
        )
        if allow_404 and resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            try:
                err_data = resp.json()
                detail = str(err_data.get("message", resp.text))
            except Exception:
                detail = resp.text[:500]
            raise GitHubAPIError(resp.status_code, detail)
        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    async def get_authenticated_user(self) -> dict[str, Any]:
        return dict(await self._request("GET", "/user"))

    async def get_repo(self, owner: str, repo: str) -> dict[str, Any]:
        return dict(await self._request("GET", f"/repos/{owner}/{repo}"))

    async def list_branches(self, owner: str, repo: str, *, per_page: int = 100) -> list[dict[str, Any]]:
        data = await self._request(
            "GET", f"/repos/{owner}/{repo}/branches", params={"per_page": per_page}
        )
        return [dict(item) for item in data] if isinstance(data, list) else []

    async def get_branch_sha(self, owner: str, repo: str, branch: str) -> str | None:
        encoded = quote(branch, safe="/")
        data = await self._request(
            "GET", f"/repos/{owner}/{repo}/git/ref/heads/{encoded}", allow_404=True
        )
        if not data:
            return None
        obj = data.get("object") or {}
        sha = obj.get("sha")
        return str(sha) if sha else None

    async def create_branch(self, owner: str, repo: str, branch: str, from_sha: str) -> dict[str, Any]:
        return dict(
            await self._request(
                "POST",
                f"/repos/{owner}/{repo}/git/refs",
                json_body={"ref": f"refs/heads/{branch}", "sha": from_sha},
            )
        )

    async def get_tree(self, owner: str, repo: str, ref: str) -> list[dict[str, Any]]:
        encoded_ref = quote(ref, safe="")
        data = await self._request(
            "GET",
            f"/repos/{owner}/{repo}/git/trees/{encoded_ref}",
            params={"recursive": "1"},
            allow_404=True,
        )
        if not data:
            return []
        tree = data.get("tree") or []
        return [dict(item) for item in tree]

    async def get_file(self, owner: str, repo: str, path: str, ref: str) -> tuple[str, str] | None:
        encoded_path = quote(path.lstrip("/"), safe="/")
        data = await self._request(
            "GET",
            f"/repos/{owner}/{repo}/contents/{encoded_path}",
            params={"ref": ref},
            allow_404=True,
        )
        if not data or not isinstance(data, dict):
            return None
        if data.get("type") != "file":
            raise GitHubAPIError(400, f"Path '{path}' is not a file.")
        sha = str(data.get("sha", ""))
        encoding = data.get("encoding")
        if encoding == "base64" and isinstance(data.get("content"), str):
            raw_bytes = base64.b64decode(data["content"])
            return raw_bytes.decode("utf-8"), sha
        if data.get("download_url"):
            raw_resp = await self._client.get(str(data["download_url"]), headers=self._default_headers())
            if raw_resp.status_code >= 400:
                raise GitHubAPIError(raw_resp.status_code, raw_resp.text[:300])
            return raw_resp.text, sha
        raise GitHubAPIError(500, f"Unsupported GitHub content encoding for '{path}': {encoding}")

    async def search_code(
        self, owner: str, repo: str, query: str, *, per_page: int = 20
    ) -> list[dict[str, Any]]:
        data = await self._request(
            "GET",
            "/search/code",
            params={"q": f"{query} repo:{owner}/{repo}", "per_page": per_page},
        )
        items = data.get("items") or []
        return [dict(item) for item in items]

    async def commit_files_atomic(
        self,
        owner: str,
        repo: str,
        *,
        branch: str,
        base_branch: str,
        files: list[DraftFile],
        commit_message: str,
    ) -> dict[str, Any]:
        """Atomically commit multiple draft upserts/deletes via GitHub Git Data API."""
        if not files:
            raise ValueError("Cannot create an empty commit with no staged files.")

        created_branch = False
        parent_sha = await self.get_branch_sha(owner, repo, branch)
        if parent_sha is None:
            base_sha = await self.get_branch_sha(owner, repo, base_branch)
            if base_sha is None:
                raise GitHubAPIError(404, f"Base branch '{base_branch}' not found in {owner}/{repo}.")
            await self.create_branch(owner, repo, branch, base_sha)
            parent_sha = base_sha
            created_branch = True

        parent_commit = await self._request(
            "GET", f"/repos/{owner}/{repo}/git/commits/{parent_sha}"
        )
        base_tree_sha = str(parent_commit["tree"]["sha"])

        tree_entries: list[dict[str, Any]] = []
        for draft in files:
            if draft.action == "delete":
                tree_entries.append(
                    {
                        "path": draft.path,
                        "mode": "100644",
                        "type": "blob",
                        "sha": None,
                    }
                )
            else:
                blob = await self._request(
                    "POST",
                    f"/repos/{owner}/{repo}/git/blobs",
                    json_body={"content": draft.content or "", "encoding": "utf-8"},
                )
                tree_entries.append(
                    {
                        "path": draft.path,
                        "mode": "100644",
                        "type": "blob",
                        "sha": str(blob["sha"]),
                    }
                )

        new_tree = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/trees",
            json_body={"base_tree": base_tree_sha, "tree": tree_entries},
        )
        new_commit = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/commits",
            json_body={
                "message": commit_message,
                "tree": str(new_tree["sha"]),
                "parents": [parent_sha],
            },
        )
        new_commit_sha = str(new_commit["sha"])

        encoded_branch = quote(branch, safe="/")
        await self._request(
            "PATCH",
            f"/repos/{owner}/{repo}/git/refs/heads/{encoded_branch}",
            json_body={"sha": new_commit_sha, "force": False},
        )

        return {
            "branch": branch,
            "base_branch": base_branch,
            "commit_sha": new_commit_sha,
            "created_branch": created_branch,
            "file_count": len(files),
        }

    async def find_open_pr(
        self, owner: str, repo: str, *, head_branch: str, base_branch: str
    ) -> dict[str, Any] | None:
        data = await self._request(
            "GET",
            f"/repos/{owner}/{repo}/pulls",
            params={"state": "open", "head": f"{owner}:{head_branch}", "base": base_branch},
        )
        if isinstance(data, list) and data:
            return dict(data[0])
        return None

    async def create_or_update_pr(
        self,
        owner: str,
        repo: str,
        *,
        title: str,
        body: str,
        head_branch: str,
        base_branch: str,
        draft: bool = False,
    ) -> dict[str, Any]:
        existing = await self.find_open_pr(
            owner, repo, head_branch=head_branch, base_branch=base_branch
        )
        if existing:
            pr_number = int(existing["number"])
            updated = await self._request(
                "PATCH",
                f"/repos/{owner}/{repo}/pulls/{pr_number}",
                json_body={"title": title, "body": body},
            )
            return {
                "action": "updated",
                "number": int(updated["number"]),
                "url": str(updated["html_url"]),
                "title": str(updated["title"]),
                "draft": bool(updated.get("draft", False)),
            }

        created = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            json_body={
                "title": title,
                "body": body,
                "head": head_branch,
                "base": base_branch,
                "draft": draft,
            },
        )
        return {
            "action": "created",
            "number": int(created["number"]),
            "url": str(created["html_url"]),
            "title": str(created["title"]),
            "draft": bool(created.get("draft", False)),
        }
