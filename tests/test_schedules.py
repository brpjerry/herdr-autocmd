"""Tests for arbitrary one-shot timed schedules (CLI store, engine, and daemon)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import time
import unittest
from zoneinfo import ZoneInfo

from autocmd.config import parse_config_text
from autocmd.daemon import (
    resolve_paths,
    start_background_watcher,
    stop_watcher,
)
from autocmd.engine import AutocmdEngine
from autocmd.schedules import (
    ManualSchedule,
    add_schedule,
    load_schedules,
    remove_schedule,
)
from autocmd.time_parser import parse_schedule_time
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


if __name__ == "__main__":
    unittest.main()
