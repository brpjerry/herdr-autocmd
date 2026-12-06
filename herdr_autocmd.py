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
    _read_json,
    is_watcher_running,
    resolve_paths,
    run_daemon,
    start_background_watcher,
    stop_watcher,
)
from autocmd.engine import compute_due_time, find_rule_match
from autocmd.herdr_client import HerdrConnectionError, HerdrSocketClient
from autocmd.schedules import (
    ManualSchedule,
    add_schedule,
    load_schedules,
    new_schedule_id,
    remove_schedule,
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
    stop_watcher(paths)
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
            print(
                f"  {item['pane_id']}  rule={item['rule_id']}  send={item['send']!r}  at {item['due_at']}  ({item['reason']})"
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


def cmd_schedule(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    pane_id = (args.pane or os.environ.get("HERDR_PANE_ID") or "").strip()
    if not pane_id:
        print(
            "Error: target pane required (pass --pane PANE_ID or run inside a Herdr pane).",
            file=sys.stderr,
        )
        return 2

    if not args.text and args.send_mode == "agent_prompt":
        print("Error: text cannot be empty when --send-mode is agent_prompt.", file=sys.stderr)
        return 2

    now = datetime.now().astimezone()
    try:
        parsed = parse_schedule_time(at=args.at, delay=args.delay, now=now)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    terminal_id: str | None = None
    try:
        client = HerdrSocketClient(str(paths.socket_path))
        panes = client.list_panes()
        matched_pane = next((p for p in panes if p.pane_id == pane_id), None)
        if matched_pane is None:
            print(f"Error: pane '{pane_id}' not found in running Herdr session.", file=sys.stderr)
            return 1
        terminal_id = matched_pane.terminal_id
    except HerdrConnectionError:
        # Allow offline scheduling if explicitly requested; otherwise warn clearly.
        print(
            f"Warning: Herdr server at {paths.socket_path} is not reachable; scheduling without live pane validation.",
            file=sys.stderr,
        )

    sched = ManualSchedule(
        id=new_schedule_id(),
        pane_id=pane_id,
        terminal_id=terminal_id,
        send=args.text,
        send_mode=args.send_mode,
        due_at=parsed.target_time,
        created_at=now,
        only_when_idle=not args.force,
        reason=f"manual ({parsed.raw_match})",
    )
    add_schedule(paths.schedules_path, paths.schedules_lock_path, sched)
    due_str = format_local_datetime(sched.due_at)
    print(f"Scheduled {sched.id}: send {sched.send!r} to {sched.pane_id} at {due_str}")

    running, _ = is_watcher_running(paths)
    if not running:
        print(
            "Note: watcher is not currently running for this session; run 'herdr-autocmd start' so it fires on time."
        )
    return 0


def cmd_schedules(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    schedules = load_schedules(paths.schedules_path, paths.schedules_lock_path)
    if args.json:
        print(json.dumps({"schedules": [s.to_dict() for s in schedules]}, indent=2))
        return 0
    if not schedules:
        print("Pending manual schedules: none")
        return 0
    print(f"Pending manual schedules ({len(schedules)}):")
    for s in schedules:
        print(
            f"  {s.id}  pane={s.pane_id}  at {format_local_datetime(s.due_at)}  send={s.send!r}  ({s.reason})"
        )
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    paths = resolve_paths()
    removed = remove_schedule(
        paths.schedules_path, paths.schedules_lock_path, args.schedule_id
    )
    if removed is None:
        print(f"No pending schedule found with id '{args.schedule_id}'.", file=sys.stderr)
        return 1
    print(f"Cancelled {removed.id} (pane={removed.pane_id}, send={removed.send!r})")
    return 0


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
        help="Target time (e.g. '3:52am', '15:52', 'Dec 6, 3:52 PM')",
    )
    time_group.add_argument(
        "--in",
        dest="delay",
        default=None,
        help="Relative delay (e.g. '15m', '2h10m', '90s')",
    )
    p_sched.add_argument(
        "--pane",
        default=None,
        help="Target Herdr pane ID (defaults to $HERDR_PANE_ID)",
    )
    p_sched.add_argument(
        "--send-mode",
        choices=sorted(VALID_SEND_MODES),
        default="auto",
        help="How to submit the text (default: auto)",
    )
    p_sched.add_argument(
        "--force",
        action="store_true",
        help="Send even if the target pane is currently working",
    )
    p_sched.add_argument("text", help="Text to send (followed by Enter)")
    p_sched.set_defaults(func=cmd_schedule)

    p_scheds = sub.add_parser("schedules", help="List pending manual one-shot schedules")
    p_scheds.add_argument("--json", action="store_true", help="Output raw JSON")
    p_scheds.set_defaults(func=cmd_schedules)

    p_cancel = sub.add_parser("cancel", help="Cancel a pending manual schedule by ID")
    p_cancel.add_argument("schedule_id", help="Schedule ID (e.g. sched-a1b2c3d4)")
    p_cancel.set_defaults(func=cmd_cancel)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
