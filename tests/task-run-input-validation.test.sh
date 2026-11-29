#!/usr/bin/env bash
# task-run.sh rejects malformed task files before starting any task, and an
# empty-but-valid task list succeeds without invoking the task adapter.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/taskmaster-task-input.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

assert_invalid() {
  local name="$1" json="$2"
  local file="$TMP_DIR/$name.json"
  printf '%s\n' "$json" > "$file"

  if "$ROOT/adapters/task-run.sh" "$file" >"$TMP_DIR/$name.out" 2>&1; then
    printf 'FAIL: %s should be rejected\n' "$name" >&2
    exit 1
  fi
  grep -q "must contain a 'tasks' array" "$TMP_DIR/$name.out" \
    || { printf 'FAIL: %s lacks a clear validation error\n' "$name" >&2; exit 1; }
  if grep -q '=== Taskmaster OpenCode Runner ===' "$TMP_DIR/$name.out"; then
    printf 'FAIL: %s started running tasks despite invalid input\n' "$name" >&2
    exit 1
  fi
}

assert_invalid missing_key '{}'
assert_invalid null_tasks '{"tasks":null}'
assert_invalid object_tasks '{"tasks":{"id":"t1"}}'

printf '%s\n' '{"tasks":[]}' > "$TMP_DIR/empty.json"
if ! "$ROOT/adapters/task-run.sh" "$TMP_DIR/empty.json" \
    >"$TMP_DIR/empty.out" 2>&1; then
  printf 'FAIL: an empty task list should succeed\n' >&2
  cat "$TMP_DIR/empty.out" >&2
  exit 1
fi
grep -q 'Passed: 0 / 0' "$TMP_DIR/empty.out" \
  || { printf 'FAIL: missing empty-list summary\n' >&2; exit 1; }

printf 'task-run input validation tests: OK\n'
