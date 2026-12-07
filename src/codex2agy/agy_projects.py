"""Migrate Codex Desktop projects into Antigravity `~/.gemini/config/projects/<uuid>.json`."""

from __future__ import annotations

import contextlib
import json
import uuid
from dataclasses import dataclass
from pathlib import Path

from codex2agy.codex_reader import CodexProject
from codex2agy.ledger import MigrationLedger
from codex2agy.paths import agy_file_uri_to_path_str, canonical_match_key, path_to_agy_file_uri
from codex2agy.platform_ops import atomic_write_bytes, ensure_private_dir


@dataclass(frozen=True, slots=True)
class ProjectMigrationItem:
    codex_project_id: str
    agy_project_id: str
    name: str
    root_paths: tuple[str, ...]
    action: str  # "created" | "reused_existing" | "skipped_no_roots"


class AgyProjectsMigrator:
    """Idempotently creates or links Antigravity project files."""

    def __init__(self, gemini_config_dir: Path) -> None:
        self.projects_dir = gemini_config_dir / "projects"

    def _scan_existing_projects(self) -> tuple[dict[tuple[str, ...], str], dict[str, str]]:
        """Return `(root_key_set -> agy_project_id, single_root_key -> agy_project_id)`."""
        by_root_tuple: dict[tuple[str, ...], str] = {}
        by_single_root: dict[str, str] = {}
        if not self.projects_dir.is_dir():
            return by_root_tuple, by_single_root

        for jf in sorted(self.projects_dir.glob("*.json")):
            with contextlib.suppress(OSError, json.JSONDecodeError):
                obj = json.loads(jf.read_text(encoding="utf-8"))
                if not isinstance(obj, dict):
                    continue
                pid = obj.get("id")
                if not isinstance(pid, str) or not pid:
                    continue
                resources = (obj.get("projectResources") or {}).get("resources") or []
                keys: list[str] = []
                for res in resources:
                    if not isinstance(res, dict):
                        continue
                    folder_obj = res.get("gitFolder") or res.get("localFolder") or res.get("folder")
                    if isinstance(folder_obj, dict):
                        uri = folder_obj.get("folderUri")
                        if isinstance(uri, str):
                            pstr = agy_file_uri_to_path_str(uri)
                            if pstr:
                                keys.append(canonical_match_key(pstr, resolve_real=True))
                if keys:
                    tup = tuple(sorted(set(keys)))
                    by_root_tuple.setdefault(tup, pid)
                    if len(tup) == 1:
                        by_single_root.setdefault(tup[0], pid)
        return by_root_tuple, by_single_root

    def migrate_projects(
        self,
        codex_projects: list[CodexProject],
        *,
        ledger: MigrationLedger,
        dry_run: bool = False,
    ) -> tuple[dict[str, str], list[ProjectMigrationItem], list[str]]:
        """Migrate projects and return `(codex_pid -> agy_pid, report_items, created_rel_paths)`."""
        by_tuple, _ = self._scan_existing_projects()
        mapping: dict[str, str] = {}
        items: list[ProjectMigrationItem] = []
        created_rel_paths: list[str] = []

        if not dry_run:
            ensure_private_dir(self.projects_dir)

        for proj in codex_projects:
            if not proj.root_paths:
                items.append(
                    ProjectMigrationItem(
                        codex_project_id=proj.project_id,
                        agy_project_id="",
                        name=proj.name,
                        root_paths=(),
                        action="skipped_no_roots",
                    )
                )
                continue

            # Resolve symlinks/junctions only if target exists locally so URIs point to real canonical folders
            normalized_roots: list[str] = []
            seen_keys: set[str] = set()
            for rp in proj.root_paths:
                key = canonical_match_key(rp, resolve_real=True)
                if key not in seen_keys:
                    seen_keys.add(key)
                    p_obj = Path(rp)
                    if p_obj.exists():
                        with contextlib.suppress(OSError):
                            rp = str(p_obj.resolve())
                    normalized_roots.append(rp)

            root_tuple = tuple(sorted(seen_keys))
            existing_agy_id = by_tuple.get(root_tuple)
            if existing_agy_id:
                mapping[proj.project_id] = existing_agy_id
                if not dry_run:
                    ledger.record_project(
                        proj.project_id, agy_project_id=existing_agy_id, name=proj.name
                    )
                items.append(
                    ProjectMigrationItem(
                        codex_project_id=proj.project_id,
                        agy_project_id=existing_agy_id,
                        name=proj.name,
                        root_paths=tuple(normalized_roots),
                        action="reused_existing",
                    )
                )
                continue

            new_id = str(uuid.uuid4())
            payload = {
                "id": new_id,
                "name": proj.name,
                "projectResources": {
                    "resources": [
                        {
                            "gitFolder": {
                                "folderUri": path_to_agy_file_uri(rp),
                                "allowWrite": True,
                            }
                        }
                        for rp in normalized_roots
                    ]
                },
            }
            if not dry_run:
                target_file = self.projects_dir / f"{new_id}.json"
                atomic_write_bytes(
                    target_file,
                    json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"),
                    overwrite=False,
                )
                created_rel_paths.append(f"config/projects/{new_id}.json")
                by_tuple[root_tuple] = new_id
                ledger.record_project(proj.project_id, agy_project_id=new_id, name=proj.name)

            mapping[proj.project_id] = new_id
            items.append(
                ProjectMigrationItem(
                    codex_project_id=proj.project_id,
                    agy_project_id=new_id,
                    name=proj.name,
                    root_paths=tuple(normalized_roots),
                    action="created",
                )
            )

        return mapping, items, created_rel_paths
