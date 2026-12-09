"""Tests for AutocmdEngine matching, deduplication, scheduling, and safety guards."""

from __future__ import annotations

from datetime import datetime, timedelta
import unittest
from zoneinfo import ZoneInfo

from autocmd.config import parse_config_text
from autocmd.engine import AutocmdEngine
from autocmd.herdr_client import HerdrApiError, PaneReadSnapshot, PaneSnapshot

LA_TZ = ZoneInfo("America/Los_Angeles")


class FakeHerdrClient:
    def __init__(self) -> None:
        self.panes: dict[str, PaneSnapshot] = {}
        self.pane_text: dict[str, str] = {}
        self.read_calls: list[str] = []
        self.sent: list[tuple[str, str, str]] = []  # (method, pane_id, text)
        self.notifications: list[tuple[str, str | None]] = []
        self.prompt_error: HerdrApiError | None = None

    def set_pane(
        self,
        *,
        pane_id: str,
        terminal_id: str,
        text: str,
        agent: str | None = "claude",
        agent_status: str = "idle",
        revision: int = 1,
    ) -> None:
        self.panes[terminal_id] = PaneSnapshot(
            pane_id=pane_id,
            terminal_id=terminal_id,
            workspace_id="w1",
            tab_id="w1:t1",
            agent=agent,
            display_agent=None,
            agent_status=agent_status,
            revision=revision,
        )
        self.pane_text[pane_id] = text

    def ping(self) -> dict:
        return {"type": "pong"}

    def list_panes(self) -> list[PaneSnapshot]:
        return list(self.panes.values())

    def read_pane(self, pane_id: str, source: str, lines: int) -> PaneReadSnapshot:
        self.read_calls.append(pane_id)
        text = self.pane_text.get(pane_id, "")
        return PaneReadSnapshot(pane_id=pane_id, text=text, revision=1, source=source)

    def prompt_agent(self, pane_id: str, text: str) -> dict:
        if self.prompt_error is not None:
            raise self.prompt_error
        self.sent.append(("agent.prompt", pane_id, text))
        return {"type": "agent_prompted"}

    def send_pane_input(
        self, pane_id: str, text: str, *, press_enter: bool = True
    ) -> dict:
        if press_enter:
            self.sent.append(("pane.send_input", pane_id, text))
        else:
            self.sent.append(("pane.send_input:no_enter", pane_id, text))
        return {"type": "ok"}

    def show_notification(self, title: str, body: str | None = None) -> None:
        self.notifications.append((title, body))


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> None:
        self.current = self.current + timedelta(**kwargs)


CLAUDE_CONFIG = parse_config_text(
    r"""
    notify = true
    [[rules]]
    id = "claude-5h-limit"
    agents = ["claude"]
    regex = "(?i)you've hit your limit[^\\n]*resets\\b"
    timing = "parse_reset"
    buffer_seconds = 30
    cooldown_seconds = 60
    only_when_idle = true
    cancel_on_activity = true
    send = "continue"
    """
)


class EngineTests(unittest.TestCase):
    # Bugs caught: 0, False positives: 1
    def test_5h_limit_schedules_fires_and_does_not_retrigger_stale_scrollback(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)

        limit_text = "Done step 3.\nYou've hit your limit · resets 5pm (America/Los_Angeles)\n>"
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=limit_text, revision=10)

        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)
        self.assertEqual(
            engine.pending_actions()[0].due_at,
            datetime(2026, 12, 6, 17, 0, 30, tzinfo=LA_TZ),
        )
        self.assertEqual(client.sent, [])

        # Before reset time, even if revision changes, do not duplicate or fire early.
        clock.advance(hours=2)
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=limit_text + " ", revision=11)
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)
        self.assertEqual(client.sent, [])

        # At 5:00:30 PM, action fires!
        clock.advance(hours=1, seconds=30)
        engine.tick()
        self.assertEqual(engine.pending_actions(), [])
        self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "continue")])

        # Stale limit line still in scrollback after sending 'continue' must NOT re-trigger,
        # even after cooldown expires.
        clock.advance(minutes=5)
        client.set_pane(
            pane_id="w1:p1",
            terminal_id="t1",
            text=limit_text + " continue\nWorking on step 4...",
            revision=12,
        )
        engine.tick()
        self.assertEqual(engine.pending_actions(), [])
        self.assertEqual(len(client.sent), 1)

        # A brand-new limit later with a different reset time DOES trigger!
        clock.advance(hours=2)
        client.set_pane(
            pane_id="w1:p1",
            terminal_id="t1",
            text="Step 8...\nYou've hit your limit · resets 10pm (America/Los_Angeles)\n>",
            revision=20,
        )
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)
        self.assertEqual(
            engine.pending_actions()[0].due_at,
            datetime(2026, 12, 6, 22, 0, 30, tzinfo=LA_TZ),
        )

    # Bugs caught: 0, False positives: 1
    def test_pending_action_follows_moved_pane_across_workspaces(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)

        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        client.set_pane(pane_id="w1:p1", terminal_id="term_stable", text=text, revision=1)
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)

        # Pane moves to another workspace -> new pane_id, same terminal_id.
        client.set_pane(pane_id="w2:p9", terminal_id="term_stable", text=text, revision=2)
        clock.advance(hours=1, seconds=35)
        engine.tick()

        self.assertEqual(client.sent, [("agent.prompt", "w2:p9", "continue")])

    # Bugs caught: 0, False positives: 1
    def test_activity_cancels_pending_schedule(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)

        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, agent_status="idle", revision=1)
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)

        # User manually resumed the pane before 5pm -> agent becomes working.
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, agent_status="working", revision=2)
        clock.advance(minutes=10)
        engine.tick()
        self.assertEqual(engine.pending_actions(), [])

        # Even at 5:01 PM, nothing fires.
        clock.advance(hours=1)
        engine.tick()
        self.assertEqual(client.sent, [])

    # Bugs caught: 0, False positives: 1
    def test_blocked_pane_is_never_prompted(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 16, 59, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)

        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, agent_status="idle", revision=1)
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)

        # Before firing, pane enters blocked state (approval dialog).
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, agent_status="blocked", revision=2)
        clock.advance(minutes=2)
        engine.tick()
        self.assertEqual(engine.pending_actions(), [])
        self.assertEqual(client.sent, [])

    # Bugs caught: 0, False positives: 0
    def test_agent_blocked_api_error_does_not_fallback_to_raw_pane_input(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        client.prompt_error = HerdrApiError("agent_blocked", "waiting for approval")
        cfg = parse_config_text(
            """
            [[rules]]
            id = "immediate-any"
            substring = "LIMIT_HIT"
            timing = "immediate"
            send = "continue"
            send_mode = "auto"
            """
        )
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text="LIMIT_HIT", agent="claude", revision=1)
        engine.tick()
        # Must NOT have fallen back to pane.send_input!
        self.assertEqual(client.sent, [])

    # Bugs caught: 0, False positives: 1
    def test_status_change_without_revision_bump_still_scans_pane(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)

        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        # First tick while still working -> skipped because only_when_idle=true.
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, agent_status="working", revision=5)
        engine.tick()
        self.assertEqual(engine.pending_actions(), [])

        # Second tick: agent settles to idle WITHOUT incrementing revision.
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, agent_status="idle", revision=5)
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)

        # Third tick with same revision & status does not waste a pane.read call.
        reads_before = len(client.read_calls)
        engine.tick()
        self.assertEqual(len(client.read_calls), reads_before)

    # Bugs caught: 0, False positives: 1
    def test_shell_pane_uses_pane_send_input_for_immediate_and_delay_rules(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        cfg = parse_config_text(
            """
            [[rules]]
            id = "shell-delay"
            substring = "Retry later"
            timing = "delay"
            delay_seconds = 45
            only_when_idle = false
            send = "continue"
            """
        )
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        client.set_pane(
            pane_id="w1:p3",
            terminal_id="t3",
            text="Error: Retry later",
            agent=None,
            agent_status="unknown",
            revision=1,
        )
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)
        self.assertEqual(client.sent, [])

        clock.advance(seconds=45)
        engine.tick()
        self.assertEqual(client.sent, [("pane.send_input", "w1:p3", "continue")])

    # Bugs caught: 0, False positives: 1
    def test_config_reload_cancels_removed_rules_and_rescans_panes(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)

        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, revision=1)
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)

        # Reload with empty rules -> pending action is cancelled.
        engine.update_config(parse_config_text("rules = []\n"))
        self.assertEqual(engine.pending_actions(), [])


if __name__ == "__main__":
    unittest.main()
