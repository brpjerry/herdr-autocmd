"""Configuration loader and validator for Herdr Autocmd."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import tomllib
from typing import Any

VALID_SOURCES = frozenset({"visible", "recent", "recent_unwrapped", "detection"})
VALID_TIMINGS = frozenset({"immediate", "delay", "parse_reset"})
VALID_SEND_MODES = frozenset({"auto", "agent_prompt", "pane_input"})

# Defaults for rules that recover from an error ("delay" and "parse_reset"): one first try,
# then one more after each wait. "immediate" rules answer prompts and have no limit.
DEFAULT_RETRY_WAITS_SECONDS = (60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0)
DEFAULT_MAX_TRIES = len(DEFAULT_RETRY_WAITS_SECONDS) + 1

# Longest time any setting accepts: one year. Due times far beyond that cannot be computed.
MAX_SECONDS = 365 * 24 * 60 * 60


class ConfigError(ValueError):
    """Raised when rules.toml contains invalid configuration."""


@dataclass(frozen=True)
class Rule:
    id: str
    enabled: bool
    description: str
    regex: re.Pattern[str] | None
    regex_raw: str | None
    substring: str | None
    agents: tuple[str, ...]
    lines: int
    source: str
    timing: str
    delay_seconds: float
    buffer_seconds: float
    fallback_delay_seconds: float | None
    max_wait_seconds: float
    cooldown_seconds: float
    max_tries: int
    retry_waits_seconds: tuple[float, ...]
    only_when_idle: bool
    cancel_on_activity: bool
    send: str
    send_mode: str

    def matches_agent(self, agent: str | None, display_agent: str | None = None) -> bool:
        """Return True if this rule applies to a pane with the given agent metadata."""
        if not self.agents:
            return True
        candidates = []
        if agent:
            candidates.append(agent.strip().lower())
        if display_agent:
            candidates.append(display_agent.strip().lower())
        if not candidates:
            return False
        for candidate in candidates:
            if candidate in self.agents:
                return True
        return False


@dataclass(frozen=True)
class Config:
    poll_interval_seconds: float
    default_lines: int
    default_source: str
    notify: bool
    max_wait_seconds: float
    rules: tuple[Rule, ...]


def ensure_config_file(config_dir: Path, default_rules_path: Path) -> tuple[Path, bool]:
    """Ensure rules.toml exists in config_dir, seeding from default_rules_path if missing."""
    config_dir.mkdir(parents=True, exist_ok=True)
    rules_path = config_dir / "rules.toml"
    if rules_path.exists():
        return rules_path, False
    shutil.copyfile(default_rules_path, rules_path)
    return rules_path, True


def _as_float(
    value: Any, field: str, *, minimum: float = 0.0, too_large_hint: str = ""
) -> float:
    """Check a number of seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{field} must be a number")
    if value < minimum:
        raise ConfigError(f"{field} must be >= {minimum}")
    if not value <= MAX_SECONDS:  # Written this way to refuse nan as well.
        raise ConfigError(
            f"{field} must be at most {MAX_SECONDS} seconds (one year){too_large_hint}"
        )
    return float(value)


def _as_int(value: Any, field: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{field} must be an integer")
    if value < minimum:
        raise ConfigError(f"{field} must be >= {minimum}")
    return value


def _as_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{field} must be a boolean")
    return value


def parse_config_text(text: str) -> Config:
    """Parse and validate TOML config text into a Config object."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML: {exc}") from exc

    poll_interval_seconds = _as_float(
        raw.get("poll_interval_seconds", 2.0), "poll_interval_seconds", minimum=0.2
    )
    default_lines = _as_int(raw.get("default_lines", 25), "default_lines", minimum=1)
    default_source = raw.get("default_source", "recent_unwrapped")
    if not isinstance(default_source, str) or default_source not in VALID_SOURCES:
        raise ConfigError(
            f"default_source must be one of {sorted(VALID_SOURCES)}"
        )
    notify = _as_bool(raw.get("notify", True), "notify")
    max_wait_seconds = _as_float(
        raw.get("max_wait_seconds", 86400.0), "max_wait_seconds", minimum=1.0
    )

    raw_rules = raw.get("rules", [])
    if not isinstance(raw_rules, list):
        raise ConfigError("rules must be an array of tables ([[rules]])")

    rules: list[Rule] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            raise ConfigError(f"rules[{idx}] must be a table")
        rule_id = item.get("id")
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise ConfigError(f"rules[{idx}].id must be a non-empty string")
        rule_id = rule_id.strip()
        if rule_id in seen_ids:
            raise ConfigError(f"duplicate rule id '{rule_id}'")
        seen_ids.add(rule_id)

        enabled = _as_bool(item.get("enabled", True), f"rules[{rule_id}].enabled")
        description = item.get("description", "")
        if not isinstance(description, str):
            raise ConfigError(f"rules[{rule_id}].description must be a string")

        regex_raw = item.get("regex")
        substring = item.get("substring")
        if regex_raw is None and substring is None:
            raise ConfigError(f"rules[{rule_id}] must specify 'regex' or 'substring'")
        if regex_raw is not None and substring is not None:
            raise ConfigError(
                f"rules[{rule_id}] cannot specify both 'regex' and 'substring'"
            )

        compiled_regex: re.Pattern[str] | None = None
        if regex_raw is not None:
            if not isinstance(regex_raw, str) or not regex_raw:
                raise ConfigError(f"rules[{rule_id}].regex must be a non-empty string")
            try:
                compiled_regex = re.compile(regex_raw, re.MULTILINE)
            except re.error as exc:
                raise ConfigError(
                    f"rules[{rule_id}].regex is invalid: {exc}"
                ) from exc

        if substring is not None:
            if not isinstance(substring, str) or not substring:
                raise ConfigError(
                    f"rules[{rule_id}].substring must be a non-empty string"
                )

        raw_agents = item.get("agents", [])
        if not isinstance(raw_agents, list) or not all(
            isinstance(a, str) and a.strip() for a in raw_agents
        ):
            raise ConfigError(
                f"rules[{rule_id}].agents must be a list of non-empty strings"
            )
        agents = tuple(a.strip().lower() for a in raw_agents)

        lines = _as_int(
            item.get("lines", default_lines), f"rules[{rule_id}].lines", minimum=1
        )
        source = item.get("source", default_source)
        if not isinstance(source, str) or source not in VALID_SOURCES:
            raise ConfigError(
                f"rules[{rule_id}].source must be one of {sorted(VALID_SOURCES)}"
            )

        timing = item.get("timing", "immediate")
        if not isinstance(timing, str) or timing not in VALID_TIMINGS:
            raise ConfigError(
                f"rules[{rule_id}].timing must be one of {sorted(VALID_TIMINGS)}"
            )

        delay_seconds = _as_float(
            item.get("delay_seconds", 0.0),
            f"rules[{rule_id}].delay_seconds",
            minimum=0.0,
        )
        buffer_seconds = _as_float(
            item.get("buffer_seconds", 60.0),
            f"rules[{rule_id}].buffer_seconds",
            minimum=0.0,
        )
        raw_fallback = item.get("fallback_delay_seconds")
        fallback_delay_seconds: float | None = None
        if raw_fallback is not None:
            fallback_delay_seconds = _as_float(
                raw_fallback,
                f"rules[{rule_id}].fallback_delay_seconds",
                minimum=0.0,
            )

        rule_max_wait = _as_float(
            item.get("max_wait_seconds", max_wait_seconds),
            f"rules[{rule_id}].max_wait_seconds",
            minimum=1.0,
        )
        cooldown_seconds = _as_float(
            item.get("cooldown_seconds", 60.0),
            f"rules[{rule_id}].cooldown_seconds",
            minimum=0.0,
            too_large_hint=f"; use {MAX_SECONDS} to send practically only once",
        )
        recovers = timing != "immediate"
        max_tries = _as_int(
            item.get("max_tries", DEFAULT_MAX_TRIES if recovers else 0),
            f"rules[{rule_id}].max_tries",
            minimum=0,
        )
        raw_waits = item.get(
            "retry_waits_seconds", list(DEFAULT_RETRY_WAITS_SECONDS) if recovers else []
        )
        if not isinstance(raw_waits, list):
            raise ConfigError(
                f"rules[{rule_id}].retry_waits_seconds must be a list of numbers"
            )
        retry_waits_seconds = tuple(
            _as_float(wait, f"rules[{rule_id}].retry_waits_seconds[{i}]")
            for i, wait in enumerate(raw_waits)
        )
        only_when_idle = _as_bool(
            item.get("only_when_idle", True), f"rules[{rule_id}].only_when_idle"
        )
        cancel_on_activity = _as_bool(
            item.get("cancel_on_activity", True),
            f"rules[{rule_id}].cancel_on_activity",
        )

        send = item.get("send")
        if not isinstance(send, str):
            raise ConfigError(f"rules[{rule_id}].send must be a string")

        send_mode = item.get("send_mode", "auto")
        if not isinstance(send_mode, str) or send_mode not in VALID_SEND_MODES:
            raise ConfigError(
                f"rules[{rule_id}].send_mode must be one of {sorted(VALID_SEND_MODES)}"
            )
        if not send and send_mode == "agent_prompt":
            raise ConfigError(
                f"rules[{rule_id}].send cannot be empty when send_mode is 'agent_prompt'"
            )

        rules.append(
            Rule(
                id=rule_id,
                enabled=enabled,
                description=description,
                regex=compiled_regex,
                regex_raw=regex_raw,
                substring=substring,
                agents=agents,
                lines=lines,
                source=source,
                timing=timing,
                delay_seconds=delay_seconds,
                buffer_seconds=buffer_seconds,
                fallback_delay_seconds=fallback_delay_seconds,
                max_wait_seconds=rule_max_wait,
                cooldown_seconds=cooldown_seconds,
                max_tries=max_tries,
                retry_waits_seconds=retry_waits_seconds,
                only_when_idle=only_when_idle,
                cancel_on_activity=cancel_on_activity,
                send=send,
                send_mode=send_mode,
            )
        )

    return Config(
        poll_interval_seconds=poll_interval_seconds,
        default_lines=default_lines,
        default_source=default_source,
        notify=notify,
        max_wait_seconds=max_wait_seconds,
        rules=tuple(rules),
    )


def load_config(path: Path) -> Config:
    """Read and parse rules.toml from disk."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"failed to read {path}: {exc}") from exc
    return parse_config_text(text)
