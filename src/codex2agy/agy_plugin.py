"""Package Codex MCP servers, skills, prompts, and AGENTS.md into one reversible Antigravity plugin."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codex2agy.paths import apply_path_mappings
from codex2agy.platform_ops import atomic_write_bytes, ensure_private_dir

# Internal Codex-only servers/skills that have no portable meaning in Antigravity
_INTERNAL_CODEX_MCP_NAMES = frozenset({"node_repl"})
_INTERNAL_CODEX_SKILL_NAMES = frozenset({"codex-primary-runtime", "hatch-pet"})
_INTERNAL_PATH_MARKERS = (
    "windowsapps\\openai.codex",
    "/applications/codex.app",
    "/.codex/plugins/cache/openai-bundled",
    "\\.codex\\plugins\\cache\\openai-bundled",
)


@dataclass(frozen=True, slots=True)
class PluginMigrationReport:
    plugin_name: str
    plugin_dir: Path
    migrated_mcp_servers: tuple[str, ...]
    skipped_mcp_servers: tuple[tuple[str, str], ...]
    migrated_skills: tuple[str, ...]
    skipped_skills: tuple[tuple[str, str], ...]
    migrated_rule: bool
    required_variables: tuple[str, ...]


def _is_internal_codex_command(cmd: str) -> bool:
    low = cmd.lower()
    return any(marker in low for marker in _INTERNAL_PATH_MARKERS)


def _expand_local_cwd(raw_cwd: str, mappings: list[tuple[str, str]]) -> str:
    expanded = os.path.expanduser(raw_cwd.replace("$HOME", str(Path.home())))
    mapped = apply_path_mappings(expanded, mappings)
    return str(Path(mapped).resolve()) if Path(mapped).exists() else mapped


def _ensure_skill_frontmatter(skill_md_text: str, folder_name: str) -> str:
    stripped = skill_md_text.lstrip("\ufeff")
    if stripped.startswith("---\n") or stripped.startswith("---\r\n"):
        end_idx = stripped.find("\n---", 4)
        if end_idx != -1:
            fm = stripped[4:end_idx]
            body = stripped[end_idx + 4 :]
            has_name = bool(re.search(r"(?m)^name\s*:", fm))
            has_desc = bool(re.search(r"(?m)^description\s*:\s*\S+", fm))
            lines = [ln for ln in fm.splitlines() if not re.match(r"^name\s*:", ln)]
            lines.insert(0, f"name: {folder_name}")
            if not has_desc:
                first_para = next(
                    (
                        ln.strip("# ").strip()
                        for ln in body.splitlines()
                        if ln.strip() and not ln.strip().startswith("#")
                    ),
                    f"Skill {folder_name} migrated from Codex.",
                )
                lines.append(f"description: {json.dumps(first_para[:200], ensure_ascii=False)}")
            return "---\n" + "\n".join(lines) + "\n---" + body

    first_para = next(
        (
            ln.strip("# ").strip()
            for ln in stripped.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ),
        f"Skill {folder_name} migrated from Codex.",
    )
    return (
        f"---\nname: {folder_name}\n"
        f"description: {json.dumps(first_para[:200], ensure_ascii=False)}\n---\n\n"
        + stripped
    )


class AgyPluginMigrator:
    """Creates `~/.gemini/config/plugins/<plugin-name>/` from `~/.codex`."""

    def __init__(
        self,
        codex_home: Path,
        gemini_config_dir: Path,
        *,
        path_mappings: list[tuple[str, str]] | None = None,
    ) -> None:
        self.codex_home = codex_home
        self.gemini_config_dir = gemini_config_dir
        self.path_mappings = path_mappings or []

    def _existing_agy_mcp_names(self) -> set[str]:
        names: set[str] = set()
        mcp_file = self.gemini_config_dir / "mcp_config.json"
        if mcp_file.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                obj = json.loads(mcp_file.read_text(encoding="utf-8"))
                if isinstance(obj, dict) and isinstance(obj.get("mcpServers"), dict):
                    names.update(obj["mcpServers"].keys())
        return names

    def _existing_agy_skill_names(self) -> set[str]:
        names: set[str] = set()
        for root in (
            self.gemini_config_dir / "skills",
            Path.home() / ".agents" / "skills",
        ):
            if root.is_dir():
                for child in root.iterdir():
                    if child.is_dir() and (child / "SKILL.md").is_file():
                        names.add(child.name)
        plugins_dir = self.gemini_config_dir / "plugins"
        if plugins_dir.is_dir():
            for pskill in plugins_dir.glob("*/skills/*/SKILL.md"):
                names.add(pskill.parent.name)
        return names

    def migrate_plugin(
        self,
        codex_config: dict[str, Any],
        *,
        plugin_name: str = "migrated-settings",
        dry_run: bool = False,
    ) -> tuple[PluginMigrationReport, list[str]]:
        plugin_dir = self.gemini_config_dir / "plugins" / plugin_name
        created_rel_paths: list[str] = []

        existing_mcps = self._existing_agy_mcp_names()
        existing_skills = self._existing_agy_skill_names()

        # 1. MCP Servers
        raw_mcps = codex_config.get("mcp_servers")
        migrated_mcps: dict[str, dict[str, Any]] = {}
        skipped_mcps: list[tuple[str, str]] = []
        required_vars: list[str] = []

        if isinstance(raw_mcps, dict):
            for sname, scfg in raw_mcps.items():
                if not isinstance(scfg, dict):
                    continue
                if sname in _INTERNAL_CODEX_MCP_NAMES:
                    skipped_mcps.append((sname, "Codex internal runtime server"))
                    continue
                cmd = scfg.get("command")
                if isinstance(cmd, str) and _is_internal_codex_command(cmd):
                    skipped_mcps.append((sname, "Points to Codex internal app bundle"))
                    continue

                target_name = f"codex-{sname}" if sname in existing_mcps else sname
                entry: dict[str, Any] = {}
                variables: list[dict[str, str]] = []
                declared_vars: set[str] = set()

                def add_var(vname: str, desc: str) -> None:
                    if vname not in declared_vars:
                        declared_vars.add(vname)
                        variables.append(
                            {"name": vname, "title": vname, "description": desc}
                        )
                        if vname not in required_vars:
                            required_vars.append(vname)

                if isinstance(cmd, str) and cmd.strip():
                    entry["command"] = apply_path_mappings(cmd, self.path_mappings)
                    if isinstance(scfg.get("args"), list):
                        entry["args"] = [str(a) for a in scfg["args"]]
                    if isinstance(scfg.get("cwd"), str) and scfg["cwd"].strip():
                        entry["cwd"] = _expand_local_cwd(scfg["cwd"], self.path_mappings)
                    if isinstance(scfg.get("env"), dict):
                        cleaned_env: dict[str, str] = {}
                        for ek, ev in scfg["env"].items():
                            evs = str(ev)
                            # Drop redundant passthrough like X="${X}" or X="$X"
                            if evs in {f"${{{ek}}}", f"${ek}"}:
                                continue
                            cleaned_env[str(ek)] = evs
                        if cleaned_env:
                            entry["env"] = cleaned_env

                elif isinstance(scfg.get("url"), str) and scfg["url"].strip():
                    url_val = scfg["url"].strip()
                    if scfg.get("type") == "sse" or url_val.rstrip("/").endswith("/sse"):
                        entry["command"] = "npx"
                        entry["args"] = ["-y", "mcp-remote", url_val]
                    else:
                        entry["url"] = url_val

                headers: dict[str, str] = {}
                if isinstance(scfg.get("http_headers"), dict):
                    for hk, hv in scfg["http_headers"].items():
                        headers[str(hk)] = str(hv)
                if isinstance(scfg.get("env_http_headers"), dict):
                    for hk, env_var in scfg["env_http_headers"].items():
                        vname = str(env_var)
                        headers[str(hk)] = f"${{{vname}}}"
                        add_var(vname, f"Header value for {hk}")
                if isinstance(scfg.get("bearer_token_env_var"), str) and scfg["bearer_token_env_var"]:
                    vname = scfg["bearer_token_env_var"]
                    headers["Authorization"] = f"Bearer ${{{vname}}}"
                    add_var(vname, f"Bearer token for {target_name}")
                if headers:
                    entry["headers"] = headers
                if scfg.get("enabled") is False:
                    entry["disabled"] = True
                if variables:
                    entry["variables"] = variables

                if "command" in entry or "url" in entry:
                    migrated_mcps[target_name] = entry
                else:
                    skipped_mcps.append((sname, "Missing command or url"))

        # 2. Skills & Prompts
        disabled_skill_paths: set[str] = set()
        raw_skill_cfg = codex_config.get("skills", {})
        if isinstance(raw_skill_cfg, dict) and isinstance(raw_skill_cfg.get("config"), list):
            for item in raw_skill_cfg["config"]:
                if isinstance(item, dict) and item.get("enabled") is False and item.get("path"):
                    disabled_skill_paths.add(Path(str(item["path"])).parent.name.lower())

        migrated_skills: list[str] = []
        skipped_skills: list[tuple[str, str]] = []
        staged_skill_dirs: list[tuple[str, Path]] = []

        skills_dir = self.codex_home / "skills"
        if skills_dir.is_dir():
            for child in sorted(skills_dir.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                if child.name in _INTERNAL_CODEX_SKILL_NAMES:
                    skipped_skills.append((child.name, "Codex-specific internal/pet skill"))
                    continue
                if child.name.lower() in disabled_skill_paths:
                    skipped_skills.append((child.name, "Disabled in Codex config.toml"))
                    continue
                if child.name in existing_skills:
                    skipped_skills.append((child.name, "Already installed in Antigravity"))
                    continue
                skill_md = child / "SKILL.md"
                if not skill_md.is_file():
                    skipped_skills.append((child.name, "No SKILL.md found"))
                    continue
                migrated_skills.append(child.name)
                staged_skill_dirs.append((child.name, child))

        staged_prompt_skills: list[tuple[str, str]] = []
        prompts_dir = self.codex_home / "prompts"
        if prompts_dir.is_dir():
            for pfile in sorted(prompts_dir.glob("*.md")):
                sname = re.sub(r"[^a-z0-9-]+", "-", pfile.stem.lower()).strip("-")
                if not sname or sname in existing_skills or sname in migrated_skills:
                    continue
                raw_body = pfile.read_text(encoding="utf-8", errors="replace")
                converted_body = re.sub(
                    r"\$ARGUMENTS|\$[1-9]|\{\{args\}\}",
                    "Apply this to what the user asked for.",
                    raw_body,
                )
                content = _ensure_skill_frontmatter(converted_body, sname)
                migrated_skills.append(sname)
                staged_prompt_skills.append((sname, content))

        # 3. Global AGENTS.md -> rules/codex.md
        agents_md = self.codex_home / "AGENTS.md"
        rule_content: str | None = None
        if agents_md.is_file():
            raw_rule = agents_md.read_text(encoding="utf-8", errors="replace").strip()
            if raw_rule and len(raw_rule.encode("utf-8")) <= 24_000:
                rule_content = f"---\ntrigger: always_on\n---\n\n{raw_rule}\n"

        has_any = bool(migrated_mcps or migrated_skills or rule_content)
        if not dry_run and has_any:
            if plugin_dir.exists():
                raise FileExistsError(
                    f"Plugin directory {plugin_dir} already exists; choose another --plugin-name"
                )
            ensure_private_dir(plugin_dir)
            created_rel_paths.append(f"config/plugins/{plugin_name}")

            plugin_json = {
                "name": plugin_name,
                "displayName": "Migrated Codex settings",
                "version": "1.0.0",
                "description": "MCP servers, skills, and instructions migrated from Codex.",
            }
            atomic_write_bytes(
                plugin_dir / "plugin.json",
                json.dumps(plugin_json, indent=2, ensure_ascii=False).encode("utf-8"),
                overwrite=True,
            )

            if migrated_mcps:
                atomic_write_bytes(
                    plugin_dir / "mcp_config.json",
                    json.dumps({"mcpServers": migrated_mcps}, indent=2, ensure_ascii=False).encode(
                        "utf-8"
                    ),
                    overwrite=True,
                )

            for sname, src_folder in staged_skill_dirs:
                dst_folder = plugin_dir / "skills" / sname
                shutil.copytree(src_folder, dst_folder)
                fixed_md = _ensure_skill_frontmatter(
                    (dst_folder / "SKILL.md").read_text(encoding="utf-8", errors="replace"),
                    sname,
                )
                atomic_write_bytes(
                    dst_folder / "SKILL.md", fixed_md.encode("utf-8"), overwrite=True
                )

            for sname, content in staged_prompt_skills:
                dst_md = plugin_dir / "skills" / sname / "SKILL.md"
                atomic_write_bytes(dst_md, content.encode("utf-8"), overwrite=True)

            if rule_content:
                atomic_write_bytes(
                    plugin_dir / "rules" / "codex.md",
                    rule_content.encode("utf-8"),
                    overwrite=True,
                )

            # Re-read and verify generated JSON files parse cleanly
            json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            if (plugin_dir / "mcp_config.json").is_file():
                json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))

        return (
            PluginMigrationReport(
                plugin_name=plugin_name,
                plugin_dir=plugin_dir,
                migrated_mcp_servers=tuple(migrated_mcps.keys()),
                skipped_mcp_servers=tuple(skipped_mcps),
                migrated_skills=tuple(migrated_skills),
                skipped_skills=tuple(skipped_skills),
                migrated_rule=bool(rule_content),
                required_variables=tuple(required_vars),
            ),
            created_rel_paths,
        )
