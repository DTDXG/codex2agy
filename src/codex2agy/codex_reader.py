"""Read-only parser for OpenAI Codex Desktop projects, conversations, automations, and configs."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from codex2agy.paths import (
    apply_path_mappings,
    canonical_match_key,
    sqlite_ro_uri,
    strip_extended_prefix,
)

_WRAPPER_REQUEST_RE = re.compile(r"##\s*My request:\s*(.+)", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class PortableEvent:
    kind: str  # "user", "assistant", "tool_call", "tool_result"
    text: str = ""
    timestamp: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_input: dict[str, Any] = field(default_factory=dict)
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class CodexProject:
    project_id: str
    name: str
    position: int
    root_paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CodexThreadSummary:
    thread_id: str
    title: str
    cwd: str | None
    rollout_path: str | None
    created_at_iso: str
    updated_at_iso: str
    archived: bool
    is_subagent: bool
    codex_project_id: str | None


@dataclass(frozen=True, slots=True)
class CodexParsedSession:
    summary: CodexThreadSummary
    events: tuple[PortableEvent, ...]
    source_kind: str  # "thread_history_sqlite" | "rollout_jsonl"


@dataclass(frozen=True, slots=True)
class CodexAutomation:
    automation_id: str
    name: str
    prompt: str
    status: str
    rrule: str
    target_thread_id: str | None
    cwds: tuple[str, ...]


def clean_thread_title(raw_title: str | None, fallback: str = "Imported Codex conversation") -> str:
    """Strip Codex file-attachment prompt wrappers and collapse whitespace into a clean title."""
    if not raw_title:
        return fallback
    text = raw_title.strip()
    m = _WRAPPER_REQUEST_RE.search(text)
    if m:
        text = m.group(1).strip()
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    cleaned = re.sub(r"\s+", " ", first_line).strip()
    if not cleaned:
        return fallback
    return cleaned[:200]


def _ms_to_iso(ms: int | float | None, fallback_iso: str | None = None) -> str:
    if isinstance(ms, (int, float)) and ms > 0:
        with contextlib.suppress(OSError, OverflowError, ValueError):
            # Handle seconds vs milliseconds
            ts = ms / 1000.0 if ms > 10_000_000_000 else float(ms)
            return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")
    if fallback_iso:
        return fallback_iso
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class CodexWorkspaceReader:
    """Strictly read-only reader for `~/.codex` across macOS, Windows, and Linux."""

    def __init__(
        self,
        codex_home: Path,
        *,
        path_mappings: list[tuple[str, str]] | None = None,
    ) -> None:
        self.codex_home = codex_home
        self.path_mappings = path_mappings or []
        self._global_state: dict[str, Any] | None = None

    def _load_global_state(self) -> dict[str, Any]:
        if self._global_state is not None:
            return self._global_state
        gs_path = self.codex_home / ".codex-global-state.json"
        if gs_path.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                data = json.loads(gs_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._global_state = data
                    return data
        self._global_state = {}
        return self._global_state

    @contextlib.contextmanager
    def _connect_ro(self, db_path: Path):
        con = sqlite3.connect(sqlite_ro_uri(db_path), uri=True, timeout=10)
        try:
            con.execute("PRAGMA query_only=ON")
            yield con
        finally:
            con.close()

    def read_projects(self) -> list[CodexProject]:
        """Read sidebar projects ordered by sidebar position."""
        state_db = self.codex_home / "state_5.sqlite"
        projects: list[CodexProject] = []

        if state_db.is_file():
            with contextlib.suppress(sqlite3.Error), self._connect_ro(state_db) as con:
                proj_rows = con.execute(
                    "SELECT id, name, position FROM projects ORDER BY position ASC, created_at_ms ASC"
                ).fetchall()
                root_rows = con.execute(
                    "SELECT project_id, position, path FROM project_roots ORDER BY project_id, position ASC"
                ).fetchall()
                roots_by_pid: dict[str, list[str]] = {}
                for pid, _pos, raw_path in root_rows:
                    if isinstance(pid, str) and isinstance(raw_path, str) and raw_path.strip():
                        mapped = apply_path_mappings(raw_path, self.path_mappings)
                        roots_by_pid.setdefault(pid, []).append(mapped)

                for pid, name, pos in proj_rows:
                    if not isinstance(pid, str) or not isinstance(name, str):
                        continue
                    roots = tuple(roots_by_pid.get(pid, []))
                    projects.append(
                        CodexProject(
                            project_id=pid,
                            name=name.strip() or "Untitled Project",
                            position=int(pos) if isinstance(pos, int) else 0,
                            root_paths=roots,
                        )
                    )
        if projects:
            return projects

        # Fallback: legacy `.codex-global-state.json` `local-projects`
        gs = self._load_global_state()
        local_projects = gs.get("local-projects")
        if isinstance(local_projects, dict):
            for idx, (pid, info) in enumerate(local_projects.items()):
                if not isinstance(info, dict):
                    continue
                name = str(info.get("name") or "Untitled Project")
                raw_roots = info.get("rootPaths") or []
                roots = tuple(
                    apply_path_mappings(str(r), self.path_mappings)
                    for r in raw_roots
                    if isinstance(r, str) and r.strip()
                )
                projects.append(
                    CodexProject(project_id=str(pid), name=name, position=idx, root_paths=roots)
                )
        return projects

    def _build_legacy_project_id_map(self) -> dict[str, str]:
        """Map legacy Codex project keys to canonical `state_5.sqlite` project IDs."""
        mapping: dict[str, str] = {}
        state_db = self.codex_home / "state_5.sqlite"
        if state_db.is_file():
            with contextlib.suppress(sqlite3.Error), self._connect_ro(state_db) as con:
                tables = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "project_idempotency_keys" in tables:
                    for key, pid in con.execute(
                        "SELECT key, project_id FROM project_idempotency_keys"
                    ).fetchall():
                        if isinstance(key, str) and isinstance(pid, str):
                            mapping[key] = pid

        gs = self._load_global_state()
        by_host = gs.get("app-server-project-id-by-legacy-project-id-by-host")
        if isinstance(by_host, dict):
            for host_map in by_host.values():
                if isinstance(host_map, dict):
                    for legacy_id, new_id in host_map.items():
                        if isinstance(legacy_id, str) and isinstance(new_id, str):
                            mapping.setdefault(legacy_id, new_id)
        return mapping

    def list_threads(
        self,
        *,
        projects: list[CodexProject] | None = None,
        include_archived: bool = False,
        include_subagents: bool = False,
    ) -> list[CodexThreadSummary]:
        """List Codex conversations with resolved 3-layer project membership."""
        resolved_projects = projects if projects is not None else self.read_projects()
        valid_pids = {p.project_id for p in resolved_projects}
        legacy_to_pid = self._build_legacy_project_id_map()

        def normalize_pid(raw_pid: str | None) -> str | None:
            if not raw_pid:
                return None
            if raw_pid in valid_pids:
                return raw_pid
            mapped = legacy_to_pid.get(raw_pid)
            return mapped if mapped in valid_pids else None

        # Layer 1b: global-state thread assignments
        gs = self._load_global_state()
        gs_thread_pid: dict[str, str] = {}
        raw_assign = gs.get("thread-project-assignments")
        if isinstance(raw_assign, dict):
            for tid, val in raw_assign.items():
                if isinstance(val, dict):
                    npid = normalize_pid(val.get("projectId"))
                    if npid:
                        gs_thread_pid[tid] = npid
        atoms = gs.get("electron-persisted-atom-state")
        if isinstance(atoms, dict):
            for key, val in atoms.items():
                if key.startswith("thread-workspace-state-v1:") and isinstance(val, dict):
                    tid = key.split(":", 1)[1]
                    proj = val.get("project")
                    if isinstance(proj, dict):
                        npid = normalize_pid(proj.get("projectId"))
                        if npid:
                            gs_thread_pid.setdefault(tid, npid)

        # Layer 2: codex.db `local_thread_catalog` titles + project_ids
        catalog_titles: dict[str, str] = {}
        catalog_pids: dict[str, str] = {}
        codex_db = self.codex_home / "sqlite" / "codex.db"
        if codex_db.is_file():
            with contextlib.suppress(sqlite3.Error), self._connect_ro(codex_db) as con:
                tables = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "local_thread_catalog" in tables:
                    for tid, dtitle, cpid in con.execute(
                        "SELECT thread_id, display_title, project_id FROM local_thread_catalog"
                    ).fetchall():
                        if isinstance(tid, str):
                            if isinstance(dtitle, str) and dtitle.strip():
                                catalog_titles[tid] = dtitle.strip()
                            if isinstance(cpid, str) and cpid.strip():
                                npid = normalize_pid(cpid.strip())
                                if npid:
                                    catalog_pids[tid] = npid

        # Layer 3: canonical realpath root index (longest root path wins)
        root_Matchers: list[tuple[str, str]] = []
        for proj in resolved_projects:
            for root_path in proj.root_paths:
                ckey = canonical_match_key(root_path, resolve_real=True)
                root_Matchers.append((ckey, proj.project_id))
                ckey_noreal = canonical_match_key(root_path, resolve_real=False)
                if ckey_noreal != ckey:
                    root_Matchers.append((ckey_noreal, proj.project_id))
        root_Matchers.sort(key=lambda item: len(item[0]), reverse=True)

        def match_cwd_to_project(cwd_str: str | None) -> str | None:
            if not cwd_str:
                return None
            for resolve_flag in (True, False):
                ckey = canonical_match_key(cwd_str, resolve_real=resolve_flag)
                for root_key, pid in root_Matchers:
                    if ckey == root_key or ckey.startswith(root_key + "/"):
                        return pid
            return None

        summaries: list[CodexThreadSummary] = []
        state_db = self.codex_home / "state_5.sqlite"
        if state_db.is_file():
            with contextlib.suppress(sqlite3.Error), self._connect_ro(state_db) as con:
                spawn_children: set[str] = set()
                tables = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "thread_spawn_edges" in tables:
                    spawn_children = {
                        r[0]
                        for r in con.execute(
                            "SELECT child_thread_id FROM thread_spawn_edges"
                        ).fetchall()
                        if isinstance(r[0], str)
                    }

                rows = con.execute(
                    "SELECT id, rollout_path, cwd, title, name, archived, "
                    "created_at_ms, updated_at_ms, project_id, attached_thread_parent_id, agent_role "
                    "FROM threads ORDER BY updated_at_ms DESC"
                ).fetchall()
                for row in rows:
                    (
                        tid,
                        rpath,
                        raw_cwd,
                        raw_title,
                        custom_name,
                        archived,
                        c_ms,
                        u_ms,
                        db_pid,
                        parent_tid,
                        agent_role,
                    ) = row
                    if not isinstance(tid, str):
                        continue
                    is_arch = bool(archived)
                    is_sub = bool(parent_tid) or tid in spawn_children or bool(agent_role)
                    if is_arch and not include_archived:
                        continue
                    if is_sub and not include_subagents:
                        continue

                    clean_rpath = strip_extended_prefix(rpath) if isinstance(rpath, str) and rpath else None
                    mapped_cwd = (
                        apply_path_mappings(raw_cwd, self.path_mappings)
                        if isinstance(raw_cwd, str) and raw_cwd.strip()
                        else None
                    )
                    resolved_pid = (
                        normalize_pid(db_pid if isinstance(db_pid, str) else None)
                        or gs_thread_pid.get(tid)
                        or catalog_pids.get(tid)
                        or match_cwd_to_project(raw_cwd if isinstance(raw_cwd, str) else None)
                        or match_cwd_to_project(mapped_cwd)
                    )
                    preferred_title = (
                        (custom_name.strip() if isinstance(custom_name, str) and custom_name.strip() else None)
                        or catalog_titles.get(tid)
                        or (raw_title if isinstance(raw_title, str) else None)
                    )
                    title = clean_thread_title(preferred_title)
                    created_iso = _ms_to_iso(c_ms)
                    updated_iso = _ms_to_iso(u_ms, fallback_iso=created_iso)

                    summaries.append(
                        CodexThreadSummary(
                            thread_id=tid,
                            title=title,
                            cwd=mapped_cwd,
                            rollout_path=clean_rpath,
                            created_at_iso=created_iso,
                            updated_at_iso=updated_iso,
                            archived=is_arch,
                            is_subagent=is_sub,
                            codex_project_id=resolved_pid,
                        )
                    )
        return summaries

    def parse_thread_events(self, summary: CodexThreadSummary) -> CodexParsedSession:
        """Parse full ordered conversation timeline from `thread_history_1.sqlite` or rollout JSONL."""
        # 1. Try canonical projected `thread_history_1.sqlite` first (handles `history_base` seamlessly)
        th_db = self.codex_home / "thread_history_1.sqlite"
        if th_db.is_file():
            events = self._parse_from_thread_history_db(th_db, summary.thread_id)
            if events and any(ev.kind == "user" and ev.text for ev in events):
                return CodexParsedSession(
                    summary=summary,
                    events=tuple(events),
                    source_kind="thread_history_sqlite",
                )

        # 2. Fallback: rollout JSONL (with `history_base` parent stitching)
        if summary.rollout_path:
            rpath = Path(summary.rollout_path)
            if not rpath.is_file():
                # Support relocated `--codex-home` where rollout_path still holds old machine prefix
                rel_match = re.search(r"sessions[\\/].+$", summary.rollout_path)
                if rel_match:
                    candidate = self.codex_home / Path(rel_match.group(0).replace("\\", "/"))
                    if candidate.is_file():
                        rpath = candidate
            if rpath.is_file():
                events = self._parse_from_rollout_jsonl(rpath)
                if events:
                    return CodexParsedSession(
                        summary=summary,
                        events=tuple(events),
                        source_kind="rollout_jsonl",
                    )

        return CodexParsedSession(summary=summary, events=(), source_kind="empty")

    def _parse_from_thread_history_db(self, th_db: Path, thread_id: str) -> list[PortableEvent]:
        events: list[PortableEvent] = []
        with contextlib.suppress(sqlite3.Error), self._connect_ro(th_db) as con:
            rows = con.execute(
                "SELECT item_type, item_json, created_at_ms FROM thread_items "
                "WHERE thread_id=? ORDER BY rollout_ordinal ASC",
                (thread_id,),
            ).fetchall()
        for item_type, item_json, c_ms in rows:
            if not isinstance(item_json, str):
                continue
            try:
                item = json.loads(item_json)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            ts = _ms_to_iso(c_ms) if c_ms else None

            if item_type == "userMessage":
                parts: list[str] = []
                for block in item.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "text":
                        txt = block.get("text")
                        if isinstance(txt, str) and txt.strip():
                            parts.append(txt)
                if parts:
                    events.append(PortableEvent(kind="user", text="\n\n".join(parts), timestamp=ts))

            elif item_type == "agentMessage":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    events.append(PortableEvent(kind="assistant", text=txt, timestamp=ts))

            elif item_type == "commandExecution":
                cid = str(item.get("id") or "")
                cmd = str(item.get("command") or "")
                events.append(
                    PortableEvent(
                        kind="tool_call",
                        timestamp=ts,
                        tool_call_id=cid,
                        tool_name="run_command",
                        tool_input={"command": cmd},
                    )
                )
                out = item.get("aggregatedOutput") or item.get("output") or ""
                exit_code = item.get("exitCode")
                is_err = isinstance(exit_code, int) and exit_code != 0
                events.append(
                    PortableEvent(
                        kind="tool_result",
                        text=str(out),
                        timestamp=ts,
                        tool_call_id=cid,
                        tool_name="run_command",
                        is_error=is_err,
                    )
                )

            elif item_type == "mcpToolCall":
                cid = str(item.get("id") or "")
                server = str(item.get("server") or "mcp")
                tool = str(item.get("tool") or "call")
                tname = f"{server}.{tool}"
                args = item.get("arguments")
                tinput = args if isinstance(args, dict) else {"arguments": args}
                events.append(
                    PortableEvent(
                        kind="tool_call",
                        timestamp=ts,
                        tool_call_id=cid,
                        tool_name=tname,
                        tool_input=tinput,
                    )
                )
                err = item.get("error")
                res = item.get("result")
                out_str = json.dumps(err or res or {}, ensure_ascii=False)
                events.append(
                    PortableEvent(
                        kind="tool_result",
                        text=out_str,
                        timestamp=ts,
                        tool_call_id=cid,
                        tool_name=tname,
                        is_error=item.get("status") == "failed" or bool(err),
                    )
                )

            elif item_type == "fileChange":
                cid = str(item.get("id") or "")
                changes = item.get("changes") or []
                paths = [
                    apply_path_mappings(str(c.get("path", "")), self.path_mappings)
                    for c in changes
                    if isinstance(c, dict) and c.get("path")
                ]
                events.append(
                    PortableEvent(
                        kind="tool_call",
                        timestamp=ts,
                        tool_call_id=cid,
                        tool_name="file_change",
                        tool_input={"paths": paths},
                    )
                )
                events.append(
                    PortableEvent(
                        kind="tool_result",
                        text=f"Updated {len(paths)} file(s)",
                        timestamp=ts,
                        tool_call_id=cid,
                        tool_name="file_change",
                    )
                )

            elif item_type == "webSearch":
                cid = str(item.get("id") or "")
                query = str(item.get("query") or "")
                events.append(
                    PortableEvent(
                        kind="tool_call",
                        timestamp=ts,
                        tool_call_id=cid,
                        tool_name="search_web",
                        tool_input={"query": query},
                    )
                )
                results = item.get("results") or []
                events.append(
                    PortableEvent(
                        kind="tool_result",
                        text=f"Search completed ({len(results)} result items)",
                        timestamp=ts,
                        tool_call_id=cid,
                        tool_name="search_web",
                    )
                )
        return events

    def _find_parent_rollout_for_thread(self, thread_id: str, exclude: Path) -> Path | None:
        sessions_dir = self.codex_home / "sessions"
        if not sessions_dir.is_dir():
            return None
        candidates: list[Path] = []
        for p in sessions_dir.rglob(f"*{thread_id}*.jsonl"):
            if p.resolve() != exclude.resolve():
                # Root rollout filenames end with `-<thread_id>.jsonl` without `_<fork_id>`
                if p.name.endswith(f"{thread_id}.jsonl"):
                    return p
                candidates.append(p)
        return sorted(candidates)[0] if candidates else None

    def _read_stitched_rollout_records(
        self, path: Path, _visited: set[Path] | None = None
    ) -> list[dict[str, Any]]:
        visited = _visited or set()
        resolved = path.resolve()
        if resolved in visited:
            return []
        visited.add(resolved)

        records: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                stripped = line.strip()
                if not stripped:
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    obj = json.loads(stripped)
                    if isinstance(obj, dict):
                        records.append(obj)

        if not records:
            return []

        first_payload = records[0].get("payload") if records[0].get("type") == "session_meta" else None
        if isinstance(first_payload, dict) and isinstance(first_payload.get("history_base"), dict):
            hb = first_payload["history_base"]
            parent_tid = hb.get("thread_id")
            end_ord = hb.get("end_ordinal_exclusive")
            if isinstance(parent_tid, str) and isinstance(end_ord, int) and end_ord > 0:
                parent_path = self._find_parent_rollout_for_thread(parent_tid, path)
                if parent_path and parent_path.is_file():
                    parent_records = self._read_stitched_rollout_records(parent_path, visited)
                    prefix = [
                        r
                        for r in parent_records
                        if isinstance(r.get("ordinal"), int) and r["ordinal"] < end_ord
                    ]
                    return prefix + records
        return records

    def _parse_from_rollout_jsonl(self, path: Path) -> list[PortableEvent]:
        records = self._read_stitched_rollout_records(path)
        if not records:
            return []

        history_mode = "legacy"
        for rec in records:
            if rec.get("type") == "session_meta" and isinstance(rec.get("payload"), dict):
                hm = rec["payload"].get("history_mode")
                if hm == "paginated":
                    history_mode = "paginated"
                break

        events: list[PortableEvent] = []
        fallback_events: list[PortableEvent] = []

        for rec in records:
            rtype = rec.get("type")
            ts = rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else None
            payload = rec.get("payload")
            if not isinstance(payload, dict):
                continue

            if rtype == "event_msg":
                etype = payload.get("type")
                if etype == "item_completed" and history_mode == "paginated":
                    item = payload.get("item")
                    if isinstance(item, dict):
                        itype = item.get("type")
                        if itype == "UserMessage":
                            texts = [
                                b.get("text", "")
                                for b in (item.get("content") or [])
                                if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                            ]
                            if texts:
                                events.append(
                                    PortableEvent(kind="user", text="\n\n".join(texts), timestamp=ts)
                                )
                        elif itype == "AgentMessage":
                            texts = [
                                b.get("text", "")
                                for b in (item.get("content") or [])
                                if isinstance(b, dict)
                                and b.get("type") in {"Text", "text"}
                                and b.get("text")
                            ]
                            if texts:
                                events.append(
                                    PortableEvent(
                                        kind="assistant", text="\n\n".join(texts), timestamp=ts
                                    )
                                )
                elif etype == "user_message" and history_mode == "legacy":
                    msg = payload.get("message")
                    if isinstance(msg, str) and msg.strip():
                        fallback_events.append(PortableEvent(kind="user", text=msg, timestamp=ts))
                elif etype == "agent_message" and history_mode == "legacy":
                    msg = payload.get("message")
                    if isinstance(msg, str) and msg.strip():
                        fallback_events.append(
                            PortableEvent(kind="assistant", text=msg, timestamp=ts)
                        )

            elif rtype == "response_item":
                ptype = payload.get("type")
                if ptype in {"message", "agent_message"} and history_mode == "legacy":
                    role = payload.get("role")
                    if role in {"user", "assistant"}:
                        texts = [
                            b.get("text", "")
                            for b in (payload.get("content") or [])
                            if isinstance(b, dict)
                            and b.get("type") in {"input_text", "output_text", "text"}
                            and b.get("text")
                        ]
                        if texts:
                            events.append(
                                PortableEvent(kind=role, text="\n\n".join(texts), timestamp=ts)
                            )
                elif ptype == "function_call":
                    cid = str(payload.get("call_id") or "")
                    name = str(payload.get("name") or "tool")
                    raw_args = payload.get("arguments")
                    args_dict: dict[str, Any] = {}
                    if isinstance(raw_args, str):
                        with contextlib.suppress(json.JSONDecodeError):
                            parsed_a = json.loads(raw_args)
                            if isinstance(parsed_a, dict):
                                args_dict = parsed_a
                    elif isinstance(raw_args, dict):
                        args_dict = raw_args
                    events.append(
                        PortableEvent(
                            kind="tool_call",
                            timestamp=ts,
                            tool_call_id=cid,
                            tool_name=name,
                            tool_input=args_dict,
                        )
                    )
                elif ptype == "function_call_output":
                    cid = str(payload.get("call_id") or "")
                    out = payload.get("output")
                    out_text = out if isinstance(out, str) else json.dumps(out or "", ensure_ascii=False)
                    events.append(
                        PortableEvent(
                            kind="tool_result",
                            text=out_text,
                            timestamp=ts,
                            tool_call_id=cid,
                        )
                    )

        has_messages = any(e.kind in {"user", "assistant"} for e in events)
        return events if has_messages else fallback_events

    def read_automations(self, *, include_paused: bool = False) -> list[CodexAutomation]:
        """Read Codex scheduled automations from `automations/*/automation.toml` and `codex.db`."""
        seen: dict[str, CodexAutomation] = {}

        auto_dir = self.codex_home / "automations"
        if auto_dir.is_dir():
            for toml_path in sorted(auto_dir.glob("*/automation.toml")):
                with contextlib.suppress(OSError, tomllib.TOMLDecodeError):
                    raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
                    aid = str(raw.get("id") or toml_path.parent.name)
                    status = str(raw.get("status") or "ACTIVE").upper()
                    if status != "ACTIVE" and not include_paused:
                        continue
                    prompt = str(raw.get("prompt") or "").strip()
                    rrule = str(raw.get("rrule") or "").strip()
                    if not prompt or not rrule:
                        continue
                    seen[aid] = CodexAutomation(
                        automation_id=aid,
                        name=str(raw.get("name") or aid),
                        prompt=prompt,
                        status=status,
                        rrule=rrule,
                        target_thread_id=str(raw["target_thread_id"])
                        if raw.get("target_thread_id")
                        else None,
                        cwds=(),
                    )

        codex_db = self.codex_home / "sqlite" / "codex.db"
        if codex_db.is_file():
            with contextlib.suppress(sqlite3.Error), self._connect_ro(codex_db) as con:
                tables = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "automations" in tables:
                    rows = con.execute(
                        "SELECT id, name, prompt, status, rrule, target_thread_id, cwds FROM automations"
                    ).fetchall()
                    for aid, name, prompt, status, rrule, ttid, raw_cwds in rows:
                        if not isinstance(aid, str) or not isinstance(prompt, str) or not isinstance(rrule, str):
                            continue
                        st = str(status or "ACTIVE").upper()
                        if st != "ACTIVE" and not include_paused:
                            continue
                        cwds_list: list[str] = []
                        if isinstance(raw_cwds, str) and raw_cwds.strip():
                            with contextlib.suppress(json.JSONDecodeError):
                                parsed_c = json.loads(raw_cwds)
                                if isinstance(parsed_c, list):
                                    cwds_list = [
                                        apply_path_mappings(str(c), self.path_mappings)
                                        for c in parsed_c
                                        if isinstance(c, str) and c.strip()
                                    ]
                        existing = seen.get(aid)
                        if existing:
                            seen[aid] = CodexAutomation(
                                automation_id=existing.automation_id,
                                name=existing.name,
                                prompt=existing.prompt,
                                status=existing.status,
                                rrule=existing.rrule,
                                target_thread_id=existing.target_thread_id or (str(ttid) if ttid else None),
                                cwds=tuple(cwds_list) or existing.cwds,
                            )
                        else:
                            seen[aid] = CodexAutomation(
                                automation_id=aid,
                                name=str(name or aid),
                                prompt=prompt.strip(),
                                status=st,
                                rrule=rrule.strip(),
                                target_thread_id=str(ttid) if ttid else None,
                                cwds=tuple(cwds_list),
                            )

        return list(seen.values())

    def read_config_toml(self) -> dict[str, Any]:
        cfg = self.codex_home / "config.toml"
        if not cfg.is_file():
            return {}
        with contextlib.suppress(OSError, tomllib.TOMLDecodeError):
            return tomllib.loads(cfg.read_text(encoding="utf-8"))
        return {}
