# codex2agy

[![LINUX DO](https://img.shields.io/badge/LINUX_DO-Community-1f883d?style=flat-square)](https://linux.do/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](./LICENSE)

[中文文档](./README.zh-CN.md)

**Full-workspace cross-platform migrator (`macOS`, `Windows`, and `Linux`) from OpenAI Codex Desktop to Google Antigravity Desktop.**

Unlike single-transcript CLI converters, `codex2agy` migrates your **entire desktop workspace** in one safe, idempotent, reversible workflow:

1. **Sidebar Projects & Multi-Root Workspaces** (`state_5.sqlite` → `~/.gemini/config/projects/<uuid>.json`), resolving NTFS junctions on Windows and `/private` symlinks on macOS.
2. **Conversation Histories Bound to Projects** (`thread_history_1.sqlite` + stitched `history_base` JSONL rollouts → `~/.gemini/antigravity/conversations/<uuid>.db` + `conversation_summaries.db` + `agyhub_summaries_proto.pb` + FTS index).
3. **Scheduled Automations** (`automations/*/automation.toml` `RRULE` → `~/.gemini/config/sidecars/<id>/sidecar.json` `CRON_TZ=<IANA_Zone>` with `--reuse-conversation` support).
4. **Global Customizations Plugin** (`config.toml` MCP servers, `~/.codex/skills/*`, `prompts/*`, and `AGENTS.md` → `~/.gemini/config/plugins/<plugin-name>/`).

Zero external runtime dependencies — pure Python 3.11+ standard library.

---

## Install

```bash
uv tool install .
# or run directly from source without installing:
PYTHONPATH=src python3 -m codex2agy --help
```

---

## Recommended Safe Workflow (macOS & Windows)

### Step 1 — Read-only audit

```bash
codex2agy scan
```

### Step 2 — Migrate projects, scheduled automations, and plugin (safe while Antigravity is open)

```bash
codex2agy migrate-config --plugin-name migrated-settings
```

### Step 3 — Pilot-test 1 conversation (quit Antigravity Desktop first, then reopen to verify)

Because Antigravity Desktop caches `agyhub_summaries_proto.pb` and holds SQLite WAL state in memory while open, **quit Antigravity Desktop** (`Cmd+Q` on macOS / close window on Windows) before writing conversations:

```bash
# Migrate a single conversation first (automatically creates a rollback snapshot)
codex2agy migrate-sessions --pilot <CODEX_THREAD_ID>
```

Reopen Antigravity Desktop and verify the conversation appears under its project and can be continued.

### Step 4 — Batch-migrate all conversations

Quit Antigravity Desktop again and run:

```bash
codex2agy migrate-sessions --all
```

 Re-running `migrate-sessions --all` later is **idempotent**: `codex2agy` tracks migrated thread IDs in `~/.gemini/codex2agy-ledger.json` and imports only new threads.

### Instant Rollback

Every write command creates a timestamped backup snapshot:

```bash
codex2agy backups
codex2agy rollback <SNAPSHOT_ID>
```

---

## Cross-Machine Migration (`Windows ↔ macOS`)

Moving from a Windows PC to a Mac (or vice versa)? Copy your `.codex` folder over and remap workspace prefixes on the fly:

```bash
codex2agy migrate-config \
  --codex-home ./win-codex-backup \
  --path-map 'D:\Codex\Projects=/Users/alice/Projects' \
  --path-map 'C:\Users\alice\Desktop=/Users/alice/Desktop'

codex2agy migrate-sessions --all \
  --codex-home ./win-codex-backup \
  --path-map 'D:\Codex\Projects=/Users/alice/Projects' \
  --path-map 'C:\Users\alice\Desktop=/Users/alice/Desktop'
```

---

## Acknowledgements & License

MIT License. Clean-room Antigravity protobuf wire encoding/decoding in `src/codex2agy/agy_sessions.py` is adapted from [`xhluca/session-migrate`](https://github.com/xhluca/session-migrate) (MIT License) and extended for Antigravity Desktop on macOS and Windows.

Community & Discussion: [LINUX DO](https://linux.do/) — 真诚、友善、团结、专业，共建你我引以为荣之社区。
