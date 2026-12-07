"""Idempotent migration ledger preventing duplicate imports across incremental runs."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from codex2agy.platform_ops import atomic_write_bytes


class MigrationLedger:
    """Tracks migrated Codex threads, projects, and automations."""

    def __init__(self, gemini_home: Path) -> None:
        self.path = gemini_home / "codex2agy-ledger.json"
        self.data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"version": 1, "projects": {}, "sessions": {}, "automations": {}}
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                loaded.setdefault("version", 1)
                loaded.setdefault("projects", {})
                loaded.setdefault("sessions", {})
                loaded.setdefault("automations", {})
                return loaded
        except (OSError, json.JSONDecodeError):
            pass
        return {"version": 1, "projects": {}, "sessions": {}, "automations": {}}

    def save(self) -> None:
        atomic_write_bytes(
            self.path,
            json.dumps(self.data, indent=2, ensure_ascii=False).encode("utf-8"),
            overwrite=True,
        )

    def get_session_target_id(self, codex_thread_id: str) -> str | None:
        entry = self.data["sessions"].get(codex_thread_id)
        if isinstance(entry, dict):
            val = entry.get("agy_conversation_id")
            return val if isinstance(val, str) else None
        return None

    def record_session(
        self,
        codex_thread_id: str,
        *,
        agy_conversation_id: str,
        project_id: str,
        title: str,
        step_count: int,
    ) -> None:
        self.data["sessions"][codex_thread_id] = {
            "agy_conversation_id": agy_conversation_id,
            "project_id": project_id,
            "title": title,
            "step_count": step_count,
            "migrated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }

    def record_project(self, codex_project_id: str, *, agy_project_id: str, name: str) -> None:
        self.data["projects"][codex_project_id] = {
            "agy_project_id": agy_project_id,
            "name": name,
            "migrated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }

    def record_automation(self, codex_auto_id: str, *, sidecar_id: str, name: str) -> None:
        self.data["automations"][codex_auto_id] = {
            "sidecar_id": sidecar_id,
            "name": name,
            "migrated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
