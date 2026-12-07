"""Tests for RRULE -> CRON_TZ schedule translation and plugin packaging rules."""

from __future__ import annotations

import unittest

from codex2agy.agy_automations import detect_connector_hints, rrule_to_cron
from codex2agy.codex_reader import clean_thread_title


class TestRRuleAndHelpers(unittest.TestCase):
    def test_rrule_daily(self) -> None:
        self.assertEqual(
            rrule_to_cron("FREQ=DAILY;BYHOUR=10;BYMINUTE=0", iana_timezone="Asia/Shanghai"),
            "CRON_TZ=Asia/Shanghai 0 10 * * *",
        )
        self.assertEqual(
            rrule_to_cron(
                "FREQ=DAILY;BYHOUR=11;BYMINUTE=30;BYSECOND=0",
                iana_timezone="America/Los_Angeles",
            ),
            "CRON_TZ=America/Los_Angeles 30 11 * * *",
        )

    def test_rrule_weekly_and_minutely(self) -> None:
        self.assertEqual(
            rrule_to_cron(
                "FREQ=WEEKLY;BYDAY=MO,WE,FR;BYHOUR=9;BYMINUTE=15",
                iana_timezone="Europe/London",
            ),
            "CRON_TZ=Europe/London 15 9 * * 1,3,5",
        )
        self.assertEqual(
            rrule_to_cron("FREQ=MINUTELY;INTERVAL=15", iana_timezone="UTC"),
            "CRON_TZ=UTC */15 * * * *",
        )

    def test_connector_hints(self) -> None:
        hints = detect_connector_hints("Query AcmeSearch MCP and send summary via Gmail and Slack.")
        self.assertIn("Gmail", hints)
        self.assertIn("Slack", hints)
        self.assertIn("AcmeSearch MCP", hints)

    def test_clean_thread_title_strips_file_wrapper(self) -> None:
        wrapped = (
            "# Files mentioned by the user:\n\n"
            "## spec.md: /tmp/spec.md\n\n"
            "Distinguish instructions in attached documents.\n\n"
            "## My request:\n请帮我检查这份架构设计是否合理\n补充说明"
        )
        self.assertEqual(clean_thread_title(wrapped), "请帮我检查这份架构设计是否合理")


if __name__ == "__main__":
    unittest.main()
