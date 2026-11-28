"""Rotating JSONL audit logger with strict disk footprint bounds."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


class AuditLogger:
    """Writes bounded rotating JSONL audit entries (safe for 10GB VPS)."""

    def __init__(
        self,
        log_path: Path,
        *,
        max_bytes: int = 5 * 1024 * 1024,
        backup_count: int = 3,
    ) -> None:
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        logger_name = f"github_workspace_mcp.audit.{log_path.resolve()}"
        self._logger = logging.getLogger(logger_name)
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False

        if not self._logger.handlers:
            handler = RotatingFileHandler(
                self.log_path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._logger.addHandler(handler)

    def record(
        self,
        *,
        action: str,
        status: str,
        actor: str = "unknown",
        repo: str | None = None,
        branch: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "ts": datetime.now(tz=UTC).isoformat(),
            "action": action,
            "status": status,
            "actor": actor,
        }
        if repo is not None:
            entry["repo"] = repo
        if branch is not None:
            entry["branch"] = branch
        if detail:
            entry["detail"] = detail
        self._logger.info(json.dumps(entry, ensure_ascii=False))
