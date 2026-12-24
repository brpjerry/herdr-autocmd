"""Core matching, deduplication, scheduling, and execution engine for Herdr Autocmd."""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re
from typing import Any, Callable

from .config import Config, Rule
from .herdr_client import (
    HerdrApiError,
    HerdrClientProtocol,
    HerdrConnectionError,
    PaneSnapshot,
)
from .schedules import ManualSchedule
from .time_parser import format_local_datetime, parse_reset_time

logger = logging.getLogger("herdr_autocmd")

# How long typed text gets to show up in a pane before an unanswered send is judged.
UNANSWERED_SEND_RECHECK_SECONDS = 2.0

# A message that comes back later than this after a send (plus the rule's cooldown) is a new
# problem: the send worked, so the rule's tries start over.
RETRY_WINDOW_SECONDS = 300.0

# How long a due send waits for the agent it is meant for. Agent detection can drop out for a
# moment, but a pane that stays without the agent is being used for something else.
AGENT_RETURN_SECONDS = 600.0

# What Herdr answers when it typed nothing because no agent was ready for a prompt. That can pass:
# the agent is still starting, or a program it runs is in the foreground.
NOT_READY_CODES = frozenset({"agent_not_ready", "agent_not_found"})

# How often a send that did not go out is tried, and how far apart: for four and a half minutes.
SEND_TRIES = 10
SEND_RETRY_SECONDS = 30.0

# How often a text is sent that Herdr did not answer and that did not show up in the pane. A
# program that hangs can still read each of these copies later.
UNANSWERED_SENDS = 2


@dataclass(frozen=True)
class MatchResult:
    snippet: str
    parse_window: str
    match_start: int
    match_end: int
    match_count: int


@dataclass
class UnansweredSend:
    """A send that went out but got no answer, so Herdr may or may not have typed it."""

    text_before: str | None
    recheck_at: datetime | None = None


@dataclass
class ScheduledAction:
    terminal_id: str
    pane_id: str
    rule_id: str
    send: str
    send_mode: str
    due_at: datetime
    created_at: datetime
    matched_snippet: str
    reason: str
    cancel_on_activity: bool
    only_when_idle: bool
    cooldown_seconds: float
    has_agent_filter: bool
    manual_schedule_id: str | None = None
    press_enter: bool = True
    target_label: str | None = None
    # Why an overdue action is still waiting: "working", "blocked", "unreachable", "agent gone",
    # "error", "not ready", or "unconfirmed" while an earlier send to the same pane is checked.
    deferred_status: str | None = None
    # What a manual schedule's pane showed when it was made (see ManualSchedule).
    agent_kind: str | None = None
    # Since when a due send finds its pane without the agent, or the shell, it is meant for.
    agent_gone_since: datetime | None = None
    # True for a send that is due at once with only_when_idle = false: a retry, like the
    # first try, goes out whatever the pane is doing.
    any_status: bool = False
    unanswered: UnansweredSend | None = None
    unanswered_sends: int = 0
    # Tries that failed before Herdr typed anything, and when the next one is due.
    failed_tries: int = 0
    retry_at: datetime | None = None
    # What the pane showed at the first try, or when a rule's message was found.
    seen_text: str | None = None


@dataclass
class RulePaneState:
    handled_current_match: bool = False
    last_matched_snippet: str = ""
    last_match_count: int = 0
    last_sent_count_before_match: int = 0
    # Lines below the last handled match that already contained our text, such as a hint.
    sent_lines_below_match: Counter[str] = field(default_factory=Counter)
    # The last handled match and the lines above it, as last seen, from the bottom up.
    lines_up_from_match: list[str] = field(default_factory=list)
    # How many lines stood below that match at first. If they go away, as many can appear above.
    lines_below_match: int = 0
    # True once our text stood behind the last handled match, on the same line.
    answer_on_line: bool = False
    # Lines with our text that showed up below the last handled match.
    answer_lines: Counter[str] = field(default_factory=Counter)
    cooldown_until: datetime | None = None
    last_sent_text: str | None = None
    last_fired_at: datetime | None = None
    tries: int = 0
    # True once Herdr confirmed that our text was sent for the last handled match.
    answered_last_match: bool = False
    # The match a cooldown is holding back, and when it was first seen.
    held_snippet: str = ""
    held_since: datetime | None = None
    # The send that activity cancelled, kept in case the pane goes idle again before it is due.
    interrupted: ScheduledAction | None = None


def find_rule_match(rule: Rule, text: str) -> MatchResult | None:
    """Find the bottom-most match of rule in text, plus trailing lines for reset parsing."""
    if not text:
        return None

    last_start = -1
    last_end = -1
    count = 0

    if rule.regex is not None:
        for m in rule.regex.finditer(text):
            count += 1
            last_start = m.start()
            last_end = m.end()
    elif rule.substring is not None:
        start = 0
        sub_len = len(rule.substring)
        while True:
            idx = text.find(rule.substring, start)
            if idx == -1:
                break
            count += 1
            last_start = idx
            last_end = idx + sub_len
            start = idx + max(1, sub_len)

    if count == 0:
        return None

    # Expand to full lines around the bottom-most match for stable deduplication,
    # and include up to 3 trailing lines so multi-line reset notices (like Gemini/Antigravity) parse cleanly.
    line_start = text.rfind("\n", 0, last_start) + 1
    line_end = text.find("\n", last_end)
    if line_end == -1:
        line_end = len(text)
    snippet = " ".join(text[line_start:line_end].split())

    after_text = text[line_start:]
    after_lines = after_text.splitlines()
    parse_window = "\n".join(after_lines[:4])

    return MatchResult(
        snippet=snippet,
        parse_window=parse_window,
        match_start=line_start,
        match_end=line_end,
        match_count=count,
    )


def _count_sent(sent: str, text: str) -> int:
    """Count what was sent in a text, but not inside longer words, such as "r" in "error"."""
    start = r"\b" if re.match(r"\w", sent) else ""
    end = r"\b" if re.search(r"\w\Z", sent) else ""
    return len(re.findall(start + re.escape(sent) + end, text))


def _lines_with(sent: str, text: str) -> Counter[str]:
    """Count the lines of text that contain what was sent (its first line, if it has several).

    Enter alone has no text of its own, so then every line counts.
    """
    first_line = sent.strip().partition("\n")[0]
    return Counter(
        line.strip()
        for line in text.splitlines()
        if line.strip() and (not first_line or _count_sent(first_line, line))
    )


def _carries_answer(line: str, prompt: str, sent: str) -> bool:
    """Whether a line is a prompt with what was sent (its first line) behind it.

    This is how a terminal shows an answer to a question such as "Proceed? [Y/n]".
    """
    answer = " ".join(sent.strip().partition("\n")[0].split())
    if not prompt or not answer or not line.startswith(prompt):
        return False
    return line[len(prompt) :].lstrip().startswith(answer)


def _lines_up_from(match: MatchResult, text: str) -> list[str]:
    """The matched line and the lines above it without empty ones, from the bottom up."""
    lines = [" ".join(line.split()) for line in reversed(text[: match.match_end].splitlines())]
    return [line for line in lines if line]


def _is_another_prompt(before: list[str], now: list[str], lines_gone: int) -> bool:
    """Whether a matched line is a different one than before, although its text is the same.

    Both lists come from _lines_up_from, and lines_gone says how many fewer lines are below the
    prompt than at first. While a prompt waits, output below it can move it up and some lines
    above it can change. A new prompt has the earlier one above it, or if that one scrolled out,
    nothing but new lines.
    """

    def same_from(start: int) -> int:
        """How many lines are as before if the earlier prompt is at this line now."""
        count = 0
        while (
            count < min(len(now) - start, len(before)) and now[start + count] == before[count]
        ):
            count += 1
        return count

    same = same_from(0)
    if same == len(now):
        return False
    for start in range(1, len(now) - 2):
        # Every prompt can have the same few lines above it, so only a longer match counts.
        if same_from(start) == min(len(now) - start, len(before)) > max(same, 2):
            return True

    # The lines right above can be a heading that every prompt has, so look at those further up.
    old, new = before[same:], now[same:]
    if len(new) < 6:
        return False  # On a nearly empty screen, an updated line looks the same as a new prompt.
    if len(old) < 3:
        # Either these lines are new, or they were out of view at first.
        return len(now) - len(before) > lines_gone
    if 2 * sum(a == b for a, b in zip(old, new)) >= min(len(old), len(new)):
        return False

    def groups_of_three(lines: list[str]) -> set[tuple[str, str, str]]:
        """Single lines such as "OK" repeat by chance, three in a row hardly do."""
        return set(zip(lines, lines[1:], lines[2:]))

    # If lines were added or removed right above a waiting prompt, the others only moved.
    shared = groups_of_three(old) & groups_of_three(new)
    old_near, new_near = groups_of_three(old[:6]), groups_of_three(new[:6])
    if 3 * len(shared) >= max(len(old), len(new)) or old_near & new_near:
        return False
    # Fewer shared lines count only close to the prompt, and only if they are not its heading:
    # those further up can belong to older prompts.
    return shared & (old_near | new_near) <= groups_of_three(now[:same])


def _is_replaced(
    rule: Rule, before: str, old: MatchResult, now: str, new: MatchResult, lines_gone: int
) -> bool:
    """Whether a message is another one than before, although its text is the same."""

    def answers_above(text: str, match: MatchResult) -> int:
        return _count_sent(rule.send, text[: match.match_start]) if rule.send else 0

    return (
        new.match_count > old.match_count
        or answers_above(now, new) > answers_above(before, old)
        or _is_another_prompt(_lines_up_from(old, before), _lines_up_from(new, now), lines_gone)
    )


def compute_due_time(
    rule: Rule, parse_window: str, now: datetime
) -> tuple[datetime | None, str]:
    """Compute when a matched rule should fire and a human-readable reason."""
    if rule.timing == "immediate":
        return now, "immediate"

    if rule.timing == "delay":
        due = now + timedelta(seconds=rule.delay_seconds)
        return due, f"fixed delay ({int(rule.delay_seconds)}s)"

    if rule.timing == "parse_reset":
        parsed = parse_reset_time(parse_window, now=now)
        if parsed is not None:
            due = parsed.target_time + timedelta(seconds=rule.buffer_seconds)
            wait_seconds = (due - now).total_seconds()
            if wait_seconds > rule.max_wait_seconds:
                return (
                    None,
                    f"parsed reset ({parsed.raw_match}) exceeds max_wait_seconds ({int(rule.max_wait_seconds)}s)",
                )
            if due < now:
                due = now
            return (
                due,
                f"parsed '{parsed.raw_match}' + {int(rule.buffer_seconds)}s buffer",
            )
        if rule.fallback_delay_seconds is not None:
            due = now + timedelta(seconds=rule.fallback_delay_seconds)
            return (
                due,
                f"reset time not parsed; fallback delay ({int(rule.fallback_delay_seconds)}s)",
            )
        return None, "reset time not parsed and no fallback_delay_seconds configured"

    return None, f"unknown timing mode '{rule.timing}'"


class AutocmdEngine:
    """Watches all panes on a local Herdr server and executes matching rules."""

    def __init__(
        self,
        config: Config,
        client: HerdrClientProtocol,
        *,
        now_fn: Callable[[], datetime] | None = None,
        on_manual_schedule_done: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self._now_fn = now_fn or (lambda: datetime.now().astimezone())
        self._on_manual_schedule_done = on_manual_schedule_done
        self._last_pane_signature: dict[str, tuple[int, str, str | None]] = {}
        # Panes with a new match that a cooldown held back, by terminal_id.
        self._recheck_at: dict[str, datetime] = {}
        self._pending: dict[tuple[str, str], ScheduledAction] = {}
        self._manual_schedules: dict[str, ManualSchedule] = {}
        self._rule_state: dict[tuple[str, str], RulePaneState] = {}
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=50)

    def now(self) -> datetime:
        current = self._now_fn()
        if current.tzinfo is None:
            current = current.astimezone()
        return current

    def update_config(self, config: Config) -> None:
        """Replace configuration (e.g. after rules.toml hot-reload)."""
        self.config = config
        # Force a rescan of all panes against the new rules.
        self._last_pane_signature.clear()
        enabled_ids = {r.id for r in config.rules if r.enabled}
        # Cancel pending actions whose rules were removed or disabled (keep manual schedules).
        for key, action in list(self._pending.items()):
            if action.manual_schedule_id is not None:
                continue
            if key[1] not in enabled_ids:
                removed = self._pending.pop(key)
                self._record_event(
                    "cancelled",
                    rule_id=removed.rule_id,
                    pane_id=removed.pane_id,
                    detail="rule disabled or removed on config reload",
                )

    def sync_manual_schedules(self, schedules: list[ManualSchedule]) -> None:
        """Synchronize persistent manual one-shot schedules into the engine."""
        incoming = {s.id: s for s in schedules}
        self._manual_schedules = incoming

        # Remove any pending manual actions that were cancelled externally.
        for key, action in list(self._pending.items()):
            if (
                action.manual_schedule_id is not None
                and action.manual_schedule_id not in incoming
            ):
                removed = self._pending.pop(key)
                self._record_event(
                    "cancelled",
                    rule_id=removed.rule_id,
                    pane_id=removed.pane_id,
                    detail="manual schedule cancelled",
                )

        # Add newly created manual schedules (or update existing ones).
        existing_manual_ids = {
            a.manual_schedule_id: key
            for key, a in self._pending.items()
            if a.manual_schedule_id is not None
        }
        for sched in schedules:
            if sched.id in existing_manual_ids:
                continue
            target_key = sched.terminal_id or f"pane:{sched.pane_id}"
            rule_id = f"schedule:{sched.id}"
            self._pending[(target_key, rule_id)] = ScheduledAction(
                terminal_id=sched.terminal_id or "",
                pane_id=sched.pane_id,
                rule_id=rule_id,
                send=sched.send,
                send_mode=sched.send_mode,
                due_at=sched.due_at,
                created_at=sched.created_at,
                matched_snippet="",
                reason=sched.reason or "manual schedule",
                cancel_on_activity=False,
                only_when_idle=sched.only_when_idle,
                cooldown_seconds=0.0,
                has_agent_filter=bool(sched.agent_kind),
                manual_schedule_id=sched.id,
                press_enter=sched.press_enter,
                target_label=sched.target_label,
                agent_kind=sched.agent_kind,
            )
            self._record_event(
                "scheduled",
                rule_id=rule_id,
                pane_id=sched.pane_id,
                detail=(
                    f"manual schedule {sched.send!r} for "
                    f"{format_local_datetime(sched.due_at)} ({sched.reason or 'manual'})"
                ),
            )

    def _finish_manual_schedule(self, schedule_id: str | None) -> None:
        if schedule_id is None:
            return
        self._manual_schedules.pop(schedule_id, None)
        if self._on_manual_schedule_done is not None:
            self._on_manual_schedule_done(schedule_id)

    def _close(self, action: ScheduledAction) -> None:
        """An action is over, sent or not. Nothing may send it again."""
        self._pending.pop((action.terminal_id, action.rule_id), None)
        self._finish_manual_schedule(action.manual_schedule_id)

    def pending_actions(self) -> list[ScheduledAction]:
        return sorted(self._pending.values(), key=lambda a: a.due_at)

    def recent_events(self) -> list[dict[str, Any]]:
        return list(self._recent_events)

    def next_due_seconds(self) -> float | None:
        if not self._pending:
            return None
        current = self.now()
        # Exclude actions already past due and deferred on pane state (working/blocked)
        # so the daemon falls back to normal poll_interval_seconds instead of busy-polling.
        upcoming = [
            due
            for a in self._pending.values()
            if (due := a.retry_at or a.due_at) > current or a.deferred_status is None
        ]
        if not upcoming:
            return None
        soonest = min(upcoming)
        return max(0.0, (soonest - current).total_seconds())

    def _record_event(
        self, kind: str, *, rule_id: str, pane_id: str, detail: str
    ) -> None:
        current = self.now()
        entry = {
            "time": format_local_datetime(current),
            "kind": kind,
            "rule_id": rule_id,
            "pane_id": pane_id,
            "detail": detail,
        }
        self._recent_events.append(entry)
        logger.info("[%s] rule=%s pane=%s %s", kind, rule_id, pane_id, detail)

    def _notify(self, title: str, body: str) -> None:
        if self.config.notify:
            self.client.show_notification(title, body)

    def tick(self) -> None:
        """Run one poll/evaluation/execution cycle across all live panes."""
        current = self.now()
        panes = self.client.list_panes()
        panes_by_term: dict[str, PaneSnapshot] = {p.terminal_id: p for p in panes}

        # 1. Prune closed panes and update pane_ids for moved panes.
        self._reconcile_panes(panes_by_term)

        # 2. Check activity cancellation and fire any due scheduled actions.
        self._process_pending(panes_by_term, current)

        # 3. Scan panes whose revision/status/agent changed since last tick, and panes where
        # a cooldown that held back a match has ended.
        enabled_rules = [r for r in self.config.rules if r.enabled]
        if not enabled_rules:
            return

        for pane in panes:
            if self._awaits_confirmation(pane.terminal_id):
                continue
            sig = (pane.revision, pane.agent_status, pane.agent)
            recheck_at = self._recheck_at.get(pane.terminal_id)
            recheck_due = recheck_at is not None and current >= recheck_at
            if self._last_pane_signature.get(pane.terminal_id) == sig and not recheck_due:
                continue
            self._recheck_at.pop(pane.terminal_id, None)
            self._last_pane_signature[pane.terminal_id] = sig
            try:
                self._scan_pane(pane, enabled_rules, current)
            except HerdrConnectionError:
                # The scan was cut short, so the pane needs another look.
                self._last_pane_signature.pop(pane.terminal_id, None)
                raise

    def _reconcile_panes(self, panes_by_term: dict[str, PaneSnapshot]) -> None:
        live_terms = set(panes_by_term.keys())
        panes_by_id: dict[str, PaneSnapshot] = {
            p.pane_id: p for p in panes_by_term.values()
        }

        for term_id in list(self._last_pane_signature.keys()):
            if term_id not in live_terms:
                self._last_pane_signature.pop(term_id, None)

        for term_id in list(self._recheck_at.keys()):
            if term_id not in live_terms:
                self._recheck_at.pop(term_id, None)

        for key in list(self._rule_state.keys()):
            if key[0] not in live_terms:
                self._rule_state.pop(key, None)

        for key, action in list(self._pending.items()):
            pane = panes_by_term.get(action.terminal_id) if action.terminal_id else None
            if pane is None and action.manual_schedule_id is not None:
                pane = panes_by_id.get(action.pane_id)
                if pane is not None:
                    action.terminal_id = pane.terminal_id
                    new_key = (pane.terminal_id, action.rule_id)
                    if new_key != key:
                        self._pending.pop(key, None)
                        self._pending[new_key] = action
            if pane is None:
                self._pending.pop(key, None)
                self._finish_manual_schedule(action.manual_schedule_id)
                self._record_event(
                    "cancelled",
                    rule_id=action.rule_id,
                    pane_id=action.pane_id,
                    detail="pane closed before scheduled action ran",
                )
            elif pane.pane_id != action.pane_id:
                old_id = action.pane_id
                action.pane_id = pane.pane_id
                self._record_event(
                    "retargeted",
                    rule_id=action.rule_id,
                    pane_id=action.pane_id,
                    detail=f"pane moved from {old_id} to {action.pane_id}",
                )

    def _process_pending(
        self, panes_by_term: dict[str, PaneSnapshot], current: datetime
    ) -> None:
        # Settle unanswered sends first, then go by due time, so that commands that had to wait
        # for one keep their order.
        in_order = sorted(
            self._pending.items(), key=lambda item: (item[1].unanswered is None, item[1].due_at)
        )
        # Panes where a scheduled command failed and is tried again. Later commands wait for it, to
        # keep their order.
        failed: set[str] = set()
        for key, action in in_order:
            pane = panes_by_term.get(action.terminal_id)
            if pane is None:
                self._pending.pop(key, None)
                continue
            is_manual = action.manual_schedule_id is not None
            if is_manual and action.terminal_id in failed and action.due_at <= current:
                action.deferred_status = "error"
                continue
            try:
                self._process_action(key, action, pane, current)
            except HerdrConnectionError:
                raise
            except Exception as exc:
                self._log_unexpected_error(pane, action.rule_id)
                if self._pending.get(key) is action:
                    self._try_later(pane, action, current, "error", repr(exc))
            if (
                is_manual
                and self._pending.get(key) is action
                and action.retry_at is not None
                and current < action.retry_at
            ):
                failed.add(action.terminal_id)

    def _process_action(
        self,
        key: tuple[str, str],
        action: ScheduledAction,
        pane: PaneSnapshot,
        current: datetime,
    ) -> None:
        """Cancel, hold or send one scheduled action."""
        if action.unanswered is not None:
            reached = self._unanswered_send_reached_pane(pane, action, current)
            if reached is None:
                return
            if reached:
                self._close(action)
                self._mark_sent(
                    pane, action, current, "without an answer from Herdr", confirmed=False
                )
                return
            if action.unanswered_sends >= UNANSWERED_SENDS:
                why = f"no answer from Herdr after {action.unanswered_sends} tries"
                self._give_up_send(pane, action, current, why)
                return
            action.unanswered = None

        if (
            action.cancel_on_activity
            and not action.any_status
            and pane.agent_status == "working"
        ):
            self._pending.pop(key, None)
            self._rule_state.setdefault(key, RulePaneState()).interrupted = action
            # Look at the pane again even if this check ends before it gets there.
            self._last_pane_signature.pop(pane.terminal_id, None)
            self._record_event(
                "cancelled",
                rule_id=action.rule_id,
                pane_id=pane.pane_id,
                detail="pane became active (working) before scheduled send",
            )
            if action.failed_tries:
                self._notify(
                    f"Autocmd canceled ({action.rule_id})",
                    f"{pane.pane_id} became active. Gave up sending {action.send!r}.",
                )
            return

        if current < action.due_at:
            return

        if self._awaits_confirmation(action.terminal_id):
            action.deferred_status = "unconfirmed"
            return

        if self._waits_for_agent(pane, action, current):
            return

        if action.retry_at is not None and current < action.retry_at:
            return

        if action.manual_schedule_id is not None:
            if action.only_when_idle and pane.agent_status in ("working", "blocked"):
                if action.deferred_status != pane.agent_status:
                    action.deferred_status = pane.agent_status
                    self._record_event(
                        "waiting",
                        rule_id=action.rule_id,
                        pane_id=pane.pane_id,
                        detail=f"pane is {pane.agent_status}; waiting until ready before sending scheduled input",
                    )
                return
            self._execute_action(pane, action, current)
            return

        if action.only_when_idle and pane.agent_status == "working":
            action.deferred_status = "working"
            return

        if pane.agent_status == "blocked" and not action.any_status:
            self._pending.pop(key, None)
            self._record_event(
                "skipped",
                rule_id=action.rule_id,
                pane_id=pane.pane_id,
                detail="pane is blocked on an approval/question dialog; not sending input",
            )
            self._notify(
                f"Autocmd canceled ({action.rule_id})",
                f"{pane.pane_id} waits for an approval or an answer. Not sent: {action.send!r}",
            )
            return

        self._execute_action(pane, action, current)

    def _waits_for_agent(
        self, pane: PaneSnapshot, action: ScheduledAction, current: datetime
    ) -> bool:
        """Hold a due send while its pane does not show the agent, or the shell, it is meant for.

        Cancels the send if that does not change: the text would go to a shell, to another
        program or to another agent. After a restart of Herdr, the wait gives the agents in the
        restored panes time to start.
        """
        if action.manual_schedule_id is not None:
            expected = action.agent_kind
            matches = expected is None or pane.agent_kind == expected
        else:
            rule = self._rule_for(action)
            expected = "/".join(rule.agents) if rule else ""
            matches = rule is None or rule.matches_agent(pane.agent, pane.display_agent)
        if matches:
            action.agent_gone_since = None
            return False

        instead = f"{pane.agent_kind or 'no agent'} instead of {expected or 'a shell'}"
        if action.agent_gone_since is None:
            action.agent_gone_since = current
            action.deferred_status = "agent gone"
            self._record_event(
                "waiting",
                rule_id=action.rule_id,
                pane_id=pane.pane_id,
                detail=f"pane shows {instead}; waiting for that to change before sending",
            )
        elif current >= action.agent_gone_since + timedelta(seconds=AGENT_RETURN_SECONDS):
            self._close(action)
            self._record_event(
                "cancelled",
                rule_id=action.rule_id,
                pane_id=pane.pane_id,
                detail=(
                    f"pane showed {instead} for {AGENT_RETURN_SECONDS / 60:g} minutes; "
                    f"{action.send!r} was not sent"
                ),
            )
            self._notify(
                f"Autocmd canceled ({action.rule_id})",
                f"{pane.pane_id} shows {instead}. Not sent: {action.send!r}",
            )
        return True

    def _awaits_confirmation(self, terminal_id: str) -> bool:
        """Whether a send to this terminal is unanswered. Typing more now would spoil the check."""
        return any(
            a.unanswered is not None and a.terminal_id == terminal_id
            for a in self._pending.values()
        )

    def _rule_for(self, action: ScheduledAction) -> Rule | None:
        return next((r for r in self.config.rules if r.id == action.rule_id), None)

    def _read_action_pane(self, pane: PaneSnapshot, action: ScheduledAction) -> str | None:
        """Read the text an action's rule looks at, or None if Herdr refuses the read."""
        rule = self._rule_for(action)
        source = rule.source if rule else self.config.default_source
        lines = rule.lines if rule else self.config.default_lines
        try:
            return self.client.read_pane(pane.pane_id, source, lines).text
        except HerdrApiError as exc:
            logger.debug("pane.read failed for %s (%s): %s", pane.pane_id, action.rule_id, exc)
            return None

    def _unanswered_send_reached_pane(
        self, pane: PaneSnapshot, action: ScheduledAction, current: datetime
    ) -> bool | None:
        """Decide whether an unanswered send was typed. None means it is too early to tell."""
        unanswered = action.unanswered
        assert unanswered is not None

        # The send only went out because the pane was not working, so now it was picked up.
        waited_for_idle = action.only_when_idle or action.cancel_on_activity
        if pane.agent_status == "working" and waited_for_idle and not action.any_status:
            return True

        if unanswered.recheck_at is None:
            unanswered.recheck_at = current + timedelta(seconds=UNANSWERED_SEND_RECHECK_SECONDS)
        if current < unanswered.recheck_at:
            return None

        before = unanswered.text_before
        after = self._read_action_pane(pane, action)
        if before is None or after is None:
            return True  # Nothing to compare, so don't risk typing it twice.
        if after == before:
            return False
        rule = self._rule_for(action)
        if rule is None or not action.send.strip():
            return True

        # Something else, such as a clock, may have changed the screen. Repeat a rule's text
        # only if its message is still there and the text did not appear.
        message = find_rule_match(rule, after)
        if message is None or message.snippet != action.matched_snippet:
            return True
        old_message = find_rule_match(rule, before)
        old_end = old_message.match_end if old_message else len(before)

        def typed_in(text: str) -> int:
            return _count_sent(" ".join(action.send.split()), " ".join(text.split()))

        # The total can stay the same when an older copy scrolled out, so also count below the
        # message.
        return typed_in(after) > typed_in(before) or (
            typed_in(after[message.match_end :]) > typed_in(before[old_end:])
        )

    def _scan_pane(
        self, pane: PaneSnapshot, enabled_rules: list[Rule], current: datetime
    ) -> None:
        # Cache reads per (source, lines) so multiple rules targeting the same pane only read once.
        read_cache: dict[tuple[str, int], str] = {}

        for rule in enabled_rules:
            try:
                if rule.matches_agent(pane.agent, pane.display_agent):
                    self._scan_rule(pane, rule, read_cache, current)
            except HerdrConnectionError:
                raise
            except HerdrApiError as exc:
                logger.debug("pane.read failed for %s (%s): %s", pane.pane_id, rule.id, exc)
                return
            except Exception:
                self._log_unexpected_error(pane, rule.id)

    @staticmethod
    def _log_unexpected_error(pane: PaneSnapshot, rule_id: str) -> None:
        """Log the current exception. The other panes and rules carry on."""
        logger.exception("Unexpected error in pane %s (rule %s)", pane.pane_id, rule_id)

    def _scan_rule(
        self,
        pane: PaneSnapshot,
        rule: Rule,
        read_cache: dict[tuple[str, int], str],
        current: datetime,
    ) -> None:
        """Look for a new match of one rule in a pane and schedule or send its text."""
        key = (pane.terminal_id, rule.id)
        if key in self._pending:
            return

        state = self._rule_state.setdefault(key, RulePaneState())
        if rule.only_when_idle and pane.agent_status in ("working", "blocked"):
            state.held_since = None
            return

        cache_key = (rule.source, rule.lines)
        if cache_key not in read_cache:
            snap = self.client.read_pane(pane.pane_id, rule.source, rule.lines)
            read_cache[cache_key] = snap.text

        text = read_cache[cache_key]
        match = find_rule_match(rule, text)

        if match is None:
            state.interrupted = None
            state.held_since = None
            state.handled_current_match = False
            state.last_match_count = 0
            state.last_sent_count_before_match = 0
            state.sent_lines_below_match = Counter()
            state.lines_up_from_match = []
            state.answer_on_line = False
            state.answer_lines = Counter()
            return

        # Someone can answer a prompt by hand while the cooldown holds it back.
        if self._is_answered(rule, state, match.snippet, state.held_snippet):
            state.last_matched_snippet = state.held_snippet

        is_new = self._is_new_match(rule, state, match, text)
        if is_new and state.cooldown_until is not None and current < state.cooldown_until:
            # The pane may never change again, so look once more when the cooldown ends.
            recheck_at = self._recheck_at.get(pane.terminal_id, state.cooldown_until)
            self._recheck_at[pane.terminal_id] = min(recheck_at, state.cooldown_until)
            if state.held_since is None or state.held_snippet != match.snippet:
                state.held_since = current
                state.held_snippet = match.snippet
            return

        # Delays and "resets in 2h" count from when the message appeared.
        seen_at = current
        if state.held_since is not None and state.held_snippet == match.snippet:
            seen_at = state.held_since
        state.held_since = None
        state.held_snippet = ""

        if not is_new:
            prompt = state.last_matched_snippet
            answer_on_line = self._is_answered(rule, state, match.snippet, prompt)
            if match.snippet == prompt or answer_on_line:
                state.answer_on_line = answer_on_line
                # Track shrinking count if older duplicate matches scroll off the top.
                state.last_match_count = min(
                    state.last_match_count, match.match_count
                )
                # Output below may have pushed the upper lines out for a moment. Keep those.
                lines_up = _lines_up_from(match, text)
                state.lines_up_from_match[: len(lines_up)] = lines_up
                if state.answered_last_match:
                    below = _lines_with(rule.send, text[match.match_end :])
                    state.answer_lines = below - state.sent_lines_below_match
            self._restore_interrupted(pane, rule, state, current)
            return

        sent_count_before = (
            _count_sent(rule.send, text[: match.match_start]) if rule.send else 0
        )
        state.interrupted = None
        state.handled_current_match = True
        state.last_matched_snippet = match.snippet
        state.last_match_count = match.match_count
        state.last_sent_count_before_match = sent_count_before
        state.sent_lines_below_match = _lines_with(rule.send, text[match.match_end :])
        state.lines_up_from_match = _lines_up_from(match, text)
        state.lines_below_match = text.count("\n", match.match_end)
        state.answer_on_line = False
        state.answer_lines = Counter()
        state.answered_last_match = False

        if state.last_fired_at is not None and current > state.last_fired_at + timedelta(
            seconds=rule.cooldown_seconds + RETRY_WINDOW_SECONDS
        ):
            state.tries = 0
        due_at, reason = compute_due_time(rule, match.parse_window, seen_at)
        if due_at is None:
            self._record_event(
                "ignored",
                rule_id=rule.id,
                pane_id=pane.pane_id,
                detail=reason,
            )
            return

        if rule.max_tries and state.tries >= rule.max_tries:
            self._give_up(pane, rule, state.tries)
            return

        if state.tries and state.last_fired_at is not None:
            # The last send did not help: wait longer before each further try.
            if rule.retry_waits_seconds:
                wait = rule.retry_waits_seconds[
                    min(state.tries, len(rule.retry_waits_seconds)) - 1
                ]
                earliest = state.last_fired_at + timedelta(seconds=wait)
                if due_at < earliest:
                    due_at = earliest
                    reason = f"waiting {wait:g}s after the last try"
            of_max = f" of {rule.max_tries}" if rule.max_tries else ""
            reason = f"{reason}; try {state.tries + 1}{of_max}"

        action = ScheduledAction(
            terminal_id=pane.terminal_id,
            pane_id=pane.pane_id,
            rule_id=rule.id,
            send=rule.send,
            send_mode=rule.send_mode,
            due_at=due_at,
            created_at=current,
            matched_snippet=match.snippet,
            reason=reason,
            cancel_on_activity=rule.cancel_on_activity,
            only_when_idle=rule.only_when_idle,
            cooldown_seconds=rule.cooldown_seconds,
            has_agent_filter=bool(rule.agents),
            any_status=due_at <= current and not rule.only_when_idle,
            seen_text=text,
        )

        # Pending until the send went through, so a connection error leaves it queued.
        self._pending[key] = action
        if due_at <= current:
            self._execute_action(pane, action, current)
        else:
            due_str = format_local_datetime(due_at)
            detail = f"scheduled {rule.send!r} for {due_str} ({reason})"
            self._record_event(
                "scheduled",
                rule_id=rule.id,
                pane_id=pane.pane_id,
                detail=detail,
            )
            self._notify(
                f"Autocmd scheduled ({rule.id})",
                f"Will send {rule.send!r} to {pane.pane_id} at {due_str}",
            )

    def _restore_interrupted(
        self, pane: PaneSnapshot, rule: Rule, state: RulePaneState, current: datetime
    ) -> None:
        """Put back a send that activity cancelled if the pane still shows the limit message.

        Activity before the reset does not have to mean that someone resumed the agent. When a
        background agent finishes or fails, it wakes the session, which hits the limit again.
        Errors that a fixed delay waits for can be over by then, so those sends stay cancelled.
        """
        if state.interrupted is None or pane.agent_status in ("working", "blocked"):
            return
        action, state.interrupted = state.interrupted, None
        if rule.timing != "parse_reset" or action.due_at <= current:
            return
        action.pane_id = pane.pane_id
        self._pending[(pane.terminal_id, rule.id)] = action
        # No notification: this can happen many times, and the announced time still holds.
        self._record_event(
            "restored",
            rule_id=rule.id,
            pane_id=pane.pane_id,
            detail=(
                f"pane went idle again before the reset; {action.send!r} is still due "
                f"{format_local_datetime(action.due_at)}"
            ),
        )

    def _give_up(self, pane: PaneSnapshot, rule: Rule, tries: int) -> None:
        after = "1 try" if tries == 1 else f"{tries} tries"
        self._record_event(
            "gave up",
            rule_id=rule.id,
            pane_id=pane.pane_id,
            detail=f"the message came back after {after}; not sending {rule.send!r} again",
        )
        self._notify(
            f"Autocmd gave up ({rule.id})",
            f"{pane.pane_id} still shows the same problem after {after}",
        )

    @staticmethod
    def _is_answered(rule: Rule, state: RulePaneState, line: str, prompt: str) -> bool:
        """Whether a line is a prompt of an immediate rule with the rule's answer behind it."""
        # The rule may have been edited since it answered.
        return rule.timing == "immediate" and any(
            _carries_answer(line, prompt, sent) for sent in (rule.send, state.last_sent_text or "")
        )

    @staticmethod
    def _is_new_match(
        rule: Rule, state: RulePaneState, match: MatchResult, text: str
    ) -> bool:
        # The answer is already there, so it must not be typed again.
        if AutocmdEngine._is_answered(
            rule, state, match.snippet, state.last_matched_snippet
        ):
            return False

        if not state.handled_current_match:
            return True

        # The last handled match had its answer behind it, and this one has none.
        if state.answer_on_line and rule.timing == "immediate":
            return True

        # Different matched line (e.g., new reset time) counts as a new event.
        if match.snippet != state.last_matched_snippet:
            return True

        # Same exact matched line repeated more times than before (e.g. a second identical limit hit).
        if match.match_count > state.last_match_count:
            return True

        # If we already fired and a NEW occurrence of our sent text now appears ABOVE
        # the bottom-most match (more times than before we fired), a fresh match arrived.
        if state.last_sent_text and state.last_fired_at is not None:
            sent_count_before = _count_sent(state.last_sent_text, text[: match.match_start])
            if sent_count_before > state.last_sent_count_before_match:
                return True
            # The counts stop growing once older lines scroll out of the lines we read. If our
            # text did not appear below the match either, the match came after our send. A send
            # that is never shown looks the same, so this needs a limit on the tries.
            if rule.max_tries and state.answered_last_match and sent_count_before:
                below = _lines_with(state.last_sent_text, text[match.match_end :])
                return not below - state.sent_lines_below_match

        # Programs repeat their prompts word for word, and the counts above stay the same when an
        # older prompt scrolls out as a new one appears.
        if rule.timing == "immediate":
            if state.answer_lines and not text[match.match_end :].strip():
                # The answer was below the earlier prompt. If it is above this one, this one is new.
                if state.answer_lines <= _lines_with(rule.send, text[: match.match_start]):
                    return True
            return _is_another_prompt(
                state.lines_up_from_match,
                _lines_up_from(match, text),
                lines_gone=state.lines_below_match - text.count("\n", match.match_end),
            )

        return False

    def _execute_action(
        self, pane: PaneSnapshot, action: ScheduledAction, current: datetime
    ) -> None:
        """Send one action. It stays pending only if it is to be sent later.

        Raises HerdrConnectionError after marking the action for a retry, and leaves it pending.
        These retries have no limit while Herdr cannot be reached, since then nothing goes out.
        """
        text_before: str | None = None
        send_started = False
        try:
            text_before = self._read_action_pane(pane, action)
            if text_before is None and action.failed_tries and action.manual_schedule_id is None:
                why = "could not check whether the message is still there"
                self._try_later(pane, action, current, "error", why)
                return
            if self._pane_moved_on(action, text_before):
                self._close(action)
                # What is there now was not looked at while this was pending.
                self._last_pane_signature.pop(pane.terminal_id, None)
                self._record_event(
                    "cancelled",
                    rule_id=action.rule_id,
                    pane_id=pane.pane_id,
                    detail=f"the pane moved on before {action.send!r} could be sent",
                )
                self._notify(
                    f"Autocmd canceled ({action.rule_id})",
                    f"{pane.pane_id} moved on. Gave up sending {action.send!r}.",
                )
                return
            send_started = True
            used_method = self._send_to_pane(pane, action)
        except HerdrConnectionError as exc:
            if send_started and exc.request_sent:
                action.unanswered = UnansweredSend(text_before)
                action.unanswered_sends += 1
            if action.deferred_status != "unreachable":
                action.deferred_status = "unreachable"
                self._record_event(
                    "waiting",
                    rule_id=action.rule_id,
                    pane_id=pane.pane_id,
                    detail=f"could not confirm sending {action.send!r}; trying again: {exc}",
                )
            raise
        except HerdrApiError as exc:
            if (
                action.manual_schedule_id is not None
                and action.only_when_idle
                and exc.code == "agent_blocked"
            ):
                if action.deferred_status != "blocked":
                    action.deferred_status = "blocked"
                    self._record_event(
                        "waiting",
                        rule_id=action.rule_id,
                        pane_id=pane.pane_id,
                        detail="pane became blocked; waiting until unblocked before sending scheduled input",
                    )
            elif exc.code in NOT_READY_CODES:
                self._try_later(pane, action, current, "not ready", str(exc))
            else:
                # Some of these errors, such as agent_prompt_failed, can come after Herdr typed
                # the text.
                self._give_up_send(pane, action, current, str(exc))
            return
        except Exception as exc:
            self._log_unexpected_error(pane, action.rule_id)
            if send_started:
                # Herdr may have typed the text, so don't risk typing it twice.
                self._give_up_send(pane, action, current, repr(exc))
            else:
                self._try_later(pane, action, current, "error", repr(exc))
            return

        # Before anything that could fail, or the text would be sent again.
        self._close(action)
        self._mark_sent(pane, action, current, f"via {used_method}")

    def _pane_moved_on(self, action: ScheduledAction, text: str | None) -> bool:
        """Whether a rule's message was left behind since the first of several tries.

        Then someone may have dealt with it, and the text would go to whatever came next.
        """
        if action.failed_tries == 0:
            if text is not None:
                action.seen_text = text
            return False
        if action.manual_schedule_id is not None:
            return False
        rule, before = self._rule_for(action), action.seen_text
        if rule is None or before is None or text is None:
            return False
        old, new = find_rule_match(rule, before), find_rule_match(rule, text)
        if new is None:
            return old is not None or text != before
        if old is not None:
            if new.snippet != old.snippet:
                return True
            lines_gone = before.count("\n", old.match_end) - text.count("\n", new.match_end)
            if lines_gone < 0:
                return True
            if not _is_replaced(rule, before, old, text, new, lines_gone):
                return False
        # The same message came up again, so the next look has to take it for a new one.
        key = (action.terminal_id, action.rule_id)
        self._rule_state.setdefault(key, RulePaneState()).handled_current_match = False
        return True

    def _try_later(
        self,
        pane: PaneSnapshot,
        action: ScheduledAction,
        current: datetime,
        status: str,
        why: str,
    ) -> None:
        """A send failed before anything was typed. Try it again in a while, but not forever."""
        action.failed_tries += 1
        if action.failed_tries >= SEND_TRIES:
            self._give_up_send(pane, action, current, f"{why} ({action.failed_tries} tries)")
            return
        action.retry_at = current + timedelta(seconds=SEND_RETRY_SECONDS)
        if action.failed_tries == 1:
            self._record_event(
                "waiting",
                rule_id=action.rule_id,
                pane_id=pane.pane_id,
                detail=(
                    f"could not send {action.send!r}; trying again every "
                    f"{SEND_RETRY_SECONDS:g}s, up to {SEND_TRIES} times: {why}"
                ),
            )
        action.deferred_status = status

    def _give_up_send(
        self, pane: PaneSnapshot, action: ScheduledAction, current: datetime, why: str
    ) -> None:
        """Drop a text that could not be sent, and say so."""
        self._close(action)
        if action.manual_schedule_id is None:
            state = self._rule_state.setdefault(
                (action.terminal_id, action.rule_id), RulePaneState()
            )
            state.cooldown_until = current + timedelta(seconds=action.cooldown_seconds)
            # What is there now was not looked at while this was pending.
            self._last_pane_signature.pop(pane.terminal_id, None)
        self._record_event(
            "error",
            rule_id=action.rule_id,
            pane_id=pane.pane_id,
            detail=f"gave up sending {action.send!r}: {why}",
        )
        self._notify(
            f"Autocmd gave up ({action.rule_id})",
            f"Gave up sending {action.send!r} to {pane.pane_id}: {why}. Check the pane.",
        )

    def _mark_sent(
        self,
        pane: PaneSnapshot,
        action: ScheduledAction,
        current: datetime,
        how: str,
        *,
        confirmed: bool = True,
    ) -> None:
        if action.manual_schedule_id is None:
            key = (action.terminal_id, action.rule_id)
            state = self._rule_state.setdefault(key, RulePaneState())
            state.last_fired_at = current
            state.last_sent_text = action.send
            state.cooldown_until = current + timedelta(seconds=action.cooldown_seconds)
            state.tries += 1
            state.answered_last_match = confirmed
        self._record_event(
            "sent",
            rule_id=action.rule_id,
            pane_id=pane.pane_id,
            detail=f"sent {action.send!r} {how}",
        )
        self._notify(
            f"Autocmd sent ({action.rule_id})",
            f"Sent {action.send!r} to {pane.pane_id}"
            + ("" if confirmed else ", but Herdr did not confirm it. Check the pane."),
        )

    def _send_to_pane(self, pane: PaneSnapshot, action: ScheduledAction) -> str:
        if not action.press_enter:
            self.client.send_pane_input(pane.pane_id, action.send, press_enter=False)
            return "pane.send_input (no enter)"

        mode = action.send_mode
        if mode == "pane_input":
            self.client.send_pane_input(pane.pane_id, action.send, press_enter=True)
            return "pane.send_input"

        if mode == "agent_prompt":
            self.client.prompt_agent(pane.pane_id, action.send)
            return "agent.prompt"

        # mode == "auto"
        if pane.agent and action.send:
            try:
                self.client.prompt_agent(pane.pane_id, action.send)
                return "agent.prompt"
            except HerdrApiError as exc:
                # Never fall back to raw pane input if the agent is blocked on an approval dialog.
                if exc.code == "agent_not_found" and not action.has_agent_filter:
                    self.client.send_pane_input(pane.pane_id, action.send, press_enter=True)
                    return "pane.send_input"
                raise

        self.client.send_pane_input(pane.pane_id, action.send, press_enter=True)
        return "pane.send_input"
