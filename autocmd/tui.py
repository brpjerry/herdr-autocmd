"""Interactive terminal UI for scheduling input into Herdr panes."""

from __future__ import annotations

try:
    import curses
except ImportError:  # pragma: no cover - depends on Python build without _curses
    curses = None  # type: ignore[assignment]
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable

from .config import VALID_SEND_MODES
from .daemon import RuntimePaths, is_watcher_running, start_background_watcher
from .herdr_client import (
    HerdrConnectionError,
    HerdrSocketClient,
    PaneSnapshot,
    list_enriched_panes,
)
from .schedules import (
    ManualSchedule,
    add_schedule,
    format_schedule_flags,
    format_schedule_target,
    load_schedules,
    new_schedule_id,
    remove_schedule,
    remove_schedules,
)
from .time_parser import format_local_datetime, parse_flexible_schedule_time

SEND_MODE_ORDER = ("auto", "agent_prompt", "pane_input")


def _single_line_preview(text: str, max_len: int = 40) -> str:
    collapsed = text.replace("\r\n", "\\n").replace("\n", "\\n").replace("\t", " ")
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max(1, max_len - 1)] + "…"


def format_pane_row(
    pane: PaneSnapshot, *, default_pane_id: str | None = None
) -> str:
    """Format a live pane entry for display in the interactive picker."""
    marker = "*" if default_pane_id and pane.pane_id == default_pane_id else " "
    identity_parts: list[str] = []
    if pane.agent_name:
        identity_parts.append(f"@{pane.agent_name}")
    agent_kind = pane.display_agent or pane.agent or "shell"
    identity_parts.append(agent_kind)
    identity = " ".join(identity_parts)

    status = pane.agent_status if pane.agent else "shell"
    context = pane.label or pane.title or (Path(pane.cwd).name if pane.cwd else "")
    if context:
        context = _single_line_preview(context, max_len=44)
        return f"{marker} {pane.pane_id:<8} [{identity:<18}] ({status:<7})  {context}"
    return f"{marker} {pane.pane_id:<8} [{identity:<18}] ({status:<7})"


def format_schedule_row(sched: ManualSchedule) -> str:
    """Format a pending manual schedule row for display."""
    target = format_schedule_target(sched.pane_id, sched.target_label)
    flag_str = format_schedule_flags(
        press_enter=sched.press_enter,
        only_when_idle=sched.only_when_idle,
        send_mode=sched.send_mode,
    )
    preview = _single_line_preview(sched.send, max_len=36)
    return f"  {sched.id}  {target:<16}  {format_local_datetime(sched.due_at)}{flag_str}  {preview!r}"


class SchedulerController:
    """Stateful controller backing the interactive scheduler UI (testable without a TTY)."""

    def __init__(
        self,
        paths: RuntimePaths,
        entrypoint_path: Path,
        *,
        default_pane_id: str | None = None,
        exclude_pane_id: str | None = None,
        client: HerdrSocketClient | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.paths = paths
        self.entrypoint_path = entrypoint_path
        self.default_pane_id = default_pane_id
        self.exclude_pane_id = exclude_pane_id
        self.client = client or HerdrSocketClient(str(paths.socket_path))
        self._now_fn = now_fn or (lambda: datetime.now().astimezone())
        self.panes: list[PaneSnapshot] = []
        self.schedules: list[ManualSchedule] = []
        self.watcher_running: bool = False
        self.watcher_pid: int | None = None
        self.connection_error: str | None = None
        self.selected_pane_idx: int = 0
        self.selected_sched_idx: int = 0

    def now(self) -> datetime:
        current = self._now_fn()
        if current.tzinfo is None:
            current = current.astimezone()
        return current

    def refresh(self) -> None:
        previous_pane_id = (
            self.panes[self.selected_pane_idx].pane_id
            if 0 <= self.selected_pane_idx < len(self.panes)
            else None
        )
        previous_sched_id = (
            self.schedules[self.selected_sched_idx].id
            if 0 <= self.selected_sched_idx < len(self.schedules)
            else None
        )

        self.connection_error = None
        try:
            all_panes = list_enriched_panes(self.client)
            if self.exclude_pane_id:
                self.panes = [p for p in all_panes if p.pane_id != self.exclude_pane_id]
            else:
                self.panes = all_panes
        except HerdrConnectionError as exc:
            self.panes = []
            self.connection_error = str(exc)

        self.schedules = load_schedules(
            self.paths.schedules_path, self.paths.schedules_lock_path
        )
        self.watcher_running, self.watcher_pid = is_watcher_running(self.paths)

        # Preserve or initialize pane selection (preferring default_pane_id, then focused pane).
        preferred_pane_id = previous_pane_id or self.default_pane_id
        if self.panes:
            idx = next(
                (
                    i
                    for i, p in enumerate(self.panes)
                    if preferred_pane_id
                    and (p.pane_id == preferred_pane_id or p.agent_name == preferred_pane_id)
                ),
                None,
            )
            if idx is None:
                idx = next((i for i, p in enumerate(self.panes) if p.focused), 0)
            self.selected_pane_idx = idx
        else:
            self.selected_pane_idx = 0

        if self.schedules:
            s_idx = next(
                (i for i, s in enumerate(self.schedules) if s.id == previous_sched_id),
                min(self.selected_sched_idx, len(self.schedules) - 1),
            )
            self.selected_sched_idx = max(0, s_idx)
        else:
            self.selected_sched_idx = 0

    def preview_time(self, time_spec: str) -> tuple[datetime | None, str]:
        cleaned = time_spec.strip()
        if not cleaned:
            return None, "enter e.g. '15m', '2h10m', '3:52am', or 'tomorrow 9am'"
        try:
            parsed = parse_flexible_schedule_time(cleaned, now=self.now())
        except ValueError as exc:
            return None, str(exc)
        return parsed.target_time, f"fires at {format_local_datetime(parsed.target_time)} ({parsed.raw_match})"

    def create_schedule(
        self,
        *,
        pane: PaneSnapshot,
        time_spec: str,
        text: str,
        send_mode: str = "auto",
        press_enter: bool = True,
        force: bool = False,
        auto_start: bool = True,
    ) -> tuple[ManualSchedule, bool]:
        if send_mode not in VALID_SEND_MODES:
            raise ValueError(f"invalid send mode: {send_mode!r}")
        if not press_enter and send_mode == "agent_prompt":
            raise ValueError("cannot disable Enter when send mode is agent_prompt")
        if not text and (send_mode == "agent_prompt" or not press_enter):
            raise ValueError("text cannot be empty for the selected send options")

        current = self.now()
        parsed = parse_flexible_schedule_time(time_spec, now=current)
        sched = ManualSchedule(
            id=new_schedule_id(),
            pane_id=pane.pane_id,
            terminal_id=pane.terminal_id,
            send=text,
            send_mode=send_mode,
            due_at=parsed.target_time,
            created_at=current,
            only_when_idle=not force,
            press_enter=press_enter,
            reason=f"manual ({parsed.raw_match})",
            target_label=pane.agent_name,
            agent_kind=pane.agent_kind,
        )
        add_schedule(self.paths.schedules_path, self.paths.schedules_lock_path, sched)

        watcher_started = False
        running, _ = is_watcher_running(self.paths)
        if not running and auto_start and self.connection_error is None:
            started, _, _ = start_background_watcher(self.paths, self.entrypoint_path)
            watcher_started = started

        self.refresh()
        return sched, watcher_started

    def cancel_schedule(self, schedule_id: str) -> ManualSchedule | None:
        removed = remove_schedule(
            self.paths.schedules_path, self.paths.schedules_lock_path, schedule_id
        )
        self.refresh()
        return removed

    def cancel_all(self) -> list[ManualSchedule]:
        removed = remove_schedules(
            self.paths.schedules_path, self.paths.schedules_lock_path, remove_all=True
        )
        self.refresh()
        return removed


def _safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    max_y, max_x = win.getmaxyx()
    if y < 0 or y >= max_y or x >= max_x - 1:
        return
    clipped = text[: max(0, max_x - x - 1)]
    if not clipped:
        return
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def _run_new_schedule_form(
    stdscr: Any, controller: SchedulerController, pane: PaneSnapshot
) -> str | None:
    """Interactive curses form to schedule text into `pane`. Returns status message or None."""
    stdscr.timeout(-1)
    fields = ["when", "text", "send_mode", "press_enter", "wait_idle", "submit"]
    focus_idx = 0
    when_buf = "15m"
    text_buf = ""
    mode_idx = 0
    press_enter = True
    wait_idle = True
    error_msg: str | None = None

    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()
        target_desc = format_schedule_target(pane.pane_id, pane.agent_name)
        kind = pane.display_agent or pane.agent or "shell"
        _safe_addstr(
            stdscr,
            0,
            1,
            f"New Scheduled Input -> {target_desc} [{kind} / {pane.agent_status}]",
            curses.A_BOLD,
        )
        _safe_addstr(stdscr, 1, 1, "-" * max(1, max_x - 2))

        send_mode = SEND_MODE_ORDER[mode_idx]
        _, preview_msg = controller.preview_time(when_buf)

        rows: list[tuple[int, str, str]] = [
            (3, "When (--in / --at):", when_buf),
            (6, "Text to send:", text_buf),
            (8, "Send mode:", f"< {send_mode} >"),
            (9, "Press Enter:", f"< {'yes' if press_enter else 'no (raw pane_input)'} >"),
            (10, "Wait if busy/blocked:", f"< {'yes' if wait_idle else 'no (--force)'} >"),
            (12, "", "[ Schedule ]  (Ctrl+S to submit, Esc to cancel)"),
        ]

        for idx, (row_y, label, val) in enumerate(rows):
            is_focused = idx == focus_idx
            attr = curses.A_REVERSE if is_focused else curses.A_NORMAL
            if label:
                _safe_addstr(stdscr, row_y, 2, f"{label:<22}", curses.A_BOLD if is_focused else 0)
                display_val = val + ("_" if is_focused and idx in (0, 1) else "")
                _safe_addstr(stdscr, row_y, 25, display_val, attr)
            else:
                _safe_addstr(stdscr, row_y, 2, val, curses.A_BOLD | attr)

        _safe_addstr(stdscr, 4, 25, f"Preview: {preview_msg}", curses.A_DIM)
        if error_msg:
            _safe_addstr(stdscr, 14, 2, f"Error: {error_msg}", curses.A_BOLD)

        _safe_addstr(
            stdscr,
            max_y - 1,
            1,
            "Tab/Up/Down: move  Space/Left/Right: toggle  Enter: next/submit  Ctrl+S: submit  Esc: cancel",
            curses.A_DIM,
        )
        stdscr.refresh()

        try:
            key = stdscr.get_wch()
        except curses.error:
            continue

        error_msg = None
        if key == curses.KEY_RESIZE:
            continue
        if key in ("\x1b", "\x03"):  # Esc or Ctrl+C cancels form
            return None
        if key == "\x13":  # Ctrl+S -> submit immediately
            focus_idx = len(fields) - 1
            key = "\n"

        if key == "\t" or key == curses.KEY_DOWN:
            focus_idx = (focus_idx + 1) % len(fields)
            continue
        if key == curses.KEY_BTAB or key == curses.KEY_UP:
            focus_idx = (focus_idx - 1) % len(fields)
            continue

        active = fields[focus_idx]

        if active in ("when", "text"):
            if key in ("\n", "\r", curses.KEY_ENTER):
                focus_idx += 1
                continue
            if key in ("\b", "\x7f", curses.KEY_BACKSPACE):
                if active == "when":
                    when_buf = when_buf[:-1]
                else:
                    text_buf = text_buf[:-1]
                continue
            if key == "\x15":  # Ctrl+U clears field
                if active == "when":
                    when_buf = ""
                else:
                    text_buf = ""
                continue
            if isinstance(key, str) and key.isprintable():
                if active == "when":
                    when_buf += key
                else:
                    text_buf += key
            continue

        if active == "send_mode":
            if key in ("\n", "\r", curses.KEY_ENTER):
                focus_idx += 1
            elif key in (" ", curses.KEY_RIGHT):
                mode_idx = (mode_idx + 1) % len(SEND_MODE_ORDER)
                if SEND_MODE_ORDER[mode_idx] == "agent_prompt":
                    press_enter = True
            elif key == curses.KEY_LEFT:
                mode_idx = (mode_idx - 1) % len(SEND_MODE_ORDER)
                if SEND_MODE_ORDER[mode_idx] == "agent_prompt":
                    press_enter = True
            continue

        if active == "press_enter":
            if key in ("\n", "\r", curses.KEY_ENTER):
                focus_idx += 1
            elif key in (" ", curses.KEY_LEFT, curses.KEY_RIGHT):
                press_enter = not press_enter
                if not press_enter and SEND_MODE_ORDER[mode_idx] == "agent_prompt":
                    mode_idx = SEND_MODE_ORDER.index("pane_input")
            continue

        if active == "wait_idle":
            if key in ("\n", "\r", curses.KEY_ENTER):
                focus_idx += 1
            elif key in (" ", curses.KEY_LEFT, curses.KEY_RIGHT):
                wait_idle = not wait_idle
            continue

        if active == "submit" and key in ("\n", "\r", " ", curses.KEY_ENTER):
            try:
                sched, started = controller.create_schedule(
                    pane=pane,
                    time_spec=when_buf,
                    text=text_buf,
                    send_mode=SEND_MODE_ORDER[mode_idx],
                    press_enter=press_enter,
                    force=not wait_idle,
                )
            except ValueError as exc:
                error_msg = str(exc)
                continue
            suffix = " (started watcher)" if started else ""
            return f"Scheduled {sched.id} for {sched.pane_id} at {format_local_datetime(sched.due_at)}{suffix}"


def _curses_main(stdscr: Any, controller: SchedulerController) -> int:
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.keypad(True)
    # Use raw mode so Ctrl+S (\x13) reaches the form instead of tty XOFF flow control,
    # and Ctrl+C (\x03) exits cleanly instead of dumping a KeyboardInterrupt traceback.
    curses.raw()
    stdscr.timeout(1000)

    controller.refresh()
    section = "panes"  # "panes" | "schedules"
    status_msg = ""
    confirm_cancel_all = False

    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        watcher_str = (
            f"running (pid {controller.watcher_pid})"
            if controller.watcher_running
            else "stopped (auto-starts on schedule)"
        )
        _safe_addstr(
            stdscr,
            0,
            1,
            f"Herdr Autocmd Scheduler  |  Watcher: {watcher_str}",
            curses.A_BOLD,
        )
        _safe_addstr(stdscr, 1, 1, "=" * max(1, max_x - 2))

        if controller.connection_error:
            _safe_addstr(
                stdscr,
                2,
                1,
                f"Herdr socket unreachable: {controller.connection_error}",
                curses.A_BOLD,
            )

        # Reserve 2 rows at bottom for status + help footer, 3 at top + 3 for section headers/spacer.
        avail_rows = max(2, max_y - 8)
        panes_height = max(1, avail_rows // 2)
        sched_height = max(1, avail_rows - panes_height)

        # Panes section
        y = 3
        panes_hdr = f"Panes ({len(controller.panes)})  [Enter/n: schedule input]"
        _safe_addstr(
            stdscr,
            y,
            1,
            panes_hdr,
            curses.A_BOLD | (curses.A_UNDERLINE if section == "panes" else 0),
        )
        y += 1

        if not controller.panes:
            _safe_addstr(stdscr, y, 3, "(no live panes found)", curses.A_DIM)
            y += panes_height
        else:
            pane_start = max(
                0,
                min(
                    controller.selected_pane_idx - panes_height // 2,
                    len(controller.panes) - panes_height,
                ),
            )
            visible_panes = controller.panes[pane_start : pane_start + panes_height]
            for offset, pane in enumerate(visible_panes):
                idx = pane_start + offset
                is_sel = section == "panes" and idx == controller.selected_pane_idx
                attr = curses.A_REVERSE if is_sel else curses.A_NORMAL
                _safe_addstr(
                    stdscr,
                    y + offset,
                    1,
                    format_pane_row(pane, default_pane_id=controller.default_pane_id),
                    attr,
                )
            y += panes_height

        # Pending schedules section
        y += 1
        sched_hdr = f"Pending Manual Schedules ({len(controller.schedules)})  [d/x: cancel, C: cancel all]"
        _safe_addstr(
            stdscr,
            y,
            1,
            sched_hdr,
            curses.A_BOLD | (curses.A_UNDERLINE if section == "schedules" else 0),
        )
        y += 1

        if not controller.schedules:
            _safe_addstr(stdscr, y, 3, "(none)", curses.A_DIM)
        else:
            sched_start = max(
                0,
                min(
                    controller.selected_sched_idx - sched_height // 2,
                    len(controller.schedules) - sched_height,
                ),
            )
            visible_scheds = controller.schedules[sched_start : sched_start + sched_height]
            for offset, sched in enumerate(visible_scheds):
                idx = sched_start + offset
                is_sel = section == "schedules" and idx == controller.selected_sched_idx
                attr = curses.A_REVERSE if is_sel else curses.A_NORMAL
                _safe_addstr(stdscr, y + offset, 1, format_schedule_row(sched), attr)

        if confirm_cancel_all:
            _safe_addstr(
                stdscr,
                max_y - 2,
                1,
                f"Cancel ALL {len(controller.schedules)} pending schedules? (y/N)",
                curses.A_BOLD,
            )
        elif status_msg:
            _safe_addstr(stdscr, max_y - 2, 1, status_msg, curses.A_BOLD)

        _safe_addstr(
            stdscr,
            max_y - 1,
            1,
            "Up/Down/j/k: navigate  Tab: switch section  Enter/n: schedule  d: cancel  r: refresh  q/Esc: quit",
            curses.A_DIM,
        )
        stdscr.refresh()

        try:
            key = stdscr.get_wch()
        except curses.error:
            # Periodic timeout refresh keeps live panes, watcher status, and pending schedules current.
            if not confirm_cancel_all:
                controller.refresh()
            continue

        if key == curses.KEY_RESIZE:
            continue

        if confirm_cancel_all:
            confirm_cancel_all = False
            if key in ("y", "Y"):
                removed = controller.cancel_all()
                status_msg = f"Cancelled {len(removed)} pending schedule(s)."
            else:
                status_msg = "Cancel all aborted."
            continue

        status_msg = ""

        if key in ("q", "Q", "\x1b", "\x03"):
            return 0
        if key == "\t":
            section = "schedules" if section == "panes" else "panes"
            continue
        if key in ("r", "R"):
            controller.refresh()
            status_msg = "Refreshed."
            continue

        if section == "panes":
            if key in (curses.KEY_DOWN, "j") and controller.panes:
                controller.selected_pane_idx = (controller.selected_pane_idx + 1) % len(controller.panes)
            elif key in (curses.KEY_UP, "k") and controller.panes:
                controller.selected_pane_idx = (controller.selected_pane_idx - 1) % len(controller.panes)
            elif key in ("\n", "\r", curses.KEY_ENTER, "n", "N") and controller.panes:
                pane = controller.panes[controller.selected_pane_idx]
                msg = _run_new_schedule_form(stdscr, controller, pane)
                stdscr.timeout(1000)
                if msg:
                    status_msg = msg
        else:
            if key in (curses.KEY_DOWN, "j") and controller.schedules:
                controller.selected_sched_idx = (controller.selected_sched_idx + 1) % len(controller.schedules)
            elif key in (curses.KEY_UP, "k") and controller.schedules:
                controller.selected_sched_idx = (controller.selected_sched_idx - 1) % len(controller.schedules)
            elif key in ("d", "x", curses.KEY_DC) and controller.schedules:
                sched = controller.schedules[controller.selected_sched_idx]
                removed = controller.cancel_schedule(sched.id)
                if removed:
                    status_msg = f"Cancelled {removed.id} (pane={removed.pane_id})."
            elif key == "C" and controller.schedules:
                confirm_cancel_all = True
            elif key in ("n", "N") and controller.panes:
                pane = controller.panes[controller.selected_pane_idx]
                msg = _run_new_schedule_form(stdscr, controller, pane)
                stdscr.timeout(1000)
                if msg:
                    status_msg = msg


def _run_fallback_line_ui(controller: SchedulerController) -> int:
    """Simple line-based interactive fallback when curses cannot initialize."""
    controller.refresh()
    if controller.connection_error:
        print(f"Error: {controller.connection_error}", file=sys.stderr)
        return 1
    if not controller.panes:
        print("No live Herdr panes found.")
        return 0

    print("Live Herdr panes:")
    for idx, pane in enumerate(controller.panes, start=1):
        print(f"  {idx}. {format_pane_row(pane, default_pane_id=controller.default_pane_id).strip()}")

    default_num = controller.selected_pane_idx + 1
    try:
        choice = input(f"Select pane [1-{len(controller.panes)}] (default {default_num}): ").strip()
        pane_idx = int(choice) - 1 if choice else controller.selected_pane_idx
        if pane_idx < 0 or pane_idx >= len(controller.panes):
            print("Invalid pane selection.", file=sys.stderr)
            return 2
        pane = controller.panes[pane_idx]
        time_spec = input("When (e.g. '15m', '3:52am', 'tomorrow 9am'): ").strip()
        text = input("Text to send: ")
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        return 0

    try:
        sched, started = controller.create_schedule(
            pane=pane,
            time_spec=time_spec,
            text=text,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(
        f"Scheduled {sched.id}: send {sched.send!r} to {sched.pane_id} at {format_local_datetime(sched.due_at)}"
    )
    if started:
        print("Started background autocmd watcher.")
    return 0


def _plugin_context_focused_pane() -> str | None:
    raw = os.environ.get("HERDR_PLUGIN_CONTEXT_JSON")
    if not raw:
        return None
    try:
        ctx = json.loads(raw)
    except ValueError:
        return None
    if isinstance(ctx, dict):
        val = ctx.get("focused_pane_id")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def run_scheduler_ui(
    paths: RuntimePaths,
    entrypoint_path: Path,
    *,
    default_pane_id: str | None = None,
    exclude_self: bool = False,
) -> int:
    """Launch the interactive scheduler UI (curses when available on a TTY, else line fallback)."""
    own_pane_id = (os.environ.get("HERDR_PANE_ID") or "").strip() or None
    exclude_pane_id = own_pane_id if exclude_self else None
    resolved_default = (
        default_pane_id
        or os.environ.get("HERDR_AUTOCMD_DEFAULT_PANE")
        or _plugin_context_focused_pane()
        or (None if exclude_self else own_pane_id)
    )
    controller = SchedulerController(
        paths,
        entrypoint_path,
        default_pane_id=resolved_default,
        exclude_pane_id=exclude_pane_id,
    )
    if curses is not None and sys.stdin.isatty() and sys.stdout.isatty():
        os.environ.setdefault("ESCDELAY", "25")
        try:
            return curses.wrapper(_curses_main, controller)
        except curses.error:
            pass
    return _run_fallback_line_ui(controller)
