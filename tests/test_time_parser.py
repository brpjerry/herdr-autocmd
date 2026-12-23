"""Tests for reset time and duration parsing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest
from zoneinfo import ZoneInfo

from autocmd.time_parser import format_local_datetime, parse_reset_time, parse_schedule_time

LA_TZ = ZoneInfo("America/Los_Angeles")


class TimeParserTests(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_claude_clock_time_with_iana_timezone_same_day(self) -> None:
        now = datetime(2026, 12, 6, 14, 15, 0, tzinfo=LA_TZ)
        parsed = parse_reset_time(
            "You've hit your limit · resets 5pm (America/Los_Angeles)", now=now
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.kind, "clock")
        self.assertEqual(
            parsed.target_time, datetime(2026, 12, 6, 17, 0, 0, tzinfo=LA_TZ)
        )

    # Bugs caught: 0, False positives: 0
    def test_claude_clock_time_rolls_over_to_next_day(self) -> None:
        now = datetime(2026, 12, 6, 22, 30, 0, tzinfo=LA_TZ)
        parsed = parse_reset_time(
            "5-hour limit reached ∙ resets 2:30am (America/Los_Angeles)", now=now
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(
            parsed.target_time, datetime(2026, 12, 7, 2, 30, 0, tzinfo=LA_TZ)
        )

    # Bugs caught: 0, False positives: 0
    def test_clock_skew_grace_window_avoids_24h_rollover(self) -> None:
        now = datetime(2026, 12, 6, 17, 0, 20, tzinfo=LA_TZ)
        parsed = parse_reset_time(
            "You've hit your limit · resets 5pm (America/Los_Angeles)", now=now
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        # Should clamp to now instead of rolling forward 24 hours.
        self.assertEqual(parsed.target_time, now)

    # Bugs caught: 0, False positives: 0
    def test_claude_date_and_time_with_utc_conversion(self) -> None:
        now = datetime(2026, 12, 6, 18, 0, 0, tzinfo=LA_TZ)
        parsed = parse_reset_time(
            "You've hit your limit · resets Dec 7, 6:00am (UTC)", now=now
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.kind, "datetime")
        expected_utc = datetime(2026, 12, 7, 6, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(parsed.target_time, expected_utc.astimezone(LA_TZ))

    # Bugs caught: 0, False positives: 0
    def test_codex_try_again_local_clock_time(self) -> None:
        now = datetime(2026, 12, 6, 13, 0, 0, tzinfo=LA_TZ)
        msg = (
            "You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
            "visit https://chatgpt.com/settings/usage to purchase more credits or try again at 4:12 PM."
        )
        parsed = parse_reset_time(msg, now=now)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(
            parsed.target_time, datetime(2026, 12, 6, 16, 12, 0, tzinfo=LA_TZ)
        )

    # Bugs caught: 1, False positives: 0
    def test_gemini_antigravity_compact_relative_duration(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ)
        msg = (
            "⚠ Individual quota reached. Please upgrade your subscription to increase your limits.\n"
            "Resets in 2h15m30s."
        )
        parsed = parse_reset_time(msg, now=now)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.kind, "relative")
        self.assertEqual(
            parsed.target_time, now + timedelta(hours=2, minutes=15, seconds=30)
        )

    # Bugs caught: 0, False positives: 0
    def test_verbose_relative_duration(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ)
        parsed = parse_reset_time(
            "Rate limit exceeded. Try again in 1 hour and 20 minutes.", now=now
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.target_time, now + timedelta(hours=1, minutes=20))

    # Bugs caught: 0, False positives: 0
    def test_pipe_epoch_timestamp(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ)
        future_epoch = int((now + timedelta(hours=3)).timestamp())
        parsed = parse_reset_time(
            f"Claude AI usage limit reached|{future_epoch}", now=now
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.kind, "epoch")
        self.assertEqual(int(parsed.target_time.timestamp()), future_epoch)

    # Bugs caught: 0, False positives: 0
    def test_iso_timestamp(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ)
        parsed = parse_reset_time(
            "Quota resets at 2026-12-06T22:30:00Z", now=now
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        expected = datetime(2026, 12, 6, 22, 30, 0, tzinfo=timezone.utc).astimezone(LA_TZ)
        self.assertEqual(parsed.target_time, expected)

    # Bugs caught: 0, False positives: 0
    def test_a_name_that_is_not_a_timezone_means_local_time(self) -> None:
        now = datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ)
        expected = datetime(2026, 12, 6, 17, 0, 0, tzinfo=LA_TZ)
        for name in ("Foo/Bar", "/tmp", "..", "America/", "America", "zone.tab"):
            for when in ("5pm", "Dec 6, 5pm"):
                with self.subTest(name=name, when=when):
                    parsed = parse_reset_time(f"resets {when} ({name})", now=now)
                    self.assertIsNotNone(parsed)
                    assert parsed is not None
                    self.assertEqual(parsed.target_time, expected)

    # Bugs caught: 0, False positives: 0
    def test_a_typed_schedule_time_rejects_an_impossible_timezone(self) -> None:
        now = datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ)
        for name in ("/tmp", "..", "America/"):
            for when in ("5pm", "tomorrow 9am", "Dec 9, 5pm"):
                with self.subTest(name=name, when=when):
                    with self.assertRaisesRegex(ValueError, "is not a timezone"):
                        parse_schedule_time(at=f"{when} ({name})", now=now)

    # Bugs caught: 0, False positives: 0
    def test_unparseable_text_returns_none(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ)
        self.assertIsNone(
            parse_reset_time("You hit a 5-hour limit, please wait until later.", now=now)
        )

    # Bugs caught: 0, False positives: 0
    def test_format_local_datetime_uses_12h_ampm(self) -> None:
        local_tz = datetime.now().astimezone().tzinfo
        dt = datetime(2026, 12, 6, 17, 5, 9, tzinfo=local_tz)
        formatted = format_local_datetime(dt)
        self.assertEqual(formatted, "Dec 6, 2026 5:05:09 PM")


if __name__ == "__main__":
    unittest.main()
