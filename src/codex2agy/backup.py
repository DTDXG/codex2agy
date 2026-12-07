"""Snapshot backup and rollback manager for Antigravity Desktop state."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from codex2agy.platform_ops import atomic_write_bytes, ensure_private_dir


@dataclass(frozen=True, slots=True)
class SnapshotInfo:
    snapshot_id: str
    snapshot_dir: Path
    created_at: str
    backed_up_files: list[str]
    created_files: list[str]


class BackupManager:
    """Creates atomic backups before writing Antigravity state and supports 1-command rollback."""

    def __init__(self, gemini_home: Path) -> None:
        self.gemini_home = gemini_home
        self.backups_root = gemini_home / "codex2agy-backups"

    def create_snapshot(self, label: str = "migrate") -> SnapshotInfo:
        ensure_private_dir(self.backups_root)
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        safe_label = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in label)
        snapshot_id = f"{ts}-{safe_label}"
        snap_dir = self.backups_root / snapshot_id
        idx = 1
        while snap_dir.exists():
            snapshot_id = f"{ts}-{safe_label}-{idx}"
            snap_dir = self.backups_root / snapshot_id
            idx += 1

        files_dir = snap_dir / "files"
        ensure_private_dir(files_dir)

        targets = [
            Path("antigravity") / "conversation_summaries.db",
            Path("antigravity") / "conversation_summaries.db-wal",
            Path("antigravity") / "conversation_summaries.db-shm",
            Path("antigravity") / "agyhub_summaries_proto.pb",
            Path("codex2agy-ledger.json"),
        ]
        backed_up: list[str] = []
        for rel in targets:
            src = self.gemini_home / rel
            if src.exists() and src.is_file():
                dst = files_dir / rel
                ensure_private_dir(dst.parent)
                shutil.copy2(src, dst)
                backed_up.append(rel.as_posix())

        created_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        manifest = {
            "snapshot_id": snapshot_id,
            "created_at": created_at,
            "backed_up_files": backed_up,
            "created_files": [],
        }
        atomic_write_bytes(
            snap_dir / "manifest.json",
            json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8"),
            overwrite=True,
        )
        return SnapshotInfo(
            snapshot_id=snapshot_id,
            snapshot_dir=snap_dir,
            created_at=created_at,
            backed_up_files=backed_up,
            created_files=[],
        )

    def record_created_files(self, snapshot_id: str, rel_paths: list[str]) -> None:
        manifest_path = self.backups_root / snapshot_id / "manifest.json"
        if not manifest_path.exists():
            return
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        existing = set(data.get("created_files", []))
        for rel in rel_paths:
            existing.add(rel)
        data["created_files"] = sorted(existing)
        atomic_write_bytes(
            manifest_path,
            json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"),
            overwrite=True,
        )

    def list_snapshots(self) -> list[dict[str, Any]]:
        if not self.backups_root.exists():
            return []
        items: list[dict[str, Any]] = []
        for child in sorted(self.backups_root.iterdir(), reverse=True):
            manifest = child / "manifest.json"
            if child.is_dir() and manifest.is_file():
                try:
                    items.append(json.loads(manifest.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    continue
        return items

    def rollback(self, snapshot_id: str) -> dict[str, Any]:
        snap_dir = self.backups_root / snapshot_id
        manifest_path = snap_dir / "manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Snapshot {snapshot_id!r} not found under {self.backups_root}")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files_dir = snap_dir / "files"

        removed: list[str] = []
        for rel_str in manifest.get("created_files", []):
            target = self.gemini_home / Path(rel_str)
            if target.exists():
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                removed.append(rel_str)

        restored: list[str] = []
        for rel_str in manifest.get("backed_up_files", []):
            src = files_dir / Path(rel_str)
            dst = self.gemini_home / Path(rel_str)
            if src.is_file():
                ensure_private_dir(dst.parent)
                shutil.copy2(src, dst)
                restored.append(rel_str)

        # If WAL/SHM did not exist at snapshot time, remove stale ones so SQLite sees the restored DB cleanly
        backed_set = set(manifest.get("backed_up_files", []))
        for side_ext in ("conversation_summaries.db-wal", "conversation_summaries.db-shm"):
            rel_side = f"antigravity/{side_ext}"
            if rel_side not in backed_set:
                stale = self.gemini_home / "antigravity" / side_ext
                if stale.exists():
                    stale.unlink()

        return {
            "snapshot_id": snapshot_id,
            "removed_created_files": removed,
            "restored_files": restored,
        }
