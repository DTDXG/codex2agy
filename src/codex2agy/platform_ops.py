"""Cross-platform OS primitives for macOS, Windows, and Linux."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Common Windows timezone -> IANA timezone table for schedule migration.
WINDOWS_TO_IANA_TZ: dict[str, str] = {
    "UTC": "UTC",
    "China Standard Time": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "Singapore Standard Time": "Asia/Singapore",
    "Hong Kong Standard Time": "Asia/Hong_Kong",
    "India Standard Time": "Asia/Kolkata",
    "SE Asia Standard Time": "Asia/Bangkok",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "New Zealand Standard Time": "Pacific/Auckland",
    "GMT Standard Time": "Europe/London",
    "W. Europe Standard Time": "Europe/Berlin",
    "Romance Standard Time": "Europe/Paris",
    "Central Europe Standard Time": "Europe/Budapest",
    "Pacific Standard Time": "America/Los_Angeles",
    "Mountain Standard Time": "America/Denver",
    "US Mountain Standard Time": "America/Phoenix",
    "Central Standard Time": "America/Chicago",
    "Eastern Standard Time": "America/New_York",
    "Atlantic Standard Time": "America/Halifax",
    "E. South America Standard Time": "America/Sao_Paulo",
}


def current_platform() -> str:
    """Return normalized platform identifier: 'macos', 'windows', or 'linux'."""
    if sys.platform == "darwin":
        return "macos"
    if os.name == "nt" or sys.platform.startswith("win"):
        return "windows"
    return "linux"


def detect_iana_timezone(platform_override: str | None = None) -> str:
    """Detect the host's IANA timezone name across macOS, Windows, and Linux."""
    tz_env = os.environ.get("TZ", "").strip()
    if tz_env and "/" in tz_env and not tz_env.startswith(":"):
        return tz_env

    plat = platform_override or current_platform()

    # macOS and Linux: /etc/localtime symlink or /etc/timezone
    if plat in {"macos", "linux"}:
        localtime = Path("/etc/localtime")
        with contextlib.suppress(OSError):
            if localtime.is_symlink():
                target = os.readlink(localtime)
                for marker in ("zoneinfo/", "zoneinfo.default/"):
                    if marker in target:
                        zone = target.split(marker, 1)[1].strip("/")
                        if "/" in zone:
                            return zone
        etc_tz = Path("/etc/timezone")
        with contextlib.suppress(OSError):
            if etc_tz.is_file():
                zone = etc_tz.read_text(encoding="utf-8").strip()
                if "/" in zone:
                    return zone

    # Windows: tzutil /g returns standard Windows zone ID (language-independent)
    if plat == "windows":
        tzutil = shutil.which("tzutil")
        if tzutil:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc = subprocess.run(
                    [tzutil, "/g"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                win_tz = proc.stdout.strip()
                if win_tz in WINDOWS_TO_IANA_TZ:
                    return WINDOWS_TO_IANA_TZ[win_tz]
                # Strip _dstoff suffix if present
                if win_tz.endswith("_dstoff"):
                    base_tz = win_tz[: -len("_dstoff")]
                    if base_tz in WINDOWS_TO_IANA_TZ:
                        return WINDOWS_TO_IANA_TZ[base_tz]

    # Fallback: UTC offset heuristic for common zones if tzutil/symlink unavailable
    with contextlib.suppress(Exception):
        from datetime import datetime

        offset = datetime.now().astimezone().utcoffset()
        if offset is not None:
            hours = offset.total_seconds() / 3600
            if hours == 8:
                return "Asia/Shanghai"
            if hours == 9:
                return "Asia/Tokyo"
            if hours == 0:
                return "UTC"
    return "UTC"


def is_antigravity_desktop_running(platform_override: str | None = None) -> bool:
    """Detect whether the Antigravity Desktop GUI/daemon is currently running."""
    plat = platform_override or current_platform()
    if plat == "windows":
        tasklist = shutil.which("tasklist")
        if not tasklist:
            return False
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc = subprocess.run(
                [tasklist, "/FI", "IMAGENAME eq Antigravity.exe", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return "antigravity.exe" in proc.stdout.lower()
    elif plat == "macos":
        pgrep = shutil.which("pgrep")
        if pgrep:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc = subprocess.run(
                    [pgrep, "-f", "/Antigravity.app/Contents/MacOS/Antigravity"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return True
                proc2 = subprocess.run(
                    [pgrep, "-x", "Antigravity"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                return proc2.returncode == 0 and bool(proc2.stdout.strip())
    else:
        pgrep = shutil.which("pgrep")
        if pgrep:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc = subprocess.run(
                    [pgrep, "-x", "antigravity"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                return proc.returncode == 0 and bool(proc.stdout.strip())
    return False


def ensure_private_dir(path: Path) -> None:
    """Create directory tree; enforce 0700 on macOS/Linux while preserving ACLs on Windows."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)


def atomic_write_bytes(path: Path, data: bytes, *, overwrite: bool = False) -> None:
    """Atomically write bytes to `path` across macOS, Windows, and Linux."""
    ensure_private_dir(path.parent)
    if not overwrite and path.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {path}")

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if hasattr(os, "fchmod"):
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            with contextlib.suppress(OSError):
                os.fsync(stream.fileno())
        if not overwrite:
            if path.exists():
                raise FileExistsError(f"Refusing to overwrite existing file: {path}")
            try:
                os.link(tmp_path, path)
                tmp_path.unlink(missing_ok=True)
            except (OSError, NotImplementedError):
                if path.exists():
                    raise FileExistsError(f"Refusing to overwrite existing file: {path}")
                os.replace(tmp_path, path)
        else:
            os.replace(tmp_path, path)

        if os.name != "nt":
            dir_fd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
