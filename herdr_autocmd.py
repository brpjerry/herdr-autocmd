#!/usr/bin/env python3
"""Herdr Autocmd plugin CLI entrypoint."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

from autocmd.config import ConfigError, ensure_config_file, load_config
from autocmd.daemon import (
    _read_json,
    is_watcher_running,
    resolve_paths,
    run_daemon,
    start_background_watcher,
    stop_watcher,
)
from autocmd.engine import compute_due_time, find_rule_match
from autocmd.time_parser import format_local_datetime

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

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
