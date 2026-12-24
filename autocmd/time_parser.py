"""Parse reset times and durations from AI agent rate-limit messages."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone, tzinfo
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Common fixed-offset timezone abbreviations as fallback when an IANA zone is not given.
TZ_ABBREV_OFFSETS: dict[str, int] = {
    "UTC": 0,
    "GMT": 0,
    "Z": 0,
    "PST": -8,
    "PDT": -7,
    "MST": -7,
    "MDT": -6,
    "CST": -6,
    "CDT": -5,
    "EST": -5,
    "EDT": -4,
    "AKST": -9,
    "AKDT": -8,
    "HST": -10,
    "CET": 1,
    "CEST": 2,
    "BST": 1,
    "JST": 9,
}

MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

# Grace window for small server/client clock skew on clock-only times (e.g. "resets 5pm" at 5:00:15 PM).
CLOCK_SKEW_GRACE_SECONDS = 120

_PIPE_EPOCH_RE = re.compile(r"\|(\d{10})\b")

_ISO_DATETIME_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)\b"
)

_DURATION_PART_RE = re.compile(
    r"(\d+)\s*(days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![A-Za-z])",
    re.IGNORECASE,
)

_RELATIVE_CUE_RE = re.compile(
    r"(?:resets?\s+(?:in|after)|try\s+again\s+(?:in|after)|available\s+(?:in|after)|wait\s+|in\s+)"
    r"((?:\d+\s*(?:days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![A-Za-z])[\s,]*(?:and\s+)?)+)",
    re.IGNORECASE,
)

_FULL_DURATION_RE = re.compile(
    r"^\s*((?:\d+\s*(?:days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m|seconds?|secs?|sec|s)(?![A-Za-z])[\s,]*(?:and\s+)?)+)\s*$",
    re.IGNORECASE,
)

_MONTH_NAMES_PATTERN = "|".join(
    sorted(MONTH_MAP.keys(), key=len, reverse=True)
)

_TZ_TAIL_PATTERN = (
    r"(?:\s*\((?P<iana>[A-Za-z0-9_/+.-]+)\)|\s+\b(?P<abbrev>"
    + "|".join(sorted(TZ_ABBREV_OFFSETS.keys(), key=len, reverse=True))
    + r")\b)?"
)

_DATE_TIME_RE = re.compile(
    rf"(?:resets?\s+(?:on\s+|at\s+)?|try\s+again\s+(?:on\s+|at\s+)?|available\s+(?:on\s+|at\s+)?|until\s+)?"
    rf"\b(?P<month>{_MONTH_NAMES_PATTERN})\.?\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?"
    rf"(?:,?\s+(?P<year>\d{{4}}))?"
    rf"(?:,?\s+(?:at\s+)?|\s+at\s+)"
    rf"(?P<hour>\d{{1,2}})(?::(?P<minute>\d{{2}})(?::(?P<second>\d{{2}}))?)?"
    rf"(?:\s*(?P<ampm>am|pm)\b)?"
    + _TZ_TAIL_PATTERN,
    re.IGNORECASE,
)

_CLOCK_TIME_RE = re.compile(
    r"(?:resets?\s+(?:at\s+)?|try\s+again\s+(?:at\s+)?|available\s+(?:at\s+)?|until\s+|at\s+)"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2})(?::(?P<second>\d{2}))?)?"
    r"(?:\s*(?P<ampm>am|pm)\b)?"
    + _TZ_TAIL_PATTERN,
    re.IGNORECASE,
)

_SCHEDULE_DAY_CLOCK_RE = re.compile(
    r"^(?P<day_kw>today|tomorrow)(?:\s+at)?\s+"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2})(?::(?P<second>\d{2}))?)?"
    r"(?:\s*(?P<ampm>am|pm)\b)?"
    + _TZ_TAIL_PATTERN
    + r"$",
    re.IGNORECASE,
)

_SCHEDULE_CLOCK_RE = re.compile(
    r"^(?:at\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2})(?::(?P<second>\d{2}))?)?"
    r"(?:\s*(?P<ampm>am|pm)\b)?"
    + _TZ_TAIL_PATTERN
    + r"$",
    re.IGNORECASE,
)

_SCHEDULE_DATE_TIME_RE = re.compile(
    rf"^(?:on\s+|at\s+)?"
    rf"(?P<month>{_MONTH_NAMES_PATTERN})\.?\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?"
    rf"(?:,?\s+(?P<year>\d{{4}}))?"
    rf"(?:,?\s+(?:at\s+)?|\s+at\s+)"
    rf"(?P<hour>\d{{1,2}})(?::(?P<minute>\d{{2}})(?::(?P<second>\d{{2}}))?)?"
    rf"(?:\s*(?P<ampm>am|pm)\b)?"
    + _TZ_TAIL_PATTERN
    + r"$",
    re.IGNORECASE,
)

_SCHEDULE_ISO_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)$"
)


@dataclass(frozen=True)
class ParsedReset:
    target_time: datetime
    kind: str
    raw_match: str


def format_local_datetime(dt: datetime) -> str:
    """Format a datetime in local time with 12-hour AM/PM clock (American English)."""
    local_dt = dt.astimezone()
    hour = local_dt.hour % 12 or 12
    ampm = "AM" if local_dt.hour < 12 else "PM"
    month = local_dt.strftime("%b")
    return f"{month} {local_dt.day}, {local_dt.year} {hour}:{local_dt.minute:02d}:{local_dt.second:02d} {ampm}"


def _local_zone(now: datetime) -> tzinfo | None:
    """The timezone of a time that names none. None is the one of this computer, as in astimezone().

    datetime.now().astimezone() only knows the current offset, which is wrong for a time after
    the next clock change.
    """
    return None if isinstance(now.tzinfo, timezone) else now.tzinfo


def _in_zone(naive: datetime, tz: tzinfo | None, now: datetime) -> datetime:
    """Read a date and time without a timezone as one in tz (see _local_zone)."""
    if tz is not None:
        return naive.replace(tzinfo=tz)
    # The current offset is right unless the clocks change. It also tells which one is meant when
    # they were just set back and an hour comes twice.
    as_now = naive.replace(tzinfo=now.tzinfo)
    return as_now if as_now.astimezone().replace(tzinfo=None) == naive else naive.astimezone()


def _resolve_timezone(
    iana: str | None, abbrev: str | None, default_tz: tzinfo | None, *, strict: bool = False
) -> tzinfo | None:
    """Find a named timezone, or use default_tz if there is no such timezone.

    With strict, an unknown name is a ValueError.
    """
    if iana:
        cleaned = iana.strip()
        upper = cleaned.upper()
        if upper in TZ_ABBREV_OFFSETS:
            return timezone(timedelta(hours=TZ_ABBREV_OFFSETS[upper]))
        try:
            return ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            if strict:
                raise ValueError(f"{cleaned!r} is not a timezone") from exc
    if abbrev:
        upper = abbrev.strip().upper()
        if upper in TZ_ABBREV_OFFSETS:
            return timezone(timedelta(hours=TZ_ABBREV_OFFSETS[upper]))
    return default_tz


def _parse_clock_components(
    hour_str: str,
    minute_str: str | None,
    second_str: str | None,
    ampm: str | None,
) -> time | None:
    hour = int(hour_str)
    minute = int(minute_str) if minute_str is not None else 0
    second = int(second_str) if second_str is not None else 0
    if minute > 59 or second > 59:
        return None
    if ampm:
        if hour < 1 or hour > 12:
            return None
        lower = ampm.lower()
        if lower == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return time(hour, minute, second)
    # Without AM/PM, require explicit minutes (e.g. 17:30) to avoid matching stray integers.
    if minute_str is None:
        return None
    if hour > 23:
        return None
    return time(hour, minute, second)


def _parse_relative_duration(text: str, now: datetime) -> ParsedReset | None:
    for match in _RELATIVE_CUE_RE.finditer(text):
        span = match.group(1)
        total_seconds = 0
        for num_str, unit in _DURATION_PART_RE.findall(span):
            num = int(num_str)
            u = unit.lower()
            if u.startswith("d"):
                total_seconds += num * 86400
            elif u.startswith("h"):
                total_seconds += num * 3600
            elif u.startswith("m"):
                total_seconds += num * 60
            elif u.startswith("s"):
                total_seconds += num
        if total_seconds > 0:
            return ParsedReset(
                target_time=now + timedelta(seconds=total_seconds),
                kind="relative",
                raw_match=match.group(0).strip(),
            )
    return None


def _parse_pipe_epoch(text: str, now: datetime) -> ParsedReset | None:
    match = _PIPE_EPOCH_RE.search(text)
    if not match:
        return None
    epoch = int(match.group(1))
    # Sanity check: within -1 hour to +30 days from now.
    now_ts = now.timestamp()
    if epoch < now_ts - 3600 or epoch > now_ts + 30 * 86400:
        return None
    target = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(now.tzinfo)
    if target < now:
        target = now
    return ParsedReset(target_time=target, kind="epoch", raw_match=match.group(0))


def _parse_iso_datetime(text: str, now: datetime) -> ParsedReset | None:
    match = _ISO_DATETIME_RE.search(text)
    if not match:
        return None
    raw = match.group(1)
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    local_tz = _local_zone(now)
    try:
        dt = datetime.fromisoformat(normalized)
        dt = _in_zone(dt, local_tz, now) if dt.tzinfo is None else dt.astimezone(local_tz)
    except ValueError:
        return None
    if dt < now - timedelta(seconds=CLOCK_SKEW_GRACE_SECONDS):
        return None
    if dt < now:
        dt = now
    return ParsedReset(target_time=dt, kind="datetime", raw_match=raw)


def _parse_date_and_time(text: str, now: datetime) -> ParsedReset | None:
    local_tz = _local_zone(now)
    for match in _DATE_TIME_RE.finditer(text):
        clock = _parse_clock_components(
            match.group("hour"),
            match.group("minute"),
            match.group("second"),
            match.group("ampm"),
        )
        if clock is None:
            continue
        month = MONTH_MAP[match.group("month").lower()]
        day = int(match.group("day"))
        tz = _resolve_timezone(match.group("iana"), match.group("abbrev"), local_tz)
        now_in_tz = now.astimezone(tz)
        year = int(match.group("year")) if match.group("year") else now_in_tz.year
        try:
            candidate = _in_zone(
                datetime(year, month, day, clock.hour, clock.minute, clock.second), tz, now
            )
        except ValueError:
            continue
        if not match.group("year") and candidate < now_in_tz - timedelta(days=1):
            try:
                candidate = _in_zone(
                    datetime(year + 1, month, day, clock.hour, clock.minute, clock.second), tz, now
                )
            except ValueError:
                continue
        target = candidate.astimezone(local_tz)
        if target < now - timedelta(seconds=CLOCK_SKEW_GRACE_SECONDS):
            continue
        if target < now:
            target = now
        return ParsedReset(
            target_time=target, kind="datetime", raw_match=match.group(0).strip()
        )
    return None


def _parse_clock_time(text: str, now: datetime) -> ParsedReset | None:
    local_tz = _local_zone(now)
    for match in _CLOCK_TIME_RE.finditer(text):
        clock = _parse_clock_components(
            match.group("hour"),
            match.group("minute"),
            match.group("second"),
            match.group("ampm"),
        )
        if clock is None:
            continue
        tz = _resolve_timezone(match.group("iana"), match.group("abbrev"), local_tz)
        now_in_tz = now.astimezone(tz)
        today = now_in_tz.date()
        candidate = _in_zone(datetime.combine(today, clock), tz, now)
        if candidate < now_in_tz - timedelta(seconds=CLOCK_SKEW_GRACE_SECONDS):
            candidate = _in_zone(datetime.combine(today + timedelta(days=1), clock), tz, now)
        elif candidate < now_in_tz:
            candidate = now_in_tz
        target = candidate.astimezone(local_tz)
        return ParsedReset(
            target_time=target, kind="clock", raw_match=match.group(0).strip()
        )
    return None


def parse_reset_time(text: str, now: datetime | None = None) -> ParsedReset | None:
    """Parse a reset timestamp or relative duration from rate-limit text.

    Returns a ParsedReset whose target_time is timezone-aware, or None if no reset time can be
    extracted. A time that names no timezone is a local time.
    """
    current = now if now is not None else datetime.now().astimezone()
    if current.tzinfo is None:
        current = current.astimezone()

    for parser in (
        _parse_pipe_epoch,
        _parse_iso_datetime,
        _parse_relative_duration,
        _parse_date_and_time,
        _parse_clock_time,
    ):
        result = parser(text, current)
        if result is not None:
            return result
    return None


def _parse_schedule_at(at: str, current: datetime) -> ParsedReset:
    """Parse an explicit --at schedule time without rate-limit past-time grace clamping."""
    cleaned = at.strip()
    if not cleaned:
        raise ValueError("time cannot be empty")

    local_tz = _local_zone(current)

    # 1. Explicit ISO datetime (e.g. 2026-12-09T09:00 or 2026-12-09 09:00)
    iso_match = _SCHEDULE_ISO_RE.fullmatch(cleaned)
    if iso_match:
        raw = iso_match.group(1)
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(normalized)
            dt = _in_zone(dt, local_tz, current) if dt.tzinfo is None else dt.astimezone(local_tz)
        except ValueError as exc:
            raise ValueError(f"could not parse time {at!r}: {exc}") from exc
        if dt <= current:
            raise ValueError(f"scheduled time {at!r} is in the past")
        return ParsedReset(target_time=dt, kind="datetime", raw_match=f"at {raw}")

    # 2. "today <clock>" / "tomorrow <clock>"
    day_match = _SCHEDULE_DAY_CLOCK_RE.fullmatch(cleaned)
    if day_match:
        clock = _parse_clock_components(
            day_match.group("hour"),
            day_match.group("minute"),
            day_match.group("second"),
            day_match.group("ampm"),
        )
        if clock is not None:
            tz = _resolve_timezone(
                day_match.group("iana"), day_match.group("abbrev"), local_tz, strict=True
            )
            now_in_tz = current.astimezone(tz)
            day_offset = 1 if day_match.group("day_kw").lower() == "tomorrow" else 0
            target_date = now_in_tz.date() + timedelta(days=day_offset)
            candidate = _in_zone(datetime.combine(target_date, clock), tz, current)
            target = candidate.astimezone(local_tz)
            if target <= current:
                raise ValueError(f"scheduled time {at!r} is in the past")
            return ParsedReset(
                target_time=target, kind="datetime", raw_match=f"at {cleaned}"
            )

    # 3. Explicit month/day + time (e.g. "Dec 9, 3:52 PM", "Dec 9 2026 15:52")
    date_match = _SCHEDULE_DATE_TIME_RE.fullmatch(cleaned)
    if date_match:
        clock = _parse_clock_components(
            date_match.group("hour"),
            date_match.group("minute"),
            date_match.group("second"),
            date_match.group("ampm"),
        )
        if clock is not None:
            month = MONTH_MAP[date_match.group("month").lower()]
            day = int(date_match.group("day"))
            tz = _resolve_timezone(
                date_match.group("iana"), date_match.group("abbrev"), local_tz, strict=True
            )
            now_in_tz = current.astimezone(tz)
            explicit_year = date_match.group("year")
            year = int(explicit_year) if explicit_year else now_in_tz.year
            try:
                candidate = _in_zone(
                    datetime(year, month, day, clock.hour, clock.minute, clock.second), tz, current
                )
            except ValueError as exc:
                raise ValueError(f"invalid date in {at!r}: {exc}") from exc
            if not explicit_year and candidate.date() < now_in_tz.date():
                try:
                    candidate = _in_zone(
                        datetime(year + 1, month, day, clock.hour, clock.minute, clock.second),
                        tz,
                        current,
                    )
                except ValueError as exc:
                    raise ValueError(f"invalid date in {at!r}: {exc}") from exc
            target = candidate.astimezone(local_tz)
            if target <= current:
                raise ValueError(f"scheduled time {at!r} is in the past")
            return ParsedReset(
                target_time=target, kind="datetime", raw_match=f"at {cleaned}"
            )

    # 4. Bare clock time (e.g. "3:52am", "15:52", "5pm (America/Los_Angeles)")
    clock_match = _SCHEDULE_CLOCK_RE.fullmatch(cleaned)
    if clock_match:
        clock = _parse_clock_components(
            clock_match.group("hour"),
            clock_match.group("minute"),
            clock_match.group("second"),
            clock_match.group("ampm"),
        )
        if clock is not None:
            tz = _resolve_timezone(
                clock_match.group("iana"), clock_match.group("abbrev"), local_tz, strict=True
            )
            now_in_tz = current.astimezone(tz)
            today = now_in_tz.date()
            candidate = _in_zone(datetime.combine(today, clock), tz, current)
            if candidate <= now_in_tz:
                candidate = _in_zone(datetime.combine(today + timedelta(days=1), clock), tz, current)
            target = candidate.astimezone(local_tz)
            raw_label = cleaned if cleaned.lower().startswith("at ") else f"at {cleaned}"
            return ParsedReset(target_time=target, kind="clock", raw_match=raw_label)

    raise ValueError(
        f"could not parse time {at!r} (examples: '3:52am', '15:52', 'tomorrow 9am', 'Dec 6, 3:52 PM')"
    )


def parse_schedule_time(
    *,
    at: str | None = None,
    delay: str | None = None,
    now: datetime | None = None,
) -> ParsedReset:
    """Parse an explicit --at timestamp/clock time or --in duration for a manual schedule."""
    if (at is None) == (delay is None):
        raise ValueError("specify exactly one of --at or --in")

    current = now if now is not None else datetime.now().astimezone()
    if current.tzinfo is None:
        current = current.astimezone()

    if delay is not None:
        cleaned = delay.strip()
        if not cleaned:
            raise ValueError("duration cannot be empty")
        if cleaned.isdigit():
            seconds = int(cleaned)
            if seconds <= 0:
                raise ValueError("duration must be positive")
            return ParsedReset(
                target_time=current + timedelta(seconds=seconds),
                kind="relative",
                raw_match=f"in {seconds}s",
            )
        if not _FULL_DURATION_RE.fullmatch(cleaned):
            raise ValueError(
                f"could not parse duration {delay!r} (examples: '15m', '2h10m', '90s')"
            )
        parsed = _parse_relative_duration(f"in {cleaned}", current)
        if parsed is None:
            raise ValueError(
                f"could not parse duration {delay!r} (examples: '15m', '2h10m', '90s')"
            )
        return parsed

    assert at is not None
    return _parse_schedule_at(at, current)


def parse_flexible_schedule_time(
    spec: str, *, now: datetime | None = None
) -> ParsedReset:
    """Parse either a relative duration ('15m', 'in 2h') or an explicit time ('3:52am', 'tomorrow 9am')."""
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("schedule time cannot be empty")
    lower = cleaned.lower()
    if lower.startswith("in "):
        return parse_schedule_time(delay=cleaned[3:], now=now)
    if lower.startswith("at "):
        return parse_schedule_time(at=cleaned[3:], now=now)
    if cleaned.isdigit() or _FULL_DURATION_RE.fullmatch(cleaned):
        return parse_schedule_time(delay=cleaned, now=now)
    return parse_schedule_time(at=cleaned, now=now)
