"""NEX Sandbox Controller — Persistent Local Execution State Store (Step 17.3).

Persists execution metadata atomically on the controller's staging volume so
restarts preserve active/terminal status, enable orphan reconciliation against
known records, and avoid spurious 404 responses during controller restarts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.logging import scrub_secrets
from app.engine.contracts import SandboxExecutionResult

logger = logging.getLogger("sandbox_controller.state_store")

STATE_DIR_NAME = ".controller_state"
_SAFE_EXEC_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{7,63}$")


@dataclass(slots=True)
class PersistedExecutionState:
    """Envelope combining public result contract with internal recovery fields."""

    result: SandboxExecutionResult
    container_id: str = ""
    deadline_epoch: float | None = None
    updated_at_epoch: float = 0.0


class ExecutionStateStore:
    """Atomic JSON file persistence stored inside `<sandbox_staging_dir>/.controller_state`."""

    def __init__(self, staging_dir: str) -> None:
        self._dir = Path(staging_dir) / STATE_DIR_NAME

    def _safe_path(self, execution_id: str) -> Path | None:
        exec_id = execution_id.strip().lower()
        if not _SAFE_EXEC_RE.fullmatch(exec_id):
            return None
        return self._dir / f"{exec_id}.json"

    def save(
        self,
        result: SandboxExecutionResult,
        *,
        container_id: str = "",
        deadline_epoch: float | None = None,
    ) -> None:
        """Atomically persist scrubbed execution state (0600)."""
        target = self._safe_path(result.execution_id)
        if target is None:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            safe_res = result.model_copy(
                update={
                    "stdout_excerpt": scrub_secrets(result.stdout_excerpt),
                    "stderr_excerpt": scrub_secrets(result.stderr_excerpt),
                    "error_message": scrub_secrets(result.error_message),
                    "log_stream_error": scrub_secrets(result.log_stream_error),
                }
            )
            payload: dict[str, Any] = {
                "result": safe_res.model_dump(mode="json"),
                "container_id": container_id,
                "deadline_epoch": deadline_epoch,
                "updated_at_epoch": time.time(),
            }
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".tmp-{result.execution_id}-",
                suffix=".json",
                dir=str(self._dir),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, separators=(",", ":"))
                os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as exc:
            logger.warning(
                "Failed persisting controller state [exec=%s]: %s",
                result.execution_id,
                exc,
            )

    def load(self, execution_id: str) -> PersistedExecutionState | None:
        """Load persisted envelope for a single execution ID, or None if missing/corrupt."""
        target = self._safe_path(execution_id)
        if target is None or not target.is_file():
            return None
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("result"), dict):
                return None
            res = SandboxExecutionResult.model_validate(raw["result"])
            return PersistedExecutionState(
                result=res,
                container_id=str(raw.get("container_id") or ""),
                deadline_epoch=(
                    float(raw["deadline_epoch"])
                    if raw.get("deadline_epoch") is not None
                    else None
                ),
                updated_at_epoch=float(raw.get("updated_at_epoch") or 0.0),
            )
        except Exception as exc:
            logger.warning("Ignoring unreadable state file [exec=%s]: %s", execution_id, exc)
            return None

    def list_all(self) -> list[PersistedExecutionState]:
        """Return all valid persisted execution states."""
        if not self._dir.is_dir():
            return []
        states: list[PersistedExecutionState] = []
        for entry in self._dir.iterdir():
            if not entry.is_file() or not entry.name.endswith(".json") or entry.name.startswith(".tmp-"):
                continue
            loaded = self.load(entry.stem)
            if loaded is not None:
                states.append(loaded)
        return states

    def delete(self, execution_id: str) -> None:
        target = self._safe_path(execution_id)
        if target is not None and target.exists():
            try:
                target.unlink()
            except OSError:
                pass
