"""Tests for arbitrary one-shot timed schedules (CLI store, engine, and daemon)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import herdr_autocmd
from autocmd.config import parse_config_text
from autocmd.daemon import (
    ManualScheduleSyncer,
    is_watcher_running,
    resolve_paths,
    start_background_watcher,
    stop_watcher,
)
from autocmd.engine import AutocmdEngine
from autocmd.herdr_client import HerdrApiError, HerdrSocketClient, resolve_target_pane
from autocmd.schedules import (
    ManualSchedule,
    add_schedule,
    load_schedules,
    remove_schedule,
    remove_schedules,
    schedule_matches_target,
)
from autocmd.time_parser import parse_flexible_schedule_time, parse_schedule_time
from autocmd.tui import SchedulerController, format_pane_row, format_schedule_row
from tests.test_daemon_and_client import ENTRYPOINT, MockHerdrSocketServer, REPO_ROOT
from tests.test_engine import FakeClock, FakeHerdrClient

LA_TZ = ZoneInfo("America/Los_Angeles")


class ScheduleFeatureTests(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_parse_schedule_time_at_and_in_formats(self) -> None:
        now = datetime(2026, 12, 6, 1, 40, 0, tzinfo=LA_TZ)

        at_12h = parse_schedule_time(at="3:52am", now=now)
        self.assertEqual(
            at_12h.target_time, datetime(2026, 12, 6, 3, 52, 0, tzinfo=LA_TZ)
        )

        at_24h = parse_schedule_time(at="15:52", now=now)
        self.assertEqual(
            at_24h.target_time, datetime(2026, 12, 6, 15, 52, 0, tzinfo=LA_TZ)
        )

        in_compact = parse_schedule_time(delay="2h12m", now=now)
        self.assertEqual(in_compact.target_time, now + timedelta(hours=2, minutes=12))

        in_seconds = parse_schedule_time(delay="45", now=now)
        self.assertEqual(in_seconds.target_time, now + timedelta(seconds=45))

        with self.assertRaises(ValueError):
            parse_schedule_time(at="not a time", now=now)
        with self.assertRaises(ValueError):
            parse_schedule_time(delay="0", now=now)
        with self.assertRaises(ValueError):
            parse_schedule_time(delay="5m garbage", now=now)

    # Bugs caught: 0, False positives: 0
    def test_parse_schedule_time_past_clock_rolls_to_tomorrow_and_rejects_past_dates(
        self,
    ) -> None:
        now = datetime(2026, 12, 6, 3, 53, 0, tzinfo=LA_TZ)

        # Even 1 minute in the past must roll over to tomorrow (no 2-minute rate-limit grace clamping).
        rolled = parse_schedule_time(at="3:52am", now=now)
        self.assertEqual(
            rolled.target_time, datetime(2026, 12, 7, 3, 52, 0, tzinfo=LA_TZ)
        )

        # Explicit "tomorrow" / "today" prefixes.
        tomorrow_9am = parse_schedule_time(at="tomorrow 9am", now=now)
        self.assertEqual(
            tomorrow_9am.target_time, datetime(2026, 12, 7, 9, 0, 0, tzinfo=LA_TZ)
        )
        today_5pm = parse_schedule_time(at="today 5pm", now=now)
        self.assertEqual(
            today_5pm.target_time, datetime(2026, 12, 6, 17, 0, 0, tzinfo=LA_TZ)
        )
        with self.assertRaises(ValueError):
            parse_schedule_time(at="today 3:52am", now=now)

        # Explicit past date or ISO datetime must raise rather than firing immediately.
        with self.assertRaises(ValueError):
            parse_schedule_time(at="2026-12-06T03:52", now=now)
        with self.assertRaises(ValueError):
            parse_schedule_time(at="Dec 6, 3:52 AM", now=now)

        # Earlier calendar month without year rolls cleanly to next year.
        next_year = parse_schedule_time(at="Jan 2, 9am", now=now)
        self.assertEqual(
            next_year.target_time, datetime(2027, 1, 2, 9, 0, 0, tzinfo=LA_TZ)
        )

    # Bugs caught: 0, False positives: 0
    def test_parse_flexible_schedule_time(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ)

        self.assertEqual(
            parse_flexible_schedule_time("15m", now=now).target_time,
            now + timedelta(minutes=15),
        )
        self.assertEqual(
            parse_flexible_schedule_time("in 1h30m", now=now).target_time,
            now + timedelta(hours=1, minutes=30),
        )
        self.assertEqual(
            parse_flexible_schedule_time("11:30am", now=now).target_time,
            datetime(2026, 12, 6, 11, 30, 0, tzinfo=LA_TZ),
        )
        self.assertEqual(
            parse_flexible_schedule_time("at 15:45", now=now).target_time,
            datetime(2026, 12, 6, 15, 45, 0, tzinfo=LA_TZ),
        )
        self.assertEqual(
            parse_flexible_schedule_time("tomorrow 9am", now=now).target_time,
            datetime(2026, 12, 7, 9, 0, 0, tzinfo=LA_TZ),
        )

    # Bugs caught: 0, False positives: 0
    def test_schedule_store_add_load_and_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sched_path = Path(tmp) / "schedules.json"
            lock_path = Path(tmp) / "schedules.lock"
            now = datetime.now().astimezone()
            s1 = ManualSchedule(
                id="sched-1111",
                pane_id="w18:p1",
                terminal_id="term_a",
                send="check status",
                send_mode="auto",
                due_at=now + timedelta(minutes=10),
                created_at=now,
                reason="manual (at 3:52am)",
            )
            add_schedule(sched_path, lock_path, s1)
            loaded = load_schedules(sched_path, lock_path)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].id, "sched-1111")
            self.assertEqual(loaded[0].pane_id, "w18:p1")
            self.assertEqual(loaded[0].send, "check status")

            removed = remove_schedule(sched_path, lock_path, "sched-1111")
            self.assertIsNotNone(removed)
            self.assertEqual(load_schedules(sched_path, lock_path), [])

    # Bugs caught: 0, False positives: 0
    def test_engine_manual_schedule_survives_activity_and_config_reload_and_fires_once(
        self,
    ) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 1, 45, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        consumed: list[str] = []
        engine = AutocmdEngine(
            parse_config_text("rules = []\n"),
            client,
            now_fn=clock,
            on_manual_schedule_done=consumed.append,
        )

        client.set_pane(
            pane_id="w18:p1",
            terminal_id="term_self",
            text="ready",
            agent="agy",
            agent_status="idle",
            revision=1,
        )
        sched = ManualSchedule(
            id="sched-wake",
            pane_id="w18:p1",
            terminal_id="term_self",
            send="Check wB:p1S now",
            send_mode="auto",
            due_at=datetime(2026, 12, 6, 3, 52, 0, tzinfo=LA_TZ),
            created_at=clock(),
            only_when_idle=True,
            reason="manual (at 3:52am)",
        )
        engine.sync_manual_schedules([sched])
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)

        # User activity before due time must NOT cancel a manual schedule.
        client.set_pane(
            pane_id="w18:p1",
            terminal_id="term_self",
            text="chatting",
            agent="agy",
            agent_status="working",
            revision=2,
        )
        clock.advance(minutes=30)
        engine.tick()
        self.assertEqual(len(engine.pending_actions()), 1)

        # Config reload must NOT cancel manual schedules.
        engine.update_config(parse_config_text("rules = []\n"))
        self.assertEqual(len(engine.pending_actions()), 1)

        # At 3:52 AM, if still working, wait until idle.
        clock.current = datetime(2026, 12, 6, 3, 52, 0, tzinfo=LA_TZ)
        engine.tick()
        self.assertEqual(client.sent, [])
        self.assertEqual(len(engine.pending_actions()), 1)

        # Once idle, fires exactly once and notifies callback to delete from disk.
        client.set_pane(
            pane_id="w18:p1",
            terminal_id="term_self",
            text="idle",
            agent="agy",
            agent_status="idle",
            revision=3,
        )
        engine.tick()
        self.assertEqual(client.sent, [("agent.prompt", "w18:p1", "Check wB:p1S now")])
        self.assertEqual(consumed, ["sched-wake"])
        self.assertEqual(engine.pending_actions(), [])

    def _due_schedule(self, agent_kind: str | None) -> tuple[FakeClock, ManualSchedule]:
        """A schedule for w1:p1 that is due now, made while the pane showed agent_kind."""
        clock = FakeClock(datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ))
        return clock, ManualSchedule(
            id="sched-1",
            pane_id="w1:p1",
            terminal_id="t1",
            send="Check the build",
            send_mode="auto",
            due_at=clock(),
            created_at=clock() - timedelta(hours=1),
            agent_kind=agent_kind,
        )

    # Bugs caught: 0, False positives: 0
    def test_a_schedule_reaches_what_it_was_made_for(self) -> None:
        restored = "t2"  # Herdr restores panes under their old ID, in new terminals.
        for name, made_for, terminal_id, shown, method in (
            ("same agent after a restart", "claude", restored, "claude", "agent.prompt"),
            ("shell", "", "t1", None, "pane.send_input"),
            ("shell after a restart", "", restored, None, "pane.send_input"),
            ("not known what for", None, restored, None, "pane.send_input"),
        ):
            with self.subTest(name):
                clock, sched = self._due_schedule(made_for)
                client = FakeHerdrClient()
                engine = AutocmdEngine(parse_config_text("rules = []\n"), client, now_fn=clock)
                client.set_pane(
                    pane_id="w1:p1", terminal_id=terminal_id, text="", agent=shown
                )
                engine.sync_manual_schedules([sched])
                engine.tick()
                self.assertEqual(client.sent, [(method, "w1:p1", "Check the build")])

    # Bugs caught: 0, False positives: 0
    def test_a_schedule_is_canceled_when_its_pane_shows_something_else(self) -> None:
        for name, made_for, terminal_id, shown, status in (
            ("only a shell after a restart", "claude", "t2", None, "unknown"),
            ("agent exited", "claude", "t1", None, "unknown"),
            ("another agent", "claude", "t1", "codex", "idle"),
            ("another agent that is busy", "claude", "t1", "codex", "working"),
            ("agent in a shell pane", "", "t1", "claude", "idle"),
        ):
            with self.subTest(name):
                clock, sched = self._due_schedule(made_for)
                client = FakeHerdrClient()
                done: list[str] = []
                engine = AutocmdEngine(
                    parse_config_text("rules = []\n"),
                    client,
                    now_fn=clock,
                    on_manual_schedule_done=done.append,
                )
                client.set_pane(
                    pane_id="w1:p1",
                    terminal_id=terminal_id,
                    text="",
                    agent=shown,
                    agent_status=status,
                )
                engine.sync_manual_schedules([sched])
                engine.tick()
                self.assertEqual(done, [])
                clock.advance(minutes=10)
                engine.tick()
                self.assertEqual(client.sent, [])
                self.assertEqual(done, ["sched-1"])
                self.assertEqual(engine.pending_actions(), [])
                self.assertEqual(len(client.notifications), 1)
                self.assertIn("Check the build", str(client.notifications[0][1]))

    # Bugs caught: 0, False positives: 1
    def test_a_schedule_for_an_agent_that_exits_at_the_last_moment_is_not_typed(self) -> None:
        for made_for, expected in (
            ("claude", []),
            (None, [("pane.send_input", "w1:p1", "Check the build")]),
        ):
            with self.subTest(made_for=made_for):
                clock, sched = self._due_schedule(made_for)
                client = FakeHerdrClient()
                engine = AutocmdEngine(parse_config_text("rules = []\n"), client, now_fn=clock)
                client.set_pane(pane_id="w1:p1", terminal_id="t1", text="", agent="claude")
                client.prompt_error = HerdrApiError("agent_not_found", "no such agent")
                engine.sync_manual_schedules([sched])
                engine.tick()
                self.assertEqual(client.sent, expected)

    # Bugs caught: 0, False positives: 0
    def test_a_restored_agent_gets_time_to_start(self) -> None:
        clock, sched = self._due_schedule("claude")
        client = FakeHerdrClient()
        engine = AutocmdEngine(parse_config_text("rules = []\n"), client, now_fn=clock)
        engine.sync_manual_schedules([sched])
        client.set_pane(pane_id="w1:p1", terminal_id="t2", text="$", agent=None)
        engine.tick()
        clock.advance(minutes=2)
        client.set_pane(pane_id="w1:p1", terminal_id="t2", text=">", agent="claude")
        for _ in range(3):
            engine.tick()
            clock.advance(seconds=2)
        self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "Check the build")])

    # Bugs caught: 0, False positives: 0
    def test_schedule_store_tells_a_shell_from_an_unknown_pane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, lock_path = Path(tmp) / "schedules.json", Path(tmp) / "schedules.lock"
            for agent_kind in ("claude", "", None):
                with self.subTest(agent_kind=agent_kind):
                    add_schedule(path, lock_path, self._due_schedule(agent_kind)[1])
                    self.assertEqual(load_schedules(path, lock_path)[0].agent_kind, agent_kind)

            # Files from before this was stored.
            stored = json.loads(path.read_text(encoding="utf-8"))
            del stored["schedules"][0]["agent_kind"]
            path.write_text(json.dumps(stored), encoding="utf-8")
            self.assertIsNone(load_schedules(path, lock_path)[0].agent_kind)

    # Bugs caught: 0, False positives: 0
    def test_daemon_hot_loads_manual_schedule_fires_and_removes_from_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sock_path = base / "herdr.sock"
            cfg_dir = base / "cfg"
            state_dir = base / "state"
            cfg_dir.mkdir()
            (cfg_dir / "rules.toml").write_text(
                "poll_interval_seconds = 0.2\nrules = []\n",
                encoding="utf-8",
            )

            server = MockHerdrSocketServer(sock_path)
            server.panes = [
                {
                    "pane_id": "w18:p1",
                    "terminal_id": "term_wake",
                    "workspace_id": "w18",
                    "tab_id": "w18:t1",
                    "focused": True,
                    "agent": "agy",
                    "agent_status": "idle",
                    "revision": 1,
                }
            ]
            server.start()

            paths = resolve_paths(
                plugin_root=REPO_ROOT,
                config_dir=cfg_dir,
                state_dir=state_dir,
                socket_path=sock_path,
            )

            try:
                started, _, _ = start_background_watcher(paths, ENTRYPOINT)
                self.assertTrue(started)

                now = datetime.now().astimezone()
                add_schedule(
                    paths.schedules_path,
                    paths.schedules_lock_path,
                    ManualSchedule(
                        id="sched-live1",
                        pane_id="w18:p1",
                        terminal_id="term_wake",
                        send="wake up check",
                        send_mode="auto",
                        due_at=now + timedelta(milliseconds=300),
                        created_at=now,
                        reason="manual (in 1s)",
                    ),
                )

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not server.prompts:
                    time.sleep(0.05)

                self.assertEqual(server.prompts, [("w18:p1", "wake up check")])

                # Confirm persisted schedule was removed so a restart will not re-fire it.
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and load_schedules(
                    paths.schedules_path, paths.schedules_lock_path
                ):
                    time.sleep(0.05)
                self.assertEqual(
                    load_schedules(paths.schedules_path, paths.schedules_lock_path), []
                )
            finally:
                stop_watcher(paths)
                server.close()

    # Bugs caught: 0, False positives: 0
    def test_engine_manual_schedule_waits_while_blocked_then_fires_and_supports_no_enter(
        self,
    ) -> None:
        clock = FakeClock(datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ))
        client = FakeHerdrClient()
        consumed: list[str] = []
        engine = AutocmdEngine(
            parse_config_text("rules = []\n"),
            client,
            now_fn=clock,
            on_manual_schedule_done=consumed.append,
        )

        client.set_pane(
            pane_id="w1:p2",
            terminal_id="term_b",
            text="Approve command?",
            agent="claude",
            agent_status="blocked",
            revision=1,
        )
        sched = ManualSchedule(
            id="sched-blocked-wait",
            pane_id="w1:p2",
            terminal_id="term_b",
            send="continue after approval",
            send_mode="auto",
            due_at=datetime(2026, 12, 6, 10, 5, 0, tzinfo=LA_TZ),
            created_at=clock(),
            only_when_idle=True,
            press_enter=True,
            reason="manual (in 5m)",
        )
        engine.sync_manual_schedules([sched])

        # At due time while pane is blocked, manual schedule must wait (not be discarded),
        # and next_due_seconds() must return None so the daemon does not busy-poll at 10 Hz.
        clock.advance(minutes=5)
        engine.tick()
        self.assertEqual(client.sent, [])
        self.assertEqual(consumed, [])
        self.assertEqual(len(engine.pending_actions()), 1)
        self.assertIsNone(engine.next_due_seconds())

        # Even if prompt_agent hits a transient agent_blocked race, keep waiting when only_when_idle=True.
        client.set_pane(
            pane_id="w1:p2",
            terminal_id="term_b",
            text="ready",
            agent="claude",
            agent_status="idle",
            revision=2,
        )
        client.prompt_error = HerdrApiError("agent_blocked", "blocked race")
        engine.tick()
        self.assertEqual(client.sent, [])
        self.assertEqual(consumed, [])
        self.assertEqual(len(engine.pending_actions()), 1)
        self.assertIsNone(engine.next_due_seconds())

        # Once unblocked, fires cleanly.
        client.prompt_error = None
        engine.tick()
        self.assertEqual(
            client.sent, [("agent.prompt", "w1:p2", "continue after approval")]
        )
        self.assertEqual(consumed, ["sched-blocked-wait"])
        self.assertEqual(engine.pending_actions(), [])

        # --force with default send_mode="auto" on a blocked agent pane tries agent.prompt,
        # records an error without falling back to raw pane_input, and consumes the schedule.
        client.set_pane(
            pane_id="w1:p2",
            terminal_id="term_b",
            text="Approve?",
            agent="claude",
            agent_status="blocked",
            revision=3,
        )
        client.prompt_error = HerdrApiError("agent_blocked", "waiting for approval")
        sched_force_auto = ManualSchedule(
            id="sched-force-auto",
            pane_id="w1:p2",
            terminal_id="term_b",
            send="forced prompt",
            send_mode="auto",
            due_at=clock(),
            created_at=clock(),
            only_when_idle=False,
            press_enter=True,
            reason="manual (in 1s)",
        )
        engine.sync_manual_schedules([sched_force_auto])
        engine.tick()
        self.assertEqual(len(client.sent), 1)  # Must not fall back to pane.send_input
        self.assertEqual(consumed, ["sched-blocked-wait", "sched-force-auto"])
        self.assertEqual(engine.pending_actions(), [])
        self.assertEqual(engine.recent_events()[-1]["kind"], "error")
        client.prompt_error = None

        # --force + --no-enter sends raw text via pane.send_input without Enter even while blocked.
        sched_raw = ManualSchedule(
            id="sched-no-enter",
            pane_id="w1:p2",
            terminal_id="term_b",
            send="draft text",
            send_mode="pane_input",
            due_at=clock(),
            created_at=clock(),
            only_when_idle=False,
            press_enter=False,
            reason="manual (in 1s)",
        )
        engine.sync_manual_schedules([sched_raw])
        engine.tick()
        self.assertEqual(
            client.sent[-1], ("pane.send_input:no_enter", "w1:p2", "draft text")
        )
        self.assertEqual(
            consumed, ["sched-blocked-wait", "sched-force-auto", "sched-no-enter"]
        )

    # Bugs caught: 0, False positives: 0
    def test_schedule_syncer_catches_concurrent_addition_during_schedule_removal(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sched_path = Path(tmp) / "schedules.json"
            lock_path = Path(tmp) / "schedules.lock"
            clock = FakeClock(datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ))
            client = FakeHerdrClient()
            client.set_pane(
                pane_id="w1:p1",
                terminal_id="term_1",
                text="ready",
                agent="claude",
                agent_status="idle",
                revision=1,
            )

            syncer_holder: list[ManualScheduleSyncer] = []
            engine = AutocmdEngine(
                parse_config_text("rules = []\n"),
                client,
                now_fn=clock,
                on_manual_schedule_done=lambda sid: syncer_holder[0].on_schedule_done(sid),
            )
            syncer = ManualScheduleSyncer(sched_path, lock_path, engine)
            syncer_holder.append(syncer)

            s1 = ManualSchedule(
                id="sched-s1",
                pane_id="w1:p1",
                terminal_id="term_1",
                send="first",
                send_mode="auto",
                due_at=clock() + timedelta(seconds=10),
                created_at=clock(),
                reason="manual",
            )
            add_schedule(sched_path, lock_path, s1)
            syncer.load_initial()
            self.assertEqual(len(engine.pending_actions()), 1)

            # Simulate another CLI process writing s2 AFTER load_initial() but BEFORE s1 fires and removes itself.
            s2 = ManualSchedule(
                id="sched-s2",
                pane_id="w1:p1",
                terminal_id="term_1",
                send="second",
                send_mode="auto",
                due_at=clock() + timedelta(seconds=20),
                created_at=clock(),
                reason="manual",
            )
            add_schedule(sched_path, lock_path, s2)

            # Fire s1 -> on_schedule_done removes s1 and marks syncer dirty without masking s2.
            clock.advance(seconds=10)
            engine.tick()
            self.assertEqual(client.sent, [("agent.prompt", "w1:p1", "first")])
            self.assertTrue(syncer.dirty)

            # Post-tick sync immediately discovers s2 even though schedules.json was just rewritten by on_schedule_done.
            self.assertTrue(syncer.sync_if_changed())
            pending_ids = [a.manual_schedule_id for a in engine.pending_actions()]
            self.assertEqual(pending_ids, ["sched-s2"])

    # Bugs caught: 0, False positives: 0
    def test_schedule_target_matching_respects_terminal_id_and_offline_fallbacks(
        self,
    ) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=LA_TZ)
        moved = ManualSchedule(
            id="sched-moved",
            pane_id="w1:p2",
            terminal_id="term_orig",
            send="hi",
            send_mode="auto",
            due_at=now + timedelta(minutes=5),
            created_at=now,
            target_label="reviewer",
        )
        # Same terminal_id after pane moved to w2:p9 -> matches.
        self.assertTrue(
            schedule_matches_target(moved, pane_id="w2:p9", terminal_id="term_orig")
        )
        # Different terminal_id even with same pane_id -> does NOT match.
        self.assertFalse(
            schedule_matches_target(moved, pane_id="w1:p2", terminal_id="term_other")
        )
        # Offline filter (terminal_id=None) falls back to target_label or pane_id.
        self.assertTrue(
            schedule_matches_target(
                moved, pane_id="reviewer", terminal_id=None, target_label="reviewer"
            )
        )

    # Bugs caught: 0, False positives: 0
    def test_daemon_does_not_miss_concurrent_schedule_written_while_previous_fires(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sock_path = base / "herdr.sock"
            cfg_dir = base / "cfg"
            state_dir = base / "state"
            cfg_dir.mkdir()
            (cfg_dir / "rules.toml").write_text(
                "poll_interval_seconds = 0.2\nrules = []\n",
                encoding="utf-8",
            )

            server = MockHerdrSocketServer(sock_path)
            server.panes = [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term_1",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": True,
                    "agent": "claude",
                    "agent_status": "idle",
                    "revision": 1,
                }
            ]
            server.start()

            paths = resolve_paths(
                plugin_root=REPO_ROOT,
                config_dir=cfg_dir,
                state_dir=state_dir,
                socket_path=sock_path,
            )

            try:
                started, _, _ = start_background_watcher(paths, ENTRYPOINT)
                self.assertTrue(started)

                now = datetime.now().astimezone()
                add_schedule(
                    paths.schedules_path,
                    paths.schedules_lock_path,
                    ManualSchedule(
                        id="sched-first",
                        pane_id="w1:p1",
                        terminal_id="term_1",
                        send="first msg",
                        send_mode="auto",
                        due_at=now + timedelta(milliseconds=250),
                        created_at=now,
                        reason="manual",
                    ),
                )
                # Write a second schedule shortly after so it overlaps with firing/removal of the first.
                time.sleep(0.1)
                add_schedule(
                    paths.schedules_path,
                    paths.schedules_lock_path,
                    ManualSchedule(
                        id="sched-second",
                        pane_id="w1:p1",
                        terminal_id="term_1",
                        send="second msg",
                        send_mode="auto",
                        due_at=now + timedelta(milliseconds=450),
                        created_at=now,
                        reason="manual",
                    ),
                )

                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and len(server.prompts) < 2:
                    time.sleep(0.05)

                self.assertEqual(
                    server.prompts,
                    [("w1:p1", "first msg"), ("w1:p1", "second msg")],
                )
            finally:
                stop_watcher(paths)
                server.close()

    # Bugs caught: 0, False positives: 0
    def test_cli_agent_targeting_stdin_no_enter_json_auto_start_and_bulk_cancel(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sock_path = base / "herdr.sock"
            cfg_dir = base / "cfg"
            state_dir = base / "state"
            cfg_dir.mkdir()
            (cfg_dir / "rules.toml").write_text(
                "poll_interval_seconds = 0.2\nrules = []\n",
                encoding="utf-8",
            )

            server = MockHerdrSocketServer(sock_path)
            server.panes = [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term_shell",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": False,
                    "agent": None,
                    "agent_status": "unknown",
                    "revision": 1,
                },
                {
                    "pane_id": "w1:p2",
                    "terminal_id": "term_rev",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": True,
                    "agent": "codex",
                    "agent_status": "idle",
                    "revision": 1,
                },
            ]
            server.agents = [
                {
                    "name": "reviewer",
                    "pane_id": "w1:p2",
                    "terminal_id": "term_rev",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": True,
                    "agent": "codex",
                    "agent_status": "idle",
                }
            ]
            server.start()

            env = {
                "HERDR_PLUGIN_ROOT": str(REPO_ROOT),
                "HERDR_PLUGIN_CONFIG_DIR": str(cfg_dir),
                "HERDR_PLUGIN_STATE_DIR": str(state_dir),
                "HERDR_SOCKET_PATH": str(sock_path),
                "HERDR_PANE_ID": "w1:p1",
                "HERDR_WORKSPACE_ID": "w1",
            }
            paths = resolve_paths(
                plugin_root=REPO_ROOT,
                config_dir=cfg_dir,
                state_dir=state_dir,
                socket_path=sock_path,
            )

            def _run_cli(argv: list[str], stdin_text: str | None = None) -> tuple[int, str, str]:
                out = io.StringIO()
                err = io.StringIO()
                with patch.dict(os.environ, env, clear=False):
                    if stdin_text is not None:
                        with (
                            patch("sys.stdin", io.StringIO(stdin_text)),
                            redirect_stdout(out),
                            redirect_stderr(err),
                        ):
                            rc = herdr_autocmd.main(argv)
                    else:
                        with redirect_stdout(out), redirect_stderr(err):
                            rc = herdr_autocmd.main(argv)
                return rc, out.getvalue(), err.getvalue()

            try:
                # 1. Schedule by --agent name with --json -> resolves pane, auto-starts watcher.
                rc, out, err = _run_cli(
                    ["schedule", "--in", "30m", "--agent", "reviewer", "--json", "Review PR"]
                )
                self.assertEqual(rc, 0, err)
                data = json.loads(out)
                self.assertEqual(data["schedule"]["pane_id"], "w1:p2")
                self.assertEqual(data["schedule"]["terminal_id"], "term_rev")
                self.assertEqual(data["schedule"]["target_label"], "reviewer")
                self.assertEqual(data["schedule"]["agent_kind"], "codex")
                self.assertTrue(data["watcher_running"])
                self.assertTrue(data["watcher_started"])
                self.assertTrue(is_watcher_running(paths)[0])

                # 2. Schedule via --stdin strips one trailing newline when Enter is enabled.
                rc, out, err = _run_cli(
                    ["schedule", "--in", "30m", "--target", "reviewer", "--stdin", "--json"],
                    stdin_text="Line 1\nLine 2\n",
                )
                self.assertEqual(rc, 0, err)
                data2 = json.loads(out)
                self.assertEqual(data2["schedule"]["send"], "Line 1\nLine 2")
                self.assertTrue(data2["schedule"]["press_enter"])

                # 3. --no-enter with --stdin preserves exact text; rejects --send-mode agent_prompt.
                rc, _, err = _run_cli(
                    [
                        "schedule",
                        "--in",
                        "30m",
                        "--pane",
                        "w1:p1",
                        "--no-enter",
                        "--send-mode",
                        "agent_prompt",
                        "--json",
                        "hello",
                    ]
                )
                self.assertEqual(rc, 2)
                self.assertIn("error", json.loads(err))

                rc, out, err = _run_cli(
                    ["schedule", "--in", "30m", "--pane", "w1:p1", "--no-enter", "--stdin", "--json"],
                    stdin_text="echo hi",
                )
                self.assertEqual(rc, 0, err)
                data3 = json.loads(out)
                self.assertFalse(data3["schedule"]["press_enter"])
                self.assertEqual(data3["schedule"]["agent_kind"], "")
                self.assertEqual(data3["schedule"]["send"], "echo hi")

                # 4. Filter schedules by agent name.
                rc, out, err = _run_cli(["schedules", "--pane", "reviewer", "--json"])
                self.assertEqual(rc, 0, err)
                filtered = json.loads(out)["schedules"]
                self.assertEqual(len(filtered), 2)

                # 5. Cancel by --pane agent name removes both reviewer schedules, keeping w1:p1.
                rc, out, err = _run_cli(["cancel", "--pane", "reviewer", "--json"])
                self.assertEqual(rc, 0, err)
                cancelled = json.loads(out)
                self.assertEqual(cancelled["count"], 2)

                # 6. Cancel --all clears remaining schedule.
                rc, out, err = _run_cli(["cancel", "--all", "--json"])
                self.assertEqual(rc, 0, err)
                self.assertEqual(json.loads(out)["count"], 1)
                self.assertEqual(
                    load_schedules(paths.schedules_path, paths.schedules_lock_path), []
                )

                # 7. open-scheduler rejects an unknown --pane target instead of passing raw typos to Herdr,
                # and respects Herdr's placement rules (overlay omits workspace_id/target_pane_id,
                # split/zoomed passes target_pane_id only, tab passes workspace_id only).
                rc, _, err = _run_cli(["open-scheduler", "--target", "nonexistent"])
                self.assertEqual(rc, 1)
                self.assertIn("not found", err)
                self.assertEqual(server.opened_plugin_panes, [])

                rc, out, err = _run_cli(["open-scheduler", "--target", "reviewer"])
                self.assertEqual(rc, 0, err)
                self.assertIn("w1:p99", out)
                self.assertEqual(len(server.opened_plugin_panes), 1)
                opened = server.opened_plugin_panes[0]
                self.assertEqual(opened["plugin_id"], "herdr-autocmd")
                self.assertEqual(opened["entrypoint"], "scheduler")
                self.assertEqual(opened["placement"], "overlay")
                self.assertNotIn("workspace_id", opened)
                self.assertNotIn("target_pane_id", opened)
                self.assertEqual(opened["env"]["HERDR_AUTOCMD_DEFAULT_PANE"], "w1:p2")

                rc, out, err = _run_cli(
                    ["open-scheduler", "--placement", "split", "--target", "reviewer"]
                )
                self.assertEqual(rc, 0, err)
                opened_split = server.opened_plugin_panes[1]
                self.assertEqual(opened_split["placement"], "split")
                self.assertNotIn("workspace_id", opened_split)
                self.assertEqual(opened_split["target_pane_id"], "w1:p2")

                rc, out, err = _run_cli(["open-scheduler", "--placement", "tab"])
                self.assertEqual(rc, 0, err)
                opened_tab = server.opened_plugin_panes[2]
                self.assertEqual(opened_tab["placement"], "tab")
                self.assertEqual(opened_tab["workspace_id"], "w1")
                self.assertNotIn("target_pane_id", opened_tab)
            finally:
                stop_watcher(paths)
                server.close()

    # Bugs caught: 0, False positives: 0
    def test_a_schedule_made_without_herdr_does_not_claim_to_know_the_pane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "HERDR_PLUGIN_ROOT": str(REPO_ROOT),
                "HERDR_PLUGIN_CONFIG_DIR": str(Path(tmp) / "cfg"),
                "HERDR_PLUGIN_STATE_DIR": str(Path(tmp) / "state"),
                "HERDR_SOCKET_PATH": str(Path(tmp) / "nobody-listens.sock"),
            }
            out = io.StringIO()
            with patch.dict(os.environ, env), redirect_stdout(out):
                code = herdr_autocmd.main(
                    ["schedule", "--in", "30m", "--pane", "w1:p1", "--json", "later"]
                )
            self.assertEqual(code, 0)
            self.assertIsNone(json.loads(out.getvalue())["schedule"]["agent_kind"])

    # Bugs caught: 0, False positives: 0
    def test_tui_controller_and_plugin_manifest(self) -> None:
        # Verify manifest parses cleanly and exposes the scheduler overlay pane and actions.
        manifest = tomllib.loads((REPO_ROOT / "herdr-plugin.toml").read_text(encoding="utf-8"))
        action_ids = {a["id"] for a in manifest.get("actions", [])}
        pane_ids = {p["id"] for p in manifest.get("panes", [])}
        self.assertIn("scheduler", action_ids)
        self.assertIn("schedules", action_ids)
        self.assertIn("scheduler", pane_ids)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sock_path = base / "herdr.sock"
            cfg_dir = base / "cfg"
            state_dir = base / "state"
            cfg_dir.mkdir()
            (cfg_dir / "rules.toml").write_text("rules = []\n", encoding="utf-8")

            server = MockHerdrSocketServer(sock_path)
            server.panes = [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term_a",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": False,
                    "agent": None,
                    "agent_status": "unknown",
                    "cwd": "/tmp/project",
                    "revision": 1,
                },
                {
                    "pane_id": "w1:p2",
                    "terminal_id": "term_b",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": True,
                    "agent": "claude",
                    "agent_status": "idle",
                    "cwd": "/tmp/repo",
                    "revision": 1,
                },
            ]
            server.agents = [
                {
                    "name": "builder",
                    "pane_id": "w1:p2",
                    "terminal_id": "term_b",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": True,
                    "agent": "claude",
                    "agent_status": "idle",
                }
            ]
            server.start()

            paths = resolve_paths(
                plugin_root=REPO_ROOT,
                config_dir=cfg_dir,
                state_dir=state_dir,
                socket_path=sock_path,
            )
            clock = FakeClock(datetime(2026, 12, 6, 12, 0, 0, tzinfo=LA_TZ))

            try:
                client = HerdrSocketClient(str(sock_path))
                resolved = resolve_target_pane(client, "builder")
                self.assertEqual(resolved.pane_id, "w1:p2")
                self.assertEqual(resolved.agent_name, "builder")

                ctrl = SchedulerController(
                    paths,
                    ENTRYPOINT,
                    default_pane_id="builder",
                    exclude_pane_id="w1:p99",
                    client=client,
                    now_fn=clock,
                )
                ctrl.refresh()
                self.assertEqual(len(ctrl.panes), 2)
                self.assertEqual(ctrl.selected_pane_idx, 1)
                self.assertEqual(ctrl.panes[1].agent_name, "builder")
                self.assertIn("@builder", format_pane_row(ctrl.panes[1], default_pane_id="w1:p2"))

                # Overlay self-exclusion filters out the overlay's own pane.
                ctrl_excl = SchedulerController(
                    paths,
                    ENTRYPOINT,
                    exclude_pane_id="w1:p2",
                    client=client,
                    now_fn=clock,
                )
                ctrl_excl.refresh()
                self.assertEqual([p.pane_id for p in ctrl_excl.panes], ["w1:p1"])

                due, preview = ctrl.preview_time("20m")
                self.assertEqual(due, clock() + timedelta(minutes=20))
                self.assertIn("fires at", preview)

                sched, _ = ctrl.create_schedule(
                    pane=ctrl.panes[1],
                    time_spec="20m",
                    text="run tests",
                    auto_start=False,
                )
                self.assertEqual(len(ctrl.schedules), 1)
                self.assertIn("@builder", format_schedule_row(sched))
                self.assertEqual(ctrl.schedules[0].agent_kind, "claude")

                removed = ctrl.cancel_schedule(sched.id)
                self.assertIsNotNone(removed)
                self.assertEqual(ctrl.schedules, [])

                # Verify remove_schedules helper with multiple criteria.
                add_schedule(paths.schedules_path, paths.schedules_lock_path, sched)
                self.assertEqual(
                    len(
                        remove_schedules(
                            paths.schedules_path,
                            paths.schedules_lock_path,
                            terminal_id="term_b",
                        )
                    ),
                    1,
                )
            finally:
                stop_watcher(paths)
                server.close()


if __name__ == "__main__":
    unittest.main()
