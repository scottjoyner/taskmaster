#!/usr/bin/env bash
#
# Taskmaster OpenCode Task Runner
#
# Reads tasks from a JSON file and runs each one through opencode with
# TASKMASTER_DONE enforcement. Tasks execute sequentially.
#
# Usage: task-run.sh <tasks.json> [--timeout N] [--variant level] [--model ...]
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <tasks.json> [--timeout N] [--variant level] [--model provider/model]" >&2
  exit 4
fi

TASKS_FILE="$1"; shift

# Defaults
TIMEOUT=300
VARIANT="minimal"
MODEL=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --timeout) TIMEOUT="$2"; shift 2 ;;
    --variant) VARIANT="$2"; shift 2 ;;
    --model)   MODEL="$2"; shift 2 ;;
    *)         echo "Unknown: $1" >&2; exit 4 ;;
  esac
done

if [[ ! -f "$TASKS_FILE" ]]; then
  echo "Task file not found: $TASKS_FILE" >&2
  exit 4
fi

if ! command -v jq >/dev/null 2>&1; then
  echo "jq is required to parse the task file." >&2
  exit 1
fi

# Validate the shape up front: `jq '.tasks | length'` also succeeds for
# missing/null/object values, which otherwise fails cryptically mid-loop.
if ! jq -e '.tasks | type == "array"' "$TASKS_FILE" >/dev/null 2>&1; then
  echo "Task file must contain a 'tasks' array: $TASKS_FILE" >&2
  exit 4
fi

# Parse task list using jq
TASK_COUNT=$(jq '.tasks | length' "$TASKS_FILE")
echo "=== Taskmaster OpenCode Runner ==="
echo "Tasks: $TASK_COUNT"
if [[ -n "$MODEL" ]]; then echo "Model: $MODEL"; fi
if [[ -n "$TIMEOUT" ]]; then echo "Timeout per task: ${TIMEOUT}s"; fi
echo ""

FAILED=0
PASSED=0
FAILED_TASKS=()

for i in $(seq 0 $((TASK_COUNT - 1))); do
  TASK_ID=$(jq -r ".tasks[$i].id" "$TASKS_FILE")
  PROMPT=$(jq -r ".tasks[$i].description" "$TASKS_FILE")
  WORKDIR=$(jq -r ".tasks[$i].workdir // empty" "$TASKS_FILE")

  # Build the actual prompt with requirements baked in
  REQUIREMENTS=$(jq -r ".tasks[$i].requirements[]? // empty" "$TASKS_FILE")
  
  FULL_PROMPT="$PROMPT"
  if [[ -n "$REQUIREMENTS" ]]; then
    FULL_PROMPT+=$'\n\nRequirements:\n'"${REQUIREMENTS}"
  fi
  
  ACCEPTANCE=$(jq -r ".tasks[$i].acceptance_criteria[]? // empty" "$TASKS_FILE")
  if [[ -n "$ACCEPTANCE" ]]; then
    FULL_PROMPT+=$'\n\nAcceptance criteria (verify each is met):\n'"${ACCEPTANCE}"
  fi

  echo "── Task $TASK_ID ──"
  
  # Run through opencode-task.sh adapter
  ARGS=(--task-id "$TASK_ID" --prompt "$FULL_PROMPT")
  if [[ -n "$TIMEOUT" ]]; then ARGS+=(--timeout "$TIMEOUT"); fi
  if [[ -n "$VARIANT" ]]; then ARGS+=(--variant "$VARIANT"); fi
  if [[ -n "$MODEL" ]]; then ARGS+=(--model "$MODEL"); fi
  if [[ -n "$WORKDIR" ]]; then ARGS+=(--workdir "$WORKDIR"); fi

  if "${SCRIPT_DIR}/opencode-task.sh" "${ARGS[@]}"; then
    echo "✓ PASSED: $TASK_ID"
    PASSED=$((PASSED + 1))
  else
    echo "✗ FAILED: $TASK_ID"
    FAILED_TASKS+=("$TASK_ID")
    FAILED=$((FAILED + 1))
  fi

  echo ""
done

echo "=== Summary ==="
echo "Passed: $PASSED / $((PASSED + FAILED))"
if [[ ${#FAILED_TASKS[@]} -gt 0 ]]; then
  echo "Failed tasks:"
  for failed_id in "${FAILED_TASKS[@]}"; do
    echo "  - $failed_id"
  done
fi

if [[ "$FAILED" -gt 0 ]]; then exit 1; fi
exit 0
