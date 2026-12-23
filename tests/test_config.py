"""Tests for configuration loading, seeding, and default starter rules."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from autocmd.config import ConfigError, ensure_config_file, load_config, parse_config_text
from autocmd.engine import compute_due_time, find_rule_match

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RULES = REPO_ROOT / "default_rules.toml"
LA_TZ = ZoneInfo("America/Los_Angeles")


class ConfigTests(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_default_rules_load_and_match_real_agent_messages(self) -> None:
        cfg = load_config(DEFAULT_RULES)
        rules_by_id = {r.id: r for r in cfg.rules}
        self.assertIn("claude-5h-limit", rules_by_id)
        self.assertIn("codex-5h-limit", rules_by_id)
        self.assertIn("gemini-antigravity-limit", rules_by_id)
        self.assertIn("agy-not-found-404", rules_by_id)

        claude_rule = rules_by_id["claude-5h-limit"]
        self.assertTrue(claude_rule.matches_agent("claude"))
        self.assertFalse(claude_rule.matches_agent("codex"))
        self.assertIsNotNone(
            find_rule_match(
                claude_rule,
                "You've hit your limit · resets 5pm (America/Los_Angeles)",
            )
        )
        # Bugs caught: 1, False positives: 0
        self.assertIsNotNone(
            find_rule_match(
                claude_rule,
                "You've hit your 5-hour limit · resets 3:50am (America/Los_Angeles)",
            )
        )

        codex_rule = rules_by_id["codex-5h-limit"]
        self.assertTrue(codex_rule.matches_agent("codex"))
        self.assertIsNotNone(
            find_rule_match(
                codex_rule,
                "You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro) or try again at 4:12 PM.",
            )
        )

        gemini_rule = rules_by_id["gemini-antigravity-limit"]
        self.assertTrue(gemini_rule.matches_agent("agy"))
        self.assertTrue(gemini_rule.matches_agent("gemini"))
        self.assertIsNotNone(
            find_rule_match(
                gemini_rule,
                "⚠ Individual quota reached. Please upgrade your subscription.\nResets in 2h15m30s.",
            )
        )

        agy_404_rule = rules_by_id["agy-not-found-404"]
        for name in ("agy", "antigravity", "antigravity-cli", "antigravity_cli"):
            self.assertTrue(agy_404_rule.matches_agent(name))
        self.assertFalse(agy_404_rule.matches_agent("claude"))
        self.assertEqual(agy_404_rule.timing, "delay")
        self.assertEqual(agy_404_rule.delay_seconds, 30.0)
        self.assertEqual(agy_404_rule.cooldown_seconds, 60.0)
        self.assertTrue(agy_404_rule.only_when_idle)
        self.assertTrue(agy_404_rule.cancel_on_activity)
        self.assertEqual(agy_404_rule.send, "continue")
        self.assertIsNotNone(
            find_rule_match(
                agy_404_rule,
                "Error: NOT_FOUND (code 404): Requested entity was not found.",
            )
        )

    # Bugs caught: 0, False positives: 0
    def test_default_claude_rule_ignores_a_reset_time_that_already_passed(self) -> None:
        # The message has no date. Read after the reset, it looks like tomorrow's.
        rule = next(r for r in load_config(DEFAULT_RULES).rules if r.id == "claude-5h-limit")
        text = "You've hit your 5-hour limit · resets 1:50am (America/Los_Angeles)"
        due_at = datetime(2026, 12, 22, 1, 51, tzinfo=LA_TZ)
        for now, expected in (
            (datetime(2026, 12, 21, 20, 50, tzinfo=LA_TZ), due_at),  # The full 5 hours before.
            (datetime(2026, 12, 22, 0, 23, tzinfo=LA_TZ), due_at),
            (datetime(2026, 12, 22, 11, 32, tzinfo=LA_TZ), None),
        ):
            with self.subTest(now=now):
                self.assertEqual(compute_due_time(rule, text, now)[0], expected)

    # Bugs caught: 0, False positives: 0
    def test_ensure_config_file_seeds_once_and_preserves_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            path, created = ensure_config_file(cfg_dir, DEFAULT_RULES)
            self.assertTrue(created)
            self.assertTrue(path.exists())

            path.write_text("# user customized\n", encoding="utf-8")
            path2, created2 = ensure_config_file(cfg_dir, DEFAULT_RULES)
            self.assertEqual(path, path2)
            self.assertFalse(created2)
            self.assertEqual(path.read_text(encoding="utf-8"), "# user customized\n")

    # Bugs caught: 0, False positives: 0
    def test_retry_limit_defaults_depend_on_timing_and_can_be_set_per_rule(self) -> None:
        def rule(timing: str, extra: str = ""):
            return parse_config_text(
                f"""
                [[rules]]
                id = "r"
                substring = "x"
                timing = "{timing}"
                send = "continue"
                {extra}
                """
            ).rules[0]

        # Rules that recover from an error are limited even in files that predate the settings.
        for timing in ("delay", "parse_reset"):
            self.assertGreater(rule(timing).max_tries, 0)
            waits = rule(timing).retry_waits_seconds
            self.assertEqual(list(waits), sorted(waits))
            self.assertEqual((waits[0], waits[-1]), (60, 3600))
        # Rules that answer prompts are not.
        self.assertEqual(rule("immediate").max_tries, 0)
        self.assertEqual(rule("immediate").retry_waits_seconds, ())

        custom = rule("delay", "max_tries = 3\nretry_waits_seconds = [5, 7.5]")
        self.assertEqual(custom.max_tries, 3)
        self.assertEqual(custom.retry_waits_seconds, (5.0, 7.5))

        for bad in (
            "max_tries = -1",
            "max_tries = 1.5",
            "retry_waits_seconds = 60",
            'retry_waits_seconds = ["60"]',
            "retry_waits_seconds = [-1]",
        ):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                rule("delay", bad)

    # Bugs caught: 0, False positives: 0
    def test_invalid_configs_raise_config_error(self) -> None:
        bad_configs = [
            # Duplicate rule ids
            """
            [[rules]]
            id = "dup"
            substring = "a"
            send = "continue"
            [[rules]]
            id = "dup"
            substring = "b"
            send = "continue"
            """,
            # Missing both regex and substring
            """
            [[rules]]
            id = "no-matcher"
            send = "continue"
            """,
            # Both regex and substring
            """
            [[rules]]
            id = "both"
            regex = "a"
            substring = "a"
            send = "continue"
            """,
            # Invalid regex
            """
            [[rules]]
            id = "bad-re"
            regex = "[unclosed"
            send = "continue"
            """,
            # Invalid timing
            """
            [[rules]]
            id = "bad-timing"
            substring = "x"
            timing = "tomorrow"
            send = "continue"
            """,
            # Empty send with agent_prompt
            """
            [[rules]]
            id = "empty-prompt"
            substring = "x"
            send = ""
            send_mode = "agent_prompt"
            """,
        ]
        for snippet in bad_configs:
            with self.assertRaises(ConfigError):
                parse_config_text(snippet)

    # Bugs caught: 0, False positives: 0
    def test_times_that_cannot_be_computed_with_are_refused(self) -> None:
        rule = '[[rules]]\nid = "r"\nsubstring = "x"\nsend = "continue"\n'
        year = 365 * 24 * 60 * 60
        for setting, before in (
            ("poll_interval_seconds", ""),
            ("max_wait_seconds", ""),
            ("delay_seconds", rule),
            ("buffer_seconds", rule),
            ("fallback_delay_seconds", rule),
            ("max_wait_seconds", rule),
            ("cooldown_seconds", rule),
            ("retry_waits_seconds", rule),
        ):
            as_list = setting == "retry_waits_seconds"
            for value in ("inf", "-inf", "nan", "1e300", "1" + "0" * 400, str(year + 1)):
                with self.subTest(setting=setting, in_rule=bool(before), value=value[:10]):
                    line = f"{setting} = " + (f"[{value}]" if as_list else value)
                    with self.assertRaisesRegex(ConfigError, setting):
                        parse_config_text(before + line)
            parse_config_text(before + f"{setting} = " + (f"[{year}]" if as_list else str(year)))

        # Someone who wants to send only once learns how.
        with self.assertRaisesRegex(ConfigError, f"use {year} to send practically only once"):
            parse_config_text(rule + "cooldown_seconds = inf")


if __name__ == "__main__":
    unittest.main()
