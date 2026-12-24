"""Tests for AutocmdEngine matching, deduplication, scheduling, and safety guards."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import unittest
from zoneinfo import ZoneInfo

from autocmd.config import Config, parse_config_text
from autocmd.engine import SEND_RETRY_SECONDS, SEND_TRIES, AutocmdEngine
from autocmd.herdr_client import (
    HerdrApiError,
    HerdrConnectionError,
    PaneReadSnapshot,
    PaneSnapshot,
)
from autocmd.schedules import ManualSchedule

LA_TZ = ZoneInfo("America/Los_Angeles")


class FakeHerdrClient:
    def __init__(self) -> None:
        self.panes: dict[str, PaneSnapshot] = {}
        self.pane_text: dict[str, str] = {}
        self.read_calls: list[str] = []
        self.sent: list[tuple[str, str, str]] = []  # (method, pane_id, text)
        self.notifications: list[tuple[str, str | None]] = []
        self.prompt_error: Exception | None = None
        self.prompt_tries = 0
        # Raised by the next send only, then cleared. With request_sent=True the answer was
        # lost after the request went out; text_typed says whether Herdr typed it anyway.
        self.connection_error_once: HerdrConnectionError | None = None
        self.text_typed = False
        self.read_error_once: Exception | None = None

    def _fail_once(self, pane_id: str, text: str) -> None:
        if self.connection_error_once is None:
            return
        error, self.connection_error_once = self.connection_error_once, None
        if self.text_typed:
            self.pane_text[pane_id] += f"\n> {text}"
        raise error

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
        if self.read_error_once is not None:
            error, self.read_error_once = self.read_error_once, None
            raise error
        text = "\n".join(self.pane_text.get(pane_id, "").split("\n")[-lines:])
        return PaneReadSnapshot(pane_id=pane_id, text=text, revision=1, source=source)

    def prompt_agent(self, pane_id: str, text: str) -> dict:
        self.prompt_tries += 1
        if self.prompt_error is not None:
            raise self.prompt_error
        self._fail_once(pane_id, text)
        self.sent.append(("agent.prompt", pane_id, text))
        return {"type": "agent_prompted"}

    def send_pane_input(
        self, pane_id: str, text: str, *, press_enter: bool = True
    ) -> dict:
        self._fail_once(pane_id, text)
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

    # Bugs caught: 0, False positives: 0
    def test_brief_activity_before_the_reset_keeps_the_send(self) -> None:
        # A background agent that fails wakes the main session, which hits the limit again at
        # once. The screen then ends with the same limit message as before.
        clock = FakeClock(datetime(2026, 12, 22, 0, 23, 53, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
        due_at = datetime(2026, 12, 22, 1, 50, 30, tzinfo=LA_TZ)

        def show(status: str, revision: int) -> None:
            client.set_pane(
                pane_id="w1:p1",
                terminal_id="t1",
                text="You've hit your limit · resets 1:50am (America/Los_Angeles)",
                agent_status=status,
                revision=revision,
            )
            engine.tick()

        show("idle", 1)
        for revision in (2, 4):  # Every background agent does this once.
            clock.advance(minutes=2)
            show("working", revision)
            self.assertEqual(engine.pending_actions(), [])
            clock.advance(seconds=2)
            show("idle", revision + 1)
            self.assertEqual([a.due_at for a in engine.pending_actions()], [due_at])
        self.assertEqual(len(client.notifications), 1)

        clock.current = due_at
        engine.tick()
        self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "continue")])

    # Bugs caught: 0, False positives: 0
    def test_activity_that_lasts_past_the_reset_drops_the_send(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 16, 50, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)

        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        for revision, status in enumerate(("idle", "working", "idle"), start=1):
            client.set_pane(
                pane_id="w1:p1", terminal_id="t1", text=text, agent_status=status, revision=revision
            )
            engine.tick()
            clock.advance(minutes=9)

        # The agent worked past 5 PM, so it is no longer limited. The old message says nothing.
        self.assertEqual(engine.pending_actions(), [])
        self.assertEqual(client.sent, [])

    # Bugs caught: 0, False positives: 0
    def test_a_resumed_pane_without_the_message_gets_no_send(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)

        limit = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        for revision, (status, text) in enumerate(
            (("idle", limit), ("working", limit), ("idle", "All done.")), start=1
        ):
            client.set_pane(
                pane_id="w1:p1", terminal_id="t1", text=text, agent_status=status, revision=revision
            )
            engine.tick()
            clock.advance(minutes=5)
        clock.advance(hours=1)
        engine.tick()
        self.assertEqual(client.sent, [])

    # Bugs caught: 0, False positives: 0
    def test_a_send_is_put_back_when_another_pane_could_not_be_read(self) -> None:
        # The failed read ends the check before it gets to the pane that was briefly active.
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)

        def show(status: str, other_revision: int) -> None:
            client.set_pane(
                pane_id="w1:p1", terminal_id="t1", text="other", revision=other_revision
            )
            client.set_pane(
                pane_id="w1:p2",
                terminal_id="t2",
                text="You've hit your limit · resets 5pm (America/Los_Angeles)",
                agent_status=status,
            )

        show("idle", 1)
        engine.tick()
        show("working", 2)
        client.read_error_once = HerdrConnectionError("timed out")
        with self.assertRaises(HerdrConnectionError):
            engine.tick()
        self.assertEqual(engine.pending_actions(), [])
        show("idle", 2)
        engine.tick()
        self.assertEqual([a.pane_id for a in engine.pending_actions()], ["w1:p2"])

    # Bugs caught: 0, False positives: 0
    def test_a_send_is_not_put_back_until_the_pane_is_idle(self) -> None:
        # Without only_when_idle, working and blocked panes are scanned too.
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        config = parse_config_text(
            """
            [[rules]]
            id = "limit"
            substring = "hit your limit"
            timing = "parse_reset"
            buffer_seconds = 0
            only_when_idle = false
            send = "continue"
            """
        )
        engine = AutocmdEngine(config, client, now_fn=clock)

        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        pending = []
        for revision, status in enumerate(("idle", "working", "blocked", "idle"), start=1):
            client.set_pane(
                pane_id="w1:p1", terminal_id="t1", text=text, agent_status=status, revision=revision
            )
            engine.tick()
            pending.append(len(engine.pending_actions()))
            clock.advance(seconds=2)
        self.assertEqual(pending, [1, 0, 0, 1])

    # Bugs caught: 0, False positives: 0
    def test_activity_ends_a_fixed_delay_for_good(self) -> None:
        # Unlike a usage limit, an error can be over before the delay is.
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        config = parse_config_text(
            """
            [[rules]]
            id = "retry"
            substring = "overloaded"
            timing = "delay"
            delay_seconds = 30
            send = "continue"
            """
        )
        engine = AutocmdEngine(config, client, now_fn=clock)

        for revision, status in enumerate(("idle", "working", "idle"), start=1):
            client.set_pane(
                pane_id="w1:p1",
                terminal_id="t1",
                text="Error: overloaded",
                agent_status=status,
                revision=revision,
            )
            engine.tick()
            clock.advance(seconds=5)
        clock.advance(minutes=1)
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
        # The send was announced, so say that it did not happen.
        self.assertIn("Not sent: 'continue'", str(client.notifications[-1][1]))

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

    # Bugs caught: 0, False positives: 0
    def test_a_due_send_is_dropped_when_its_agent_does_not_come_back(self) -> None:
        limit = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        for name, agent, status in (
            ("exited", None, "unknown"),
            ("replaced", "codex", "idle"),
            ("replaced, at a dialog", "codex", "blocked"),
        ):
            with self.subTest(name):
                clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=limit)
                engine.tick()

                client.set_pane(
                    pane_id="w1:p1",
                    terminal_id="t1",
                    text=f"{limit}\n$ ",
                    agent=agent,
                    agent_status=status,
                    revision=2,
                )
                clock.advance(hours=1, seconds=30)
                engine.tick()
                self.assertEqual(len(engine.pending_actions()), 1)
                # The overdue action must not make the watcher poll faster than normal.
                self.assertIsNone(engine.next_due_seconds())

                clock.advance(minutes=9, seconds=59)
                engine.tick()
                self.assertEqual(len(engine.pending_actions()), 1)

                clock.advance(seconds=1)
                engine.tick()
                self.assertEqual(engine.pending_actions(), [])
                last_event = engine.recent_events()[-1]
                self.assertEqual(last_event["kind"], "cancelled")
                self.assertIn("instead of claude", last_event["detail"])
                self.assertIn("Not sent: 'continue'", str(client.notifications[-1][1]))

                # An agent started later is not the one that was waiting for the reset.
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=limit, revision=3)
                clock.advance(minutes=1)
                engine.tick()
                self.assertEqual(client.sent, [])

    # Bugs caught: 0, False positives: 0
    def test_a_due_send_waits_for_an_agent_that_is_not_detected_for_a_moment(self) -> None:
        limit = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=limit)
        engine.tick()

        clock.advance(hours=1, seconds=30)
        client.set_pane(
            pane_id="w1:p1", terminal_id="t1", text=limit, agent=None, agent_status="unknown"
        )
        engine.tick()
        self.assertEqual(client.sent, [])

        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=limit)
        for _ in range(3):
            clock.advance(seconds=2)
            engine.tick()
        self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "continue")])
        self.assertEqual(engine.pending_actions(), [])

    # Bugs caught: 0, False positives: 0
    def test_each_absence_of_the_agent_gets_the_full_wait(self) -> None:
        # Missing twice for 7 minutes, and busy in between.
        cfg = parse_config_text(
            """
            [[rules]]
            id = "retry"
            agents = ["claude"]
            substring = "overloaded"
            timing = "delay"
            delay_seconds = 30
            cancel_on_activity = false
            send = "continue"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        for agent, status, minutes in (
            ("claude", "idle", 1),
            (None, "unknown", 7),
            (None, "unknown", 0),
            ("claude", "working", 7),
            (None, "unknown", 7),
            (None, "unknown", 0),
            ("claude", "idle", 1),
        ):
            client.set_pane(
                pane_id="w1:p1",
                terminal_id="t1",
                text="Error: overloaded",
                agent=agent,
                agent_status=status,
            )
            self.assertEqual(client.sent, [])
            engine.tick()
            clock.advance(minutes=minutes)
        self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "continue")])

    # Bugs caught: 0, False positives: 0
    def test_a_rule_for_any_pane_does_not_wait_for_an_agent(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "anywhere"
            substring = "Retry later"
            timing = "delay"
            delay_seconds = 45
            send = "continue"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text="Retry later")
        engine.tick()
        client.set_pane(
            pane_id="w1:p1",
            terminal_id="t1",
            text="Retry later\n$ ",
            agent=None,
            agent_status="unknown",
            revision=2,
        )
        clock.advance(seconds=45)
        engine.tick()
        self.assertEqual(client.sent, [("pane.send_input", "w1:p1", "continue")])

    # Bugs caught: 0, False positives: 0
    def test_delayed_send_survives_one_connection_error(self) -> None:
        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        for failing_call in ("prompt", "read before the prompt"):
            with self.subTest(failing_call=failing_call):
                clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text)
                engine.tick()

                clock.advance(hours=1, seconds=30)
                if failing_call == "prompt":
                    client.connection_error_once = HerdrConnectionError("refused")
                else:
                    # No answer to the read: nothing was typed yet, so the send must not be
                    # mistaken for one that may have gone through.
                    client.read_error_once = HerdrConnectionError("timed out", request_sent=True)
                with self.assertRaises(HerdrConnectionError):
                    engine.tick()
                self.assertEqual(client.sent, [])
                self.assertEqual(len(engine.pending_actions()), 1)
                # The overdue action must not make the watcher poll faster than normal.
                self.assertIsNone(engine.next_due_seconds())

                clock.advance(seconds=2)
                engine.tick()
                self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "continue")])

                clock.advance(minutes=5)
                engine.tick()
                self.assertEqual(len(client.sent), 1)
                self.assertEqual(engine.pending_actions(), [])

    # Bugs caught: 0, False positives: 0
    def test_immediate_send_survives_one_connection_error(self) -> None:
        for only_when_idle, status in (("true", "idle"), ("false", "working"), ("false", "blocked")):
            with self.subTest(only_when_idle=only_when_idle, status=status):
                clock = FakeClock(datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                cfg = parse_config_text(
                    f"""
                    [[rules]]
                    id = "press-on"
                    substring = "Press on?"
                    timing = "immediate"
                    only_when_idle = {only_when_idle}
                    send = "yes"

                    [[rules]]
                    id = "second-rule"
                    substring = "Press on?"
                    timing = "delay"
                    delay_seconds = 600
                    only_when_idle = false
                    cancel_on_activity = false
                    send = "later"
                    """
                )
                engine = AutocmdEngine(cfg, client, now_fn=clock)
                client.set_pane(
                    pane_id="w1:p1", terminal_id="t1", text="Press on?", agent_status=status
                )
                client.connection_error_once = HerdrConnectionError("connection refused")
                with self.assertRaises(HerdrConnectionError):
                    engine.tick()
                self.assertEqual(client.sent, [])

                clock.advance(seconds=2)
                engine.tick()
                self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "yes")])
                # The rule after the failed one still gets its look at the pane.
                self.assertEqual(
                    [a.rule_id for a in engine.pending_actions()], ["second-rule"]
                )

    # Bugs caught: 0, False positives: 0
    def test_activity_after_a_failed_send_cancels_it(self) -> None:
        for request_sent in (False, True):
            with self.subTest(request_sent=request_sent):
                clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
                # The sent text also stands above the limit, as it does after an earlier one.
                text = "> continue\nYou've hit your limit · resets 5pm (America/Los_Angeles)"
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text)
                engine.tick()

                clock.advance(hours=1, seconds=30)
                client.connection_error_once = HerdrConnectionError(
                    "no answer", request_sent=request_sent
                )
                with self.assertRaises(HerdrConnectionError):
                    engine.tick()

                client.set_pane(
                    pane_id="w1:p1", terminal_id="t1", text=text, agent_status="working"
                )
                clock.advance(seconds=2)
                engine.tick()
                self.assertEqual(engine.pending_actions(), [])

                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, revision=2)
                clock.advance(minutes=5)
                engine.tick()
                self.assertEqual(client.sent, [])
                self.assertEqual(engine.pending_actions(), [])

    # Bugs caught: 0, False positives: 0
    def test_send_without_an_answer_is_repeated_only_if_it_was_not_typed(self) -> None:
        limit = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        hint = "/upgrade to continue now"
        # (typed by Herdr, unrelated screen change such as a clock, sends expected afterwards)
        for typed, clock_line, expected in (
            (True, "", 0),
            (True, "\n5:01 PM", 0),
            (False, "", 1),
            (False, "\n5:01 PM", 1),
        ):
            with self.subTest(typed=typed, clock_line=clock_line):
                clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=f"{limit}\n{hint}")
                engine.tick()

                clock.advance(hours=1, seconds=30)
                client.connection_error_once = HerdrConnectionError("timed out", request_sent=True)
                client.text_typed = typed
                with self.assertRaises(HerdrConnectionError):
                    engine.tick()
                client.pane_text["w1:p1"] += clock_line

                for _ in range(5):
                    clock.advance(seconds=2)
                    engine.tick()
                self.assertEqual(len(client.sent), expected)
                self.assertEqual(engine.pending_actions(), [])

    # Bugs caught: 0, False positives: 0
    def test_a_letter_inside_another_word_does_not_confirm_an_unanswered_send(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "retry"
            substring = "Hit the key"
            timing = "immediate"
            send = "r"
            """
        )
        for typed, expected in ((True, 0), (False, 1)):
            with self.subTest(typed=typed):
                clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(cfg, client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text="Hit the key")
                client.connection_error_once = HerdrConnectionError("timed out", request_sent=True)
                client.text_typed = typed
                with self.assertRaises(HerdrConnectionError):
                    engine.tick()
                client.pane_text["w1:p1"] = "error\n" + client.pane_text["w1:p1"]
                for _ in range(3):
                    clock.advance(seconds=2)
                    engine.tick()
                self.assertEqual(len(client.sent), expected)

    # Bugs caught: 0, False positives: 0
    def test_manual_schedule_without_an_answer_is_never_typed_twice(self) -> None:
        for typed, expected in ((True, 0), (False, 1)):
            with self.subTest(typed=typed):
                clock = FakeClock(datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                done: list[str] = []
                engine = AutocmdEngine(
                    parse_config_text("rules = []\n"),
                    client,
                    now_fn=clock,
                    on_manual_schedule_done=done.append,
                )
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text="$", agent=None)
                engine.sync_manual_schedules(
                    [
                        ManualSchedule(
                            id="sched-1",
                            pane_id="w1:p1",
                            terminal_id="t1",
                            send="make deploy",
                            send_mode="auto",
                            due_at=clock(),
                            created_at=clock(),
                        )
                    ]
                )
                client.connection_error_once = HerdrConnectionError("timed out", request_sent=True)
                client.text_typed = typed
                with self.assertRaises(HerdrConnectionError):
                    engine.tick()
                self.assertEqual(done, [])

                for _ in range(5):
                    clock.advance(seconds=2)
                    engine.tick()
                self.assertEqual(len(client.sent), expected)
                self.assertEqual(done, ["sched-1"])
                # Someone who relies on the schedule can see that Herdr never confirmed it.
                confirmed = "did not confirm" not in str(client.notifications[-1][1])
                self.assertEqual(confirmed, not typed)

    # Bugs caught: 0, False positives: 0
    def test_unanswered_send_is_recognized_when_older_text_scrolled_out(self) -> None:
        # The three lines read contain the sent text once before and once after it was typed.
        for regex, send, before in (
            ("LIMIT", "continue", "> continue\nLIMIT\n>"),
            ("^READY$", "echo READY", "> echo READY\nREADY\n>"),  # Contains the message itself.
        ):
            with self.subTest(send=send):
                cfg = parse_config_text(
                    f"""
                    [[rules]]
                    id = "short-window"
                    regex = "{regex}"
                    lines = 3
                    timing = "delay"
                    delay_seconds = 10
                    send = "{send}"
                    """
                )
                clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(cfg, client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=before)
                engine.tick()
                clock.advance(seconds=10)
                client.connection_error_once = HerdrConnectionError("timed out", request_sent=True)
                client.text_typed = True
                with self.assertRaises(HerdrConnectionError):
                    engine.tick()
                for _ in range(3):
                    clock.advance(seconds=2)
                    engine.tick()
                self.assertEqual(client.sent, [])
                self.assertEqual(engine.pending_actions(), [])

    # Bugs caught: 0, False positives: 2
    def test_a_sent_action_is_not_repeated_when_recording_it_fails(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "once"
            substring = "LIMIT"
            timing = "immediate"
            send = "continue"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        # The end of this cooldown cannot be computed. rules.toml does not accept it.
        endless = replace(cfg.rules[0], cooldown_seconds=float("inf"))
        engine = AutocmdEngine(replace(cfg, rules=(endless,)), client, now_fn=clock)
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text="LIMIT")
        with self.assertLogs("herdr_autocmd", "ERROR"):
            engine.tick()
        engine.tick()
        self.assertEqual(len(client.sent), 1)

    # Bugs caught: 0, False positives: 0
    def test_nothing_else_is_sent_to_a_pane_while_a_send_is_unconfirmed(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(parse_config_text("rules = []\n"), client, now_fn=clock)
        for pane_id, terminal_id in (("w1:p1", "t1"), ("w1:p2", "t2")):
            client.set_pane(pane_id=pane_id, terminal_id=terminal_id, text="$", agent=None)

        def schedule(name: str, pane: str, send: str, seconds: int) -> ManualSchedule:
            return ManualSchedule(
                id=name,
                pane_id=f"w1:p{pane}",
                terminal_id=f"t{pane}",
                send=send,
                send_mode="auto",
                due_at=clock() + timedelta(seconds=seconds),
                created_at=clock(),
            )

        # "third" is known first, so the order of sending has to come from the due times.
        third = schedule("third", "1", "make deploy", 2)
        engine.sync_manual_schedules([third])
        engine.sync_manual_schedules(
            [
                third,
                schedule("first", "1", "pwd", 0),
                schedule("second", "1", "cd project", 1),
                schedule("other-pane", "2", "ls", 2),
            ]
        )
        client.connection_error_once = HerdrConnectionError("timed out", request_sent=True)
        with self.assertRaises(HerdrConnectionError):
            engine.tick()

        clock.advance(seconds=2)
        engine.tick()
        self.assertEqual(client.sent, [("pane.send_input", "w1:p2", "ls")])
        self.assertIsNone(engine.next_due_seconds())

        clock.advance(seconds=2)
        engine.tick()
        self.assertEqual(
            [text for _, pane_id, text in client.sent if pane_id == "w1:p1"],
            ["pwd", "cd project", "make deploy"],
        )

    # Bugs caught: 0, False positives: 1
    def test_a_pane_that_cannot_be_scanned_does_not_block_the_others(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        client.set_pane(pane_id="w1:bad", terminal_id="t1", text=text)
        client.set_pane(pane_id="w1:good", terminal_id="t2", text=text)
        real_read = client.read_pane

        def read(pane_id: str, source: str, lines: int) -> PaneReadSnapshot:
            if pane_id == "w1:bad":
                raise ValueError("unexpected text")
            return real_read(pane_id, source, lines)

        client.read_pane = read
        with self.assertLogs("herdr_autocmd", "ERROR") as logs:
            engine.tick()
        self.assertEqual([a.pane_id for a in engine.pending_actions()], ["w1:good"])
        self.assertIn("pane w1:bad (rule claude-5h-limit)", logs.output[0])

    # Bugs caught: 0, False positives: 0
    def test_a_rule_that_fails_does_not_block_the_next_rule_in_the_pane(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "bad"
            substring = "LIMIT"
            source = "visible"
            timing = "immediate"
            send = "continue"

            [[rules]]
            id = "good"
            substring = "LIMIT"
            source = "recent"
            timing = "immediate"
            send = "continue"
            """
        )
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client)
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text="LIMIT")
        real_read = client.read_pane

        def read(pane_id: str, source: str, lines: int) -> PaneReadSnapshot:
            if source == "visible":
                raise ValueError("unexpected text")
            return real_read(pane_id, source, lines)

        client.read_pane = read
        with self.assertLogs("herdr_autocmd", "ERROR"):
            engine.tick()
        self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "continue")])

    # Bugs caught: 0, False positives: 1
    def test_scheduled_commands_keep_their_order_when_one_fails_unexpectedly(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(parse_config_text("rules = []\n"), client, now_fn=clock)
        for number in ("1", "2"):
            client.set_pane(
                pane_id=f"w1:p{number}", terminal_id=f"t{number}", text="$", agent=None
            )
        engine.sync_manual_schedules(
            [
                ManualSchedule(
                    id=send,
                    pane_id=f"w1:p{number}",
                    terminal_id=f"t{number}",
                    send=send,
                    send_mode="auto",
                    due_at=clock() + timedelta(seconds=seconds),
                    created_at=clock(),
                )
                for number, send, seconds in (
                    ("1", "cd project", 0),
                    ("1", "make deploy", 1),
                    ("2", "ls", 2),
                )
            ]
        )
        client.read_error_once = ValueError("unexpected text")
        clock.advance(seconds=2)
        with self.assertLogs("herdr_autocmd", "ERROR"):
            engine.tick()
        self.assertEqual(client.sent, [("pane.send_input", "w1:p2", "ls")])
        self.assertEqual(engine.next_due_seconds(), SEND_RETRY_SECONDS)

        # The second command also waits while the first one is not tried again yet.
        clock.advance(seconds=2)
        engine.tick()
        self.assertEqual(len(client.sent), 1)

        clock.advance(seconds=SEND_RETRY_SECONDS)
        engine.tick()
        self.assertEqual([text for _, _, text in client.sent], ["ls", "cd project", "make deploy"])

    # Bugs caught: 0, False positives: 1
    def test_a_due_send_that_fails_unexpectedly_does_not_block_the_others(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
        text = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        for name in ("bad", "good"):
            client.set_pane(pane_id=f"w1:{name}", terminal_id=name, text=text)
        engine.tick()
        real_read = client.read_pane

        def read(pane_id: str, source: str, lines: int) -> PaneReadSnapshot:
            if pane_id == "w1:bad":
                raise ValueError("unexpected answer")
            return real_read(pane_id, source, lines)

        client.read_pane = read
        client.set_pane(pane_id="w1:new", terminal_id="new", text=text.replace("5pm", "6pm"))
        clock.advance(hours=1, seconds=30)
        with self.assertLogs("herdr_autocmd", "ERROR") as logs:
            engine.tick()
        self.assertEqual(client.sent, [("agent.prompt", "w1:good", "continue")])
        self.assertIn("pane w1:bad (rule claude-5h-limit)", logs.output[0])
        self.assertEqual([a.pane_id for a in engine.pending_actions()], ["w1:bad", "w1:new"])
        # The failing send must not make the watcher check all the time, only for the next try.
        self.assertEqual(engine.next_due_seconds(), SEND_RETRY_SECONDS)

    def _due_send(
        self, kind: str
    ) -> tuple[AutocmdEngine, FakeClock, FakeHerdrClient, list[str]]:
        """A "continue" for a Claude pane that is due now, from a rule or a manual schedule.

        The list collects the manual schedules that are done.
        """
        clock = FakeClock(datetime(2026, 12, 6, 16, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        done: list[str] = []
        limit = "You've hit your limit · resets 5pm (America/Los_Angeles)\n> "
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=limit)
        engine = AutocmdEngine(
            CLAUDE_CONFIG if kind == "rule" else parse_config_text("rules = []\n"),
            client,
            now_fn=clock,
            on_manual_schedule_done=done.append,
        )
        if kind == "schedule":
            due_at = clock() + timedelta(hours=1)
            engine.sync_manual_schedules(
                [
                    ManualSchedule(
                        id="sched-1",
                        pane_id="w1:p1",
                        terminal_id="t1",
                        send="continue",
                        send_mode="auto",
                        due_at=due_at,
                        created_at=clock(),
                        agent_kind="claude",
                    )
                ]
            )
        engine.tick()
        client.notifications.clear()
        clock.advance(hours=1, seconds=30)
        return engine, clock, client, done

    # Bugs caught: 0, False positives: 0
    def test_a_send_waits_for_an_agent_that_is_not_ready(self) -> None:
        for kind in ("rule", "schedule"):
            for code in ("agent_not_ready", "agent_not_found"):
                with self.subTest(kind=kind, code=code):
                    engine, clock, client, done = self._due_send(kind)
                    client.prompt_error = HerdrApiError(code, "refused")
                    for _ in range(60):  # Two minutes of checks.
                        engine.tick()
                        clock.advance(seconds=2)
                    self.assertEqual((client.sent, client.notifications), ([], []))
                    self.assertLessEqual(client.prompt_tries, 5)

                    client.prompt_error = None
                    for _ in range(60):
                        engine.tick()
                        clock.advance(seconds=2)
                    self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "continue")])
                    self.assertEqual(done, ["sched-1"] if kind == "schedule" else [])

    # Bugs caught: 0, False positives: 0
    def test_a_text_that_cannot_be_sent_is_given_up_with_a_notice(self) -> None:
        # (error, whether reading the pane fails instead of the prompt, expected prompts). After
        # the errors with one prompt, the text may already have reached the pane.
        for error, reading_fails, prompts in (
            (HerdrApiError("agent_not_ready", "still starting"), False, SEND_TRIES),
            (HerdrApiError("agent_prompt_failed", "pty actor closed"), False, 1),
            (HerdrApiError("timeout", "submission timed out"), False, 1),
            (AttributeError("unexpected answer"), False, 1),
            (KeyError("read"), True, 0),
        ):
            for kind in ("rule", "schedule"):
                with self.subTest(error=error, kind=kind), self.assertLogs("herdr_autocmd"):
                    engine, clock, client, done = self._due_send(kind)
                    if reading_fails:
                        reads: list[str] = []

                        def read(pane_id: str, source: str, lines: int) -> PaneReadSnapshot:
                            reads.append(pane_id)
                            raise error

                        client.read_pane = read
                    else:
                        client.prompt_error = error
                    for _ in range(300):  # Ten minutes of checks.
                        engine.tick()
                        clock.advance(seconds=2)
                    self.assertEqual((client.prompt_tries, client.sent), (prompts, []))
                    if reading_fails and kind == "schedule":
                        self.assertEqual(len(reads), SEND_TRIES)
                    self.assertEqual(engine.pending_actions(), [])
                    self.assertEqual(done, ["sched-1"] if kind == "schedule" else [])
                    self.assertEqual(len(client.notifications), 1)
                    title, body = client.notifications[0]
                    self.assertIn("gave up", title)
                    self.assertIn("Gave up sending 'continue' to w1:p1", str(body))

    # Bugs caught: 0, False positives: 0
    def test_a_text_that_never_gets_an_answer_is_not_sent_over_and_over(self) -> None:
        # The program in the pane hangs. It could read every copy once it runs again.
        for kind in ("rule", "schedule"):
            with self.subTest(kind=kind):
                engine, clock, client, done = self._due_send(kind)
                client.prompt_error = HerdrConnectionError("timed out", request_sent=True)
                for _ in range(300):
                    try:
                        engine.tick()
                    except HerdrConnectionError:
                        pass
                    clock.advance(seconds=2)
                self.assertEqual(client.prompt_tries, 2)
                self.assertEqual(engine.pending_actions(), [])
                self.assertEqual(done, ["sched-1"] if kind == "schedule" else [])
                self.assertEqual([title for title, _ in client.notifications], [
                    f"Autocmd gave up ({'claude-5h-limit' if kind == 'rule' else 'schedule:sched-1'})"
                ])

    # Bugs caught: 0, False positives: 0
    def test_a_rule_does_not_try_again_once_its_message_was_dealt_with(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "go-on"
            substring = "Go on?"
            timing = "immediate"
            only_when_idle = false
            cooldown_seconds = 10
            lines = 5
            send = "yes"
            """
        )
        for name, later, expected in (
            ("unchanged", "Go on?\n> \n9:00 AM", 1),
            ("a clock went on", "Go on?\n> \n9:01 AM", 1),
            ("answered by hand", "Go on?\n> yes\nDelete all files?\n> \n9:01 AM", 0),
            ("cleared", "> \n9:01 AM", 0),
            # The next question gets its own answer, once.
            ("asked again", "Go on?\n> yes\nGo on?\n> \n9:01 AM", 1),
            ("asked again, first one out of view", "> yes\nGo on?\n> \n9:01 AM", 1),
        ):
            with self.subTest(name):
                clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(cfg, client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text="Go on?\n> \n9:00 AM")
                client.prompt_error = HerdrApiError("agent_not_ready", "still starting")
                engine.tick()
                client.prompt_error = None
                for revision in range(2, 62):
                    client.set_pane(
                        pane_id="w1:p1", terminal_id="t1", text=later, revision=revision
                    )
                    clock.advance(seconds=2)
                    engine.tick()
                self.assertEqual(len(client.sent), expected)
                self.assertEqual(engine.pending_actions(), [])
                dropped = [body for title, body in client.notifications if "canceled" in title]
                self.assertEqual(len(dropped), 0 if name in ("unchanged", "a clock went on") else 1)

    # Bugs caught: 0, False positives: 0
    def test_a_refused_answer_goes_only_to_a_prompt_without_an_answer_on_its_line(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "proceed"
            substring = "Proceed?"
            timing = "immediate"
            only_when_idle = false
            cooldown_seconds = 10
            lines = 4
            send = "y"
            """
        )
        # (name, the pane at the refused try, at the next ones, expected answers)
        for name, before, later, expected in (
            ("still waiting", "a\nProceed?", "a\nProceed?", 1),
            ("waiting below an answered one", "Proceed? y\na\nProceed?", None, 1),
            ("answered by hand", "a\nProceed?", "a\nProceed? y", 0),
            ("answered by hand, with output", "a\nProceed?", "a\nProceed? y\nInstalling...", 0),
            ("asked again", "a\nProceed?", "a\nProceed? y\nb\nProceed?", 1),
            ("asked again, first one out of view", "a\nProceed?", "b\nc\nd\ne\nProceed?", 1),
            ("both answered by hand", "a\nProceed?", "Proceed? y\nb\nProceed? y", 0),
        ):
            with self.subTest(name):
                clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(cfg, client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=before)
                client.prompt_error = HerdrApiError("agent_not_ready", "still starting")
                engine.tick()
                client.prompt_error = None
                text = later or before
                for revision in range(2, 62):
                    client.set_pane(
                        pane_id="w1:p1", terminal_id="t1", text=text, revision=revision
                    )
                    clock.advance(seconds=2)
                    sent_before = len(client.sent)
                    engine.tick()
                    if len(client.sent) > sent_before:
                        # The terminal shows the answer on the line of the waiting prompt.
                        text += " y"
                self.assertEqual(len(client.sent), expected)
                self.assertEqual(engine.pending_actions(), [])

    # Bugs caught: 0, False positives: 0
    def test_an_unanswered_send_is_recognized_on_the_line_of_the_prompt(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "proceed"
            substring = "Proceed?"
            timing = "immediate"
            only_when_idle = false
            cooldown_seconds = 10
            send = "y"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text="Proceed?")
        client.prompt_error = HerdrConnectionError("timed out", request_sent=True)
        with self.assertRaises(HerdrConnectionError):
            engine.tick()
        client.prompt_error = None
        for revision in range(2, 32):
            client.set_pane(
                pane_id="w1:p1", terminal_id="t1", text="Proceed? y", revision=revision
            )
            clock.advance(seconds=2)
            engine.tick()
        self.assertEqual((client.prompt_tries, engine.pending_actions()), (1, []))

    # Bugs caught: 0, False positives: 0
    def test_a_rule_tries_again_only_after_it_could_read_the_pane(self) -> None:
        limit = "You've hit your limit · resets 5pm (America/Los_Angeles)\n> "
        refused = HerdrApiError("pane_read_failed", "refused")
        for first_read_fails in (False, True):
            for later, expected in ((limit, 1), ("Delete all files?\n> ", 0)):
                with self.subTest(first_read_fails=first_read_fails, later=later):
                    engine, clock, client, _ = self._due_send("rule")
                    client.prompt_error = HerdrApiError("agent_not_ready", "still starting")
                    client.read_error_once = refused if first_read_fails else None
                    engine.tick()
                    client.prompt_error = None
                    client.pane_text["w1:p1"] = later
                    client.read_error_once = refused
                    clock.advance(seconds=SEND_RETRY_SECONDS)
                    engine.tick()
                    self.assertEqual(client.sent, [])
                    clock.advance(seconds=SEND_RETRY_SECONDS)
                    engine.tick()
                    self.assertEqual(len(client.sent), expected)
                    self.assertEqual(engine.pending_actions(), [])

    # Bugs caught: 0, False positives: 0
    def test_a_rule_says_so_when_activity_ends_its_tries(self) -> None:
        engine, clock, client, _ = self._due_send("rule")
        client.prompt_error = HerdrApiError("agent_not_ready", "still starting")
        engine.tick()
        client.panes["t1"] = replace(client.panes["t1"], agent_status="working")
        clock.advance(seconds=2)
        engine.tick()
        self.assertEqual(engine.pending_actions(), [])
        self.assertIn("Gave up sending 'continue'", str(client.notifications[-1][1]))

    # Bugs caught: 0, False positives: 0
    def test_a_message_that_replaces_an_equal_one_gets_its_own_delay(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "retry"
            substring = "Retry later"
            timing = "delay"
            delay_seconds = 100
            cooldown_seconds = 10
            lines = 7
            send = "go"
            """
        )
        old = "\n".join([*"abcdef", "Retry later"])
        for name, at_first_try, later in (
            ("after new output", old, "\n".join([*"uvwxyz", "Retry later"])),
            ("after the pane was cleared", "", old),
        ):
            with self.subTest(name):
                clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(cfg, client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=old)
                engine.tick()
                client.pane_text["w1:p1"] = at_first_try
                client.prompt_error = HerdrApiError("agent_not_ready", "still starting")
                clock.advance(seconds=100)
                engine.tick()
                self.assertEqual(client.prompt_tries, 1)
                client.prompt_error = None
                client.pane_text["w1:p1"] = later
                clock.advance(seconds=SEND_RETRY_SECONDS)
                engine.tick()
                self.assertEqual((client.sent, len(engine.pending_actions())), ([], 1))
                for _ in range(200):
                    clock.advance(seconds=2)
                    engine.tick()
                self.assertEqual(len(client.sent), 1)

    # Bugs caught: 0, False positives: 0
    def test_a_message_that_appears_while_a_send_is_tried_again_is_not_missed(self) -> None:
        engine, clock, client, _ = self._due_send("rule")
        client.prompt_error = HerdrApiError("agent_not_ready", "still starting")
        engine.tick()
        client.prompt_error = None
        client.set_pane(
            pane_id="w1:p1",
            terminal_id="t1",
            text="You've hit your limit · resets 9pm (America/Los_Angeles)\n> ",
            revision=2,
        )
        for _ in range(60):
            clock.advance(seconds=2)
            engine.tick()
        self.assertEqual(client.sent, [])
        self.assertEqual(
            [a.due_at for a in engine.pending_actions()],
            [datetime(2026, 12, 6, 21, 0, 30, tzinfo=LA_TZ)],
        )

    # Bugs caught: 0, False positives: 0
    def test_a_limit_with_an_impossible_timezone_is_scheduled_in_local_time(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 14, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
        client.set_pane(
            pane_id="w1:p1", terminal_id="t1", text="You've hit your limit · resets 5pm (/tmp)"
        )
        engine.tick()
        self.assertEqual(
            [a.due_at for a in engine.pending_actions()],
            [datetime(2026, 12, 6, 17, 0, 30, tzinfo=LA_TZ)],
        )

    # Bugs caught: 0, False positives: 0
    def test_new_limit_during_cooldown_is_scheduled_once_it_ends(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 17, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
        old = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=old, revision=1)
        engine.tick()
        clock.advance(seconds=30)
        engine.tick()
        self.assertEqual(len(client.sent), 1)

        # The answer to 'continue' is another limit. From here on the pane never changes.
        clock.advance(seconds=10)
        client.set_pane(
            pane_id="w1:p1",
            terminal_id="t1",
            text=f"{old}\n> continue\nYou've hit your limit · resets 10pm (America/Los_Angeles)",
            revision=2,
        )
        engine.tick()
        self.assertEqual(engine.pending_actions(), [])

        # The second look waits for the end of the cooldown instead of reading every tick.
        reads = len(client.read_calls)
        clock.advance(seconds=20)
        engine.tick()
        self.assertEqual(len(client.read_calls), reads)

        clock.advance(seconds=30)
        engine.tick()
        self.assertEqual(
            [a.due_at for a in engine.pending_actions()],
            [datetime(2026, 12, 6, 22, 0, 30, tzinfo=LA_TZ)],
        )
        self.assertEqual(len(client.sent), 1)

    # Bugs caught: 0, False positives: 0
    def test_second_look_after_cooldown_survives_a_connection_error(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 17, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
        old = "You've hit your limit · resets 5pm (America/Los_Angeles)"
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text=old, revision=1)
        engine.tick()
        clock.advance(seconds=30)
        engine.tick()
        self.assertEqual(len(client.sent), 1)
        clock.advance(seconds=10)
        client.set_pane(
            pane_id="w1:p1",
            terminal_id="t1",
            text=f"{old}\n> continue\nYou've hit your limit · resets 10pm (America/Los_Angeles)",
            revision=2,
        )
        engine.tick()

        clock.advance(seconds=50)
        client.read_error_once = HerdrConnectionError("timed out", request_sent=True)
        with self.assertRaises(HerdrConnectionError):
            engine.tick()
        clock.advance(seconds=2)
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)

    # Bugs caught: 0, False positives: 0
    def test_held_back_limit_counts_from_when_it_appeared(self) -> None:
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
                client = FakeHerdrClient()
                engine = AutocmdEngine(CLAUDE_CONFIG, client, now_fn=clock)
                limit = "You've hit your limit · resets in 1h"
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=limit, revision=1)
                engine.tick()
                clock.advance(hours=1, seconds=30)
                engine.tick()
                self.assertEqual(len(client.sent), 1)

                # The same line again, 10 seconds into the cooldown.
                text = f"{limit}\n> continue\n{limit}"
                clock.advance(seconds=10)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, revision=2)
                engine.tick()
                appeared = clock.current
                if resumed:
                    # Someone gets the agent going again, and it hits the limit much later.
                    client.set_pane(
                        pane_id="w1:p1",
                        terminal_id="t1",
                        text=text,
                        agent_status="working",
                        revision=3,
                    )
                    engine.tick()
                    clock.advance(minutes=30)
                    text += f"\n{limit}"
                    appeared = clock.current
                    client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, revision=4)
                else:
                    clock.advance(seconds=50)
                engine.tick()
                self.assertEqual(
                    [a.due_at for a in engine.pending_actions()],
                    [appeared + timedelta(hours=1, seconds=30)],
                )

    # Bugs caught: 0, False positives: 0
    def test_returning_error_is_retried_with_growing_waits_and_then_given_up(self) -> None:
        # No retry settings: rules.toml files written before they existed get them too.
        defaults = [60, 120, 300, 600, 1800, 3600]
        for name, settings, error, expected_waits in (
            ("defaults", "", "NOT_FOUND", defaults),
            ("sent text in a hint below", "", "NOT_FOUND\n/upgrade to continue now", defaults),
            ("sent text in the message", "", "NOT_FOUND, type continue to retry", defaults),
            (
                "last wait repeats",
                "max_tries = 5\nretry_waits_seconds = [60, 120]",
                "NOT_FOUND",
                [60, 120, 120, 120],
            ),
            ("cooldown only", "max_tries = 3\nretry_waits_seconds = []", "NOT_FOUND", [60, 60]),
        ):
            with self.subTest(name):
                cfg = parse_config_text(
                    f"""
                    [[rules]]
                    id = "agy-404"
                    substring = "NOT_FOUND"
                    timing = "delay"
                    delay_seconds = 30
                    cooldown_seconds = 60
                    send = "continue"
                    {settings}
                    """
                )
                start = datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ)
                clock = FakeClock(start)
                client = FakeHerdrClient()
                engine = AutocmdEngine(cfg, client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text=error, agent="agy")
                last_reason = ""

                def run(hours: float) -> list[float]:
                    """Tick every 2 seconds; every 'continue' gets the same error back at once."""
                    nonlocal last_reason
                    sent_at: list[float] = []
                    end = clock.current + timedelta(hours=hours)
                    while clock.current < end:
                        before = len(client.sent)
                        last_reason = next(
                            (a.reason for a in engine.pending_actions()), last_reason
                        )
                        engine.tick()
                        if len(client.sent) > before:
                            sent_at.append((clock.current - start).total_seconds())
                            client.set_pane(
                                pane_id="w1:p1",
                                terminal_id="t1",
                                # Several lines per try, so older ones scroll out of the 25 read.
                                text=client.pane_text["w1:p1"]
                                + f"\n> continue\n\n\n\n\n{error}\n>",
                                agent="agy",
                                revision=len(client.sent) + 1,
                            )
                        clock.advance(seconds=2)
                    return sent_at

                sent_at = run(hours=6)
                waits = [later - earlier for earlier, later in zip(sent_at, sent_at[1:])]
                self.assertEqual(sent_at[0], 30)
                self.assertEqual(waits, expected_waits)
                self.assertEqual(engine.pending_actions(), [])
                self.assertEqual([e["kind"] for e in engine.recent_events()].count("gave up"), 1)
                self.assertIn("gave up", client.notifications[-1][0])
                if expected_waits[-1] > 60:
                    # Status explains the wait that applies, not the rule's 30 seconds.
                    self.assertIn(f"{expected_waits[-1]}s", last_reason)
                    self.assertIn(f"try {len(sent_at)} of {len(sent_at)}", last_reason)

                # Hours later the same error is a new problem and gets a full set of tries again.
                client.set_pane(
                    pane_id="w1:p1", terminal_id="t1", text="all good", agent="agy", revision=1000
                )
                engine.tick()
                client.set_pane(
                    pane_id="w1:p1", terminal_id="t1", text=error, agent="agy", revision=1001
                )
                self.assertEqual(len(run(hours=6)), len(sent_at))

    # Bugs caught: 0, False positives: 0
    def test_sent_text_that_replaces_a_hint_still_counts_as_the_answer(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "agy-404"
            substring = "NOT_FOUND"
            timing = "delay"
            delay_seconds = 30
            send = "continue"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        above = "> continue\nNOT_FOUND\n"
        client.set_pane(
            pane_id="w1:p1", terminal_id="t1", text=above + "/upgrade to continue now", agent="agy"
        )
        engine.tick()
        clock.advance(seconds=30)
        engine.tick()
        self.assertEqual(len(client.sent), 1)

        client.set_pane(
            pane_id="w1:p1",
            terminal_id="t1",
            text=above + "> continue\nDone.",
            agent="agy",
            revision=2,
        )
        for _ in range(3):
            clock.advance(minutes=1)
            engine.tick()
        self.assertEqual(engine.pending_actions(), [])
        self.assertEqual(len(client.sent), 1)

    # Bugs caught: 0, False positives: 0
    def test_a_send_that_never_shows_up_does_not_repeat_an_unlimited_rule(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "hotkey"
            substring = "Hit the key"
            timing = "immediate"
            cooldown_seconds = 10
            only_when_idle = false
            send = "r"
            send_mode = "pane_input"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        for i in range(10):
            # The prompt stays, and nothing below it shows the key that was sent.
            client.set_pane(
                pane_id="w1:p1",
                terminal_id="t1",
                text=f"Transfer ready\nHit the key\n{i}",
                agent=None,
                agent_status="unknown",
                revision=i,
            )
            engine.tick()
            clock.advance(seconds=20)
        self.assertEqual(len(client.sent), 1)

    # Bugs caught: 0, False positives: 0
    def test_a_limit_beyond_the_maximum_wait_is_ignored_not_given_up(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "limit"
            substring = "limit"
            timing = "parse_reset"
            buffer_seconds = 0
            max_tries = 1
            send = "continue"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        client.set_pane(pane_id="w1:p1", terminal_id="t1", text="5-hour limit, resets in 1m")
        engine.tick()
        clock.advance(minutes=1)
        engine.tick()
        self.assertEqual(len(client.sent), 1)
        client.set_pane(
            pane_id="w1:p1", terminal_id="t1", text="weekly limit, resets in 72h", revision=2
        )
        clock.advance(minutes=2)
        engine.tick()
        self.assertEqual(engine.recent_events()[-1]["kind"], "ignored")

    # Bugs caught: 0, False positives: 0
    def test_errors_far_apart_do_not_add_up_to_giving_up(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "agy-404"
            substring = "NOT_FOUND"
            timing = "delay"
            delay_seconds = 30
            max_tries = 2
            send = "continue"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        # The agent works for 20 minutes after each 'continue', so every error is a new one.
        text = ""
        for i in range(5):
            text += "\nNOT_FOUND"
            client.set_pane(
                pane_id="w1:p1", terminal_id="t1", text=text, agent="agy", revision=2 * i + 1
            )
            engine.tick()
            clock.advance(seconds=30)
            engine.tick()
            self.assertEqual(len(client.sent), i + 1)
            text += "\n> continue"
            client.set_pane(
                pane_id="w1:p1",
                terminal_id="t1",
                text=text,
                agent="agy",
                agent_status="working",
                revision=2 * i + 2,
            )
            engine.tick()
            clock.advance(minutes=20)

        # The last 'continue' worked: the old errors above it must not start anything.
        client.set_pane(
            pane_id="w1:p1", terminal_id="t1", text=text + "\nDone.", agent="agy", revision=100
        )
        engine.tick()
        self.assertEqual(engine.pending_actions(), [])
        self.assertEqual(len(client.sent), 5)

    # Bugs caught: 0, False positives: 0
    def test_immediate_rules_keep_answering_repeated_prompts(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "confirm"
            substring = "Press Enter to continue"
            timing = "immediate"
            cooldown_seconds = 10
            only_when_idle = false
            send = ""
            send_mode = "pane_input"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        for i in range(20):
            client.set_pane(
                pane_id="w1:p1",
                terminal_id="t1",
                text=f"Step {i}: Press Enter to continue",
                agent=None,
                agent_status="unknown",
                revision=i,
            )
            engine.tick()
            self.assertEqual(len(client.sent), i + 1)
            clock.advance(seconds=10)

    @staticmethod
    def _answers_to(
        screens: list[str], *, send: str = "", lines: int = 25, seconds: int = 10
    ) -> list[int]:
        """Show one screen after another and count the answers sent after each."""
        cfg = parse_config_text(
            f"""
            [[rules]]
            id = "confirm"
            substring = "Press Enter to continue"
            timing = "immediate"
            lines = {lines}
            cooldown_seconds = 10
            only_when_idle = false
            send = "{send}"
            send_mode = "pane_input"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        answers = []
        for revision, screen in enumerate(screens):
            client.set_pane(
                pane_id="w1:p1",
                terminal_id="t1",
                text=screen,
                agent=None,
                agent_status="unknown",
                revision=revision,
            )
            engine.tick()
            answers.append(len(client.sent))
            clock.advance(seconds=seconds)
        return answers

    # Bugs caught: 0, False positives: 0
    def test_identical_prompts_are_each_answered_once_at_any_distance(self) -> None:
        def numbered(prompt: int, line: int) -> str:
            return f"step {prompt}, line {line}"

        def always_the_same(prompt: int, line: int) -> str:
            return "working"

        for output, looks_between in (
            (numbered, False),
            (numbered, True),
            # Without a look in between, nothing tells these prompts apart.
            (always_the_same, True),
        ):
            for send in ("", "yes"):
                for earlier_lines in (0, 40):
                    for distance in range(1, 31):
                        with self.subTest(
                            output=output.__name__,
                            looks_between=looks_between,
                            send=send,
                            earlier_lines=earlier_lines,
                            distance=distance,
                        ):
                            text = [f"earlier line {i}" for i in range(earlier_lines)]
                            screens, expected = [], []
                            for prompt in range(12):
                                text.append("Press Enter to continue")
                                # The second look comes before the program reacts.
                                screens += ["\n".join(text)] * 2
                                expected += [prompt + 1] * 2
                                if send:
                                    text.append(f"> {send}")
                                text += [output(prompt, line) for line in range(distance)]
                                if looks_between:
                                    screens.append("\n".join(text))
                                    expected.append(prompt + 1)
                            self.assertEqual(self._answers_to(screens, send=send), expected)

    # Bugs caught: 0, False positives: 0
    def test_a_prompt_that_stays_while_other_lines_change_is_answered_once(self) -> None:
        prompt = "Press Enter to continue"
        above = [f"line {i}" for i in range(30)]
        with_older_prompts = [prompt if i % 7 == 5 else line for i, line in enumerate(above)]
        for name, screen in {
            "counter below": lambda i: above + [prompt, f"{i} s"],
            "output below": lambda i: above + [prompt] + [f"output {n}" for n in range(3 * i)],
            "hint below that comes and goes": lambda i: (
                above + [prompt] + ["Press r to retry"] * (i % 2)
            ),
            "several fields above": lambda i: (
                ["Job", f"{i} %", "Elapsed", f"{i} s", "Left", f"{9 - i} s"]
                + ["Speed", f"{i} MB/s", "Ready", prompt]
            ),
            "progress above": lambda i: above + [f"{i} %", prompt],
            "progress above, short screen": lambda i: [f"{i} %", prompt],
            "progress below older prompts": lambda i: with_older_prompts + [f"{i} %", prompt],
            "clock at the top": lambda i: [f"9:{i:02} AM"] + above[:20] + [prompt],
            "log above": lambda i: above + [f"error {n}" for n in range(5 * i)] + [prompt],
            "log and progress above": lambda i: (
                above[:-1] + [f"{i} %"] + [f"error {n}" for n in range(5 * i)] + [prompt]
            ),
            "two fields and a line that comes and goes above": lambda i: (
                above[:20] + [f"Elapsed {i} s", "Ready", "Status", f"{i} %"]
                + ["Checking..."] * (i % 2) + [prompt]
            ),
            "line between two identical menus": lambda i: (
                [*"abcdef", prompt] + ["Checking..."] * (i % 2) + [*"abcdef", prompt]
            ),
            "progress below an older prompt with the same lines above": lambda i: (
                above + ["---", "Ready", prompt] + above[:18] + [f"{i} %", "---", "Ready", prompt]
            ),
            "progress below two prompts": lambda i: (
                ["Job", prompt, f"{i} %", "Job", prompt, f"{i + 1} %"]
            ),
        }.items():
            screens = ["\n".join(screen(i)) for i in range(8)]
            for send in ("", "r"):
                with self.subTest(name, send=send):
                    self.assertEqual(self._answers_to(screens, send=send), [1] * 8)
            with self.subTest(name, answer="behind the prompt"):
                answered = [
                    f"{prompt} r".join(text.rsplit(prompt, 1)) if i else text
                    for i, text in enumerate(screens)
                ]
                self.assertEqual(self._answers_to(answered, send="r"), [1] * 8)

    # Bugs caught: 0, False positives: 0
    def test_a_prompt_pushed_up_by_output_that_goes_away_is_answered_once(self) -> None:
        first = [f"line {i}" for i in range(30)] + ["Press Enter to continue"]
        for send in ("", "r"):
            for pushed_by in range(1, 25):
                with self.subTest(send=send, pushed_by=pushed_by):
                    pushed_up = first + [f"output {i}" for i in range(pushed_by)]
                    for shown in ([first, pushed_up, first], [pushed_up, first, first]):
                        screens = ["\n".join(lines) for lines in shown]
                        self.assertEqual(self._answers_to(screens, send=send), [1, 1, 1])

    # Bugs caught: 0, False positives: 0
    def test_prompts_below_the_same_heading_are_each_answered(self) -> None:
        for heading in (["---", "Ready"], ["---", "Options", "a) one", "b) two", "Ready"]):
            for earlier_lines in (["$ ./install.sh"], [f"line {i}" for i in range(30)]):
                for distance in range(1, 31):
                    with self.subTest(heading=heading, earlier=earlier_lines[0], distance=distance):
                        text = list(earlier_lines)
                        at_prompts, with_looks_between = [], []
                        for prompt in range(5):
                            text += heading + ["Press Enter to continue"]
                            at_prompts.append("\n".join(text))
                            text += [f"step {prompt}, line {i}" for i in range(distance)]
                            with_looks_between += [at_prompts[-1], "\n".join(text)]
                        # This program does not show what was typed.
                        self.assertEqual(self._answers_to(at_prompts, send="y"), [1, 2, 3, 4, 5])
                        self.assertEqual(
                            self._answers_to(with_looks_between, send="y"),
                            [1, 1, 2, 2, 3, 3, 4, 4, 5, 5],
                        )

    # Repeated prompts that get only two answers, by the number of equal lines above each prompt
    # and of other lines before the next one. There, a new prompt looks like the answered one with
    # some changed lines above it. A missing answer is better than a second one, which could go to
    # whatever runs by then.
    UNANSWERED_LAYOUTS = {
        (heading, distance)
        for heading, distances in {
            7: [9],
            8: [7, 8],
            9: [5, 6, 7, 8],
            10: [3, 4, 5, 6, 7],
            11: [1, 2, 3, 4, 5, 6],
        }.items()
        for distance in distances
    }
    # These get all answers if the watcher also looks at the pane between the prompts.
    ANSWERED_WITH_LOOKS_BETWEEN = {(7, 9), (8, 8), (9, 8), (10, 7)}

    # Bugs caught: 0, False positives: 0
    def test_prompts_in_360_layouts_are_answered_once_except_for_the_known_ones(self) -> None:
        for heading in range(12):
            for distance in range(1, 31):
                text = [f"line {i}" for i in range(30)]
                at_prompts, with_looks_between = [], []
                for prompt in range(5):
                    text += [f"heading {i}" for i in range(heading)] + ["Press Enter to continue"]
                    at_prompts.append("\n".join(text))
                    text += [f"step {prompt}, line {i}" for i in range(distance)]
                    with_looks_between += [at_prompts[-1], "\n".join(text)]
                with self.subTest(heading=heading, distance=distance):
                    layout = (heading, distance)
                    known = layout in self.UNANSWERED_LAYOUTS
                    # This program does not show what was typed.
                    self.assertEqual(
                        self._answers_to(at_prompts, send="y"),
                        [1, 2, 2, 2, 2] if known else [1, 2, 3, 4, 5],
                    )
                    known = known and layout not in self.ANSWERED_WITH_LOOKS_BETWEEN
                    self.assertEqual(
                        self._answers_to(with_looks_between, send="y"),
                        [1, 1] + [2] * 8 if known else [1, 1, 2, 2, 3, 3, 4, 4, 5, 5],
                    )

    # Bugs caught: 0, False positives: 0
    def test_an_answer_behind_its_prompt_is_not_typed_again(self) -> None:
        prompt = "Press Enter to continue"
        for shown in ("yes", " yes", " yesInstalling..."):
            for distance in range(1, 31):
                with self.subTest(shown=shown, distance=distance):
                    text = [f"line {i}" for i in range(30)]
                    screens, expected = [], []
                    for number in range(12):
                        text.append(prompt)
                        screens.append("\n".join(text))
                        text[-1] += shown
                        screens.append("\n".join(text))
                        text += [f"step {number}, line {i}" for i in range(distance)]
                        screens.append("\n".join(text))
                        expected += [number + 1] * 3
                    self.assertEqual(self._answers_to(screens, send="yes"), expected)
                    # Here, the answers show up only together with the next prompt. Then those
                    # that are 2 to 20 lines apart can stay without an answer once older ones
                    # scroll out. None may get two.
                    twice = [screen for screen in screens[::3] for _ in range(2)]
                    answers = self._answers_to(twice, send="yes")
                    self.assertEqual(answers[::2], answers[1::2])
                    if distance in range(2, 21):
                        self.assertEqual(answers[:4], [1, 1, 2, 2])
                    else:
                        self.assertEqual(answers[::2], list(range(1, 13)))

    # Bugs caught: 0, False positives: 0
    def test_a_prompt_answered_by_hand_during_the_cooldown_gets_no_answer(self) -> None:
        prompt = "Press Enter to continue"
        for second in (prompt, f"Step 2: {prompt}"):
            with self.subTest(second=second):
                first = f"{prompt} y\nstep 1\n{second}"
                screens = [prompt, first] + [f"{first} y\nstep 2"] * 5
                self.assertEqual(self._answers_to(screens, send="y", seconds=4), [1] * 7)
                # For a moment, a redraw shows only the first prompt.
                screens[2:4] = [f"{prompt} y"]
                self.assertEqual(self._answers_to(screens, send="y", seconds=4), [1] * 6)

    # Bugs caught: 0, False positives: 0
    def test_a_prompt_that_waited_for_the_cooldown_does_not_hide_later_ones(self) -> None:
        prompt = "Press Enter to continue"
        screens = [f"Step 1: {prompt}"] + [prompt] * 5 + [f"Step 2: {prompt}"] * 4
        screens += [f"{prompt} recording"]
        answers = self._answers_to(screens, send="r", seconds=4)
        self.assertEqual(answers, [1, 1, 1, 2, 2, 2, 3, 3, 3, 3, 4])

    # Bugs caught: 0, False positives: 0
    def test_a_prompt_answered_by_hand_stays_answered_after_the_agent_worked(self) -> None:
        cfg = parse_config_text(
            """
            [[rules]]
            id = "confirm"
            substring = "Proceed?"
            timing = "immediate"
            cooldown_seconds = 10
            send = "y"
            """
        )
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        first = "Step 1: Proceed?"
        for revision, (screen, status) in enumerate(
            (
                (first, "idle"),
                (f"{first} y\nStep 2: Proceed?", "idle"),
                (f"{first} y\nStep 2: Proceed? y", "working"),
                (f"{first} y\nStep 2: Proceed? y\nDone", "idle"),
            )
        ):
            client.set_pane(
                pane_id="w1:p1",
                terminal_id="t1",
                text=screen,
                agent_status=status,
                revision=revision,
            )
            engine.tick()
            clock.advance(seconds=4)
        clock.advance(seconds=20)
        engine.tick()
        self.assertEqual(len(client.sent), 1)

    # Bugs caught: 0, False positives: 0
    def test_a_prompt_is_answered_again_once_the_answer_behind_it_is_gone(self) -> None:
        prompt = "Press Enter to continue"
        screens = [prompt, f"{prompt} y", prompt, f"{prompt} y"]
        self.assertEqual(self._answers_to(screens, send="y"), [1, 1, 2, 2])

    # Bugs caught: 0, False positives: 0
    def test_a_new_answer_in_the_rules_is_not_sent_to_an_answered_prompt(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()

        def config(send: str) -> Config:
            return parse_config_text(
                f"""
                [[rules]]
                id = "confirm"
                substring = "Proceed?"
                timing = "immediate"
                cooldown_seconds = 10
                send = "{send}"
                """
            )

        engine = AutocmdEngine(config("y"), client, now_fn=clock)
        for revision, (send, screen) in enumerate(
            (
                ("y", "Proceed?"),
                ("y", "Proceed? y\nInstalling..."),
                ("n", "Proceed? y\nInstalling..."),
                ("n", "Proceed? y\nInstalling...\nProceed?"),
            )
        ):
            engine.update_config(config(send))
            client.set_pane(pane_id="w1:p1", terminal_id="t1", text=screen, revision=revision)
            engine.tick()
            clock.advance(seconds=20)
        self.assertEqual([text for _, _, text in client.sent], ["y", "n"])

    # Bugs caught: 0, False positives: 0
    def test_a_limit_message_that_grows_is_not_taken_for_an_answered_prompt(self) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 9, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        cfg = parse_config_text(
            """
            [[rules]]
            id = "limit"
            substring = "Usage limit"
            timing = "parse_reset"
            send = "r"
            """
        )
        engine = AutocmdEngine(cfg, client, now_fn=clock)
        for revision, text in enumerate(("Usage limit", "Usage limit resets in 10m")):
            client.set_pane(pane_id="w1:p1", terminal_id="t1", text=text, revision=revision)
            engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)

    # Bugs caught: 0, False positives: 0
    def test_a_new_prompt_after_two_menus_close_together_is_answered(self) -> None:
        menu = ["---", "Options", "a) one", "b) two", "Ready", "Press Enter to continue"]
        first = menu + ["step 1"] + menu
        for distance in range(1, 31):
            with self.subTest(distance=distance):
                second = first + [f"output {i}" for i in range(distance)] + menu
                screens = ["\n".join(first), "\n".join(second)]
                self.assertEqual(self._answers_to(screens, send="y"), [1, 2])

    # Bugs caught: 0, False positives: 0
    def test_prompts_above_the_same_help_lines_are_each_answered(self) -> None:
        for earlier_lines in (["$ ./install.sh"], [f"line {i}" for i in range(30)]):
            for distance in range(1, 31):
                with self.subTest(earlier=earlier_lines[0], distance=distance):
                    text = list(earlier_lines)
                    screens = []
                    for prompt in range(5):
                        text += ["Press Enter to continue"] + [f"help {i}" for i in range(6)]
                        screens.append("\n".join(text))
                        text += [f"step {prompt}, line {i}" for i in range(distance)]
                    self.assertEqual(self._answers_to(screens, send="y"), [1, 2, 3, 4, 5])

    # Bugs caught: 0, False positives: 0
    def test_an_identical_prompt_during_the_cooldown_is_answered_once_it_ends(self) -> None:
        prompt = "Press Enter to continue"
        first = [f"line {i}" for i in range(30)] + [prompt]
        second = first + [f"output {i}" for i in range(30)] + [prompt]
        screens = ["\n".join(s) for s in (first, second, second, second, second)]
        self.assertEqual(self._answers_to(screens, seconds=4), [1, 1, 1, 2, 2])

    # Bugs caught: 0, False positives: 0
    def test_an_answer_seen_below_a_prompt_marks_the_next_one_as_new(self) -> None:
        # Only three lines are read, so there is little above the prompts to compare.
        prompt = "Press Enter to continue"
        screens = [
            f"> yes\nstep 1\n{prompt}",
            f"step 1\n{prompt}\n> yes",
            f"> yes\nstep 2\n{prompt}",
        ]
        self.assertEqual(self._answers_to(screens, send="yes", lines=3), [1, 1, 2])


if __name__ == "__main__":
    unittest.main()
