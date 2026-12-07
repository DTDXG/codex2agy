"""Migrate Codex scheduled automations (`RRULE`) to Antigravity `sidecar.json` (`CRON_TZ`)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from codex2agy.codex_reader import CodexAutomation
from codex2agy.ledger import MigrationLedger
from codex2agy.paths import path_to_agy_file_uri
from codex2agy.platform_ops import atomic_write_bytes, ensure_private_dir

_RRULE_DAY_MAP = {
    "SUN": "0",
    "SU": "0",
    "MON": "1",
    "MO": "1",
    "TUE": "2",
    "TU": "2",
    "WED": "3",
    "WE": "3",
    "THU": "4",
    "TH": "4",
    "FRI": "5",
    "FR": "5",
    "SAT": "6",
    "SA": "6",
}

# Generic cloud / MCP keywords for informational post-migration hints only (never mutates prompt)
_CONNECTOR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Gmail", re.compile(r"\bgmail\b", re.IGNORECASE)),
    ("Slack", re.compile(r"\bslack\b", re.IGNORECASE)),
    ("Linear", re.compile(r"\blinear\b", re.IGNORECASE)),
    ("Notion", re.compile(r"\bnotion\b", re.IGNORECASE)),
    ("Jira", re.compile(r"\bjira\b", re.IGNORECASE)),
    ("External MCP Server", re.compile(r"\b([A-Za-z0-9_-]+)\s+MCP\b")),
)


@dataclass(frozen=True, slots=True)
class AutomationMigrationItem:
    codex_automation_id: str
    sidecar_id: str
    display_name: str
    cron_schedule: str
    reuse_conversation: bool
    connector_hints: tuple[str, ...]
    action: str  # "created" | "skipped_exists"


def slugify_sidecar_id(raw_id: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", raw_id.lower()).strip("-")
    return slug or "migrated-automation"


def rrule_to_cron(rrule: str, *, iana_timezone: str) -> str:
    """Translate RFC 5545 `RRULE` string into `CRON_TZ=<zone> <5-field-cron>`."""
    cleaned = rrule.strip()
    if cleaned.upper().startswith("RRULE:"):
        cleaned = cleaned[6:].strip()

    parts: dict[str, str] = {}
    for token in cleaned.split(";"):
        if "=" in token:
            k, v = token.split("=", 1)
            parts[k.strip().upper()] = v.strip().upper()

    freq = parts.get("FREQ", "")
    if not freq:
        raise ValueError(f"Unsupported RRULE without FREQ: {rrule!r}")

    interval = int(parts.get("INTERVAL", "1") or "1")
    byminute = parts.get("BYMINUTE", "0")
    byhour = parts.get("BYHOUR", "9")
    byday = parts.get("BYDAY", "")

    def parse_int_list(val: str, lo: int, hi: int) -> str:
        nums = [int(x) for x in val.split(",") if x.strip()]
        if not nums or any(n < lo or n > hi for n in nums):
            raise ValueError(f"Invalid numeric RRULE component {val!r} in {rrule!r}")
        return ",".join(str(n) for n in nums)

    minute_field = parse_int_list(byminute, 0, 59)

    if freq == "MINUTELY":
        step = max(1, interval)
        cron_5 = f"*/{step} * * * *" if step > 1 else "* * * * *"
    elif freq == "HOURLY":
        step = max(1, interval)
        hour_part = f"*/{step}" if step > 1 else "*"
        cron_5 = f"{minute_field} {hour_part} * * *"
    elif freq == "DAILY":
        hour_field = parse_int_list(byhour, 0, 23)
        dom_part = f"*/{interval}" if interval > 1 else "*"
        cron_5 = f"{minute_field} {hour_field} {dom_part} * *"
    elif freq == "WEEKLY":
        hour_field = parse_int_list(byhour, 0, 23)
        if byday:
            days: list[str] = []
            for tok in byday.split(","):
                # Strip ordinal prefixes like 1MO -> MO if present
                letters = re.sub(r"^[+-]?\d+", "", tok.strip())
                if letters not in _RRULE_DAY_MAP:
                    raise ValueError(f"Unsupported BYDAY token {tok!r} in {rrule!r}")
                days.append(_RRULE_DAY_MAP[letters])
            dow_field = ",".join(days)
        else:
            dow_field = "1"
        cron_5 = f"{minute_field} {hour_field} * * {dow_field}"
    else:
        raise ValueError(f"Unsupported RRULE frequency {freq!r} in {rrule!r}")

    return f"CRON_TZ={iana_timezone} {cron_5}"


def detect_connector_hints(prompt: str) -> tuple[str, ...]:
    hints: list[str] = []
    for label, pattern in _CONNECTOR_PATTERNS:
        for match in pattern.finditer(prompt):
            if label == "External MCP Server":
                name = f"{match.group(1)} MCP"
                if name not in hints:
                    hints.append(name)
            elif label not in hints:
                hints.append(label)
    return tuple(hints)


class AgyAutomationsMigrator:
    """Writes Antigravity scheduled sidecar configs without auto-enabling them."""

    def __init__(self, gemini_config_dir: Path) -> None:
        self.sidecars_dir = gemini_config_dir / "sidecars"

    def migrate_automations(
        self,
        automations: list[CodexAutomation],
        *,
        iana_timezone: str,
        ledger: MigrationLedger,
        dry_run: bool = False,
    ) -> tuple[list[AutomationMigrationItem], list[str]]:
        items: list[AutomationMigrationItem] = []
        created_rel_paths: list[str] = []

        if not dry_run:
            ensure_private_dir(self.sidecars_dir)

        for auto in automations:
            base_id = slugify_sidecar_id(f"codex-{auto.automation_id}")
            sidecar_dir = self.sidecars_dir / base_id
            sidecar_file = sidecar_dir / "sidecar.json"

            cron_expr = rrule_to_cron(auto.rrule, iana_timezone=iana_timezone)
            reuse_conv = bool(auto.target_thread_id)
            hints = detect_connector_hints(auto.prompt)

            if sidecar_file.exists():
                items.append(
                    AutomationMigrationItem(
                        codex_automation_id=auto.automation_id,
                        sidecar_id=base_id,
                        display_name=auto.name,
                        cron_schedule=cron_expr,
                        reuse_conversation=reuse_conv,
                        connector_hints=hints,
                        action="skipped_exists",
                    )
                )
                continue

            args: list[str] = [cron_expr]
            if reuse_conv:
                args.append("--reuse-conversation")
            args.extend(["agentapi", "new-conversation", "--", auto.prompt])

            payload: dict[str, object] = {
                "builtin": "schedule",
                "args": args,
                "restart_policy": "always",
                "display_name": auto.name,
                "description": f"Migrated from Codex ({cron_expr}).",
            }
            if auto.cwds:
                payload["agent_permissions"] = {
                    "workspace_uris": [path_to_agy_file_uri(c) for c in auto.cwds]
                }

            if not dry_run:
                ensure_private_dir(sidecar_dir)
                atomic_write_bytes(
                    sidecar_file,
                    json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"),
                    overwrite=False,
                )
                created_rel_paths.append(f"config/sidecars/{base_id}/sidecar.json")
                ledger.record_automation(
                    auto.automation_id, sidecar_id=base_id, name=auto.name
                )

            items.append(
                AutomationMigrationItem(
                    codex_automation_id=auto.automation_id,
                    sidecar_id=base_id,
                    display_name=auto.name,
                    cron_schedule=cron_expr,
                    reuse_conversation=reuse_conv,
                    connector_hints=hints,
                    action="created",
                )
            )

        return items, created_rel_paths
