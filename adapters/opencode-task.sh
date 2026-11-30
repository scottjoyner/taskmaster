#!/usr/bin/env bash
#
# Taskmaster adapter for OpenCode CLI.
#
# Wraps `opencode run` with the TASKMASTER_DONE completion contract.
# If a task does not emit the done signal, it is retried up to TASKMASTER_MAX
# times (default: 3 attempts; 0 opts in to unlimited attempts).
#
# Usage:
#   opencode-task.sh --task-id <id> --prompt "<user request>" [--timeout <seconds>] \
#                    [--workdir <path>] [--variant <level>] [--model <provider/model>]
#
# Exit codes:
#   0 = done signal emitted and detected
#   1 = task failed (no done signal after max attempts, or opencode crashed)
#   4 = invalid usage

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DONE_PREFIX="TASKMASTER_DONE"
MAX_ATTEMPTS="${TASKMASTER_MAX:-3}"
TIMEOUT=300
WORKDIR=""
VARIANT="minimal"
MODEL=""
PROMPT=""
TASK_ID=""

usage() {
  cat <<'USAGE'
Usage: opencode-task.sh --task-id <id> --prompt "<request>" [--timeout N] \
                       [--workdir /path] [--variant level] [--model provider/model]
Options:
  --task-id    Unique task identifier (used in done signal)
  --prompt     The user request or description for this task
  --timeout    Max seconds per attempt (default: 300)
  --workdir    Working directory for the opencode run
  --variant    Reasoning effort level: minimal, high, max (default: minimal)
  --model      Override model (e.g., openrouter/anthropic/claude-sonnet-4)
Environment:
  TASKMASTER_MAX             Maximum attempts (default: 3; 0 = unlimited)
  TASKMASTER_RETRY_DELAY     Base backoff seconds between retries (default: 0)
  TASKMASTER_RETRY_MAX_DELAY Backoff cap in seconds (default: 30)
USAGE
}

need_value() {
  if [[ $# -lt 2 ]]; then
    printf 'Missing value for %s.\n' "$1" >&2
    exit 4
  fi
  VALUE="$2"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --task-id)  need_value "$@"; TASK_ID="$VALUE"; shift 2 ;;
    --prompt)   need_value "$@"; PROMPT="$VALUE"; shift 2 ;;
    --timeout)  need_value "$@"; TIMEOUT="$VALUE"; shift 2 ;;
    --workdir)  need_value "$@"; WORKDIR="$VALUE"; shift 2 ;;
    --variant)  need_value "$@"; VARIANT="$VALUE"; shift 2 ;;
    --model)    need_value "$@"; MODEL="$VALUE"; shift 2 ;;
    -h|--help)  usage; exit 0 ;;
    *)          echo "Unknown argument: $1" >&2; exit 4 ;;
  esac
done

if [[ -z "$TASK_ID" ]]; then
  echo "Missing --task-id." >&2; exit 4
fi

# Normalize the task id before it is embedded in the done signal. Callers
# (including task-run.sh) may pass an id with incidental surrounding
# whitespace; the agent echoes the canonical id, so the token must use that
# same canonical form. Embedded line breaks or the "::" delimiter would make
# grep -F matching ambiguous and are rejected instead of silently accepted.
TASK_ID="${TASK_ID#"${TASK_ID%%[![:space:]]*}"}"
TASK_ID="${TASK_ID%"${TASK_ID##*[![:space:]]}"}"
if [[ -z "$TASK_ID" ]]; then
  echo "Missing --task-id." >&2; exit 4
fi
if [[ "$TASK_ID" == *"::"* || "$TASK_ID" == *$'\n'* || "$TASK_ID" == *$'\r'* ]]; then
  echo 'Task id must not contain "::" or line breaks.' >&2; exit 4
fi

if [[ -z "$PROMPT" ]]; then
  echo "Missing --prompt." >&2; exit 4
fi
# Only canonical decimal integers: values like "08" would fail bash's
# arithmetic base parsing and silently turn the retry bound into unlimited.
if [[ ! "$MAX_ATTEMPTS" =~ ^(0|[1-9][0-9]*)$ ]]; then
  echo "TASKMASTER_MAX must be a non-negative integer (got: $MAX_ATTEMPTS)." >&2
  exit 4
fi

# Retry backoff: the base delay doubles on each retry and is clamped to a cap.
# The default base of 0 keeps the adapter's historical no-wait behavior.
RETRY_DELAY="${TASKMASTER_RETRY_DELAY:-0}"
RETRY_MAX_DELAY="${TASKMASTER_RETRY_MAX_DELAY:-30}"
for setting in "TASKMASTER_RETRY_DELAY:$RETRY_DELAY" \
               "TASKMASTER_RETRY_MAX_DELAY:$RETRY_MAX_DELAY"; do
  name="${setting%%:*}"
  value="${setting#*:}"
  if [[ ! "$value" =~ ^(0|[1-9][0-9]*)$ ]]; then
    echo "$name must be a non-negative integer (got: $value)." >&2
    exit 4
  fi
done

compute_retry_delay() {
  local attempt="$1"
  local delay="$RETRY_DELAY"
  local i

  if (( delay == 0 || RETRY_MAX_DELAY == 0 )); then
    printf '0'
    return
  fi
  # Double once per completed attempt, stopping as soon as the cap is reached
  # so a long run of failures cannot overflow bash's integer arithmetic.
  for (( i = 1; i < attempt && delay < RETRY_MAX_DELAY; i++ )); do
    delay=$(( delay * 2 ))
  done
  if (( delay > RETRY_MAX_DELAY )); then
    delay="$RETRY_MAX_DELAY"
  fi
  printf '%s' "$delay"
}

DONE_SIGNAL="${DONE_PREFIX}::${TASK_ID}"

# Source the compliance prompt for retry feedback.
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../taskmaster-compliance-prompt.sh" 2>/dev/null || true

is_done() {
  local text="$1"
  [[ -n "$text" ]] && grep -qF "${DONE_SIGNAL}" <<<"$text"
}

if ! command -v opencode >/dev/null 2>&1; then
  echo "opencode CLI not found in PATH." >&2
  exit 1
fi

CMD=()
build_cmd() {
  CMD=(opencode run "$1")
  if [[ -n "$VARIANT" ]]; then CMD+=(--variant "$VARIANT"); fi
  if [[ -n "$MODEL" ]]; then CMD+=(--model "$MODEL"); fi
}

run_attempt() {
  if [[ -n "$WORKDIR" ]]; then
    ( cd "$WORKDIR" && timeout "$TIMEOUT" "${CMD[@]}" 2>&1 )
  else
    timeout "$TIMEOUT" "${CMD[@]}" 2>&1
  fi
}

ATTEMPT=0
ATTEMPT_PROMPT="$PROMPT"

while :; do
  ATTEMPT=$((ATTEMPT + 1))
  if [[ "$MAX_ATTEMPTS" -gt 0 ]] && (( ATTEMPT > MAX_ATTEMPTS )); then
    echo "[TASKMASTER] Task $TASK_ID exceeded max attempts ($MAX_ATTEMPTS). Giving up." >&2
    exit 1
  fi

  if [[ "$MAX_ATTEMPTS" -gt 0 ]]; then
    printf '[TASKMASTER (%d/%d)] Running task %s\n' \
      "$ATTEMPT" "$MAX_ATTEMPTS" "$TASK_ID" >&2
  else
    printf '[TASKMASTER] Running task %s (attempt %d)\n' \
      "$TASK_ID" "$ATTEMPT" >&2
  fi

  build_cmd "$ATTEMPT_PROMPT"

  # Capture the real exit status: an `if` condition keeps `set -e` from
  # aborting on a failing run, and no intervening assignment resets $?.
  if LAST_OUTPUT="$(run_attempt)"; then
    EXIT_CODE=0
  else
    EXIT_CODE=$?
  fi

  if is_done "$LAST_OUTPUT"; then
    echo "[TASKMASTER] Task $TASK_ID: done signal detected." >&2
    exit 0
  fi

  if (( EXIT_CODE == 124 )); then
    echo "[TASKMASTER] Task $TASK_ID timed out after ${TIMEOUT}s." >&2
  elif (( EXIT_CODE != 0 )); then
    echo "[TASKMASTER] Task $TASK_ID failed with exit code $EXIT_CODE." >&2
  fi

  # On retry, re-anchor the model with the compliance prompt and done token.
  if declare -F build_taskmaster_compliance_prompt >/dev/null; then
    GUARD="$(build_taskmaster_compliance_prompt "$DONE_SIGNAL")"
    ATTEMPT_PROMPT="${PROMPT}"$'\n\n'"${GUARD}"
    echo "[TASKMASTER] Injecting completion guard for task $TASK_ID..." >&2
  fi

  # Wait only when another attempt will actually happen. The sleep is skipped
  # after the final allowed attempt (and entirely when the base delay is 0).
  if [[ "$MAX_ATTEMPTS" -eq 0 ]] || (( ATTEMPT < MAX_ATTEMPTS )); then
    SLEEP_SECONDS="$(compute_retry_delay "$ATTEMPT")"
    if (( SLEEP_SECONDS > 0 )); then
      printf '[TASKMASTER] Backing off %ss before retry %d.\n' \
        "$SLEEP_SECONDS" "$((ATTEMPT + 1))" >&2
      sleep "$SLEEP_SECONDS"
    fi
  fi
done
