"""Cross-platform path discovery, normalization, symlink/junction matching, and file:// URIs."""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote, unquote, urlparse

_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):(?:[\\/](.*))?$")


@dataclass(frozen=True, slots=True)
class DiscoveredPaths:
    codex_home: Path
    gemini_home: Path

    @property
    def gemini_config_dir(self) -> Path:
        return self.gemini_home / "config"

    @property
    def agy_app_data_dir(self) -> Path:
        return self.gemini_home / "antigravity"


def discover_default_paths(
    codex_home: str | Path | None = None,
    gemini_home: str | Path | None = None,
) -> DiscoveredPaths:
    """Discover Codex and Antigravity directories on macOS, Windows, and Linux."""
    home = Path.home()
    resolved_codex = (
        Path(codex_home).expanduser()
        if codex_home
        else Path(os.environ.get("CODEX_HOME", str(home / ".codex"))).expanduser()
    )
    resolved_gemini = (
        Path(gemini_home).expanduser()
        if gemini_home
        else Path(os.environ.get("GEMINI_HOME", str(home / ".gemini"))).expanduser()
    )
    return DiscoveredPaths(codex_home=resolved_codex, gemini_home=resolved_gemini)


def strip_extended_prefix(raw_path: str) -> str:
    """Strip Windows extended-length prefixes (`\\\\?\\` and `\\\\?\\UNC\\`)."""
    p = raw_path.strip()
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[len("\\\\?\\UNC\\") :]
    if p.startswith("\\\\?\\"):
        return p[4:]
    if p.startswith("//?/"):
        return p[4:]
    return p


def parse_path_mappings(raw_mappings: list[str] | None) -> list[tuple[str, str]]:
    """Parse `--path-map OLD=NEW` arguments for cross-machine Windows <-> macOS migration."""
    if not raw_mappings:
        return []
    result: list[tuple[str, str]] = []
    for item in raw_mappings:
        if "=" not in item:
            raise ValueError(f"Invalid --path-map value {item!r}; expected OLD_PREFIX=NEW_PREFIX")
        src, dst = item.split("=", 1)
        src_clean = strip_extended_prefix(src).rstrip("/\\")
        dst_clean = strip_extended_prefix(dst).rstrip("/\\")
        if not src_clean or not dst_clean:
            raise ValueError(f"Invalid --path-map value {item!r}; prefixes must be non-empty")
        result.append((src_clean, dst_clean))
    # Match longest prefix first
    result.sort(key=lambda pair: len(pair[0]), reverse=True)
    return result


def apply_path_mappings(raw_path: str, mappings: list[tuple[str, str]]) -> str:
    """Rewrite `raw_path` if it matches any cross-machine `--path-map` prefix."""
    cleaned = strip_extended_prefix(raw_path)
    if not mappings:
        return cleaned

    norm_slashes = cleaned.replace("\\", "/")
    for src, dst in mappings:
        src_norm = src.replace("\\", "/")
        is_win_src = bool(_WIN_DRIVE_RE.match(src_norm))
        lhs = norm_slashes.lower() if is_win_src else norm_slashes
        rhs = src_norm.lower() if is_win_src else src_norm
        if lhs == rhs or lhs.startswith(rhs + "/"):
            suffix = norm_slashes[len(src_norm) :]
            dst_is_win = bool(_WIN_DRIVE_RE.match(dst))
            joined = dst.replace("\\", "/") + suffix
            return joined.replace("/", "\\") if dst_is_win else joined
    return cleaned


def path_to_agy_file_uri(raw_path: str | Path) -> str:
    """Convert a macOS/POSIX or Windows path into Antigravity Desktop's `file://` URI format.

    - macOS / Linux: `/Users/alice/my app` -> `file:///Users/alice/my%20app`
    - Windows: `C:\\Users\\alice\\my app` -> `file:///c%3A/Users/alice/my%20app`
    """
    text = strip_extended_prefix(str(raw_path))
    m = _WIN_DRIVE_RE.match(text)
    if m:
        drive = m.group(1).lower()
        rest = (m.group(2) or "").replace("\\", "/")
        parts = [p for p in PureWindowsPath(f"{drive.upper()}:\\{rest}").parts[1:] if p not in {"\\", "/"}]
        encoded_parts = [quote(part, safe="-._~:@!$&'()*+,;=") for part in parts]
        suffix = "/".join(encoded_parts)
        return f"file:///{drive}%3A/{suffix}" if suffix else f"file:///{drive}%3A"

    posix = PurePosixPath(text.replace("\\", "/"))
    parts = [p for p in posix.parts if p != "/"]
    encoded_parts = [quote(part, safe="-._~:@!$&'()*+,;=") for part in parts]
    return "file:///" + "/".join(encoded_parts)


def agy_file_uri_to_path_str(uri: str) -> str | None:
    """Convert an Antigravity `file://` URI back into a normalized local path string."""
    if not uri or not uri.startswith("file://"):
        return None
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    raw = unquote(parsed.path or "")
    # Windows URI like `/c:/Users/...` or `/C:/Users/...`
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":" and raw[1].isalpha():
        win = raw[1:]
        return win.replace("/", "\\")
    return raw


def canonical_match_key(raw_path: str | Path, *, resolve_real: bool = True) -> str:
    """Return a canonical comparison key that handles Windows junctions/casing and macOS `/private` symlinks."""
    cleaned = strip_extended_prefix(str(raw_path))
    if resolve_real:
        with contextlib.suppress(OSError):
            if os.path.exists(cleaned):
                cleaned = strip_extended_prefix(os.path.realpath(cleaned))

    # macOS standard `/private/var` and `/private/tmp` normalization when path doesn't exist locally
    for prefix in ("/private/var/", "/private/tmp/"):
        alt = prefix[len("/private") :]
        if cleaned.startswith(alt) and os.path.exists("/private" + cleaned):
            cleaned = "/private" + cleaned

    m = _WIN_DRIVE_RE.match(cleaned)
    if m:
        drive = m.group(1).lower()
        rest = (m.group(2) or "").replace("\\", "/").rstrip("/")
        return f"{drive}:/{rest.lower()}" if rest else f"{drive}:"

    return cleaned.replace("\\", "/").rstrip("/") or "/"


def sqlite_ro_uri(db_path: Path) -> str:
    """Build a cross-platform read-only SQLite URI (`file:///...?mode=ro`) for macOS, Windows, and Linux."""
    resolved = Path(strip_extended_prefix(str(db_path.expanduser().resolve())))
    posix_str = resolved.as_posix()
    if not posix_str.startswith("/"):
        # Windows drive path `C:/foo/bar.db` -> `/C:/foo/bar.db`
        posix_str = "/" + posix_str
    encoded = quote(posix_str, safe="/:")
    return f"file:{encoded}?mode=ro"
