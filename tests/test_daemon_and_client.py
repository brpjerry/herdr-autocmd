"""Integration tests for Unix socket client and background daemon lifecycle."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from autocmd.daemon import (
    is_watcher_running,
    resolve_paths,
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


if __name__ == "__main__":
    unittest.main()
