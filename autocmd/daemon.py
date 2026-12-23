"""Per-socket background watcher lifecycle and status management."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any, TextIO

from .config import Config, ConfigError, ensure_config_file, load_config
from .engine import AutocmdEngine
from .herdr_client import HerdrConnectionError, HerdrSocketClient
from .schedules import load_schedules, remove_schedule
from .time_parser import format_local_datetime

logger = logging.getLogger("herdr_autocmd")

# Longest pause between attempts while a live Herdr server does not answer.
RECONNECT_MAX_DELAY_SECONDS = 30.0
# A server that was killed leaves its socket file behind with nobody listening on it.
REFUSED_EXIT_SECONDS = 60.0


@dataclass(frozen=True)
class RuntimePaths:
    plugin_root: Path
    config_dir: Path
    state_dir: Path
    socket_path: Path
    default_rules_path: Path
    rules_path: Path
    socket_key: str
    lock_path: Path
    pid_path: Path
    status_path: Path
    log_path: Path
    schedules_path: Path
    schedules_lock_path: Path


def _socket_key(socket_path: Path) -> str:
    try:
        canonical = str(socket_path.resolve())
    except OSError:
        canonical = str(socket_path)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def resolve_paths(
    *,
    plugin_root: Path | None = None,
    config_dir: Path | None = None,
    state_dir: Path | None = None,
    socket_path: Path | None = None,
) -> RuntimePaths:
    root = plugin_root or Path(
        os.environ.get("HERDR_PLUGIN_ROOT")
        or Path(__file__).resolve().parent.parent
    )
    xdg_config = Path(
        os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    )
    xdg_state = Path(
        os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")
    )
    cfg_dir = config_dir or Path(
        os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
        or (xdg_config / "herdr" / "plugins" / "config" / "herdr-autocmd")
    )
    st_dir = state_dir or Path(
        os.environ.get("HERDR_PLUGIN_STATE_DIR")
        or (xdg_state / "herdr" / "plugins" / "herdr-autocmd")
    )
    sock = socket_path or Path(
        os.environ.get("HERDR_SOCKET_PATH")
        or (xdg_config / "herdr" / "herdr.sock")
    )
    key = _socket_key(sock)
    return RuntimePaths(
        plugin_root=root,
        config_dir=cfg_dir,
        state_dir=st_dir,
        socket_path=sock,
        default_rules_path=root / "default_rules.toml",
        rules_path=cfg_dir / "rules.toml",
        socket_key=key,
        lock_path=st_dir / f"watcher-{key}.lock",
        pid_path=st_dir / f"watcher-{key}.pid.json",
        status_path=st_dir / f"watcher-{key}.status.json",
        log_path=st_dir / f"watcher-{key}.log",
        schedules_path=st_dir / f"watcher-{key}.schedules.json",
        schedules_lock_path=st_dir / f"watcher-{key}.schedules.lock",
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _socket_identity(socket_path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(socket_path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def is_watcher_running(paths: RuntimePaths) -> tuple[bool, int | None]:
    """Check whether a watcher holds the exclusive lock for this Herdr socket."""
    if not paths.lock_path.exists():
        return False, None
    try:
        with paths.lock_path.open("a+") as handle:
            try:
                # A shared lock, so that two checks at once do not take each other for a watcher.
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pid_info = _read_json(paths.pid_path)
                pid = pid_info.get("pid") if pid_info else None
                return True, int(pid) if isinstance(pid, int) else None
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return False, None
    except OSError:
        return False, None


def _take_watcher_lock(handle: TextIO) -> bool:
    """Take the single-instance lock, or return False if another watcher holds it.

    is_watcher_running() also takes the lock for an instant, so one failed attempt proves nothing.
    """
    deadline = time.monotonic() + 0.5
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


def _serves_current_socket(paths: RuntimePaths) -> bool:
    """Whether the running watcher was started for the socket that exists now.

    A restarted Herdr puts a new socket at the same path. The old server's watcher then still
    holds the lock until it notices.
    """
    pid_info = _read_json(paths.pid_path) or {}
    bound_to = (pid_info.get("socket_dev"), pid_info.get("socket_ino"))
    return bound_to == _socket_identity(paths.socket_path)


def _nobody_listens(exc: HerdrConnectionError) -> bool:
    return isinstance(exc.__cause__, ConnectionRefusedError)


def _retry_delay(poll_interval: float, failures: int) -> float:
    """Pause after the given number of failed checks in a row: 1x, 2x, 4x... the poll interval."""
    grown = poll_interval * 2 ** min(failures - 1, 10)
    return max(poll_interval, min(grown, RECONNECT_MAX_DELAY_SECONDS))


class _LocalTimeFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created).astimezone()
        return format_local_datetime(dt)


def configure_logging(log_path: Path, *, foreground: bool = False) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger("herdr_autocmd")
    root_logger.setLevel(logging.INFO)
    root_logger.handlers.clear()

    formatter = _LocalTimeFormatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(
        log_path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    if foreground:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        root_logger.addHandler(stream_handler)


def _build_status_payload(
    *,
    paths: RuntimePaths,
    running: bool,
    pid: int | None,
    started_at: str,
    engine: AutocmdEngine,
    config_error: str | None,
) -> dict[str, Any]:
    now_str = format_local_datetime(datetime.now().astimezone())
    pending = [
        {
            "rule_id": a.rule_id,
            "manual_schedule_id": a.manual_schedule_id,
            "pane_id": a.pane_id,
            "terminal_id": a.terminal_id,
            "target_label": a.target_label,
            "send": a.send,
            "send_mode": a.send_mode,
            "press_enter": a.press_enter,
            "only_when_idle": a.only_when_idle,
            "due_at": format_local_datetime(a.due_at),
            "reason": a.reason,
        }
        for a in engine.pending_actions()
    ]
    rules = [
        {
            "id": r.id,
            "enabled": r.enabled,
            "agents": list(r.agents),
            "timing": r.timing,
            "send": r.send,
        }
        for r in engine.config.rules
    ]
    return {
        "running": running,
        "pid": pid,
        "socket_path": str(paths.socket_path),
        "rules_path": str(paths.rules_path),
        "log_path": str(paths.log_path),
        "started_at": started_at,
        "updated_at": now_str,
        "config_error": config_error,
        "rules": rules,
        "pending_actions": pending,
        "recent_events": engine.recent_events(),
    }


def _file_mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _file_stat_key(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_ino, st.st_size)
    except OSError:
        return None


class ManualScheduleSyncer:
    """Tracks schedules.json changes without masking concurrent writes on removal."""

    def __init__(self, schedules_path: Path, lock_path: Path, engine: AutocmdEngine) -> None:
        self._schedules_path = schedules_path
        self._lock_path = lock_path
        self._engine = engine
        self._last_stat: tuple[int, int, int] | None = None
        self.dirty = False

    def load_initial(self) -> None:
        stat_before = _file_stat_key(self._schedules_path)
        initial = load_schedules(self._schedules_path, self._lock_path)
        self._last_stat = stat_before
        self.dirty = False
        if initial:
            self._engine.sync_manual_schedules(initial)

    def on_schedule_done(self, schedule_id: str) -> None:
        remove_schedule(self._schedules_path, self._lock_path, schedule_id)
        # Mark dirty so any schedule written concurrently is synced right after tick().
        self.dirty = True

    def sync_if_changed(self) -> bool:
        current_stat = _file_stat_key(self._schedules_path)
        if not self.dirty and current_stat == self._last_stat:
            return False
        # Capture stat before reading so a concurrent write right after load is never masked.
        stat_before = current_stat
        schedules = load_schedules(self._schedules_path, self._lock_path)
        self._last_stat = stat_before
        self.dirty = False
        self._engine.sync_manual_schedules(schedules)
        return True


def start_background_watcher(
    paths: RuntimePaths, entrypoint_script: Path, *, timeout_seconds: float = 10.0
) -> tuple[bool, int | None, str]:
    """Ensure a background watcher is running for the Herdr server now at paths.socket_path.

    Returns (started_new, pid, message). pid is None if no such watcher is running.
    """
    ensure_config_file(paths.config_dir, paths.default_rules_path)
    paths.state_dir.mkdir(parents=True, exist_ok=True)

    deadline = time.monotonic() + timeout_seconds
    running, existing_pid = is_watcher_running(paths)
    while running and existing_pid is None and time.monotonic() < deadline:
        # Another watcher is starting and has not written its PID file yet.
        time.sleep(0.05)
        running, existing_pid = is_watcher_running(paths)
    if running and not _serves_current_socket(paths):
        _, stop_message = stop_watcher(paths)
        running, existing_pid = is_watcher_running(paths)
        if running and not _serves_current_socket(paths):
            return False, None, f"the previous Herdr server's watcher did not stop: {stop_message}"
    if running:
        return False, existing_pid, f"already running (pid {existing_pid})"

    env = os.environ.copy()
    env["HERDR_PLUGIN_ROOT"] = str(paths.plugin_root)
    env["HERDR_PLUGIN_CONFIG_DIR"] = str(paths.config_dir)
    env["HERDR_PLUGIN_STATE_DIR"] = str(paths.state_dir)
    env["HERDR_SOCKET_PATH"] = str(paths.socket_path)

    # Close inherited stdout/stderr so Herdr's plugin command runner finishes immediately.
    process = subprocess.Popen(
        [sys.executable, str(entrypoint_script), "run"],
        cwd=str(paths.plugin_root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        running, pid = is_watcher_running(paths)
        if running and pid is not None:
            return True, pid, f"started (pid {pid})"
        if not running and process.poll() is not None:
            return False, None, f"watcher exited right away (check {paths.log_path})"
        time.sleep(0.05)

    return False, None, f"watcher did not report ready within {timeout_seconds:.1f}s (check {paths.log_path})"


def stop_watcher(paths: RuntimePaths, *, timeout_seconds: float = 10.0) -> tuple[bool, str]:
    """Stop the running watcher for paths.socket_path if active.

    The timeout leaves room for a watcher that is waiting for an answer from Herdr.
    """
    running, pid = is_watcher_running(paths)
    if not running:
        return False, "not running"
    if pid is None:
        return False, "watcher lock is held, but PID file is missing"

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False, "already exited"
    except OSError as exc:
        return False, f"failed to stop pid {pid}: {exc}"

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        still_running, _ = is_watcher_running(paths)
        if not still_running:
            return True, f"stopped (pid {pid})"
        time.sleep(0.05)

    return False, f"sent SIGTERM to pid {pid}, still shutting down"


def run_daemon(
    paths: RuntimePaths,
    *,
    foreground: bool = False,
    max_ticks: int | None = None,
) -> int:
    """Run the single-instance watcher loop bound to paths.socket_path."""
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    ensure_config_file(paths.config_dir, paths.default_rules_path)
    configure_logging(paths.log_path, foreground=foreground)

    lock_handle = paths.lock_path.open("a+")
    if not _take_watcher_lock(lock_handle):
        logger.info("Watcher already running for %s; exiting.", paths.socket_path)
        lock_handle.close()
        return 0
    # From here on, a PID file belongs to whoever holds the lock, not to a killed watcher.
    paths.pid_path.unlink(missing_ok=True)

    stop_requested = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True
        logger.info("Received signal %d; stopping watcher.", signum)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    started_at = format_local_datetime(datetime.now().astimezone())
    pid = os.getpid()
    sock_ident = _socket_identity(paths.socket_path)
    if sock_ident is None:
        logger.warning("Herdr socket %s does not exist; exiting.", paths.socket_path)
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        lock_handle.close()
        return 1

    client = HerdrSocketClient(str(paths.socket_path))
    try:
        client.ping()
    except HerdrConnectionError as exc:
        logger.warning("Herdr server unreachable at %s: %s", paths.socket_path, exc)
        if _nobody_listens(exc):
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            lock_handle.close()
            return 1
        # The server is there but slow to answer: the loop below keeps trying.

    config_error: str | None = None
    try:
        config = load_config(paths.rules_path)
    except ConfigError as exc:
        config_error = str(exc)
        logger.error("Failed to load %s: %s", paths.rules_path, exc)
        config = Config(
            poll_interval_seconds=2.0,
            default_lines=25,
            default_source="recent_unwrapped",
            notify=True,
            max_wait_seconds=86400.0,
            rules=(),
        )
    rules_mtime = _file_mtime_ns(paths.rules_path)
    syncer: ManualScheduleSyncer | None = None

    def _on_schedule_done(schedule_id: str) -> None:
        assert syncer is not None
        syncer.on_schedule_done(schedule_id)

    engine = AutocmdEngine(config, client, on_manual_schedule_done=_on_schedule_done)
    syncer = ManualScheduleSyncer(paths.schedules_path, paths.schedules_lock_path, engine)
    syncer.load_initial()

    _atomic_write_json(
        paths.pid_path,
        {
            "pid": pid,
            "socket_path": str(paths.socket_path),
            "socket_dev": sock_ident[0],
            "socket_ino": sock_ident[1],
            "started_at": started_at,
        },
    )
    _atomic_write_json(
        paths.status_path,
        _build_status_payload(
            paths=paths,
            running=True,
            pid=pid,
            started_at=started_at,
            engine=engine,
            config_error=config_error,
        ),
    )

    logger.info(
        "Started herdr-autocmd watcher (pid=%d, socket=%s, rules=%d)",
        pid,
        paths.socket_path,
        len(config.rules),
    )

    ticks = 0
    consecutive_conn_errors = 0
    refused_since: float | None = None

    try:
        while not stop_requested:
            # Exit cleanly if Herdr stopped or performed live handoff (new socket inode).
            current_ident = _socket_identity(paths.socket_path)
            if current_ident != sock_ident:
                logger.info(
                    "Herdr socket changed or removed (%s); exiting watcher.",
                    paths.socket_path,
                )
                break

            # Hot-reload rules.toml when modified.
            current_mtime = _file_mtime_ns(paths.rules_path)
            if current_mtime is not None and current_mtime != rules_mtime:
                rules_mtime = current_mtime
                try:
                    new_config = load_config(paths.rules_path)
                    engine.update_config(new_config)
                    config_error = None
                    logger.info(
                        "Reloaded %s (%d rules)",
                        paths.rules_path,
                        len(new_config.rules),
                    )
                except ConfigError as exc:
                    config_error = str(exc)
                    logger.error(
                        "Keeping previous rules; failed to reload %s: %s",
                        paths.rules_path,
                        exc,
                    )

            # Sync manual one-shot schedules whenever schedules.json changes.
            syncer.sync_if_changed()

            try:
                engine.tick()
                consecutive_conn_errors = 0
                refused_since = None
            except HerdrConnectionError as exc:
                consecutive_conn_errors += 1
                logger.warning(
                    "Herdr connection error (%d): %s", consecutive_conn_errors, exc
                )
                if _socket_identity(paths.socket_path) != sock_ident:
                    logger.info("Herdr server appears to have stopped; exiting watcher.")
                    break
                if not _nobody_listens(exc):
                    refused_since = None
                elif refused_since is None:
                    refused_since = time.monotonic()
                elif time.monotonic() - refused_since >= REFUSED_EXIT_SECONDS:
                    logger.info("Herdr server appears to have stopped; exiting watcher.")
                    break
            except Exception:
                logger.exception("Unexpected error during autocmd tick")

            # Re-check schedules right after tick() so concurrent additions during firing aren't delayed.
            if syncer.dirty:
                syncer.sync_if_changed()

            _atomic_write_json(
                paths.status_path,
                _build_status_payload(
                    paths=paths,
                    running=True,
                    pid=pid,
                    started_at=started_at,
                    engine=engine,
                    config_error=config_error,
                ),
            )

            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                break

            wait_seconds = engine.config.poll_interval_seconds
            next_due = engine.next_due_seconds()
            if consecutive_conn_errors:
                wait_seconds = _retry_delay(wait_seconds, consecutive_conn_errors)
            elif next_due is not None:
                wait_seconds = min(wait_seconds, max(0.1, next_due))

            sleep_until = time.monotonic() + wait_seconds
            while not stop_requested and time.monotonic() < sleep_until:
                remaining = sleep_until - time.monotonic()
                time.sleep(min(0.25, max(0.0, remaining)))
    finally:
        _atomic_write_json(
            paths.status_path,
            _build_status_payload(
                paths=paths,
                running=False,
                pid=None,
                started_at=started_at,
                engine=engine,
                config_error=config_error,
            ),
        )
        try:
            paths.pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        finally:
            lock_handle.close()
        logger.info("Stopped herdr-autocmd watcher (pid=%d).", pid)

    return 0
