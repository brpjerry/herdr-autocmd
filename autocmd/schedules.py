"""Persistent one-shot manual schedules stored per Herdr socket."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
from typing import Any, Callable
import uuid

from .config import VALID_SEND_MODES
from .time_parser import format_local_datetime


@dataclass(frozen=True)
class ManualSchedule:
    id: str
    pane_id: str
    terminal_id: str | None
    send: str
    send_mode: str
    due_at: datetime
    created_at: datetime
    only_when_idle: bool = True
    press_enter: bool = True
    reason: str = ""
    target_label: str | None = None
    # The kind of agent the pane showed, such as "claude", or "" for a shell. None if that is not
    # known: the schedule was made by an older version or while Herdr was not reachable.
    agent_kind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "pane_id": self.pane_id,
            "terminal_id": self.terminal_id,
            "send": self.send,
            "send_mode": self.send_mode,
            "due_at_ts": self.due_at.timestamp(),
            "due_at": format_local_datetime(self.due_at),
            "created_at_ts": self.created_at.timestamp(),
            "created_at": format_local_datetime(self.created_at),
            "only_when_idle": self.only_when_idle,
            "press_enter": self.press_enter,
            "reason": self.reason,
            "target_label": self.target_label,
            "agent_kind": self.agent_kind,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ManualSchedule | None:
        try:
            sched_id = str(raw["id"]).strip()
            pane_id = str(raw["pane_id"]).strip()
            if not sched_id or not pane_id:
                return None
            terminal_id = raw.get("terminal_id")
            if terminal_id is not None:
                terminal_id = str(terminal_id).strip() or None
            send = str(raw["send"])
            send_mode = str(raw.get("send_mode", "auto"))
            if send_mode not in VALID_SEND_MODES:
                send_mode = "auto"
            due_at = datetime.fromtimestamp(float(raw["due_at_ts"])).astimezone()
            created_at = datetime.fromtimestamp(
                float(raw.get("created_at_ts", raw["due_at_ts"]))
            ).astimezone()
            only_when_idle = bool(raw.get("only_when_idle", True))
            press_enter = bool(raw.get("press_enter", True))
            reason = str(raw.get("reason", ""))
            raw_label = raw.get("target_label")
            target_label = (
                str(raw_label).strip() or None if raw_label is not None else None
            )
            raw_kind = raw.get("agent_kind")
            return cls(
                id=sched_id,
                pane_id=pane_id,
                terminal_id=terminal_id,
                send=send,
                send_mode=send_mode,
                due_at=due_at,
                created_at=created_at,
                only_when_idle=only_when_idle,
                press_enter=press_enter,
                reason=reason,
                target_label=target_label,
                agent_kind=str(raw_kind) if raw_kind is not None else None,
            )
        except (KeyError, TypeError, ValueError):
            return None


def new_schedule_id() -> str:
    return f"sched-{uuid.uuid4().hex[:8]}"


def _read_schedules_unlocked(path: Path) -> list[ManualSchedule]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = raw.get("schedules", []) if isinstance(raw, dict) else []
    if not isinstance(items, list):
        return []
    schedules: list[ManualSchedule] = []
    for item in items:
        if isinstance(item, dict):
            parsed = ManualSchedule.from_dict(item)
            if parsed is not None:
                schedules.append(parsed)
    return schedules


def _write_schedules_unlocked(path: Path, schedules: list[ManualSchedule]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    payload = {"schedules": [s.to_dict() for s in schedules]}
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _with_lock(lock_path: Path, fn: Callable[[], Any]) -> Any:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def load_schedules(path: Path, lock_path: Path) -> list[ManualSchedule]:
    return _with_lock(lock_path, lambda: _read_schedules_unlocked(path))


def add_schedule(
    path: Path, lock_path: Path, schedule: ManualSchedule
) -> ManualSchedule:
    def _add() -> ManualSchedule:
        schedules = _read_schedules_unlocked(path)
        schedules = [s for s in schedules if s.id != schedule.id]
        schedules.append(schedule)
        schedules.sort(key=lambda s: s.due_at)
        _write_schedules_unlocked(path, schedules)
        return schedule

    return _with_lock(lock_path, _add)


def format_schedule_target(pane_id: str, target_label: str | None = None) -> str:
    """Format a schedule target pane ID with optional live agent label."""
    if target_label:
        return f"{pane_id} (@{target_label})"
    return pane_id


def format_schedule_flags(
    *,
    press_enter: bool = True,
    only_when_idle: bool = True,
    send_mode: str = "auto",
) -> str:
    """Format non-default delivery flags as a compact bracketed suffix."""
    flags: list[str] = []
    if not press_enter:
        flags.append("no-enter")
    if not only_when_idle:
        flags.append("force")
    if send_mode != "auto":
        flags.append(send_mode)
    return f" [{','.join(flags)}]" if flags else ""


def schedule_matches_target(
    sched: ManualSchedule,
    *,
    pane_id: str | None = None,
    terminal_id: str | None = None,
    target_label: str | None = None,
) -> bool:
    """Return True if a manual schedule matches the given pane/agent filter."""
    if terminal_id is not None and sched.terminal_id is not None:
        return sched.terminal_id == terminal_id
    if pane_id is not None and sched.pane_id == pane_id:
        return True
    if target_label is not None and sched.target_label == target_label:
        return True
    return False


def remove_schedules(
    path: Path,
    lock_path: Path,
    *,
    schedule_id: str | None = None,
    pane_id: str | None = None,
    terminal_id: str | None = None,
    target_label: str | None = None,
    remove_all: bool = False,
) -> list[ManualSchedule]:
    def _matches(s: ManualSchedule) -> bool:
        if remove_all:
            return True
        if schedule_id is not None:
            return s.id == schedule_id
        return schedule_matches_target(
            s,
            pane_id=pane_id,
            terminal_id=terminal_id,
            target_label=target_label,
        )

    def _remove() -> list[ManualSchedule]:
        schedules = _read_schedules_unlocked(path)
        removed: list[ManualSchedule] = []
        kept: list[ManualSchedule] = []
        for s in schedules:
            if _matches(s):
                removed.append(s)
            else:
                kept.append(s)
        if removed:
            _write_schedules_unlocked(path, kept)
        return removed

    return _with_lock(lock_path, _remove)


def remove_schedule(
    path: Path, lock_path: Path, schedule_id: str
) -> ManualSchedule | None:
    removed = remove_schedules(path, lock_path, schedule_id=schedule_id)
    return removed[0] if removed else None
