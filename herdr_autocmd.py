#!/usr/bin/env python3
"""Herdr Autocmd plugin CLI entrypoint."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys

from autocmd.config import ConfigError, VALID_SEND_MODES, ensure_config_file, load_config
from autocmd.daemon import (
    RuntimePaths,
    _read_json,
    is_watcher_running,
    resolve_paths,
    run_daemon,
    start_background_watcher,
    stop_watcher,
)
from autocmd.engine import compute_due_time, find_rule_match
from autocmd.herdr_client import (
    HerdrApiError,
    HerdrConnectionError,
    HerdrSocketClient,
    resolve_target_pane,
)
from autocmd.schedules import (
    ManualSchedule,
    add_schedule,
    format_schedule_flags,
    format_schedule_target,
    load_schedules,
    new_schedule_id,
    remove_schedules,
    schedule_matches_target,
)
from autocmd.time_parser import format_local_datetime, parse_schedule_time

ENTRYPOINT_PATH = Path(__file__).resolve()


def cmd_start(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    started, pid, message = start_background_watcher(paths, ENTRYPOINT_PATH)
    print(f"herdr-autocmd: {message}")
    print(f"config: {paths.rules_path}")
    return 0 if (started or pid is not None) else 1


def cmd_stop(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    _, message = stop_watcher(paths)
    print(f"herdr-autocmd: {message}")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    _, stop_message = stop_watcher(paths)
    still_running, _ = is_watcher_running(paths)
    if still_running:
        print(f"herdr-autocmd: not restarted: {stop_message}")
        return 1
    started, pid, message = start_background_watcher(paths, ENTRYPOINT_PATH)
    print(f"herdr-autocmd: {message}")
    print(f"config: {paths.rules_path}")
    return 0 if (started or pid is not None) else 1


def cmd_run(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    return run_daemon(paths, foreground=args.foreground)


def cmd_init_config(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    rules_path, created = ensure_config_file(
        paths.config_dir, paths.default_rules_path
    )
    if created:
        print(f"Created default rules config: {rules_path}")
    else:
        print(f"Rules config already exists: {rules_path}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    running, pid = is_watcher_running(paths)
    status = _read_json(paths.status_path) or {}
    status["running"] = running
    status["pid"] = pid
    status.setdefault("socket_path", str(paths.socket_path))
    status.setdefault("rules_path", str(paths.rules_path))
    status.setdefault("log_path", str(paths.log_path))

    if args.json:
        print(json.dumps(status, indent=2))
        return 0

    state_str = f"running (pid {pid})" if running else "stopped"
    print(f"herdr-autocmd: {state_str}")
    print(f"socket: {status['socket_path']}")
    print(f"config: {status['rules_path']}")
    print(f"log:    {status['log_path']}")

    if status.get("config_error"):
        print(f"config error: {status['config_error']}")

    rules = status.get("rules", [])
    if rules:
        enabled_count = sum(1 for r in rules if r.get("enabled"))
        print(f"\nRules ({enabled_count}/{len(rules)} enabled):")
        for r in rules:
            flag = "on " if r.get("enabled") else "off"
            agents = ",".join(r.get("agents") or []) or "all panes"
            print(
                f"  [{flag}] {r['id']}  agents={agents}  timing={r['timing']}  send={r['send']!r}"
            )

    pending = status.get("pending_actions", [])
    if pending:
        print(f"\nPending scheduled actions ({len(pending)}):")
        for item in pending:
            target = format_schedule_target(item["pane_id"], item.get("target_label"))
            flag_str = format_schedule_flags(
                press_enter=item.get("press_enter", True) is not False,
                only_when_idle=item.get("only_when_idle", True) is not False,
                send_mode=str(item.get("send_mode", "auto")),
            )
            print(
                f"  {target}  rule={item['rule_id']}{flag_str}  send={item['send']!r}  at {item['due_at']}  ({item['reason']})"
            )
    else:
        print("\nPending scheduled actions: none")

    events = status.get("recent_events", [])
    if events:
        print(f"\nRecent events (last {min(len(events), 10)}):")
        for ev in events[-10:]:
            print(
                f"  {ev['time']}  [{ev['kind']}]  pane={ev['pane_id']}  rule={ev['rule_id']}  {ev['detail']}"
            )
    return 0


def cmd_test_match(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    rules_path = Path(args.config) if args.config else paths.rules_path
    if not rules_path.exists():
        rules_path = paths.default_rules_path

    try:
        config = load_config(rules_path)
    except ConfigError as exc:
        print(f"Config error in {rules_path}: {exc}", file=sys.stderr)
        return 1

    text = sys.stdin.read() if args.stdin else args.text
    now = datetime.now().astimezone()
    matched_any = False

    for rule in config.rules:
        if not rule.enabled:
            continue
        if args.agent and not rule.matches_agent(args.agent):
            continue
        match = find_rule_match(rule, text)
        if match is None:
            continue
        matched_any = True
        due_at, reason = compute_due_time(rule, match.parse_window, now)
        due_str = format_local_datetime(due_at) if due_at is not None else "skipped"
        print(
            f"MATCH rule={rule.id} send={rule.send!r} due={due_str} ({reason})"
        )

    if not matched_any:
        print("No enabled rules matched.")
    return 0


def _emit_error(message: str, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"error": message}), file=sys.stderr)
    else:
        print(f"Error: {message}", file=sys.stderr)


def cmd_schedule(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    as_json = bool(args.json)

    agent_only = bool(args.agent)
    raw_target = (
        args.agent
        or args.pane
        or os.environ.get("HERDR_PANE_ID")
        or ""
    ).strip()
    if not raw_target:
        _emit_error(
            "target pane or agent required (pass --pane/--target, --agent, or run inside a Herdr pane).",
            as_json=as_json,
        )
        return 2

    if args.stdin and args.text is not None:
        _emit_error("cannot specify both positional text and --stdin.", as_json=as_json)
        return 2
    if not args.stdin and args.text is None:
        _emit_error("text to send is required (pass TEXT or --stdin).", as_json=as_json)
        return 2

    press_enter = not args.no_enter
    if not press_enter and args.send_mode == "agent_prompt":
        _emit_error(
            "--no-enter cannot be combined with --send-mode agent_prompt.",
            as_json=as_json,
        )
        return 2

    if args.stdin:
        text = sys.stdin.read()
        if press_enter:
            if text.endswith("\r\n"):
                text = text[:-2]
            elif text.endswith("\n"):
                text = text[:-1]
    else:
        assert args.text is not None
        text = args.text

    if not text and args.send_mode == "agent_prompt":
        _emit_error(
            "text cannot be empty when --send-mode is agent_prompt.",
            as_json=as_json,
        )
        return 2
    if not text and not press_enter:
        _emit_error(
            "text cannot be empty when --no-enter is set.",
            as_json=as_json,
        )
        return 2

    now = datetime.now().astimezone()
    try:
        parsed = parse_schedule_time(at=args.at, delay=args.delay, now=now)
    except ValueError as exc:
        _emit_error(str(exc), as_json=as_json)
        return 2

    pane_id = raw_target
    terminal_id: str | None = None
    target_label: str | None = raw_target if agent_only else None
    agent_kind: str | None = None
    server_reachable = True
    warning: str | None = None
    try:
        client = HerdrSocketClient(str(paths.socket_path))
        resolved = resolve_target_pane(client, raw_target, agent_only=agent_only)
        pane_id = resolved.pane_id
        terminal_id = resolved.terminal_id
        target_label = resolved.agent_name
        agent_kind = resolved.agent_kind
    except LookupError as exc:
        _emit_error(str(exc), as_json=as_json)
        return 1
    except HerdrConnectionError:
        server_reachable = False
        if agent_only:
            _emit_error(
                f"Herdr server at {paths.socket_path} is not reachable; cannot resolve --agent '{raw_target}'.",
                as_json=as_json,
            )
            return 1
        warning = (
            f"Herdr server at {paths.socket_path} is not reachable; scheduling without live pane validation."
        )
        if not as_json:
            print(f"Warning: {warning}", file=sys.stderr)

    sched = ManualSchedule(
        id=new_schedule_id(),
        pane_id=pane_id,
        terminal_id=terminal_id,
        send=text,
        send_mode=args.send_mode,
        due_at=parsed.target_time,
        created_at=now,
        only_when_idle=not args.force,
        press_enter=press_enter,
        reason=f"manual ({parsed.raw_match})",
        target_label=target_label,
        agent_kind=agent_kind,
    )
    add_schedule(paths.schedules_path, paths.schedules_lock_path, sched)

    running, pid = is_watcher_running(paths)
    watcher_started = False
    watcher_note: str | None = None
    if not running and server_reachable and not args.no_start:
        started, started_pid, start_msg = start_background_watcher(paths, ENTRYPOINT_PATH)
        watcher_started = started
        running = started or started_pid is not None
        pid = started_pid
        if not running:
            watcher_note = f"failed to auto-start watcher: {start_msg}"
    elif not running:
        watcher_note = (
            "watcher is not currently running for this session; run 'herdr-autocmd start' so it fires on time."
        )

    if as_json:
        payload = {
            "schedule": sched.to_dict(),
            "watcher_running": running,
            "watcher_started": watcher_started,
            "watcher_pid": pid,
        }
        if warning:
            payload["warning"] = warning
        if watcher_note:
            payload["note"] = watcher_note
        print(json.dumps(payload, indent=2))
        return 0

    due_str = format_local_datetime(sched.due_at)
    target_str = format_schedule_target(sched.pane_id, sched.target_label)
    flag_str = format_schedule_flags(
        press_enter=sched.press_enter,
        only_when_idle=sched.only_when_idle,
        send_mode=sched.send_mode,
    )
    print(f"Scheduled {sched.id}: send {sched.send!r} to {target_str}{flag_str} at {due_str}")
    if watcher_started:
        print(f"Started background autocmd watcher (pid {pid}).")
    elif watcher_note:
        print(f"Note: {watcher_note}")
    return 0


def _resolve_filter_target(
    paths: RuntimePaths, raw_target: str
) -> tuple[str | None, str | None, str | None]:
    """Resolve a --pane/--target filter against live Herdr when reachable, else fall back to raw ID/label."""
    cleaned = raw_target.strip()
    try:
        client = HerdrSocketClient(str(paths.socket_path))
        resolved = resolve_target_pane(client, cleaned)
        return resolved.pane_id, resolved.terminal_id, resolved.agent_name
    except (HerdrConnectionError, LookupError):
        return cleaned, None, cleaned


def cmd_schedules(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    schedules = load_schedules(paths.schedules_path, paths.schedules_lock_path)
    if args.pane:
        pane_id, terminal_id, target_label = _resolve_filter_target(paths, args.pane)
        schedules = [
            s
            for s in schedules
            if schedule_matches_target(
                s,
                pane_id=pane_id,
                terminal_id=terminal_id,
                target_label=target_label,
            )
        ]

    if args.json:
        print(json.dumps({"schedules": [s.to_dict() for s in schedules]}, indent=2))
        return 0
    if not schedules:
        print("Pending manual schedules: none")
        return 0
    print(f"Pending manual schedules ({len(schedules)}):")
    for s in schedules:
        target_str = format_schedule_target(s.pane_id, s.target_label)
        flag_str = format_schedule_flags(
            press_enter=s.press_enter,
            only_when_idle=s.only_when_idle,
            send_mode=s.send_mode,
        )
        print(
            f"  {s.id}  pane={target_str}{flag_str}  at {format_local_datetime(s.due_at)}  send={s.send!r}  ({s.reason})"
        )
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    as_json = bool(args.json)

    modes_selected = sum(
        bool(x) for x in (args.schedule_id, args.pane, args.all)
    )
    if modes_selected != 1:
        _emit_error(
            "specify exactly one of SCHEDULE_ID, --pane/--target, or --all.",
            as_json=as_json,
        )
        return 2

    if args.all:
        removed = remove_schedules(
            paths.schedules_path, paths.schedules_lock_path, remove_all=True
        )
    elif args.pane:
        pane_id, terminal_id, target_label = _resolve_filter_target(paths, args.pane)
        removed = remove_schedules(
            paths.schedules_path,
            paths.schedules_lock_path,
            pane_id=pane_id,
            terminal_id=terminal_id,
            target_label=target_label,
        )
    else:
        removed = remove_schedules(
            paths.schedules_path,
            paths.schedules_lock_path,
            schedule_id=args.schedule_id,
        )
        if not removed:
            _emit_error(
                f"no pending schedule found with id '{args.schedule_id}'.",
                as_json=as_json,
            )
            return 1

    if as_json:
        print(
            json.dumps(
                {
                    "cancelled": [s.to_dict() for s in removed],
                    "count": len(removed),
                },
                indent=2,
            )
        )
        return 0

    if not removed:
        print("No pending manual schedules matched.")
        return 0

    for item in removed:
        print(
            f"Cancelled {item.id} (pane={format_schedule_target(item.pane_id, item.target_label)}, send={item.send!r})"
        )
    return 0


def _plugin_context_value(key: str) -> str | None:
    raw = os.environ.get("HERDR_PLUGIN_CONTEXT_JSON")
    if not raw:
        return None
    try:
        ctx = json.loads(raw)
    except ValueError:
        return None
    if isinstance(ctx, dict):
        val = ctx.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def cmd_open_scheduler(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    raw_default = (
        args.pane
        or os.environ.get("HERDR_PANE_ID")
        or _plugin_context_value("focused_pane_id")
        or ""
    ).strip() or None
    workspace_id = (
        os.environ.get("HERDR_WORKSPACE_ID")
        or _plugin_context_value("workspace_id")
        or ""
    ).strip() or None
    client = HerdrSocketClient(str(paths.socket_path))

    default_pane = raw_default
    if args.pane:
        try:
            default_pane = resolve_target_pane(client, args.pane).pane_id
        except LookupError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except HerdrConnectionError as exc:
            print(f"Error: failed to open scheduler pane: {exc}", file=sys.stderr)
            return 1

    env: dict[str, str] = {}
    if default_pane:
        env["HERDR_AUTOCMD_DEFAULT_PANE"] = default_pane

    # Herdr's plugin.pane.open validates target params per placement:
    # - overlay / popup: must target the active pane (no workspace_id / target_pane_id)
    # - split / zoomed: accept target_pane_id (no workspace_id)
    # - tab: accepts workspace_id (no target_pane_id)
    placement = args.placement
    req_workspace_id = workspace_id if placement == "tab" else None
    req_target_pane_id = default_pane if placement in ("split", "zoomed") else None

    try:
        result = client.open_plugin_pane(
            "herdr-autocmd",
            "scheduler",
            placement=placement,
            focus=True,
            workspace_id=req_workspace_id,
            target_pane_id=req_target_pane_id,
            env=env or None,
        )
    except (HerdrConnectionError, HerdrApiError) as exc:
        print(f"Error: failed to open scheduler pane: {exc}", file=sys.stderr)
        return 1

    opened_id: str | None = None
    if isinstance(result, dict):
        plugin_pane = result.get("plugin_pane")
        pane_info = (
            plugin_pane.get("pane")
            if isinstance(plugin_pane, dict)
            else result.get("pane")
        )
        if isinstance(pane_info, dict) and pane_info.get("pane_id"):
            opened_id = str(pane_info["pane_id"])
    if opened_id:
        print(f"Opened herdr-autocmd scheduler pane ({opened_id}).")
    else:
        print("Opened herdr-autocmd scheduler pane.")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    # Import lazily so non-UI commands (including the background watcher) never depend on curses.
    from autocmd.tui import run_scheduler_ui

    paths = resolve_paths()
    return run_scheduler_ui(
        paths,
        ENTRYPOINT_PATH,
        default_pane_id=args.pane,
        exclude_self=bool(args.exclude_self),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="herdr_autocmd.py",
        description="Herdr Autocmd watcher plugin.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ensure = sub.add_parser("ensure-running", help="Start watcher if not running (startup hook)")
    p_ensure.set_defaults(func=cmd_start)

    p_start = sub.add_parser("start", help="Start background watcher")
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", help="Stop background watcher")
    p_stop.set_defaults(func=cmd_stop)

    p_restart = sub.add_parser("restart", help="Restart background watcher")
    p_restart.set_defaults(func=cmd_restart)

    p_run = sub.add_parser("run", help="Run watcher loop")
    p_run.add_argument("--foreground", action="store_true", help="Also log to stderr")
    p_run.set_defaults(func=cmd_run)

    p_init = sub.add_parser("init-config", help="Create default rules.toml if missing")
    p_init.set_defaults(func=cmd_init_config)

    p_status = sub.add_parser("status", help="Show watcher status and pending schedules")
    p_status.add_argument("--json", action="store_true", help="Output raw JSON")
    p_status.set_defaults(func=cmd_status)

    p_test = sub.add_parser("test-match", help="Test rules against sample text")
    p_test.add_argument("text", nargs="?", default="", help="Sample text to match")
    p_test.add_argument("--stdin", action="store_true", help="Read sample text from stdin")
    p_test.add_argument("--agent", default=None, help="Simulate pane agent name (e.g. claude)")
    p_test.add_argument("--config", default=None, help="Path to rules.toml")
    p_test.set_defaults(func=cmd_test_match)

    p_sched = sub.add_parser(
        "schedule", help="Schedule a one-shot message to be sent to a pane at a specific time"
    )
    time_group = p_sched.add_mutually_exclusive_group(required=True)
    time_group.add_argument(
        "--at",
        default=None,
        help="Target time (e.g. '3:52am', '15:52', 'tomorrow 9am', 'Dec 6, 3:52 PM')",
    )
    time_group.add_argument(
        "--in",
        dest="delay",
        default=None,
        help="Relative delay (e.g. '15m', '2h10m', '90s')",
    )
    target_group = p_sched.add_mutually_exclusive_group(required=False)
    target_group.add_argument(
        "--pane",
        "--target",
        dest="pane",
        default=None,
        help="Target Herdr pane ID (e.g. w1:p2) or live agent name (defaults to $HERDR_PANE_ID)",
    )
    target_group.add_argument(
        "--agent",
        default=None,
        help="Target live Herdr agent name (e.g. reviewer)",
    )
    p_sched.add_argument(
        "--send-mode",
        choices=sorted(VALID_SEND_MODES),
        default="auto",
        help="How to submit the text (default: auto)",
    )
    p_sched.add_argument(
        "--no-enter",
        action="store_true",
        help="Send literal text via pane.send_input without pressing Enter",
    )
    p_sched.add_argument(
        "--force",
        action="store_true",
        help="Send even if the target pane is currently working or blocked",
    )
    p_sched.add_argument(
        "--stdin",
        action="store_true",
        help="Read text to send from stdin (strips one trailing newline unless --no-enter is set)",
    )
    p_sched.add_argument(
        "--no-start",
        action="store_true",
        help="Do not auto-start the background watcher if it is not running",
    )
    p_sched.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON",
    )
    p_sched.add_argument("text", nargs="?", default=None, help="Text to send (followed by Enter unless --no-enter)")
    p_sched.set_defaults(func=cmd_schedule)

    p_scheds = sub.add_parser("schedules", help="List pending manual one-shot schedules")
    p_scheds.add_argument(
        "--pane",
        "--target",
        dest="pane",
        default=None,
        help="Filter schedules by pane ID or live agent name",
    )
    p_scheds.add_argument("--json", action="store_true", help="Output raw JSON")
    p_scheds.set_defaults(func=cmd_schedules)

    p_cancel = sub.add_parser("cancel", help="Cancel pending manual schedule(s)")
    p_cancel.add_argument("schedule_id", nargs="?", default=None, help="Schedule ID (e.g. sched-a1b2c3d4)")
    p_cancel.add_argument(
        "--pane",
        "--target",
        dest="pane",
        default=None,
        help="Cancel all pending schedules targeting this pane ID or live agent name",
    )
    p_cancel.add_argument(
        "--all",
        action="store_true",
        help="Cancel all pending manual schedules for this Herdr session",
    )
    p_cancel.add_argument("--json", action="store_true", help="Output raw JSON")
    p_cancel.set_defaults(func=cmd_cancel)

    p_open_ui = sub.add_parser(
        "open-scheduler",
        help="Open the interactive scheduler UI inside a Herdr plugin overlay pane",
    )
    p_open_ui.add_argument(
        "--placement",
        choices=("overlay", "split", "tab", "zoomed"),
        default="overlay",
        help="Herdr plugin pane placement (default: overlay)",
    )
    p_open_ui.add_argument(
        "--pane",
        "--target",
        dest="pane",
        default=None,
        help="Default pane ID to pre-select (defaults to $HERDR_PANE_ID)",
    )
    p_open_ui.set_defaults(func=cmd_open_scheduler)

    p_ui = sub.add_parser(
        "ui",
        help="Run the interactive terminal scheduler UI in the current terminal",
    )
    p_ui.add_argument(
        "--pane",
        "--target",
        dest="pane",
        default=None,
        help="Default pane ID to pre-select",
    )
    p_ui.add_argument(
        "--exclude-self",
        action="store_true",
        help="Exclude the current $HERDR_PANE_ID from target selection (used inside overlay panes)",
    )
    p_ui.set_defaults(func=cmd_ui)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
