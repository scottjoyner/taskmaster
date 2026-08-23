#!/usr/bin/env bash
#
# Taskmaster adapter for OpenCode CLI.
#
# Wraps `opencode run` with the TASKMASTER_DONE completion contract.
# If a task does not emit the done signal, it is retried up to TASKMASTER_MAX times.
#
# Usage:
#   opencode-task.sh --task-id <id> --prompt "<user request>" [--timeout <seconds>] \
#                    [--workdir <path>] [--variant <level>] [--model <provider/model>]
#
# Exit codes:
#   0 = done signal emitted and detected
#   1 = task failed (no done signal after max retries, or opencode crashed)
#   2 = invalid usage

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TASKMASTER_DONE_PREFIX="TASKMASTER_DONE"
MAX_RETRIES="${TASKMASTER_MAX:-0}"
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
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --task-id)     TASK_ID="$2"; shift 2 ;;
    --prompt)      PROMPT="$2"; shift 2 ;;
    --timeout)     TIMEOUT="$2"; shift 2 ;;
    --workdir)     WORKDIR="$2"; shift 2 ;;
    --variant)     VARIANT="$2"; shift 2 ;;
    --model)       MODEL="$2"; shift 2 ;;
    -h|--help)     usage; exit 0 ;;
    *)             echo "Unknown argument: $1" >&2; exit 4 ;;
  esac
done

if [[ -z "$TASK_ID" ]]; then
  echo "Missing --task-id." >&2; exit 4
fi
if [[ -z "$PROMPT" ]]; then
  echo "Missing --prompt." >&2; exit 4
fi

DONE_SIGNAL="${TASKMASTER_DONE_PREFIX}::${TASK_ID}"

# Source the compliance prompt for retry feedback
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/../taskmaster-compliance-prompt.sh" 2>/dev/null || true

is_done() {
  local text="$1"
  [[ -n "$text" ]] && grep -qF "${DONE_SIGNAL}" <<<"$text"
}

# Check if opencode is available
if ! command -v opencode >/dev/null 2>&1; then
  echo "opencode CLI not found in PATH." >&2
  exit 1
fi

# Build the model flag
MODEL_FLAG=""
if [[ -n "$MODEL" ]]; then
  MODEL_FLAG="--model $MODEL"
fi

# Build variant flag
VARIANT_FLAG="--variant $VARIANT"

# Run with retries
RETRY=0
LAST_OUTPUT=""

while true; do
  RETRY=$((RETRY + 1))
  
  # Print status
  if [[ "$MAX_RETRIES" -gt 0 ]]; then
    printf '[TASKMASTER (%d/%d)] Running task %s: %s\n' \
      "$RETRY" "$MAX_RETRIES" "$TASK_ID" "${PROMPT:0:80}" >&2
  else
    printf '[TASKMASTER] Running task %s (attempt %d): %s\n' \
      "$TASK_ID" "$RETRY" "${PROMPT:0:80}" >&2
  fi

  # Execute opencode run with timeout
  WORKDIR_FLAG=""
  if [[ -n "$WORKDIR" ]]; then
    WORKDIR_FLAG="cd $WORKDIR && "
  fi

  OUTPUT=$(timeout "$TIMEOUT" bash -c \
    "${WORKDIR_FLAG}opencode run '$(echo "$PROMPT" | sed "s/'/'\\''/g')" ${VARIANT_FLAG} ${MODEL_FLAG} 2>&1) || true

  LAST_OUTPUT="$OUTPUT"

  # Check if task completed (timeout, crash, or done signal)
  EXIT_CODE=$?
  
  if is_done "$OUTPUT"; then
    echo "[TASKMASTER] Task $TASK_ID: done signal detected." >&2
    exit 0
  fi

  # Check for timeout or hard failure
  if [[ $EXIT_CODE -eq 124 ]]; then
    echo "[TASKMASTER] Task $TASK_ID timed out after ${TIMEOUT}s." >&2
  elif [[ $EXIT_CODE -ne 0 ]]; then
    echo "[TASKMASTER] Task $TASK_ID failed with exit code $EXIT_CODE." >&2
  fi

  # Check if we should retry or give up
  if [[ "$MAX_RETRIES" -gt 0 ]] && [[ "$RETRY" -ge "$MAX_RETRIES" ]]; then
    echo "[TASKMASTER] Task $TASK_ID exceeded max retries ($MAX_RETRIES). Giving up." >&2
    exit 1
  fi
  
  # If no done signal and we can retry, inject compliance prompt for next attempt
  if [[ -n "${build_taskmaster_compliance_prompt:-}" ]]; then
    echo "[TASKMASTER] Injecting completion guard for task $TASK_ID..." >&2
  fi

done
