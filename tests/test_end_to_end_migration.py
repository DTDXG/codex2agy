"""End-to-end synthetic integration test covering migrate-config, migrate-sessions, history_base, and rollback."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from codex2agy.agy_sessions import decode_proto_message
from codex2agy.cli import main


class TestEndToEndMigration(unittest.TestCase):
    def _build_synthetic_codex(self, codex_home: Path, workspace_dir: Path) -> None:
        codex_home.mkdir(parents=True, exist_ok=True)
        (codex_home / "sqlite").mkdir(parents=True, exist_ok=True)
        (codex_home / "sessions" / "2026" / "11" / "01").mkdir(parents=True, exist_ok=True)
        (codex_home / "automations" / "daily-check").mkdir(parents=True, exist_ok=True)
        (codex_home / "skills" / "custom-helper").mkdir(parents=True, exist_ok=True)
        (codex_home / "skills" / "hatch-pet").mkdir(parents=True, exist_ok=True)

        # 1. Stitched `history_base` parent + child JSONL rollouts for thread t-jsonl
        parent_rollout = (
            codex_home / "sessions" / "2026" / "11" / "01" / "rollout-2026-11-01-t-jsonl.jsonl"
        )
        child_rollout = (
            codex_home
            / "sessions"
            / "2026"
            / "11"
            / "01"
            / "rollout-2026-11-01-t-jsonl_fork1.jsonl"
        )
        parent_lines = [
            {
                "ordinal": 0,
                "type": "session_meta",
                "payload": {"id": "t-jsonl", "history_mode": "paginated", "cwd": str(workspace_dir)},
            },
            {
                "ordinal": 1,
                "type": "event_msg",
                "timestamp": "2026-11-01T10:00:00Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "UserMessage",
                        "content": [{"type": "text", "text": "First turn in parent rollout"}],
                    },
                },
            },
            {
                "ordinal": 2,
                "type": "event_msg",
                "timestamp": "2026-11-01T10:00:05Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "AgentMessage",
                        "content": [{"type": "Text", "text": "Reply from parent rollout"}],
                    },
                },
            },
        ]
        child_lines = [
            {
                "ordinal": 0,
                "type": "session_meta",
                "payload": {
                    "id": "t-jsonl",
                    "history_mode": "paginated",
                    "history_base": {"thread_id": "t-jsonl", "end_ordinal_exclusive": 3},
                },
            },
            {
                "ordinal": 1,
                "type": "event_msg",
                "timestamp": "2026-11-01T11:00:00Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "UserMessage",
                        "content": [{"type": "text", "text": "Follow-up after history_base"}],
                    },
                },
            },
            {
                "ordinal": 2,
                "type": "event_msg",
                "timestamp": "2026-11-01T11:00:05Z",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "AgentMessage",
                        "content": [{"type": "Text", "text": "Continued seamlessly"}],
                    },
                },
            },
        ]
        parent_rollout.write_text(
            "\n".join(json.dumps(x) for x in parent_lines) + "\n", encoding="utf-8"
        )
        child_rollout.write_text(
            "\n".join(json.dumps(x) for x in child_lines) + "\n", encoding="utf-8"
        )

        # 2. state_5.sqlite with 1 project + 2 threads (one backed by thread_history_1, one by history_base JSONL)
        with contextlib.closing(sqlite3.connect(codex_home / "state_5.sqlite")) as db:
            db.executescript(
                """
                CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, metadata TEXT, position INT, created_at_ms INT, updated_at_ms INT);
                CREATE TABLE project_roots (project_id TEXT, position INT, path TEXT);
                CREATE TABLE project_idempotency_keys (key TEXT, project_id TEXT, created_at_ms INT);
                CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT, status TEXT);
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT, name TEXT,
                    archived INT, created_at_ms INT, updated_at_ms INT, project_id TEXT,
                    attached_thread_parent_id TEXT, agent_role TEXT
                );
                """
            )
            db.execute(
                "INSERT INTO projects VALUES('proj-1', 'Demo Service', '{}', 0, 1760000000000, 1760000000000)"
            )
            db.execute(
                "INSERT INTO project_roots VALUES('proj-1', 0, ?)", (str(workspace_dir),)
            )
            db.execute(
                "INSERT INTO threads VALUES('t-sqlite', '', ?, 'Refactor auth flow', '', 0, 1760000000000, 1760000100000, NULL, NULL, NULL)",
                (str(workspace_dir),),
            )
            db.execute(
                "INSERT INTO threads VALUES('t-jsonl', ?, ?, 'Long paginated thread', '', 0, 1760000200000, 1760000300000, NULL, NULL, NULL)",
                (str(child_rollout), str(workspace_dir)),
            )
            db.commit()

        # 3. thread_history_1.sqlite for t-sqlite
        with contextlib.closing(sqlite3.connect(codex_home / "thread_history_1.sqlite")) as hdb:
            hdb.execute(
                "CREATE TABLE thread_items (thread_id TEXT, rollout_ordinal INT, item_type TEXT, item_json TEXT, created_at_ms INT)"
            )
            hdb.execute(
                "INSERT INTO thread_items VALUES('t-sqlite', 0, 'userMessage', ?, 1760000000000)",
                (json.dumps({"type": "userMessage", "content": [{"type": "text", "text": "Check pytest"}]}),),
            )
            hdb.execute(
                "INSERT INTO thread_items VALUES('t-sqlite', 1, 'commandExecution', ?, 1760000010000)",
                (
                    json.dumps(
                        {
                            "type": "commandExecution",
                            "id": "call-1",
                            "command": "pytest -q",
                            "aggregatedOutput": "3 passed",
                            "exitCode": 0,
                        }
                    ),
                ),
            )
            hdb.execute(
                "INSERT INTO thread_items VALUES('t-sqlite', 2, 'agentMessage', ?, 1760000020000)",
                (json.dumps({"type": "agentMessage", "text": "All 3 tests passed."}),),
            )
            hdb.commit()

        # 4. automation.toml + config.toml + skill + AGENTS.md
        (codex_home / "automations" / "daily-check" / "automation.toml").write_text(
            'id = "daily-check"\nname = "Daily CI Summary"\nstatus = "ACTIVE"\n'
            'rrule = "FREQ=DAILY;BYHOUR=9;BYMINUTE=30"\n'
            'target_thread_id = "t-sqlite"\n'
            'prompt = "Check CI status and send report via Gmail."\n',
            encoding="utf-8",
        )
        (codex_home / "config.toml").write_text(
            '[mcp_servers.node_repl]\ncommand = "internal"\n\n'
            '[mcp_servers.docs_server]\nurl = "https://example.com/mcp"\n',
            encoding="utf-8",
        )
        (codex_home / "skills" / "custom-helper" / "SKILL.md").write_text(
            "# Custom Helper\n\nHelps run local checks.\n", encoding="utf-8"
        )
        (codex_home / "skills" / "hatch-pet" / "SKILL.md").write_text(
            "---\nname: hatch-pet\ndescription: internal pet\n---\n", encoding="utf-8"
        )
        (codex_home / "AGENTS.md").write_text("Explain concisely.\n", encoding="utf-8")

    def test_full_migration_idempotency_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_home = root / ".codex"
            gemini_home = root / ".gemini"
            ws_dir = root / "demo-service"
            ws_dir.mkdir()
            self._build_synthetic_codex(codex_home, ws_dir)

            # 1. Migrate config
            rc1 = main(
                [
                    "migrate-config",
                    "--codex-home",
                    str(codex_home),
                    "--gemini-home",
                    str(gemini_home),
                    "--timezone",
                    "UTC",
                ]
            )
            self.assertEqual(rc1, 0)

            proj_files = list((gemini_home / "config" / "projects").glob("*.json"))
            self.assertEqual(len(proj_files), 1)
            agy_project_id = json.loads(proj_files[0].read_text(encoding="utf-8"))["id"]

            sidecar = json.loads(
                (
                    gemini_home
                    / "config"
                    / "sidecars"
                    / "codex-daily-check"
                    / "sidecar.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(sidecar["args"][0], "CRON_TZ=UTC 30 9 * * *")
            self.assertIn("--reuse-conversation", sidecar["args"])

            mcp_cfg = json.loads(
                (
                    gemini_home
                    / "config"
                    / "plugins"
                    / "migrated-settings"
                    / "mcp_config.json"
                ).read_text(encoding="utf-8")
            )
            self.assertIn("docs_server", mcp_cfg["mcpServers"])
            self.assertNotIn("node_repl", mcp_cfg["mcpServers"])
            self.assertTrue(
                (
                    gemini_home
                    / "config"
                    / "plugins"
                    / "migrated-settings"
                    / "skills"
                    / "custom-helper"
                    / "SKILL.md"
                ).is_file()
            )
            self.assertFalse(
                (
                    gemini_home
                    / "config"
                    / "plugins"
                    / "migrated-settings"
                    / "skills"
                    / "hatch-pet"
                ).exists()
            )

            # 2. Migrate sessions (both thread_history_1 and stitched history_base JSONL)
            rc2 = main(
                [
                    "migrate-sessions",
                    "--all",
                    "--force-while-running",
                    "--codex-home",
                    str(codex_home),
                    "--gemini-home",
                    str(gemini_home),
                ]
            )
            self.assertEqual(rc2, 0)

            conv_dbs = list((gemini_home / "antigravity" / "conversations").glob("*.db"))
            self.assertEqual(len(conv_dbs), 2)
            with contextlib.closing(sqlite3.connect(conv_dbs[0])) as cdb:
                self.assertEqual(cdb.execute("PRAGMA user_version").fetchone(), (1,))

            with contextlib.closing(
                sqlite3.connect(gemini_home / "antigravity" / "conversation_summaries.db")
            ) as sdb:
                rows = sdb.execute(
                    "SELECT conversation_id, title, project_id, step_count, app_data_dir, status FROM conversation_summaries"
                ).fetchall()
            self.assertEqual(len(rows), 2)
            for _cid, _title, pid, scount, app_dir, status in rows:
                self.assertEqual(pid, agy_project_id)
                self.assertGreaterEqual(scount, 4)
                self.assertEqual(app_dir, "antigravity")
                self.assertEqual(status, "CASCADE_RUN_STATUS_IDLE")

            pb_bytes = (gemini_home / "antigravity" / "agyhub_summaries_proto.pb").read_bytes()
            self.assertEqual(len(decode_proto_message(pb_bytes)), 2)

            # 3. Re-running migrate-sessions --all is idempotent (0 newly added)
            rc3 = main(
                [
                    "migrate-sessions",
                    "--all",
                    "--force-while-running",
                    "--codex-home",
                    str(codex_home),
                    "--gemini-home",
                    str(gemini_home),
                ]
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(
                len(list((gemini_home / "antigravity" / "conversations").glob("*.db"))), 2
            )

            # 4. Rollback the session migration snapshot
            snaps = sorted(
                d.name for d in (gemini_home / "codex2agy-backups").iterdir() if "sessions" in d.name
            )
            self.assertTrue(snaps)
            rc4 = main(
                [
                    "rollback",
                    snaps[0],
                    "--force-while-running",
                    "--gemini-home",
                    str(gemini_home),
                ]
            )
            self.assertEqual(rc4, 0)
            self.assertEqual(
                len(list((gemini_home / "antigravity" / "conversations").glob("*.db"))), 0
            )


if __name__ == "__main__":
    unittest.main()
