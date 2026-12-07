"""Privacy guard test ensuring no host-specific personal paths, emails, or internal IPs enter the repository."""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?!(?:example\.com|users\.noreply\.github\.com)\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PRIVATE_IP_RE = re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b")


class TestPrivacyGuard(unittest.TestCase):
    def test_repository_contains_no_host_personal_data(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        host_user = os.environ.get("USERNAME") or os.environ.get("USER") or Path.home().name
        # Only check host username if it isn't a generic CI runner name
        check_user = host_user.lower() not in {"runner", "root", "ubuntu", "admin", "user", "alex", "alice"}

        checked_files = 0
        for path in repo_root.rglob("*"):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(repo_root).parts
            if any(p in {".git", "__pycache__", ".pytest_cache", ".venv", "venv"} for p in rel_parts):
                continue
            if path.suffix in {".pyc", ".pyo", ".pyd"}:
                continue

            text = path.read_text(encoding="utf-8", errors="replace")
            checked_files += 1

            if check_user and len(host_user) >= 4:
                self.assertNotIn(
                    f"Users\\{host_user}",
                    text,
                    f"Leaked host Windows user path in {path.relative_to(repo_root)}",
                )
                self.assertNotIn(
                    f"/Users/{host_user}",
                    text,
                    f"Leaked host macOS user path in {path.relative_to(repo_root)}",
                )

            email_match = _EMAIL_RE.search(text)
            self.assertIsNone(
                email_match,
                f"Leaked non-example email {email_match.group(0) if email_match else ''} in {path.relative_to(repo_root)}",
            )

            ip_match = _PRIVATE_IP_RE.search(text)
            self.assertIsNone(
                ip_match,
                f"Leaked private IP {ip_match.group(0) if ip_match else ''} in {path.relative_to(repo_root)}",
            )

        self.assertGreaterEqual(checked_files, 12)


if __name__ == "__main__":
    unittest.main()
