# herdr-autocmd

A simple, dependency-free [Herdr](https://herdr.dev) plugin that watches all panes on your local machine for matching text and automatically sends follow-up input in the same pane — primarily built to send `"continue"` once a 5-hour AI coding agent usage limit resets.

## Features

- **Automatic across all local panes & sessions**: Runs via Herdr's `[[startup]]` hook for every local Herdr server on the machine, automatically watching all workspaces, tabs, and newly opened or moved panes.
- **Built-in starter rules**: Preconfigured for **Claude Code**, **Codex CLI**, and **Gemini CLI / Antigravity** 5-hour/quota limits.
- **Flexible timing**:
  - `parse_reset`: Parses reset timestamps and durations (e.g., `resets 5pm (America/Los_Angeles)`, `try again at 4:12 PM`, `Resets in 2h15m30s`, `resets Dec 7, 3pm (UTC)`) and waits until reset + a safety buffer.
  - `delay`: Waits a fixed number of seconds after a match.
  - `immediate`: Fires immediately on match.
- **Safe by default**:
  - Uses `agent.prompt` for detected AI agents (honoring bracketed paste and never typing into `blocked` approval dialogs) and `pane.send_input` for raw shell panes.
  - Cancels a pending schedule automatically if you manually resume the pane (`working`) before the reset time.
  - Tracks panes by `terminal_id`, so scheduled actions follow panes moved across tabs or workspaces.
  - Deduplicates stale scrollback lines so old limit banners don't re-trigger in a loop.
  - Exits cleanly as soon as its Herdr server stops or performs live handoff.
- **Zero dependencies**: Pure Python 3.11+ standard library. No build step.

## Install

Install directly from GitHub:

```bash
herdr plugin install brpjerry/herdr-autocmd
```

Or link this directory for local development:

```bash
herdr plugin link /home/imouto/Documents/Github/herdr-autocmd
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
| `agents` | `[]` | Optional list of agent names (e.g. `["claude"]`, `["codex"]`, `["gemini", "agy"]`). Empty matches all panes, including plain shells. |
| `lines` | `25` | Number of bottom lines read from the pane. |
| `source` | `"recent_unwrapped"` | Herdr read source: `recent_unwrapped`, `recent`, `visible`, or `detection`. |
| `timing` | `"immediate"` | `"immediate"`, `"delay"`, or `"parse_reset"`. |
| `delay_seconds` | `0` | Wait duration when `timing = "delay"`. |
| `buffer_seconds` | `60` | Extra seconds added after a parsed reset time. |
| `fallback_delay_seconds` | *(none)* | Optional fallback delay if `parse_reset` cannot parse a time; omit to skip unparseable matches. |
| `max_wait_seconds` | `86400` | Maximum allowed wait for a parsed reset time. |
| `cooldown_seconds` | `60` | Minimum seconds before the same rule can re-trigger on the same pane. |
| `only_when_idle` | `true` | Avoid matching or firing while an agent is `working` or `blocked`. |
| `cancel_on_activity` | `true` | Cancel a pending scheduled send if the pane becomes `working` first. |
| `send` | *(required)* | Text to submit (followed by Enter). Use `""` with `send_mode = "pane_input"` to press Enter only. |
| `send_mode` | `"auto"` | `"auto"` (`agent.prompt` for agents, `pane.send_input` for raw panes), `"agent_prompt"`, or `"pane_input"`. |

## Useful Commands

```bash
# Check watcher status, loaded rules, and pending scheduled sends
herdr plugin action invoke herdr-autocmd.status

# Start / stop / restart the watcher for the current Herdr session
herdr plugin action invoke herdr-autocmd.start
herdr plugin action invoke herdr-autocmd.stop
herdr plugin action invoke herdr-autocmd.restart

# Schedule an arbitrary one-shot message to the current pane (or --pane <id>)
python3 herdr_autocmd.py schedule --at "3:52am" "Check if the build finished"
python3 herdr_autocmd.py schedule --in "20m" --pane w1:p2 "continue"
python3 herdr_autocmd.py schedules
python3 herdr_autocmd.py cancel sched-a1b2c3d4

# Test a sample message locally against your rules
python3 herdr_autocmd.py test-match --agent claude "You've hit your limit · resets 5pm (America/Los_Angeles)"
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
