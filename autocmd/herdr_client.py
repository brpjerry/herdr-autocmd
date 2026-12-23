"""Direct Unix-socket JSON client for the local Herdr server API."""

from __future__ import annotations

from dataclasses import dataclass
import json
import socket
from typing import Any, Protocol


class HerdrConnectionError(RuntimeError):
    """Raised when the local Herdr API socket cannot be reached or gives no usable answer.

    request_sent is True when the whole request went out before the failure, so Herdr may
    have acted on it even though no answer arrived.
    """

    def __init__(self, message: str, *, request_sent: bool = False) -> None:
        super().__init__(message)
        self.request_sent = request_sent


class HerdrApiError(RuntimeError):
    """Raised when the Herdr server returns a structured JSON error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _agent_kind(agent: str | None, display_agent: str | None) -> str:
    """The kind of agent in a pane, such as "claude", or "" for a pane without one."""
    return (agent or display_agent or "").strip().lower()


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
    title: str | None = None
    cwd: str | None = None
    focused: bool = False
    agent_name: str | None = None

    @property
    def agent_kind(self) -> str:
        return _agent_kind(self.agent, self.display_agent)


@dataclass(frozen=True)
class AgentSnapshot:
    name: str | None
    pane_id: str
    terminal_id: str
    workspace_id: str
    tab_id: str
    agent: str | None
    display_agent: str | None
    agent_status: str
    focused: bool = False


@dataclass(frozen=True)
class ResolvedTarget:
    pane_id: str
    terminal_id: str | None
    agent_kind: str
    agent_name: str | None = None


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
    def send_pane_input(
        self, pane_id: str, text: str, *, press_enter: bool = True
    ) -> dict[str, Any]: ...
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

        request_sent = False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout)
                sock.connect(self.socket_path)
                sock.sendall(encoded)
                request_sent = True
                response_line = self._read_line(sock)
        except OSError as exc:
            raise HerdrConnectionError(
                f"failed to communicate with Herdr socket {self.socket_path}: {exc}",
                request_sent=request_sent,
            ) from exc

        if not response_line:
            raise HerdrConnectionError(
                f"Herdr socket {self.socket_path} closed without a response",
                request_sent=True,
            )

        try:
            response = json.loads(response_line)
        except json.JSONDecodeError as exc:
            raise HerdrConnectionError(
                f"invalid JSON response from Herdr: {exc}", request_sent=True
            ) from exc

        if "error" in response:
            err = response["error"]
            raise HerdrApiError(
                str(err.get("code", "unknown_error")),
                str(err.get("message", "unknown error")),
            )

        result = response.get("result")
        if not isinstance(result, dict):
            raise HerdrConnectionError(
                "unexpected Herdr response without result object", request_sent=True
            )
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
            title = (
                item.get("title")
                or item.get("terminal_title_stripped")
                or item.get("terminal_title")
            )
            cwd = item.get("foreground_cwd") or item.get("cwd")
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
                    title=str(title) if title else None,
                    cwd=str(cwd) if cwd else None,
                    focused=bool(item.get("focused", False)),
                )
            )
        return panes

    @staticmethod
    def _parse_agent(item: dict[str, Any]) -> AgentSnapshot:
        raw_name = item.get("name")
        return AgentSnapshot(
            name=str(raw_name).strip() if isinstance(raw_name, str) and raw_name.strip() else None,
            pane_id=str(item["pane_id"]),
            terminal_id=str(item["terminal_id"]),
            workspace_id=str(item["workspace_id"]),
            tab_id=str(item["tab_id"]),
            agent=item.get("agent"),
            display_agent=item.get("display_agent"),
            agent_status=str(item.get("agent_status", "unknown")),
            focused=bool(item.get("focused", False)),
        )

    def list_agents(self) -> list[AgentSnapshot]:
        result = self.request("agent.list", {})
        raw_agents = result.get("agents", [])
        return [self._parse_agent(item) for item in raw_agents if isinstance(item, dict)]

    def get_agent(self, target: str) -> AgentSnapshot:
        result = self.request("agent.get", {"target": target})
        agent = result.get("agent")
        if not isinstance(agent, dict):
            raise HerdrConnectionError("unexpected agent.get response without agent object")
        return self._parse_agent(agent)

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

    def send_pane_input(
        self, pane_id: str, text: str, *, press_enter: bool = True
    ) -> dict[str, Any]:
        if not press_enter and not text:
            raise ValueError("text cannot be empty when press_enter is False")
        params: dict[str, Any] = {
            "pane_id": pane_id,
        }
        if press_enter:
            params["keys"] = ["enter"]
        if text:
            params["text"] = text
        return self.request("pane.send_input", params)

    def open_plugin_pane(
        self,
        plugin_id: str,
        entrypoint: str,
        *,
        placement: str = "overlay",
        focus: bool = True,
        workspace_id: str | None = None,
        target_pane_id: str | None = None,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "plugin_id": plugin_id,
            "entrypoint": entrypoint,
            "placement": placement,
            "focus": focus,
        }
        if workspace_id:
            params["workspace_id"] = workspace_id
        if target_pane_id:
            params["target_pane_id"] = target_pane_id
        if env:
            params["env"] = env
        return self.request("plugin.pane.open", params)

    def show_notification(self, title: str, body: str | None = None) -> None:
        params: dict[str, Any] = {"title": title}
        if body:
            params["body"] = body
        try:
            self.request("notification.show", params)
        except (HerdrConnectionError, HerdrApiError):
            # Notifications are best-effort and must never interrupt rule execution.
            pass


def list_enriched_panes(client: HerdrSocketClient) -> list[PaneSnapshot]:
    """Return live panes enriched with any assigned live agent names."""
    panes = client.list_panes()
    try:
        agents = client.list_agents()
    except HerdrApiError:
        return panes

    names_by_term: dict[str, str] = {}
    names_by_pane: dict[str, str] = {}
    for agent in agents:
        if agent.name:
            names_by_term[agent.terminal_id] = agent.name
            names_by_pane[agent.pane_id] = agent.name

    enriched: list[PaneSnapshot] = []
    for pane in panes:
        agent_name = (
            pane.agent_name
            or names_by_term.get(pane.terminal_id)
            or names_by_pane.get(pane.pane_id)
        )
        if agent_name != pane.agent_name:
            enriched.append(
                PaneSnapshot(
                    pane_id=pane.pane_id,
                    terminal_id=pane.terminal_id,
                    workspace_id=pane.workspace_id,
                    tab_id=pane.tab_id,
                    agent=pane.agent,
                    display_agent=pane.display_agent,
                    agent_status=pane.agent_status,
                    revision=pane.revision,
                    label=pane.label,
                    title=pane.title,
                    cwd=pane.cwd,
                    focused=pane.focused,
                    agent_name=agent_name,
                )
            )
        else:
            enriched.append(pane)
    return enriched


def resolve_target_pane(
    client: HerdrSocketClient, target: str, *, agent_only: bool = False
) -> ResolvedTarget:
    """Resolve a pane ID or live Herdr agent name to a live pane target."""
    cleaned = target.strip()
    if not cleaned:
        raise LookupError("target pane or agent name cannot be empty.")

    if not agent_only:
        panes = client.list_panes()
        matched_pane = next((p for p in panes if p.pane_id == cleaned), None)
        if matched_pane is not None:
            return ResolvedTarget(
                pane_id=matched_pane.pane_id,
                terminal_id=matched_pane.terminal_id,
                agent_kind=matched_pane.agent_kind,
                agent_name=matched_pane.agent_name,
            )

    try:
        agents = client.list_agents()
    except HerdrApiError:
        agents = []

    matched_agent = next((a for a in agents if a.name == cleaned), None)
    if matched_agent is not None:
        return ResolvedTarget(
            pane_id=matched_agent.pane_id,
            terminal_id=matched_agent.terminal_id,
            agent_kind=_agent_kind(matched_agent.agent, matched_agent.display_agent),
            agent_name=matched_agent.name,
        )

    if agent_only:
        raise LookupError(f"live agent '{cleaned}' not found in running Herdr session.")
    raise LookupError(f"pane or live agent '{cleaned}' not found in running Herdr session.")
