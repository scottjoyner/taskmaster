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

need_value() {
  if [[ $# -lt 2 ]]; then
    printf 'Missing value for %s.\n' "$1" >&2
    exit 4
  fi
  VALUE="$2"
}

# Defaults
TIMEOUT=300
VARIANT="minimal"
MODEL=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --timeout) need_value "$@"; TIMEOUT="$VALUE"; shift 2 ;;
    --variant) need_value "$@"; VARIANT="$VALUE"; shift 2 ;;
    --model)   need_value "$@"; MODEL="$VALUE"; shift 2 ;;
    *)         echo "Unknown: $1" >&2; exit 4 ;;
  esac
done

if [[ ! -f "$TASKS_FILE" ]]; then
  echo "Task file not found: $TASKS_FILE" >&2
  exit 4
fi

# Validate the whole task contract before spawning any adapter. A malformed
# task would otherwise surface as a literal "null" id/description (and a
# TASKMASTER_DONE::null token), or as a mid-batch jq/arithmetic failure after
# earlier tasks have already run.
CONTRACT_ERROR="$(
  jq -r '
    def bad_optional_array($v):
      if $v == null then false
      elif ($v | type) != "array" then true
      else any($v[]; type != "string")
      end;

    if type != "object" then "tasks file root must be an object"
    elif (.tasks | type) != "array" then "tasks must be an array"
    else
      (first(
        .tasks | to_entries[]
        | .key as $i
        | .value as $t
        | if ($t | type) != "object" then "tasks[\($i)] must be an object"
          elif (($t.id | type) != "string") or (($t.id | length) == 0) then
            "tasks[\($i)].id must be a non-empty string"
          elif (($t.description | type) != "string") or (($t.description | length) == 0) then
            "tasks[\($i)].description must be a non-empty string"
          elif bad_optional_array($t.requirements) then
            "tasks[\($i)].requirements must be an array of strings"
          elif bad_optional_array($t.acceptance_criteria) then
            "tasks[\($i)].acceptance_criteria must be an array of strings"
          elif ($t.workdir != null) and (($t.workdir | type) != "string") then
            "tasks[\($i)].workdir must be a string"
          else empty end
      ) // "")
    end
  ' "$TASKS_FILE" 2>/dev/null || printf 'tasks file is not valid JSON'
)"
if [[ -n "$CONTRACT_ERROR" ]]; then
  printf 'Invalid task contract: %s\n' "$CONTRACT_ERROR" >&2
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
