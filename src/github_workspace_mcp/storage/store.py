"""SQLite-backed state store for zero-clone drafts and OAuth 2.1 tokens."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal


class QuotaExceededError(ValueError):
    """Raised when staged drafts would exceed the configured disk quota."""


@dataclass(frozen=True)
class DraftFile:
    """A single staged file modification in a working branch."""

    repo_alias: str
    branch: str
    path: str
    action: Literal["upsert", "delete"]
    content: str | None
    base_sha: str | None
    byte_size: int
    updated_at: float


@dataclass(frozen=True)
class StorageStats:
    """Summary of current SQLite storage usage."""

    db_file_bytes: int
    draft_count: int
    draft_bytes: int
    draft_quota_bytes: int
    oauth_clients: int
    active_access_tokens: int
    active_refresh_tokens: int


def hash_token(token: str) -> str:
    """Return a SHA-256 hex digest for storing tokens without plaintext."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class StateStore:
    """Thread-safe SQLite store keeping drafts and OAuth state compact."""

    def __init__(self, db_path: Path, *, draft_quota_bytes: int = 30 * 1024 * 1024) -> None:
        self.db_path = db_path
        self.draft_quota_bytes = draft_quota_bytes
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS repo_sessions (
                repo_alias TEXT PRIMARY KEY,
                branch TEXT NOT NULL,
                base_branch TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS draft_files (
                repo_alias TEXT NOT NULL,
                branch TEXT NOT NULL,
                path TEXT NOT NULL,
                action TEXT NOT NULL CHECK(action IN ('upsert', 'delete')),
                content TEXT,
                base_sha TEXT,
                byte_size INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL,
                PRIMARY KEY (repo_alias, branch, path)
            );

            CREATE TABLE IF NOT EXISTS oauth_clients (
                client_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS oauth_pending (
                state TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS oauth_codes (
                code TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS oauth_access_tokens (
                token_hash TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
                token_hash TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Working Branch Sessions
    # ------------------------------------------------------------------

    def set_active_branch(self, repo_alias: str, branch: str, base_branch: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO repo_sessions (repo_alias, branch, base_branch, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(repo_alias) DO UPDATE SET
                    branch = excluded.branch,
                    base_branch = excluded.base_branch,
                    updated_at = excluded.updated_at
                """,
                (repo_alias, branch, base_branch, now),
            )
            self._conn.commit()

    def get_active_branch(self, repo_alias: str) -> tuple[str, str] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT branch, base_branch FROM repo_sessions WHERE repo_alias = ?",
                (repo_alias,),
            ).fetchone()
            if row is None:
                return None
            return str(row["branch"]), str(row["base_branch"])

    # ------------------------------------------------------------------
    # Draft Files (Zero-Clone Staging)
    # ------------------------------------------------------------------

    def _total_draft_bytes(self) -> int:
        row = self._conn.execute("SELECT COALESCE(SUM(byte_size), 0) AS total FROM draft_files").fetchone()
        return int(row["total"]) if row else 0

    def put_draft(
        self,
        *,
        repo_alias: str,
        branch: str,
        path: str,
        content: str,
        base_sha: str | None = None,
    ) -> DraftFile:
        byte_size = len(content.encode("utf-8"))
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                "SELECT byte_size FROM draft_files WHERE repo_alias = ? AND branch = ? AND path = ?",
                (repo_alias, branch, path),
            ).fetchone()
            old_size = int(existing["byte_size"]) if existing else 0
            projected = self._total_draft_bytes() - old_size + byte_size
            if projected > self.draft_quota_bytes:
                raise QuotaExceededError(
                    f"Draft quota exceeded ({projected} > {self.draft_quota_bytes} bytes). "
                    "Commit open drafts or run `gw-mcp clean`."
                )

            self._conn.execute(
                """
                INSERT INTO draft_files (repo_alias, branch, path, action, content, base_sha, byte_size, updated_at)
                VALUES (?, ?, ?, 'upsert', ?, ?, ?, ?)
                ON CONFLICT(repo_alias, branch, path) DO UPDATE SET
                    action = 'upsert',
                    content = excluded.content,
                    base_sha = COALESCE(excluded.base_sha, draft_files.base_sha),
                    byte_size = excluded.byte_size,
                    updated_at = excluded.updated_at
                """,
                (repo_alias, branch, path, content, base_sha, byte_size, now),
            )
            self._conn.commit()
            return DraftFile(
                repo_alias=repo_alias,
                branch=branch,
                path=path,
                action="upsert",
                content=content,
                base_sha=base_sha,
                byte_size=byte_size,
                updated_at=now,
            )

    def mark_draft_deleted(
        self,
        *,
        repo_alias: str,
        branch: str,
        path: str,
        base_sha: str | None = None,
    ) -> DraftFile:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO draft_files (repo_alias, branch, path, action, content, base_sha, byte_size, updated_at)
                VALUES (?, ?, ?, 'delete', NULL, ?, 0, ?)
                ON CONFLICT(repo_alias, branch, path) DO UPDATE SET
                    action = 'delete',
                    content = NULL,
                    base_sha = COALESCE(excluded.base_sha, draft_files.base_sha),
                    byte_size = 0,
                    updated_at = excluded.updated_at
                """,
                (repo_alias, branch, path, base_sha, now),
            )
            self._conn.commit()
            return DraftFile(
                repo_alias=repo_alias,
                branch=branch,
                path=path,
                action="delete",
                content=None,
                base_sha=base_sha,
                byte_size=0,
                updated_at=now,
            )

    def get_draft(self, repo_alias: str, branch: str, path: str) -> DraftFile | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT repo_alias, branch, path, action, content, base_sha, byte_size, updated_at
                FROM draft_files
                WHERE repo_alias = ? AND branch = ? AND path = ?
                """,
                (repo_alias, branch, path),
            ).fetchone()
            return self._row_to_draft(row) if row else None

    def list_drafts(self, repo_alias: str, branch: str | None = None) -> list[DraftFile]:
        with self._lock:
            if branch is None:
                rows = self._conn.execute(
                    """
                    SELECT repo_alias, branch, path, action, content, base_sha, byte_size, updated_at
                    FROM draft_files
                    WHERE repo_alias = ?
                    ORDER BY branch, path
                    """,
                    (repo_alias,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT repo_alias, branch, path, action, content, base_sha, byte_size, updated_at
                    FROM draft_files
                    WHERE repo_alias = ? AND branch = ?
                    ORDER BY path
                    """,
                    (repo_alias, branch),
                ).fetchall()
            return [self._row_to_draft(row) for row in rows]

    def clear_branch_drafts(self, repo_alias: str, branch: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM draft_files WHERE repo_alias = ? AND branch = ?",
                (repo_alias, branch),
            )
            self._conn.commit()
            return cur.rowcount

    def clear_repo_state(self, repo_alias: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM draft_files WHERE repo_alias = ?",
                (repo_alias,),
            )
            self._conn.execute(
                "DELETE FROM repo_sessions WHERE repo_alias = ?",
                (repo_alias,),
            )
            self._conn.commit()
            return cur.rowcount

    @staticmethod
    def _row_to_draft(row: sqlite3.Row) -> DraftFile:
        action_raw = str(row["action"])
        action: Literal["upsert", "delete"] = "delete" if action_raw == "delete" else "upsert"
        return DraftFile(
            repo_alias=str(row["repo_alias"]),
            branch=str(row["branch"]),
            path=str(row["path"]),
            action=action,
            content=str(row["content"]) if row["content"] is not None else None,
            base_sha=str(row["base_sha"]) if row["base_sha"] is not None else None,
            byte_size=int(row["byte_size"]),
            updated_at=float(row["updated_at"]),
        )

    # ------------------------------------------------------------------
    # OAuth 2.1 State Persistence
    # ------------------------------------------------------------------

    def save_oauth_client(self, client_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO oauth_clients (client_id, payload_json, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET payload_json = excluded.payload_json
                """,
                (client_id, json.dumps(payload), time.time()),
            )
            self._conn.commit()

    def get_oauth_client(self, client_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM oauth_clients WHERE client_id = ?",
                (client_id,),
            ).fetchone()
            if row is None:
                return None
            return dict(json.loads(str(row["payload_json"])))

    def save_oauth_pending(self, state: str, payload: dict[str, Any], expires_at: float) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO oauth_pending (state, payload_json, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(state) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    expires_at = excluded.expires_at
                """,
                (state, json.dumps(payload), expires_at),
            )
            self._conn.commit()

    def pop_oauth_pending(self, state: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, expires_at FROM oauth_pending WHERE state = ?",
                (state,),
            ).fetchone()
            self._conn.execute("DELETE FROM oauth_pending WHERE state = ?", (state,))
            self._conn.commit()
            if row is None or float(row["expires_at"]) < now:
                return None
            return dict(json.loads(str(row["payload_json"])))

    def save_oauth_code(self, code: str, payload: dict[str, Any], expires_at: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO oauth_codes (code, payload_json, expires_at) VALUES (?, ?, ?)",
                (code, json.dumps(payload), expires_at),
            )
            self._conn.commit()

    def get_oauth_code(self, code: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, expires_at FROM oauth_codes WHERE code = ?",
                (code,),
            ).fetchone()
            if row is None or float(row["expires_at"]) < now:
                return None
            return dict(json.loads(str(row["payload_json"])))

    def delete_oauth_code(self, code: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM oauth_codes WHERE code = ?", (code,))
            self._conn.commit()

    def save_access_token(self, token: str, payload: dict[str, Any], expires_at: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO oauth_access_tokens (token_hash, payload_json, expires_at) VALUES (?, ?, ?)",
                (hash_token(token), json.dumps(payload), expires_at),
            )
            self._conn.commit()

    def get_access_token(self, token: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, expires_at FROM oauth_access_tokens WHERE token_hash = ?",
                (hash_token(token),),
            ).fetchone()
            if row is None or float(row["expires_at"]) < now:
                return None
            return dict(json.loads(str(row["payload_json"])))

    def delete_access_token(self, token: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM oauth_access_tokens WHERE token_hash = ?",
                (hash_token(token),),
            )
            self._conn.commit()

    def save_refresh_token(self, token: str, payload: dict[str, Any], expires_at: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO oauth_refresh_tokens (token_hash, payload_json, expires_at) VALUES (?, ?, ?)",
                (hash_token(token), json.dumps(payload), expires_at),
            )
            self._conn.commit()

    def get_refresh_token(self, token: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json, expires_at FROM oauth_refresh_tokens WHERE token_hash = ?",
                (hash_token(token),),
            ).fetchone()
            if row is None or float(row["expires_at"]) < now:
                return None
            return dict(json.loads(str(row["payload_json"])))

    def delete_refresh_token(self, token: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM oauth_refresh_tokens WHERE token_hash = ?",
                (hash_token(token),),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Maintenance & Diagnostics (10GB VPS friendly)
    # ------------------------------------------------------------------

    def cleanup_expired(self, *, draft_ttl_hours: int = 72) -> dict[str, int]:
        now = time.time()
        draft_cutoff = now - draft_ttl_hours * 3600
        with self._lock:
            drafts = self._conn.execute(
                "DELETE FROM draft_files WHERE updated_at < ?", (draft_cutoff,)
            ).rowcount
            pending = self._conn.execute(
                "DELETE FROM oauth_pending WHERE expires_at < ?", (now,)
            ).rowcount
            codes = self._conn.execute(
                "DELETE FROM oauth_codes WHERE expires_at < ?", (now,)
            ).rowcount
            access = self._conn.execute(
                "DELETE FROM oauth_access_tokens WHERE expires_at < ?", (now,)
            ).rowcount
            refresh = self._conn.execute(
                "DELETE FROM oauth_refresh_tokens WHERE expires_at < ?", (now,)
            ).rowcount
            self._conn.commit()
            self._conn.execute("VACUUM;")
        return {
            "expired_drafts": drafts,
            "expired_pending_logins": pending,
            "expired_codes": codes,
            "expired_access_tokens": access,
            "expired_refresh_tokens": refresh,
        }

    def stats(self) -> StorageStats:
        now = time.time()
        with self._lock:
            draft_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(byte_size), 0) AS total FROM draft_files"
            ).fetchone()
            clients_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM oauth_clients"
            ).fetchone()
            access_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM oauth_access_tokens WHERE expires_at >= ?", (now,)
            ).fetchone()
            refresh_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM oauth_refresh_tokens WHERE expires_at >= ?", (now,)
            ).fetchone()
        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        return StorageStats(
            db_file_bytes=db_bytes,
            draft_count=int(draft_row["cnt"]),
            draft_bytes=int(draft_row["total"]),
            draft_quota_bytes=self.draft_quota_bytes,
            oauth_clients=int(clients_row["cnt"]),
            active_access_tokens=int(access_row["cnt"]),
            active_refresh_tokens=int(refresh_row["cnt"]),
        )
