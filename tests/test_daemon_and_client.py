"""Integration tests for Unix socket client and background daemon lifecycle."""

from __future__ import annotations

from contextlib import redirect_stdout
import fcntl
import functools
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import herdr_autocmd
from autocmd.daemon import (
    RECONNECT_MAX_DELAY_SECONDS,
    RuntimePaths,
    _retry_delay,
    is_watcher_running,
    resolve_paths,
    run_daemon,
    start_background_watcher,
    stop_watcher,
)
from autocmd.herdr_client import HerdrApiError, HerdrConnectionError, HerdrSocketClient

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO_ROOT / "herdr_autocmd.py"


class MockHerdrSocketServer:
    """Minimal Unix socket server speaking Herdr's newline-delimited JSON protocol."""

    def __init__(self, socket_path: Path) -> None:
        self.socket_path = socket_path
        self.panes: list[dict] = []
        self.agents: list[dict] = []
        self.pane_text: dict[str, str] = {}
        self.prompts: list[tuple[str, str]] = []
        self.inputs: list[tuple[str, str, list[str]]] = []
        self.opened_plugin_panes: list[dict] = []
        self.notifications: list[dict] = []
        self.next_error: dict | None = None
        # How many of the next requests to read but never answer, like a stalled server.
        self.stall_requests = 0
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(socket_path))
        self._sock.listen(16)
        self._sock.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sock.close()
        self.socket_path.unlink(missing_ok=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                if not data:
                    continue
                if self.stall_requests > 0:
                    self.stall_requests -= 1
                    conn.settimeout(30.0)
                    conn.recv(1)  # Returns once the client gives up and closes.
                    continue
                req = json.loads(data.decode("utf-8"))
                resp = self._dispatch(req)
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def _dispatch(self, req: dict) -> dict:
        req_id = req.get("id", "")
        if self.next_error is not None:
            err = self.next_error
            self.next_error = None
            return {"id": req_id, "error": err}

        method = req.get("method")
        params = req.get("params", {})
        if method == "ping":
            return {"id": req_id, "result": {"type": "pong", "protocol": 22, "version": "0.9.5"}}
        if method == "pane.list":
            return {"id": req_id, "result": {"type": "pane_list", "panes": self.panes}}
        if method == "agent.list":
            return {"id": req_id, "result": {"type": "agent_list", "agents": self.agents}}
        if method == "agent.get":
            target = params.get("target")
            matched = next(
                (
                    a
                    for a in self.agents
                    if a.get("name") == target or a.get("pane_id") == target
                ),
                None,
            )
            if matched is None:
                return {
                    "id": req_id,
                    "error": {"code": "not_found", "message": f"agent {target!r} not found"},
                }
            return {"id": req_id, "result": {"type": "agent_info", "agent": matched}}
        if method == "plugin.pane.open":
            placement = params.get("placement") or "overlay"
            if placement in ("overlay", "popup") and (
                params.get("workspace_id") is not None
                or params.get("target_pane_id") is not None
                or params.get("direction") is not None
            ):
                return {
                    "id": req_id,
                    "error": {
                        "code": "invalid_params",
                        "message": "overlay and popup plugin panes target the active pane",
                    },
                }
            if placement in ("split", "zoomed") and params.get("workspace_id") is not None:
                return {
                    "id": req_id,
                    "error": {
                        "code": "invalid_params",
                        "message": "split and zoomed plugin panes target an existing pane; use target_pane_id",
                    },
                }
            if placement == "tab" and (
                params.get("target_pane_id") is not None
                or params.get("direction") is not None
            ):
                return {
                    "id": req_id,
                    "error": {
                        "code": "invalid_params",
                        "message": "tab plugin panes support workspace_id but not target_pane_id or direction",
                    },
                }
            self.opened_plugin_panes.append(params)
            return {
                "id": req_id,
                "result": {
                    "type": "plugin_pane_opened",
                    "plugin_pane": {
                        "plugin_id": params.get("plugin_id"),
                        "entrypoint": params.get("entrypoint"),
                        "pane": {"pane_id": "w1:p99", "terminal_id": "term_overlay"},
                    },
                },
            }
        if method == "pane.read":
            pane_id = params["pane_id"]
            return {
                "id": req_id,
                "result": {
                    "type": "pane_read",
                    "read": {
                        "pane_id": pane_id,
                        "workspace_id": "w1",
                        "tab_id": "w1:t1",
                        "source": params["source"],
                        "format": "text",
                        "text": self.pane_text.get(pane_id, ""),
                        "revision": 1,
                        "truncated": False,
                    },
                },
            }
        if method == "agent.prompt":
            self.prompts.append((params["target"], params["text"]))
            return {"id": req_id, "result": {"type": "agent_prompted", "agent": {}}}
        if method == "pane.send_input":
            self.inputs.append((params["pane_id"], params.get("text", ""), params.get("keys", [])))
            return {"id": req_id, "result": {"type": "ok"}}
        if method == "notification.show":
            self.notifications.append(params)
            return {"id": req_id, "result": {"type": "ok"}}
        return {
            "id": req_id,
            "error": {"code": "unknown_method", "message": f"unknown: {method}"},
        }


class DaemonAndClientTests(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_socket_client_roundtrip_and_api_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "herdr.sock"
            server = MockHerdrSocketServer(sock_path)
            server.panes = [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term1",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": True,
                    "agent": "claude",
                    "agent_status": "idle",
                    "revision": 7,
                }
            ]
            server.pane_text["w1:p1"] = "hello world"
            server.start()
            try:
                client = HerdrSocketClient(str(sock_path))
                self.assertEqual(client.ping()["type"], "pong")
                panes = client.list_panes()
                self.assertEqual(len(panes), 1)
                self.assertEqual(panes[0].pane_id, "w1:p1")
                self.assertEqual(panes[0].revision, 7)

                snap = client.read_pane("w1:p1", "recent_unwrapped", 20)
                self.assertEqual(snap.text, "hello world")

                client.prompt_agent("w1:p1", "continue")
                self.assertEqual(server.prompts, [("w1:p1", "continue")])

                client.send_pane_input("w1:p1", "echo hi")
                client.send_pane_input("w1:p1", "partial", press_enter=False)
                self.assertEqual(
                    server.inputs,
                    [
                        ("w1:p1", "echo hi", ["enter"]),
                        ("w1:p1", "partial", []),
                    ],
                )

                server.next_error = {"code": "agent_blocked", "message": "blocked"}
                with self.assertRaises(HerdrApiError) as ctx:
                    client.prompt_agent("w1:p1", "continue")
                self.assertEqual(ctx.exception.code, "agent_blocked")
            finally:
                server.close()

    # Bugs caught: 0, False positives: 0
    def test_socket_client_tells_unsent_requests_from_unanswered_ones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "herdr.sock"
            client = HerdrSocketClient(str(sock_path), timeout=0.2)
            with self.assertRaises(HerdrConnectionError) as ctx:
                client.prompt_agent("w1:p1", "continue")
            self.assertFalse(ctx.exception.request_sent)

            # A listener that never answers: the request goes out, then the client times out.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stalled:
                stalled.bind(str(sock_path))
                stalled.listen(1)
                with self.assertRaises(HerdrConnectionError) as ctx:
                    client.prompt_agent("w1:p1", "continue")
                self.assertTrue(ctx.exception.request_sent)

    # Bugs caught: 0, False positives: 0
    def test_background_watcher_single_instance_fires_and_exits_on_server_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sock_path = base / "herdr.sock"
            cfg_dir = base / "cfg"
            state_dir = base / "state"
            cfg_dir.mkdir()
            (cfg_dir / "rules.toml").write_text(
                """
                poll_interval_seconds = 0.2
                notify = true
                [[rules]]
                id = "test-continue"
                agents = ["claude"]
                substring = "TRIGGER_CONTINUE"
                timing = "immediate"
                send = "continue"
                """,
                encoding="utf-8",
            )

            server = MockHerdrSocketServer(sock_path)
            server.panes = [
                {
                    "pane_id": "w1:p1",
                    "terminal_id": "term1",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "focused": True,
                    "agent": "claude",
                    "agent_status": "idle",
                    "revision": 1,
                }
            ]
            server.pane_text["w1:p1"] = "Agent paused: TRIGGER_CONTINUE"
            server.start()

            paths = resolve_paths(
                plugin_root=REPO_ROOT,
                config_dir=cfg_dir,
                state_dir=state_dir,
                socket_path=sock_path,
            )

            try:
                started, pid, _ = start_background_watcher(paths, ENTRYPOINT)
                self.assertTrue(started)
                self.assertIsNotNone(pid)

                # Second start must recognize existing watcher (single-instance lock).
                started2, pid2, _ = start_background_watcher(paths, ENTRYPOINT)
                self.assertFalse(started2)
                self.assertEqual(pid2, pid)

                # Wait for watcher to detect TRIGGER_CONTINUE and send 'continue'.
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not server.prompts:
                    time.sleep(0.05)
                self.assertEqual(server.prompts, [("w1:p1", "continue")])

                # Stop mock Herdr server -> watcher should detect socket removal and exit cleanly!
                server.close()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    running, _ = is_watcher_running(paths)
                    if not running:
                        break
                    time.sleep(0.05)
                running, _ = is_watcher_running(paths)
                self.assertFalse(running)
            finally:
                stop_watcher(paths)
                if sock_path.exists():
                    server.close()


IDLE_TRIGGER_PANE = {
    "pane_id": "w1:p1",
    "terminal_id": "term1",
    "workspace_id": "w1",
    "tab_id": "w1:t1",
    "focused": True,
    "agent": "claude",
    "agent_status": "idle",
    "revision": 1,
}


def make_paths(base: Path, *, poll_interval: float) -> RuntimePaths:
    cfg_dir = base / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "rules.toml").write_text(
        f"""
        poll_interval_seconds = {poll_interval}
        [[rules]]
        id = "test-continue"
        agents = ["claude"]
        substring = "TRIGGER_CONTINUE"
        timing = "immediate"
        send = "continue"
        """,
        encoding="utf-8",
    )
    return resolve_paths(
        plugin_root=REPO_ROOT,
        config_dir=cfg_dir,
        state_dir=base / "state",
        socket_path=base / "herdr.sock",
    )


class WatcherLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def _run_in_process(self, paths: RuntimePaths, *, max_ticks: int) -> None:
        """Run the watcher loop here, with a client that gives up after 0.2 seconds."""
        for signum in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        impatient_client = functools.partial(HerdrSocketClient, timeout=0.2)
        with patch("autocmd.daemon.HerdrSocketClient", impatient_client):
            run_daemon(paths, max_ticks=max_ticks)

    def _cli(self, paths: RuntimePaths, *args: str) -> tuple[int, str]:
        env = {
            "HERDR_PLUGIN_ROOT": str(paths.plugin_root),
            "HERDR_PLUGIN_CONFIG_DIR": str(paths.config_dir),
            "HERDR_PLUGIN_STATE_DIR": str(paths.state_dir),
            "HERDR_SOCKET_PATH": str(paths.socket_path),
        }
        out = io.StringIO()
        with patch.dict(os.environ, env), redirect_stdout(out):
            code = herdr_autocmd.main(list(args))
        return code, out.getvalue()

    # Bugs caught: 0, False positives: 0
    def test_start_right_after_the_socket_was_replaced_moves_to_the_new_server(self) -> None:
        # A long poll interval keeps the old watcher from noticing the new socket by itself.
        paths = make_paths(self.base, poll_interval=30)
        old_server = MockHerdrSocketServer(paths.socket_path)
        old_server.start()
        self.addCleanup(old_server.close)
        started, old_pid, message = start_background_watcher(paths, ENTRYPOINT)
        self.addCleanup(stop_watcher, paths)
        self.assertTrue(started, message)

        new_server = MockHerdrSocketServer(self.base / "new.sock")
        new_server.panes = [IDLE_TRIGGER_PANE]
        new_server.pane_text["w1:p1"] = "TRIGGER_CONTINUE"
        new_server.start()
        self.addCleanup(new_server.close)
        os.replace(self.base / "new.sock", paths.socket_path)
        old_server.socket_path = self.base / "gone.sock"

        started, new_pid, message = start_background_watcher(paths, ENTRYPOINT)
        self.assertTrue(started, message)
        self.assertNotEqual(new_pid, old_pid)
        self.assertEqual(is_watcher_running(paths), (True, new_pid))

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not new_server.prompts:
            time.sleep(0.05)
        self.assertEqual(new_server.prompts, [("w1:p1", "continue")])

        # Now that a watcher serves this socket, another start leaves it alone.
        started, pid, _ = start_background_watcher(paths, ENTRYPOINT)
        self.assertEqual((started, pid), (False, new_pid))

    # Bugs caught: 0, False positives: 0
    def test_watcher_outlives_a_stalled_server(self) -> None:
        for stage in ("at startup", "while running"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                paths = make_paths(Path(tmp), poll_interval=0.2)
                server = MockHerdrSocketServer(paths.socket_path)
                server.panes = [IDLE_TRIGGER_PANE]
                server.start()
                try:
                    if stage == "at startup":
                        server.pane_text["w1:p1"] = "TRIGGER_CONTINUE"
                        server.stall_requests = 3
                    else:
                        # Let the ping and one full check through, then stall.
                        real_dispatch = server._dispatch

                        def stall_after_first_read(req: dict) -> dict:
                            if req["method"] == "pane.read" and not server.pane_text:
                                server.pane_text["w1:p1"] = "TRIGGER_CONTINUE"
                                server.panes = [{**IDLE_TRIGGER_PANE, "revision": 2}]
                                server.stall_requests = 3
                                return {
                                    "id": req["id"],
                                    "result": {
                                        "read": {"pane_id": "w1:p1", "text": "", "revision": 1}
                                    },
                                }
                            return real_dispatch(req)

                        server._dispatch = stall_after_first_read
                    self._run_in_process(paths, max_ticks=6)
                    self.assertEqual(server.prompts, [("w1:p1", "continue")])
                finally:
                    server.close()

    # Bugs caught: 0, False positives: 0
    def test_a_bad_edit_of_the_rules_keeps_the_previous_ones_and_shows_in_the_status(self) -> None:
        paths = make_paths(self.base, poll_interval=0.2)
        os.utime(paths.rules_path, (1, 1))  # The edit is noticed by a changed file time.
        server = MockHerdrSocketServer(paths.socket_path)
        server.panes = [IDLE_TRIGGER_PANE]
        server.start()
        self.addCleanup(server.close)
        real_dispatch = server._dispatch

        def edit_during_first_check(req: dict) -> dict:
            # The watcher read the good rules at its start. The trigger appears after the edit.
            if req["method"] == "pane.read" and not server.pane_text:
                server.pane_text["w1:p1"] = "TRIGGER_CONTINUE"
                server.panes = [{**IDLE_TRIGGER_PANE, "revision": 2}]
                with paths.rules_path.open("a", encoding="utf-8") as rules:
                    rules.write("cooldown_seconds = inf\n")
                return {
                    "id": req["id"],
                    "result": {"read": {"pane_id": "w1:p1", "text": "", "revision": 1}},
                }
            return real_dispatch(req)

        server._dispatch = edit_during_first_check
        self._run_in_process(paths, max_ticks=3)
        self.assertEqual(server.prompts, [("w1:p1", "continue")])
        code, status = self._cli(paths, "status")
        self.assertEqual(code, 0)
        self.assertIn("config error: rules[test-continue].cooldown_seconds must be", status)
        self.assertIn("Rules (1/1 enabled)", status)

    # Bugs caught: 0, False positives: 0
    def test_attempts_on_a_stalled_server_get_rarer_up_to_a_limit(self) -> None:
        delays = [_retry_delay(2.0, failures) for failures in range(1, 5000)]
        self.assertEqual(delays[:5], [2.0, 4.0, 8.0, 16.0, 30.0])
        self.assertEqual(delays, sorted(delays))
        self.assertEqual(delays[-1], RECONNECT_MAX_DELAY_SECONDS)
        # Never faster than a poll interval that is longer than the limit.
        self.assertEqual(_retry_delay(120.0, 1), 120.0)

    # Bugs caught: 0, False positives: 0
    def test_watcher_exits_when_nobody_listens_on_the_socket_any_more(self) -> None:
        # A killed server leaves its socket file behind.
        paths = make_paths(self.base, poll_interval=0.2)
        server = MockHerdrSocketServer(paths.socket_path)
        server.panes = [IDLE_TRIGGER_PANE]
        real_dispatch = server._dispatch

        def die_after_first_list(req: dict) -> dict:
            if req["method"] == "pane.list":
                server._stop.set()
                server._sock.close()
            return real_dispatch(req)

        server._dispatch = die_after_first_list
        server.start()
        started_at = time.monotonic()
        with (
            patch("autocmd.daemon.REFUSED_EXIT_SECONDS", 0.3),
            patch("autocmd.daemon.RECONNECT_MAX_DELAY_SECONDS", 0.4),
        ):
            self._run_in_process(paths, max_ticks=10)
        # It keeps trying for a while (a restart is quick), and then gives up by itself.
        self.assertGreaterEqual(time.monotonic() - started_at, 0.3)
        self.assertIn("appears to have stopped", paths.log_path.read_text(encoding="utf-8"))
        self.assertTrue(paths.socket_path.exists())
        self.assertEqual(is_watcher_running(paths), (False, None))

    # Bugs caught: 0, False positives: 0
    def test_watcher_starts_although_a_status_check_holds_the_lock_for_a_moment(self) -> None:
        paths = make_paths(self.base, poll_interval=0.2)
        server = MockHerdrSocketServer(paths.socket_path)
        server.panes = [IDLE_TRIGGER_PANE]
        server.pane_text["w1:p1"] = "TRIGGER_CONTINUE"
        server.start()
        self.addCleanup(server.close)
        paths.state_dir.mkdir()
        lock = paths.lock_path.open("a+")
        self.addCleanup(lock.close)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        release = threading.Timer(0.1, fcntl.flock, (lock.fileno(), fcntl.LOCK_UN))
        release.start()
        self.addCleanup(release.join)

        self._run_in_process(paths, max_ticks=1)
        self.assertEqual(server.prompts, [("w1:p1", "continue")])

    # Bugs caught: 0, False positives: 0
    def test_two_status_checks_at_once_do_not_look_like_a_watcher(self) -> None:
        paths = make_paths(self.base, poll_interval=0.2)
        paths.state_dir.mkdir()
        seen_during_check: list[tuple[bool, int | None]] = []
        real_flock = fcntl.flock

        def check_again_while_locked(fd: int, operation: int) -> None:
            real_flock(fd, operation)
            if operation != fcntl.LOCK_UN and not seen_during_check:
                seen_during_check.append((True, None))  # Only the outer check gets here.
                seen_during_check[0] = is_watcher_running(paths)

        paths.lock_path.touch()
        with patch("autocmd.daemon.fcntl.flock", check_again_while_locked):
            self.assertEqual(is_watcher_running(paths), (False, None))
        self.assertEqual(seen_during_check, [(False, None)])

    # Bugs caught: 0, False positives: 0
    def test_restart_replaces_the_watcher(self) -> None:
        paths = make_paths(self.base, poll_interval=0.2)
        server = MockHerdrSocketServer(paths.socket_path)
        server.start()
        self.addCleanup(server.close)
        self.addCleanup(stop_watcher, paths)
        started, old_pid, message = start_background_watcher(paths, ENTRYPOINT)
        self.assertTrue(started, message)

        code, output = self._cli(paths, "restart")
        self.assertEqual(code, 0, output)
        running, new_pid = is_watcher_running(paths)
        self.assertTrue(running)
        self.assertNotEqual(new_pid, old_pid)

    # Bugs caught: 0, False positives: 0
    def test_restart_fails_if_the_old_watcher_does_not_stop(self) -> None:
        paths = make_paths(self.base, poll_interval=0.2)
        server = MockHerdrSocketServer(paths.socket_path)
        server.start()
        self.addCleanup(server.close)

        # Stands in for a stuck watcher: it holds the lock and ignores SIGTERM.
        paths.state_dir.mkdir()
        lock = paths.lock_path.open("a+")
        self.addCleanup(lock.close)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        stuck = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
                "print('ready', flush=True); time.sleep(60)",
            ],
            stdout=subprocess.PIPE,
        )
        self.addCleanup(stuck.wait)
        self.addCleanup(stuck.kill)
        self.addCleanup(stuck.stdout.close)
        stuck.stdout.readline()
        ident = os.stat(paths.socket_path)
        paths.pid_path.write_text(
            json.dumps(
                {"pid": stuck.pid, "socket_dev": ident.st_dev, "socket_ino": ident.st_ino}
            ),
            encoding="utf-8",
        )

        impatient_stop = functools.partial(stop_watcher, timeout_seconds=0.3)
        with patch("herdr_autocmd.stop_watcher", impatient_stop):
            code, output = self._cli(paths, "restart")
        self.assertNotEqual(code, 0, output)
        self.assertIn("still", output)


if __name__ == "__main__":
    unittest.main()
