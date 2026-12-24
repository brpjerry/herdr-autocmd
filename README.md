# herdr-autocmd

A simple, dependency-free [Herdr](https://herdr.dev) plugin that watches all panes on your local machine for matching text and automatically sends follow-up input in the same pane — primarily built to send `"continue"` once a 5-hour AI coding agent usage limit resets — and lets humans or AI agents manually schedule one-shot text input to any Herdr pane via CLI or an interactive Herdr overlay UI.

## Features

- **Automatic across all local panes & sessions**: Runs via Herdr's `[[startup]]` hook for every local Herdr server on the machine, automatically watching all workspaces, tabs, and newly opened or moved panes.
- **Manual scheduling for humans & agents**: Schedule arbitrary one-shot text into any pane (by pane ID or live agent name) at an explicit time or relative delay, via CLI (`--json`, `--stdin`, `--no-enter`, `--force`, bulk `cancel`) or the built-in interactive Herdr overlay UI.
- **Built-in starter rules**: Preconfigured for **Claude Code**, **Codex CLI**, and **Gemini CLI / Antigravity** 5-hour/quota limits, plus transient Antigravity `404` retry recovery that gives up if the error keeps coming back. (Existing `rules.toml` files are preserved on plugin updates; copy new starter rules from `default_rules.toml` if desired.)
- **Flexible timing**:
  - `parse_reset`: Parses reset timestamps and durations (e.g., `resets 5pm (America/Los_Angeles)`, `try again at 4:12 PM`, `Resets in 2h15m30s`, `resets Dec 7, 3pm (UTC)`) and waits until reset + a safety buffer.
  - `delay`: Waits a fixed number of seconds after a match.
  - `immediate`: Fires immediately on match.
- **Safe by default**:
  - Uses `agent.prompt` for detected AI agents (honoring bracketed paste and never typing into `blocked` approval dialogs) and `pane.send_input` for raw shell panes.
  - Cancels a pending rule schedule automatically if you manually resume the pane (`working`) before the reset time. If the pane goes idle again before the reset and still shows the limit message, the send is put back: a background agent that finishes or fails also makes the pane `working` for a moment.
  - Before a rule with an `agents` list sends, it checks that the pane still shows one of these agents. If the agent has exited or another one took its place, the send waits up to 10 minutes for it to come back and is then canceled with a notification, so `"continue"` does not end up in a shell.
  - Manual schedules survive activity and wait cleanly until the pane is no longer `working` or `blocked` (unless `--force` is passed).
  - A manual schedule is only sent to what it was made for: the same kind of agent, or a shell. This also holds after a restart of Herdr, which restores the panes but not always their agents. If the pane shows something else when the text is due, it waits up to 10 minutes. Then the schedule is canceled, and a notification shows the text that was not sent.
  - Keeps a due send when Herdr is briefly unreachable and tries again on the next poll. If the request went out but no answer came back, it first checks whether the text already reached the pane. If it did not, the text is sent once more at most. A program that hangs can still read both copies later.
  - If the agent is not ready for a prompt, for example because it is still starting, the send is tried again every 30 seconds, up to 10 times. A rule stops trying when the message is gone or something new follows it.
  - Shows a notification for every text that is given up, from rules and from manual schedules. If Herdr reports an error that can come after typing, the text is not sent again, so check the pane before you repeat it yourself.
  - Tracks panes by `terminal_id`, so scheduled actions follow panes moved across tabs or workspaces.
  - Deduplicates stale scrollback lines so old limit banners don't re-trigger in a loop.
  - Tells an identical new prompt, such as "Press Enter to continue", from the one an `immediate` rule already answered by the lines around it. An answer that stands behind its prompt, as in `Proceed? [Y/n] y`, is recognized as well. This has limits: if a program prints the same lines again before the next prompt, the two can look alike, and the rule stays quiet. It also takes any text behind the prompt that starts like its answer for that answer, so a rule that sends `r` skips `Continue recording?` after `Continue`. The watcher also looks at a pane again only when Herdr reports a new status, agent or revision for it, so in a plain shell it can miss prompts that appear later.
  - Exits when its Herdr server stops or performs live handoff. The startup hook of the new server then starts a new watcher, and takes over from the old one if it is still running. A new watcher does not know what the old one sent, so it can answer a message that is still on the screen once more.
  - Keeps trying, at growing intervals of up to 30 seconds (or the poll interval, if that is longer), while a running Herdr server does not answer.
- **Zero dependencies**: Pure Python 3.11+ standard library. No build step.

## Install

Install directly from GitHub:

```bash
herdr plugin install brpjerry/herdr-autocmd
```

Or link this directory for local development:

```bash
herdr plugin link /path/to/herdr-autocmd
```

Because `[[startup]]` hooks run when a Herdr server starts, start the watcher immediately for your currently running session with:

```bash
herdr plugin action invoke herdr-autocmd.start
```

On future Herdr server startups, the watcher starts automatically. To update later when installed from GitHub:

```bash
herdr plugin update herdr-autocmd
```

## Configuration

On first run, the plugin creates `rules.toml` in its Herdr config directory (find the path with `herdr plugin config-dir herdr-autocmd`). Changes to `rules.toml` are hot-reloaded automatically—no restart needed.

You can also initialize the config file explicitly:

```bash
herdr plugin action invoke herdr-autocmd.init-config
```

### Example rule

```toml
[[rules]]
id = "claude-5h-limit"
enabled = true
agents = ["claude"]
regex = "(?i)(?:you['’]ve hit your(?:\\s+[\\w-]+)* limit|5-hour limit reached|usage limit reached|session limit reached)[^\\n]{0,160}(?:resets\\b|try again\\b|\\|\\d{10}\\b)"
lines = 25
source = "recent_unwrapped"
timing = "parse_reset"
buffer_seconds = 60
fallback_delay_seconds = 300
max_wait_seconds = 18300
cooldown_seconds = 60
only_when_idle = true
cancel_on_activity = true
send = "continue"
send_mode = "auto"
```

### Rule fields

| Field | Default | Description |
| --- | --- | --- |
| `id` | *(required)* | Unique rule identifier. |
| `enabled` | `true` | Set `false` to disable without removing. |
| `regex` / `substring` | *(one required)* | Pattern matched against the bottom `lines` of pane output. |
| `agents` | `[]` | Optional list of agent names (e.g. `["claude"]`, `["codex"]`, `["gemini", "agy"]`), checked when the text matches and again before sending. Empty matches all panes, including plain shells. |
| `lines` | `25` | Number of bottom lines read from the pane. |
| `source` | `"recent_unwrapped"` | Herdr read source: `recent_unwrapped`, `recent`, `visible`, or `detection`. |
| `timing` | `"immediate"` | `"immediate"`, `"delay"`, or `"parse_reset"`. |
| `delay_seconds` | `0` | Wait duration when `timing = "delay"`. |
| `buffer_seconds` | `60` | Extra seconds added after a parsed reset time. |
| `fallback_delay_seconds` | *(none)* | Optional fallback delay if `parse_reset` cannot parse a time; omit to skip unparseable matches. |
| `max_wait_seconds` | `86400` | Maximum allowed wait for a parsed reset time. A message whose reset is further away is ignored. The starter Claude rule uses `18300` (5 hours plus some slack), because an old "resets 1:50am" that is still on the screen would otherwise count as tomorrow's. It therefore also ignores a weekly limit that resets later than that. |
| `cooldown_seconds` | `60` | Minimum seconds between two sends of the same rule to the same pane. A new message that appears during this time is picked up when it ends. For "practically only once", use the maximum of `31536000`. |
| `max_tries` | `7` | Give up after this many sends that did not help (see [Repeated errors](#repeated-errors)). `0` means no limit, which is the default for `timing = "immediate"`. |
| `retry_waits_seconds` | `[60, 120, 300, 600, 1800, 3600]` | Minimum wait after the first send, the second send and so on before the rule tries again. The last value repeats if `max_tries` allows more. Default for `timing = "immediate"`: `[]` (no extra wait). |
| `only_when_idle` | `true` | Avoid matching or firing while an agent is `working` or `blocked`. |
| `cancel_on_activity` | `true` | Cancel a pending scheduled send if the pane becomes `working` first. With `timing = "parse_reset"`, the send is put back if the pane goes idle before the reset and still shows the message. |
| `send` | *(required)* | Text to submit (followed by Enter). Use `""` with `send_mode = "pane_input"` to press Enter only. |
| `send_mode` | `"auto"` | `"auto"` (`agent.prompt` for agents, `pane.send_input` for raw panes), `"agent_prompt"`, or `"pane_input"`. |

All times are in seconds, up to one year (`31536000`). `inf`, `nan` and larger numbers are refused. If `rules.toml` has an error, `status` shows what is wrong. After a faulty edit, the watcher keeps the previous rules. If it starts with a faulty file, no rules run until the file is corrected.

### Repeated errors

Some errors come straight back after "continue". For rules with `timing = "delay"` or `"parse_reset"`, the watcher waits longer before each further try: 1, 2, 5, 10, 30 and 60 minutes. After 7 tries, about 1 hour and 50 minutes in total, it gives up and shows a notification. A later reset time in the message itself still applies.

The tries start over when the message stays away for 5 minutes after the cooldown that follows a send, so separate limits or errors during a long run do not add up. Rules in an existing `rules.toml` use these defaults too, unless they set `max_tries` or `retry_waits_seconds`.

## Manual Scheduling (Humans & Agents)

You (or coding agents running inside Herdr) can schedule one-shot text input to any live pane or named agent. Manual schedules are persisted per Herdr session, hot-loaded by the watcher, auto-start the watcher if it is stopped, follow moved panes via `terminal_id`, survive pane activity, and wait if the pane is `working` or `blocked` until it is ready (unless `--force` is passed).

### Interactive Overlay UI (inside Herdr)

Open the interactive scheduler overlay from Herdr's action menu (`Schedule pane input`), CLI, or a custom keybinding:

```bash
# Open the interactive scheduler overlay inside Herdr
herdr plugin action invoke herdr-autocmd.scheduler

# Or open the plugin pane directly (supports overlay, split, tab, zoomed)
herdr plugin pane open --plugin herdr-autocmd --entrypoint scheduler --placement overlay --focus

# Or run the TUI directly in the current terminal
python3 herdr_autocmd.py ui
```

Optional Herdr keybinding in `~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "prefix+S"
type = "plugin_action"
command = "herdr-autocmd.scheduler"
description = "Open Autocmd scheduler overlay"
```

### CLI Examples

```bash
# Schedule to the current pane ($HERDR_PANE_ID)
python3 herdr_autocmd.py schedule --at "3:52am" "Check if the build finished"
python3 herdr_autocmd.py schedule --at "tomorrow 9am" "Run the morning sync"
python3 herdr_autocmd.py schedule --in "20m" "continue"

# Times are local, also after a clock change, unless a timezone is named (an unknown one is an error)
python3 herdr_autocmd.py schedule --at "Mar 20, 5pm (America/New_York)" "Check the release"

# Target another pane by pane ID or live Herdr agent name
python3 herdr_autocmd.py schedule --in "15m" --pane w1:p2 "Check test results"
python3 herdr_autocmd.py schedule --in "10m" --target reviewer "Review the latest commit"
python3 herdr_autocmd.py schedule --in "10m" --agent reviewer --json "Review the latest commit"

# Pipe multiline text via stdin (strips one trailing newline unless --no-enter is set)
printf 'Line 1\nLine 2\n' | python3 herdr_autocmd.py schedule --in "5m" --pane w1:p2 --stdin

# Type literal text without pressing Enter (uses pane.send_input)
python3 herdr_autocmd.py schedule --in "30s" --pane w1:p3 --no-enter "git status"

# Send immediately at due time even if the pane is busy/blocked (combine with --send-mode pane_input for raw input)
python3 herdr_autocmd.py schedule --in "1m" --pane w1:p2 --force --send-mode pane_input "y"

# List pending schedules (optionally filtered by pane ID or agent name)
python3 herdr_autocmd.py schedules
python3 herdr_autocmd.py schedules --pane reviewer --json

# Cancel by schedule ID, by pane/agent target, or all pending schedules
python3 herdr_autocmd.py cancel sched-a1b2c3d4
python3 herdr_autocmd.py cancel --pane reviewer --json
python3 herdr_autocmd.py cancel --all
```

## Useful Commands

```bash
# Check watcher status, loaded rules, and pending scheduled sends
herdr plugin action invoke herdr-autocmd.status

# Start / stop / restart the watcher for the current Herdr session
herdr plugin action invoke herdr-autocmd.start
herdr plugin action invoke herdr-autocmd.stop
herdr plugin action invoke herdr-autocmd.restart

# List pending manual schedules via plugin action
herdr plugin action invoke herdr-autocmd.schedules

# Test a sample message locally against your rules
python3 herdr_autocmd.py test-match --agent claude "You've hit your limit · resets 5pm (America/Los_Angeles)"
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

CI runs the same command on every pull request and push to `main`, with Python 3.11 and 3.14.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
