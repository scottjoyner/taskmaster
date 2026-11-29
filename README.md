# Taskmaster

Taskmaster is a completion guard for coding agents.

It addresses a common failure mode: the agent makes partial progress, writes a
summary, and stops before the user goal is actually finished.

## Philosophy

Taskmaster is built around one idea: progress is not completion.

- Evidence over narrative: The agent should not be allowed to stop based on a convincing summary alone. Completion must be explicit and machine-checkable.
- Same-session recovery: When a turn is incomplete, the right move is to continue in the same running session, not restart from scratch.
- Goal re-anchoring: Compliance prompts force the model back to the user's actual request, not its own local notion of "good enough".
- Automation-safe signaling: A deterministic done token makes completion parseable for wrappers and CI-style flows.

## Core Contract

A run is complete only when the assistant emits:

```text
TASKMASTER_DONE::<session_id>
```

If that token is missing at stop time, Taskmaster blocks stop and pushes the
current turn to continue. Codex monitoring stays active for later turns in the
same long-lived session.

### Enforcement Prompt

Taskmaster uses one shared compliance prompt for all agents.

- Codex: the wrapper/injector path injects this shared prompt back into the
  same running session when stop conditions are not met.
- Claude: the Stop hook returns this same shared prompt as the block reason.
- OpenCode: the retrying adapter re-anchors the next attempt with this prompt.

The shared prompt source lives in `taskmaster-compliance-prompt.sh`. It enforces:

1. **Goal confrontation** — write out the user's stated goal verbatim, answer yes/no on whether it's achieved
2. **Re-read original messages** — list every discrete request
3. **Check task plan** — walk through each step including verification steps
4. **Check for errors or incomplete work** — fix everything that failed
5. **Check for loose ends** — TODOs, placeholder code, missing tests
6. **Never declare a blocker and stop** — try different approaches
7. **DO NOT NARRATE — EXECUTE** — if work remains, just do it

When AND ONLY when everything is genuinely 100% done (or explicitly deprioritized by the user), include:

```text
TASKMASTER_DONE::<session_id>
```

## How It Works

- Codex path:
  - Runs through a wrapper (`codex` shim / `codex-taskmaster` launcher).
  - Enables Codex session logs.
  - Watches `task_complete` / `turn_complete` events.
  - If done token is missing, injects a continuation prompt into the same
    running Codex process via expect PTY.
  - A done token suppresses injection for that completed turn only; it does
    not permanently disable Taskmaster for future turns in the same session.
- Claude path:
  - Registers a `Stop` command hook.
  - Hook runs `check-completion.sh`.
  - If done token is missing, the stop is blocked with corrective feedback.

## Install

```bash
bash ~/.codex/skills/taskmaster/install.sh
```

Auto-detection behavior:
- Installs Codex integration when `codex` or `~/.codex` exists.
- Installs Claude integration when `claude` or `~/.claude` exists.
- If both are present, installs both.
- If neither is detected, defaults to both.

Optional target override:

```bash
TASKMASTER_INSTALL_TARGET=codex bash ~/.codex/skills/taskmaster/install.sh
TASKMASTER_INSTALL_TARGET=claude bash ~/.codex/skills/taskmaster/install.sh
TASKMASTER_INSTALL_TARGET=both bash ~/.codex/skills/taskmaster/install.sh
```

Installed artifacts:
- Codex:
  - `~/.codex/skills/taskmaster/`
  - `~/.codex/bin/codex-taskmaster`
  - `~/.codex/bin/codex` (shim to Taskmaster wrapper)
- Claude:
  - `~/.claude/skills/taskmaster/`
  - `~/.claude/hooks/taskmaster-check-completion.sh`
  - Stop-hook entry added to `~/.claude/settings.json`

## Usage

### Codex

Run normally:

```bash
codex [args]
```

Explicit alias is also available:

```bash
codex-taskmaster [args]
```

Interactive resume is also supported:

```bash
codex resume [session-or-thread]
```

### Claude

Run Claude normally after install. Taskmaster hook enforcement is automatic.

### OpenCode (experimental)

The adapters in `adapters/` wrap `opencode run` without installing a shim:

```bash
adapters/opencode-task.sh --task-id my-task --prompt "Fix the failing test" \
  --timeout 300 --workdir /path/to/repo
```

To run a batch from a JSON file shaped as `{"tasks": [{"id": ..., "description": ...,
"requirements": [...], "acceptance_criteria": [...], "workdir": ...}]}`:

```bash
adapters/task-run.sh tasks.json --timeout 300 --variant minimal
```

Each attempt is wrapped with a timeout and its combined output is scanned for
`TASKMASTER_DONE::<task-id>`; the adapter exits 0 only when that signal is seen.
It retries a failed attempt up to `TASKMASTER_MAX` times (default 3).

## Adapters

Adapter implementations for different coding agents:

| Adapter | Status    | Description                                                  |
|---------|-----------|--------------------------------------------------------------|
| codex   | Complete  | expect PTY bridge + session log polling                     |
| claude  | Complete  | Stop hook integration (via `check-completion.sh`)           |
| opencode| WIP       | Wrapper script with subprocess timeout and output scanning  |

## Configuration

- `TASKMASTER_MAX`:
  - Hook checks: default `0` (unlimited stop-block warnings).
  - OpenCode adapters: default `3` attempts; `0` opts in to unlimited attempts.
- `TASKMASTER_RETRY_DELAY`: base seconds of backoff between OpenCode retries
  (default `0`); the delay doubles on each retry.
- `TASKMASTER_RETRY_MAX_DELAY`: cap in seconds for that backoff (default `30`).

## Uninstall

```bash
bash ~/.codex/skills/taskmaster/uninstall.sh
```

Auto-detection behavior mirrors install and removes Taskmaster from detected
Codex/Claude environments.

Optional target override:

```bash
TASKMASTER_UNINSTALL_TARGET=codex bash ~/.codex/skills/taskmaster/uninstall.sh
TASKMASTER_UNINSTALL_TARGET=claude bash ~/.codex/skills/taskmaster/uninstall.sh
TASKMASTER_UNINSTALL_TARGET=both bash ~/.codex/skills/taskmaster/uninstall.sh
```

## Requirements

- `bash`
- `jq`
- Codex integration:
  - Codex CLI
  - `expect`
- Claude integration:
  - Claude Code with `Stop` hooks enabled
  - `python3` (for install/uninstall settings updates)
- OpenCode adapters:
  - `opencode` CLI
  - `timeout` (GNU coreutils)

## License

MIT
