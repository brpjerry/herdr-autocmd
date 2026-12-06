"""Direct Unix-socket JSON client for the local Herdr server API."""

from __future__ import annotations

from dataclasses import dataclass
import json
import socket
from typing import Any, Protocol


class HerdrConnectionError(RuntimeError):
    """Raised when the local Herdr API socket cannot be reached."""


class HerdrApiError(RuntimeError):
    """Raised when the Herdr server returns a structured JSON error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PaneSnapshot:
    pane_id: str
    terminal_id: str
    workspace_id: str
    tab_id: str
    agent: str | None
    display_agent: str | None
    agent_status: str
    revision: int
    label: str | None = None


@dataclass(frozen=True)
class PaneReadSnapshot:
    pane_id: str
    text: str
    revision: int
    source: str


class HerdrClientProtocol(Protocol):
    def ping(self) -> dict[str, Any]: ...
    def list_panes(self) -> list[PaneSnapshot]: ...
    def read_pane(self, pane_id: str, source: str, lines: int) -> PaneReadSnapshot: ...
    def prompt_agent(self, pane_id: str, text: str) -> dict[str, Any]: ...
    def send_pane_input(self, pane_id: str, text: str) -> dict[str, Any]: ...
    def show_notification(self, title: str, body: str | None = None) -> None: ...


class HerdrSocketClient:
    """Minimal newline-delimited JSON client for Herdr's local Unix socket."""

    def __init__(self, socket_path: str, timeout: float = 5.0) -> None:
        self.socket_path = socket_path
        self.timeout = timeout
        self._req_counter = 0

    def _next_id(self) -> str:
        self._req_counter += 1
        return f"herdr-autocmd:{self._req_counter}"

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = self._next_id()
        payload: dict[str, Any] = {
            "id": req_id,
            "method": method,
            "params": params if params is not None else {},
        }
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")

        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout)
                sock.connect(self.socket_path)
                sock.sendall(encoded)
                response_line = self._read_line(sock)
        except OSError as exc:
            raise HerdrConnectionError(
                f"failed to communicate with Herdr socket {self.socket_path}: {exc}"
            ) from exc

        if not response_line:
            raise HerdrConnectionError(
                f"Herdr socket {self.socket_path} closed without a response"
            )

        try:
            response = json.loads(response_line)
        except json.JSONDecodeError as exc:
            raise HerdrConnectionError(
                f"invalid JSON response from Herdr: {exc}"
            ) from exc

        if "error" in response:
            err = response["error"]
            raise HerdrApiError(
                str(err.get("code", "unknown_error")),
                str(err.get("message", "unknown error")),
            )

        result = response.get("result")
        if not isinstance(result, dict):
            raise HerdrConnectionError("unexpected Herdr response without result object")
        return result

    @staticmethod
    def _read_line(sock: socket.socket) -> str:
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            nl_idx = data.find(b"\n")
            if nl_idx != -1:
                chunks.append(data[:nl_idx])
                break
            chunks.append(data)
        return b"".join(chunks).decode("utf-8", errors="replace").strip()

    def ping(self) -> dict[str, Any]:
        return self.request("ping", {})

    def list_panes(self) -> list[PaneSnapshot]:
        result = self.request("pane.list", {})
        raw_panes = result.get("panes", [])
        panes: list[PaneSnapshot] = []
        for item in raw_panes:
            panes.append(
                PaneSnapshot(
                    pane_id=str(item["pane_id"]),
                    terminal_id=str(item["terminal_id"]),
                    workspace_id=str(item["workspace_id"]),
                    tab_id=str(item["tab_id"]),
                    agent=item.get("agent"),
                    display_agent=item.get("display_agent"),
                    agent_status=str(item.get("agent_status", "unknown")),
                    revision=int(item.get("revision", 0)),
                    label=item.get("label"),
                )
            )
        return panes

    def read_pane(self, pane_id: str, source: str, lines: int) -> PaneReadSnapshot:
        result = self.request(
            "pane.read",
            {
                "pane_id": pane_id,
                "source": source,
                "lines": lines,
                "format": "text",
                "strip_ansi": True,
            },
        )
        read = result["read"]
        return PaneReadSnapshot(
            pane_id=str(read["pane_id"]),
            text=str(read.get("text", "")),
            revision=int(read.get("revision", 0)),
            source=str(read.get("source", source)),
        )

    def prompt_agent(self, pane_id: str, text: str) -> dict[str, Any]:
        return self.request(
            "agent.prompt",
            {
                "target": pane_id,
                "text": text,
            },
        )

    def send_pane_input(self, pane_id: str, text: str) -> dict[str, Any]:
        params: dict[str, Any] = {
            "pane_id": pane_id,
            "keys": ["enter"],
        }
        if text:
            params["text"] = text
        return self.request("pane.send_input", params)

    def show_notification(self, title: str, body: str | None = None) -> None:
        params: dict[str, Any] = {"title": title}
        if body:
            params["body"] = body
        try:
            self.request("notification.show", params)
        except (HerdrConnectionError, HerdrApiError):
            # Notifications are best-effort and must never interrupt rule execution.
            pass
