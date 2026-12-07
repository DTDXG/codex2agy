"""Antigravity Desktop conversation SQLite + Protobuf encoder and transactional installer.

Portions of the clean-room protobuf wire helpers and step layout are adapted from
`session-migrate` (https://github.com/xhluca/session-migrate, MIT License) and extended
for cross-platform Antigravity Desktop (`~/.gemini/antigravity`) on macOS, Windows, and Linux.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from codex2agy.codex_reader import CodexParsedSession, PortableEvent
from codex2agy.paths import path_to_agy_file_uri
from codex2agy.platform_ops import atomic_write_bytes, ensure_private_dir

OUTSIDE_PROJECT_ID = "outside-of-project"
DESKTOP_APP_DATA_DIR = "antigravity"
DESKTOP_IDLE_STATUS = "CASCADE_RUN_STATUS_IDLE"
DESKTOP_TRAJECTORY_TYPE = 4
DESKTOP_TRAJECTORY_SOURCE = 1

STEP_STATUS_DONE = 3
STEP_STATUS_ERROR = 7
STEP_TYPE_USER_INPUT = 14
STEP_TYPE_PLANNER_RESPONSE = 15
STEP_TYPE_GENERIC = 132

_STEP_PAYLOAD_FIELDS = {
    STEP_TYPE_USER_INPUT: 19,
    STEP_TYPE_PLANNER_RESPONSE: 20,
    STEP_TYPE_GENERIC: 140,
}

_SUMMARY_COLUMNS = (
    "conversation_id",
    "title",
    "preview",
    "step_count",
    "last_modified_time",
    "workspace_uris",
    "status",
    "source",
    "project_id",
    "agent_name",
    "parent_conversation_id",
    "nesting_depth",
    "battle_id",
    "winning_conversation_id",
    "not_fully_idle",
    "killed",
    "last_user_input_time",
    "last_user_input_step_index",
    "app_data_dir",
)


@dataclass(frozen=True, slots=True)
class _WireField:
    number: int
    wire_type: int
    value: int | bytes


@dataclass(frozen=True, slots=True)
class _StepRow:
    index: int
    step_type: int
    status: int
    metadata: bytes | None
    payload: bytes


@dataclass(frozen=True, slots=True)
class MigratedSessionResult:
    codex_thread_id: str
    agy_conversation_id: str
    project_id: str
    title: str
    step_count: int
    action: str  # "migrated" | "already_migrated" | "skipped_empty"


# --- Minimal clean-room Protobuf wire codec ---


def _encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("Protobuf varint must be non-negative")
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _field_varint(number: int, value: int) -> bytes:
    return _encode_varint((number << 3) | 0) + _encode_varint(value)


def _field_bytes(number: int, value: bytes) -> bytes:
    return _encode_varint((number << 3) | 2) + _encode_varint(len(value)) + value


def _field_text(number: int, value: str) -> bytes:
    return _field_bytes(number, value.encode("utf-8", errors="replace"))


def _decode_varint(buf: bytes, offset: int) -> tuple[int, int]:
    shift = 0
    result = 0
    while offset < len(buf):
        b = buf[offset]
        offset += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, offset
        shift += 7
        if shift > 70:
            raise ValueError("Malformed protobuf varint")
    raise ValueError("Truncated protobuf varint")


def decode_proto_message(data: bytes) -> list[_WireField]:
    fields: list[_WireField] = []
    offset = 0
    n = len(data)
    while offset < n:
        tag, offset = _decode_varint(data, offset)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            raise ValueError("Invalid protobuf field number 0")
        if wire_type == 0:
            val, offset = _decode_varint(data, offset)
            fields.append(_WireField(field_num, wire_type, val))
        elif wire_type == 1:
            if offset + 8 > n:
                raise ValueError("Truncated fixed64 field")
            fields.append(_WireField(field_num, wire_type, data[offset : offset + 8]))
            offset += 8
        elif wire_type == 2:
            length, offset = _decode_varint(data, offset)
            if offset + length > n:
                raise ValueError("Truncated length-delimited field")
            fields.append(_WireField(field_num, wire_type, data[offset : offset + length]))
            offset += length
        elif wire_type == 5:
            if offset + 4 > n:
                raise ValueError("Truncated fixed32 field")
            fields.append(_WireField(field_num, wire_type, data[offset : offset + 4]))
            offset += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}")
    return fields


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _trajectory_metadata_proto(
    *,
    conversation_id: str,
    started_at_iso: str,
    project_id: str,
    workspace_uri: str | None,
) -> bytes:
    seconds = max(0, int(_parse_iso(started_at_iso).timestamp()))
    blob = (
        _field_bytes(2, _field_varint(1, seconds))
        + _field_text(6, conversation_id)
        + _field_text(18, project_id)
    )
    if workspace_uri:
        blob += _field_bytes(1, _field_text(1, workspace_uri))
        blob += _field_text(7, workspace_uri)
    return blob


def _summary_proto(
    *,
    conversation_id: str,
    trajectory_id: str,
    title: str,
    preview: str,
    step_count: int,
    created_at_iso: str,
    updated_at_iso: str,
    last_user_input_index: int,
    project_id: str,
    workspace_uri: str | None,
) -> bytes:
    created_sec = max(0, int(_parse_iso(created_at_iso).timestamp()))
    modified_sec = max(0, int(_parse_iso(updated_at_iso).timestamp()))
    created_ts = _field_varint(1, created_sec)
    modified_ts = _field_varint(1, modified_sec)
    meta = _trajectory_metadata_proto(
        conversation_id=conversation_id,
        started_at_iso=created_at_iso,
        project_id=project_id,
        workspace_uri=workspace_uri,
    )
    out = (
        _field_text(1, title[:4096])
        + _field_varint(2, step_count)
        + _field_bytes(3, modified_ts)
        + _field_text(4, trajectory_id)
        + _field_varint(5, 1)  # IDLE
        + _field_bytes(7, created_ts)
    )
    if workspace_uri:
        out += _field_bytes(9, _field_text(1, workspace_uri))
    out += (
        _field_bytes(10, modified_ts)
        + _field_bytes(15, _field_text(1, title[:4096]))
        + _field_varint(16, last_user_input_index)
        + _field_bytes(17, meta)
        + _field_varint(22, DESKTOP_TRAJECTORY_TYPE)
        + _field_varint(28, 4)
    )
    return out


def build_conversation_db_bytes(
    events: Sequence[PortableEvent],
    *,
    conversation_id: str,
    trajectory_id: str,
    created_at_iso: str,
    project_id: str,
    workspace_uri: str | None,
) -> tuple[bytes, int, int, str]:
    """Serialize portable events into a validated Antigravity `conversations/<uuid>.db` SQLite image.

    Returns `(sqlite_bytes, step_count, last_user_step_idx, first_user_preview)`.
    """
    rows: list[_StepRow] = []
    pending_calls: list[tuple[str | None, str, str, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    seq = 0
    first_user_preview = ""
    last_user_idx = -1

    def append_step(
        step_type: int, status: int, native_payload: bytes, *, metadata: bytes | None = None
    ) -> None:
        nonlocal last_user_idx
        idx = len(rows)
        if step_type == STEP_TYPE_USER_INPUT:
            last_user_idx = idx
        reference = (
            _field_text(1, trajectory_id)
            + _field_varint(2, idx)
            + _field_text(4, conversation_id)
        )
        full_meta = (metadata or b"") + _field_bytes(20, reference)
        outer = (
            _field_varint(1, step_type)
            + _field_varint(4, status)
            + _field_bytes(5, full_meta)
            + _field_bytes(_STEP_PAYLOAD_FIELDS[step_type], native_payload)
        )
        rows.append(_StepRow(idx, step_type, status, full_meta, outer))

    for ev in events:
        if ev.kind == "user" and ev.text.strip():
            if not first_user_preview:
                first_user_preview = ev.text.strip()
            append_step(STEP_TYPE_USER_INPUT, STEP_STATUS_DONE, _field_text(2, ev.text))

        elif ev.kind == "assistant" and ev.text.strip():
            planner = _field_text(1, ev.text) + _field_text(6, str(uuid.uuid4()))
            append_step(STEP_TYPE_PLANNER_RESPONSE, STEP_STATUS_DONE, planner)

        elif ev.kind == "tool_call":
            seq += 1
            src_id = ev.tool_call_id
            call_id = src_id or f"codex2agy-{conversation_id}-{seq}"
            if call_id in seen_ids:
                call_id = f"{call_id}-{seq}"
            seen_ids.add(call_id)
            tname = ev.tool_name or "tool"
            tinput = ev.tool_input if isinstance(ev.tool_input, dict) else {}
            try:
                args_json = json.dumps(tinput, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError):
                args_json = "{}"
                tinput = {}
            native_call = _field_text(1, call_id) + _field_text(2, tname) + _field_text(3, args_json)
            planner = _field_text(6, str(uuid.uuid4())) + _field_bytes(7, native_call)
            append_step(STEP_TYPE_PLANNER_RESPONSE, STEP_STATUS_DONE, planner)
            pending_calls.append((src_id, call_id, tname, tinput))

        elif ev.kind == "tool_result":
            match_idx: int | None = None
            if ev.tool_call_id:
                for i, p in enumerate(pending_calls):
                    if p[0] == ev.tool_call_id:
                        match_idx = i
                        break
            elif pending_calls:
                match_idx = 0

            if match_idx is not None:
                _, call_id, tname, tinput = pending_calls.pop(match_idx)
            else:
                seq += 1
                call_id = ev.tool_call_id or f"codex2agy-{conversation_id}-{seq}"
                tname = ev.tool_name or "tool"
                tinput = {}
                native_call = _field_text(1, call_id) + _field_text(2, tname) + _field_text(3, "{}")
                append_step(
                    STEP_TYPE_PLANNER_RESPONSE,
                    STEP_STATUS_DONE,
                    _field_text(6, str(uuid.uuid4())) + _field_bytes(7, native_call),
                )

            arg_entries: list[bytes] = []
            for k, v in tinput.items():
                if isinstance(k, str) and k:
                    try:
                        v_str = json.dumps(v, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                    except (TypeError, ValueError):
                        continue
                    arg_entries.append(_field_bytes(1, _field_text(1, k) + _field_text(2, v_str)))

            linkage = _field_text(1, "codex2agy_call_id") + _field_text(2, call_id)
            generic_res = _field_text(1, ev.text or "") + _field_bytes(2, linkage)
            generic_payload = b"".join(arg_entries) + _field_bytes(2, generic_res)
            native_call = (
                _field_text(1, call_id)
                + _field_text(2, tname)
                + _field_text(3, json.dumps(tinput, ensure_ascii=False, separators=(",", ":")))
            )
            append_step(
                STEP_TYPE_GENERIC,
                STEP_STATUS_ERROR if ev.is_error else STEP_STATUS_DONE,
                generic_payload,
                metadata=_field_bytes(4, native_call),
            )

    if last_user_idx < 0:
        raise ValueError("Cannot build Antigravity conversation without at least one user message")

    with tempfile.TemporaryDirectory(prefix="codex2agy-conv-") as tmp_dir:
        db_file = Path(tmp_dir) / "conversation.db"
        with contextlib.closing(sqlite3.connect(db_file)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA user_version=1")
            db.executescript(
                """
                CREATE TABLE trajectory_meta (
                  trajectory_id text, cascade_id text, trajectory_type integer, source integer,
                  PRIMARY KEY (trajectory_id)
                );
                CREATE TABLE steps (
                  idx integer, step_type integer NOT NULL DEFAULT 0,
                  status integer NOT NULL DEFAULT 0,
                  has_subtrajectory numeric NOT NULL DEFAULT false,
                  metadata blob, error_details blob, permissions blob, task_details blob,
                  render_info blob, step_payload blob,
                  step_format integer NOT NULL DEFAULT 0,
                  PRIMARY KEY (idx)
                );
                CREATE INDEX idx_steps_status ON steps(status);
                CREATE INDEX idx_steps_step_type ON steps(step_type);
                CREATE TABLE gen_metadata (
                  idx integer, data blob, size integer NOT NULL DEFAULT 0, PRIMARY KEY (idx)
                );
                CREATE TABLE executor_metadata (idx integer, data blob, PRIMARY KEY (idx));
                CREATE TABLE parent_references (idx integer, data blob, PRIMARY KEY (idx));
                CREATE TABLE trajectory_metadata_blob (
                  id text DEFAULT "main", data blob, PRIMARY KEY (id)
                );
                CREATE TABLE battle_mode_infos (idx integer, data blob, PRIMARY KEY (idx));
                """
            )
            db.execute(
                "INSERT INTO trajectory_meta VALUES(?,?,?,?)",
                (trajectory_id, conversation_id, DESKTOP_TRAJECTORY_TYPE, DESKTOP_TRAJECTORY_SOURCE),
            )
            db.executemany(
                "INSERT INTO steps(idx,step_type,status,has_subtrajectory,metadata,step_payload,step_format) "
                "VALUES(?,?,?,0,?,?,0)",
                [(r.index, r.step_type, r.status, r.metadata, r.payload) for r in rows],
            )
            tmeta = _trajectory_metadata_proto(
                conversation_id=conversation_id,
                started_at_iso=created_at_iso,
                project_id=project_id,
                workspace_uri=workspace_uri,
            )
            db.execute("INSERT INTO trajectory_metadata_blob(id,data) VALUES('main',?)", (tmeta,))
            db.commit()
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise RuntimeError("Generated conversation SQLite database failed integrity_check")
        data = db_file.read_bytes()

    return data, len(rows), last_user_idx, first_user_preview


class AgyDesktopSessionsMigrator:
    """Installs migrated conversations into `~/.gemini/antigravity`."""

    def __init__(self, agy_app_data_dir: Path) -> None:
        self.root = agy_app_data_dir
        self.conversations_dir = self.root / "conversations"
        self.summaries_db_path = self.root / "conversation_summaries.db"
        self.proto_cache_path = self.root / "agyhub_summaries_proto.pb"

    def _ensure_summaries_db(self) -> None:
        ensure_private_dir(self.root)
        ensure_private_dir(self.conversations_dir)
        if self.summaries_db_path.is_file():
            return
        with contextlib.closing(sqlite3.connect(self.summaries_db_path)) as db:
            db.executescript(
                """
                CREATE TABLE conversation_summaries (
                  conversation_id TEXT PRIMARY KEY,
                  title TEXT NOT NULL DEFAULT "",
                  preview TEXT NOT NULL DEFAULT "",
                  step_count INTEGER NOT NULL DEFAULT 0,
                  last_modified_time datetime NOT NULL,
                  workspace_uris TEXT NOT NULL DEFAULT "",
                  status TEXT NOT NULL DEFAULT "",
                  source TEXT NOT NULL DEFAULT "",
                  project_id TEXT NOT NULL DEFAULT "",
                  agent_name TEXT NOT NULL DEFAULT "",
                  parent_conversation_id TEXT NOT NULL DEFAULT "",
                  nesting_depth INTEGER NOT NULL DEFAULT 0,
                  battle_id TEXT NOT NULL DEFAULT "",
                  winning_conversation_id TEXT NOT NULL DEFAULT "",
                  not_fully_idle numeric NOT NULL DEFAULT false,
                  killed numeric NOT NULL DEFAULT false,
                  last_user_input_time datetime NOT NULL,
                  last_user_input_step_index INTEGER NOT NULL DEFAULT -1,
                  app_data_dir TEXT NOT NULL DEFAULT "",
                  raw_summary BLOB,
                  group_id TEXT NOT NULL DEFAULT ""
                );
                CREATE INDEX idx_conversation_summaries_last_user_input_time
                  ON conversation_summaries(last_user_input_time);
                CREATE INDEX idx_conversation_summaries_last_modified_time
                  ON conversation_summaries(last_modified_time);
                """
            )

    def _append_proto_cache_entries(self, entries: list[tuple[str, bytes]]) -> None:
        existing_bytes = self.proto_cache_path.read_bytes() if self.proto_cache_path.is_file() else b""
        existing_ids: set[str] = set()
        if existing_bytes:
            for f in decode_proto_message(existing_bytes):
                if f.number == 1 and isinstance(f.value, bytes):
                    sub = decode_proto_message(f.value)
                    for sf in sub:
                        if sf.number == 1 and isinstance(sf.value, bytes):
                            existing_ids.add(sf.value.decode("utf-8", errors="replace"))

        appended = bytearray(existing_bytes)
        for cid, summary_blob in entries:
            if cid in existing_ids:
                continue
            entry_msg = _field_text(1, cid) + _field_bytes(2, summary_blob)
            appended.extend(_field_bytes(1, entry_msg))

        atomic_write_bytes(self.proto_cache_path, bytes(appended), overwrite=True)

    def install_sessions(
        self,
        parsed_sessions: Sequence[CodexParsedSession],
        *,
        project_id_map: dict[str, str],
        dry_run: bool = False,
    ) -> tuple[list[MigratedSessionResult], list[str]]:
        """Convert and install multiple Codex sessions atomically.

        Returns `(results, created_rel_paths_under_gemini_home)`.
        """
        results: list[MigratedSessionResult] = []
        created_rel_paths: list[str] = []
        staged_summary_rows: list[tuple[tuple[Any, ...], bytes, str]] = []
        proto_cache_entries: list[tuple[str, bytes]] = []

        if not dry_run:
            self._ensure_summaries_db()

        for ps in parsed_sessions:
            if not any(ev.kind == "user" and ev.text.strip() for ev in ps.events):
                results.append(
                    MigratedSessionResult(
                        codex_thread_id=ps.summary.thread_id,
                        agy_conversation_id="",
                        project_id="",
                        title=ps.summary.title,
                        step_count=0,
                        action="skipped_empty",
                    )
                )
                continue

            agy_cid = str(uuid.uuid4())
            traj_id = str(uuid.uuid4())
            while traj_id == agy_cid:
                traj_id = str(uuid.uuid4())

            target_project_id = (
                project_id_map.get(ps.summary.codex_project_id or "", "") or OUTSIDE_PROJECT_ID
            )
            workspace_uri = path_to_agy_file_uri(ps.summary.cwd) if ps.summary.cwd else None
            workspace_uris_str = (
                json.dumps([workspace_uri], ensure_ascii=False, separators=(",", ":"))
                if workspace_uri
                else ""
            )

            conv_bytes, step_count, last_user_idx, first_preview = build_conversation_db_bytes(
                ps.events,
                conversation_id=agy_cid,
                trajectory_id=traj_id,
                created_at_iso=ps.summary.created_at_iso,
                project_id=target_project_id,
                workspace_uri=workspace_uri,
            )
            preview = (first_preview or ps.summary.title)[:16384]
            summary_blob = _summary_proto(
                conversation_id=agy_cid,
                trajectory_id=traj_id,
                title=ps.summary.title,
                preview=preview,
                step_count=step_count,
                created_at_iso=ps.summary.created_at_iso,
                updated_at_iso=ps.summary.updated_at_iso,
                last_user_input_index=last_user_idx,
                project_id=target_project_id,
                workspace_uri=workspace_uri,
            )

            modified_dt_str = _parse_iso(ps.summary.updated_at_iso).isoformat(sep=" ")
            row_values = (
                agy_cid,
                ps.summary.title[:4096],
                preview,
                step_count,
                modified_dt_str,
                workspace_uris_str,
                DESKTOP_IDLE_STATUS,
                "",
                target_project_id,
                "",
                "",
                0,
                "",
                "",
                0,
                0,
                modified_dt_str,
                last_user_idx,
                DESKTOP_APP_DATA_DIR,
            )

            if not dry_run:
                conv_path = self.conversations_dir / f"{agy_cid}.db"
                atomic_write_bytes(conv_path, conv_bytes, overwrite=False)
                created_rel_paths.append(f"antigravity/conversations/{agy_cid}.db")
                staged_summary_rows.append((row_values, summary_blob, agy_cid))
                proto_cache_entries.append((agy_cid, summary_blob))

            results.append(
                MigratedSessionResult(
                    codex_thread_id=ps.summary.thread_id,
                    agy_conversation_id=agy_cid,
                    project_id=target_project_id,
                    title=ps.summary.title,
                    step_count=step_count,
                    action="migrated",
                )
            )

        if not dry_run and staged_summary_rows:
            with contextlib.closing(sqlite3.connect(self.summaries_db_path, timeout=15)) as sdb:
                cols = {r[1] for r in sdb.execute("PRAGMA table_info('conversation_summaries')")}
                for row_values, summary_blob, agy_cid in staged_summary_rows:
                    sdb.execute(
                        f"INSERT INTO conversation_summaries({','.join(_SUMMARY_COLUMNS)}) "
                        f"VALUES({','.join('?' for _ in _SUMMARY_COLUMNS)})",
                        row_values,
                    )
                    if "raw_summary" in cols:
                        sdb.execute(
                            "UPDATE conversation_summaries SET raw_summary=? WHERE conversation_id=?",
                            (summary_blob, agy_cid),
                        )
                    # Populate FTS index if present so sidebar search finds migrated conversations
                    fts_exists = sdb.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='conversations_fts'"
                    ).fetchone()
                    if fts_exists:
                        sdb.execute(
                            "INSERT INTO conversations_fts("
                            "conversation_id, chunk_index, chunk_first_step, chunk_last_step, "
                            "last_modified_time, step_count, last_step_created_at, archived, "
                            "user_step_byte_offsets, agent_step_byte_offsets, "
                            "title, workspace, project, user_body, agent_body"
                            ") VALUES(?, 0, 0, ?, ?, ?, ?, 0, '', '', ?, ?, ?, ?, '')",
                            (
                                agy_cid,
                                max(0, row_values[3] - 1),
                                row_values[4],
                                row_values[3],
                                row_values[4],
                                row_values[1],
                                row_values[5],
                                row_values[8],
                                row_values[2][:4000],
                            ),
                        )
                sdb.commit()

            self._append_proto_cache_entries(proto_cache_entries)

        return results, created_rel_paths
