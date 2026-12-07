"""Command-line interface for `codex2agy` (macOS, Windows, and Linux)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from codex2agy import __version__
from codex2agy.agy_automations import AgyAutomationsMigrator, detect_connector_hints, rrule_to_cron
from codex2agy.agy_plugin import AgyPluginMigrator
from codex2agy.agy_projects import AgyProjectsMigrator
from codex2agy.agy_sessions import OUTSIDE_PROJECT_ID, AgyDesktopSessionsMigrator
from codex2agy.backup import BackupManager
from codex2agy.codex_reader import CodexWorkspaceReader
from codex2agy.ledger import MigrationLedger
from codex2agy.paths import discover_default_paths, parse_path_mappings
from codex2agy.platform_ops import (
    current_platform,
    detect_iana_timezone,
    is_antigravity_desktop_running,
)


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--codex-home", help="Path to source .codex directory (default: ~/.codex)")
    parser.add_argument(
        "--gemini-home", help="Path to target .gemini directory (default: ~/.gemini)"
    )
    parser.add_argument(
        "--path-map",
        action="append",
        default=[],
        metavar="OLD=NEW",
        help="Rewrite workspace path prefix (repeatable, e.g. for Windows <-> macOS migration)",
    )
    parser.add_argument("--timezone", help="Override IANA timezone for scheduled automations")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary")


def _cmd_scan(args: argparse.Namespace) -> int:
    paths = discover_default_paths(args.codex_home, args.gemini_home)
    mappings = parse_path_mappings(args.path_map)
    tz = args.timezone or detect_iana_timezone()
    reader = CodexWorkspaceReader(paths.codex_home, path_mappings=mappings)

    projects = reader.read_projects()
    threads = reader.list_threads(projects=projects, include_archived=False, include_subagents=False)
    automations = reader.read_automations(include_paused=False)
    codex_cfg = reader.read_config_toml()

    plugin_preview, _ = AgyPluginMigrator(
        paths.codex_home, paths.gemini_config_dir, path_mappings=mappings
    ).migrate_plugin(codex_cfg, plugin_name="migrated-settings", dry_run=True)

    proj_counts: dict[str, int] = {}
    for t in threads:
        key = t.codex_project_id or OUTSIDE_PROJECT_ID
        proj_counts[key] = proj_counts.get(key, 0) + 1

    summary: dict[str, Any] = {
        "platform": current_platform(),
        "timezone": tz,
        "antigravity_running": is_antigravity_desktop_running(),
        "codex_home": str(paths.codex_home),
        "gemini_home": str(paths.gemini_home),
        "projects": [
            {
                "id": p.project_id,
                "name": p.name,
                "roots": list(p.root_paths),
                "active_conversations": proj_counts.get(p.project_id, 0),
            }
            for p in projects
        ],
        "unassigned_conversations": proj_counts.get(OUTSIDE_PROJECT_ID, 0),
        "total_migrable_conversations": len(threads),
        "automations": [
            {
                "id": a.automation_id,
                "name": a.name,
                "rrule": a.rrule,
                "cron": rrule_to_cron(a.rrule, iana_timezone=tz),
                "reuse_conversation": bool(a.target_thread_id),
                "connector_hints": list(detect_connector_hints(a.prompt)),
            }
            for a in automations
        ],
        "customizations": {
            "mcp_servers": list(plugin_preview.migrated_mcp_servers),
            "skipped_mcp_servers": [
                {"name": n, "reason": r} for n, r in plugin_preview.skipped_mcp_servers
            ],
            "skills": list(plugin_preview.migrated_skills),
            "skipped_skills": [{"name": n, "reason": r} for n, r in plugin_preview.skipped_skills],
            "global_rule_agents_md": plugin_preview.migrated_rule,
            "required_variables": list(plugin_preview.required_variables),
        },
    }

    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    print(f"=== codex2agy scan ({summary['platform']}, tz={tz}) ===")
    print(f"Source Codex : {paths.codex_home}")
    print(f"Target Gemini: {paths.gemini_home}")
    print(f"Antigravity Desktop running: {'YES' if summary['antigravity_running'] else 'no'}")
    print(f"\n[1] Projects ({len(projects)}):")
    for p in summary["projects"]:
        print(f"  - {p['name']} ({p['active_conversations']} convs) -> {', '.join(p['roots'])}")
    print(
        f"\n[2] Conversations: {len(threads)} active top-level "
        f"({summary['unassigned_conversations']} outside projects)"
    )
    print(f"\n[3] Scheduled Automations ({len(automations)}):")
    for a in summary["automations"]:
        hints = f" | external hints: {', '.join(a['connector_hints'])}" if a["connector_hints"] else ""
        print(f"  - {a['name']} ({a['id']}) -> {a['cron']}{hints}")
    print("\n[4] Global Customizations Plugin:")
    print(f"  - MCP servers : {', '.join(plugin_preview.migrated_mcp_servers) or '(none)'}")
    print(f"  - Skills      : {', '.join(plugin_preview.migrated_skills) or '(none)'}")
    print(f"  - AGENTS.md   : {'yes' if plugin_preview.migrated_rule else 'no'}")
    return 0


def _cmd_migrate_config(args: argparse.Namespace) -> int:
    paths = discover_default_paths(args.codex_home, args.gemini_home)
    mappings = parse_path_mappings(args.path_map)
    tz = args.timezone or detect_iana_timezone()
    reader = CodexWorkspaceReader(paths.codex_home, path_mappings=mappings)
    ledger = MigrationLedger(paths.gemini_home)
    backup_mgr = BackupManager(paths.gemini_home)

    snap = None if args.dry_run else backup_mgr.create_snapshot("migrate-config")
    created_all: list[str] = []

    projects = reader.read_projects()
    proj_map, proj_items, proj_created = AgyProjectsMigrator(
        paths.gemini_config_dir
    ).migrate_projects(projects, ledger=ledger, dry_run=args.dry_run)
    created_all.extend(proj_created)

    automations = reader.read_automations(include_paused=False)
    auto_items, auto_created = AgyAutomationsMigrator(
        paths.gemini_config_dir
    ).migrate_automations(automations, iana_timezone=tz, ledger=ledger, dry_run=args.dry_run)
    created_all.extend(auto_created)

    plugin_report = None
    if not args.skip_plugin:
        codex_cfg = reader.read_config_toml()
        plugin_report, plug_created = AgyPluginMigrator(
            paths.codex_home, paths.gemini_config_dir, path_mappings=mappings
        ).migrate_plugin(codex_cfg, plugin_name=args.plugin_name, dry_run=args.dry_run)
        created_all.extend(plug_created)

    if not args.dry_run and snap is not None:
        ledger.save()
        backup_mgr.record_created_files(snap.snapshot_id, created_all)

    result = {
        "dry_run": args.dry_run,
        "snapshot_id": snap.snapshot_id if snap else None,
        "projects": [
            {
                "name": it.name,
                "codex_project_id": it.codex_project_id,
                "agy_project_id": it.agy_project_id,
                "action": it.action,
                "roots": list(it.root_paths),
            }
            for it in proj_items
        ],
        "automations": [
            {
                "id": it.codex_automation_id,
                "sidecar_id": it.sidecar_id,
                "display_name": it.display_name,
                "cron": it.cron_schedule,
                "reuse_conversation": it.reuse_conversation,
                "connector_hints": list(it.connector_hints),
                "action": it.action,
            }
            for it in auto_items
        ],
        "plugin": {
            "name": plugin_report.plugin_name,
            "mcp_servers": list(plugin_report.migrated_mcp_servers),
            "skipped_mcp_servers": [
                {"name": n, "reason": r} for n, r in plugin_report.skipped_mcp_servers
            ],
            "skills": list(plugin_report.migrated_skills),
            "skipped_skills": [{"name": n, "reason": r} for n, r in plugin_report.skipped_skills],
            "migrated_rule": plugin_report.migrated_rule,
            "required_variables": list(plugin_report.required_variables),
        }
        if plugin_report
        else None,
    }

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    prefix = "[DRY-RUN] " if args.dry_run else ""
    print(f"{prefix}Configuration migration complete.")
    if snap:
        print(f"Snapshot ID : {snap.snapshot_id} (rollback with: codex2agy rollback {snap.snapshot_id})")
    print(f"Projects    : {sum(1 for x in proj_items if x.action == 'created')} created, "
          f"{sum(1 for x in proj_items if x.action == 'reused_existing')} reused")
    print(f"Automations : {sum(1 for x in auto_items if x.action == 'created')} created "
          f"(enable in Antigravity Automations Dashboard)")
    if plugin_report:
        print(
            f"Plugin      : {plugin_report.plugin_name} "
            f"({len(plugin_report.migrated_mcp_servers)} MCPs, "
            f"{len(plugin_report.migrated_skills)} skills, "
            f"rule={'yes' if plugin_report.migrated_rule else 'no'})"
        )
    return 0


def _cmd_migrate_sessions(args: argparse.Namespace) -> int:
    if not args.pilot and not args.all and not args.project:
        print("Error: specify --pilot <THREAD_ID>, --project <NAME_OR_ID>, or --all", file=sys.stderr)
        return 2

    if not args.dry_run and not args.force_while_running and is_antigravity_desktop_running():
        print(
            "Error: Antigravity Desktop is currently running.\n"
            "Because Antigravity caches `agyhub_summaries_proto.pb` and holds WAL locks in memory,\n"
            "please quit Antigravity Desktop before running `migrate-sessions`, then reopen it afterwards.\n"
            "(Pass --force-while-running only if you know no GUI instance is active.)",
            file=sys.stderr,
        )
        return 3

    paths = discover_default_paths(args.codex_home, args.gemini_home)
    mappings = parse_path_mappings(args.path_map)
    reader = CodexWorkspaceReader(paths.codex_home, path_mappings=mappings)
    ledger = MigrationLedger(paths.gemini_home)
    backup_mgr = BackupManager(paths.gemini_home)

    projects = reader.read_projects()
    # Ensure project UUID mapping is loaded from ledger or existing config/projects
    proj_map, _, _ = AgyProjectsMigrator(paths.gemini_config_dir).migrate_projects(
        projects, ledger=ledger, dry_run=True
    )
    for cpid, entry in ledger.data.get("projects", {}).items():
        if isinstance(entry, dict) and isinstance(entry.get("agy_project_id"), str):
            proj_map[cpid] = entry["agy_project_id"]

    threads = reader.list_threads(
        projects=projects,
        include_archived=args.include_archived,
        include_subagents=False,
    )

    # Filter threads
    selected = threads
    if args.pilot:
        selected = [t for t in threads if t.thread_id == args.pilot or t.thread_id.startswith(args.pilot)]
        if not selected:
            print(f"Error: no Codex thread matching {args.pilot!r}", file=sys.stderr)
            return 1
        selected = selected[:1]
    elif args.project:
        q = args.project.lower()
        matching_pids = {
            p.project_id for p in projects if p.project_id.lower() == q or p.name.lower() == q
        }
        selected = [t for t in threads if t.codex_project_id in matching_pids]

    if args.limit and args.limit > 0:
        selected = selected[: args.limit]

    to_parse = []
    skipped_already = 0
    for t in selected:
        if ledger.get_session_target_id(t.thread_id):
            skipped_already += 1
            continue
        to_parse.append(reader.parse_thread_events(t))

    snap = None if args.dry_run else backup_mgr.create_snapshot("migrate-sessions")
    installer = AgyDesktopSessionsMigrator(paths.agy_app_data_dir)
    results, created_rels = installer.install_sessions(
        to_parse, project_id_map=proj_map, dry_run=args.dry_run
    )

    if not args.dry_run and snap is not None:
        for res in results:
            if res.action == "migrated":
                ledger.record_session(
                    res.codex_thread_id,
                    agy_conversation_id=res.agy_conversation_id,
                    project_id=res.project_id,
                    title=res.title,
                    step_count=res.step_count,
                )
        ledger.save()
        backup_mgr.record_created_files(snap.snapshot_id, created_rels)

    migrated_list = [r for r in results if r.action == "migrated"]
    empty_list = [r for r in results if r.action == "skipped_empty"]

    payload = {
        "dry_run": args.dry_run,
        "snapshot_id": snap.snapshot_id if snap else None,
        "migrated_count": len(migrated_list),
        "skipped_already_migrated": skipped_already,
        "skipped_empty": len(empty_list),
        "sessions": [
            {
                "codex_thread_id": r.codex_thread_id,
                "agy_conversation_id": r.agy_conversation_id,
                "project_id": r.project_id,
                "title": r.title,
                "step_count": r.step_count,
            }
            for r in migrated_list
        ],
    }

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    prefix = "[DRY-RUN] " if args.dry_run else ""
    print(f"{prefix}Session migration finished.")
    if snap:
        print(f"Snapshot ID : {snap.snapshot_id} (rollback with: codex2agy rollback {snap.snapshot_id})")
    print(
        f"Migrated    : {len(migrated_list)} | Already migrated: {skipped_already} | Empty skipped: {len(empty_list)}"
    )
    for r in migrated_list[:15]:
        print(f"  + [{r.step_count} steps] {r.title} -> {r.agy_conversation_id} (project={r.project_id})")
    if len(migrated_list) > 15:
        print(f"  ... and {len(migrated_list) - 15} more.")
    return 0


def _cmd_backups(args: argparse.Namespace) -> int:
    paths = discover_default_paths(args.codex_home, args.gemini_home)
    snaps = BackupManager(paths.gemini_home).list_snapshots()
    if args.json:
        print(json.dumps(snaps, indent=2, ensure_ascii=False))
        return 0
    if not snaps:
        print("No snapshots found.")
        return 0
    for s in snaps:
        print(
            f"{s['snapshot_id']}  created={s['created_at']}  "
            f"backed_up={len(s.get('backed_up_files', []))}  "
            f"created_files={len(s.get('created_files', []))}"
        )
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    if not args.force_while_running and is_antigravity_desktop_running():
        print(
            "Error: Quit Antigravity Desktop before running rollback so restored DB files are not overwritten.",
            file=sys.stderr,
        )
        return 3
    paths = discover_default_paths(args.codex_home, args.gemini_home)
    info = BackupManager(paths.gemini_home).rollback(args.snapshot_id)
    if args.json:
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0
    print(
        f"Rolled back snapshot {info['snapshot_id']}: "
        f"removed {len(info['removed_created_files'])} created item(s), "
        f"restored {len(info['restored_files'])} backed-up file(s)."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex2agy",
        description="Cross-platform (macOS & Windows) full-workspace migrator from OpenAI Codex Desktop to Google Antigravity Desktop.",
    )
    parser.add_argument("--version", action="version", version=f"codex2agy {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="Read-only audit of Codex projects, sessions, automations, and configs")
    _add_common_args(p_scan)
    p_scan.set_defaults(func=_cmd_scan)

    p_cfg = sub.add_parser(
        "migrate-config",
        help="Migrate projects, scheduled automations, and MCP/skills/rules plugin (safe while Antigravity is open)",
    )
    _add_common_args(p_cfg)
    p_cfg.add_argument("--plugin-name", default="migrated-settings", help="Target Antigravity plugin folder name")
    p_cfg.add_argument("--skip-plugin", action="store_true", help="Skip plugin creation")
    p_cfg.add_argument("--dry-run", action="store_true", help="Preview without writing files")
    p_cfg.set_defaults(func=_cmd_migrate_config)

    p_sess = sub.add_parser(
        "migrate-sessions",
        help="Migrate Codex conversation histories into Antigravity Desktop (quit Antigravity first)",
    )
    _add_common_args(p_sess)
    p_sess.add_argument("--pilot", metavar="THREAD_ID", help="Migrate a single Codex thread ID first for verification")
    p_sess.add_argument("--project", metavar="NAME_OR_ID", help="Migrate all conversations in a specific Codex project")
    p_sess.add_argument("--all", action="store_true", help="Migrate all active top-level Codex conversations")
    p_sess.add_argument("--limit", type=int, default=0, help="Cap number of conversations migrated in this run")
    p_sess.add_argument("--include-archived", action="store_true", help="Also migrate archived Codex conversations")
    p_sess.add_argument("--force-while-running", action="store_true", help="Bypass running Antigravity process check")
    p_sess.add_argument("--dry-run", action="store_true", help="Validate conversion without writing files")
    p_sess.set_defaults(func=_cmd_migrate_sessions)

    p_bkp = sub.add_parser("backups", help="List available rollback snapshots")
    _add_common_args(p_bkp)
    p_bkp.set_defaults(func=_cmd_backups)

    p_rb = sub.add_parser("rollback", help="Restore Antigravity state from a backup snapshot")
    _add_common_args(p_rb)
    p_rb.add_argument("snapshot_id", help="Snapshot ID printed during migration")
    p_rb.add_argument("--force-while-running", action="store_true", help="Bypass running Antigravity process check")
    p_rb.set_defaults(func=_cmd_rollback)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
