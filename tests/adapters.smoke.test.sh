#!/usr/bin/env bash
# Smoke tests for the OpenCode shell adapters: syntax, permissions, done-signal
# detection, bounded retries, exit-code capture, and batch failure reporting.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

# Stale .backup-* snapshots are excluded: they contain unresolved merge markers
# and are not part of the maintained scripts.
mapfile -t scripts < <(git ls-files '*.sh' | grep -v '^\.backup-')
for script in "${scripts[@]}"; do
  bash -n "$script" || fail "bash -n failed for $script"
done

for adapter in adapters/opencode-task.sh adapters/task-run.sh; do
  [[ -x "$adapter" ]] || fail "$adapter is not executable"
done

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/taskmaster-adapters-smoke.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT
mkdir -p "$TMP_DIR/bin"

cat > "$TMP_DIR/bin/opencode" <<'STUB'
#!/usr/bin/env bash
# Stub: emit the done signal when the prompt asks for it, otherwise fail with
# TASKMASTER_TEST_RC (default 1). Logs every argument for prompt assertions.
[[ -z "${TASKMASTER_STUB_LOG:-}" ]] || printf '%s\n' "$@" >>"$TASKMASTER_STUB_LOG"
# Only inspect the user prompt ($2): retry prompts contain the compliance
# guard, which mentions the done token, but that is not a real completion.
user_prompt="${2:-}"
user_prompt="${user_prompt%%$'\n'*}"
if [[ "$user_prompt" =~ (TASKMASTER_DONE::[^[:space:]]+) ]]; then
  printf '%s\n' "${BASH_REMATCH[1]}"
  exit 0
fi
printf 'stub opencode: no done signal\n'
exit "${TASKMASTER_TEST_RC:-1}"
STUB
chmod +x "$TMP_DIR/bin/opencode"

# 1. Done signal is detected and exits 0.
if PATH="$TMP_DIR/bin:$PATH" adapters/opencode-task.sh \
    --task-id smoke --prompt 'emit TASKMASTER_DONE::smoke now' \
    >"$TMP_DIR/ok.out" 2>"$TMP_DIR/ok.err"; then
  :
else
  fail 'expected success when the stub emits the done signal'
fi
grep -q 'done signal detected' "$TMP_DIR/ok.err" || fail 'missing done-signal message'

# 2. Missing done signal is bounded by TASKMASTER_MAX (no infinite loop).
if PATH="$TMP_DIR/bin:$PATH" TASKMASTER_MAX=2 adapters/opencode-task.sh \
    --task-id no-done --prompt 'do work without a signal' \
    >"$TMP_DIR/fail.out" 2>"$TMP_DIR/fail.err"; then
  fail 'expected failure when the stub never emits the done signal'
else
  rc=$?
fi
[[ "$rc" -eq 1 ]] || fail "expected exit 1, got $rc"
[[ "$(grep -c 'Running task no-done' "$TMP_DIR/fail.err")" -eq 2 ]] \
  || fail 'expected exactly two attempts with TASKMASTER_MAX=2'
grep -q 'exceeded max attempts (2)' "$TMP_DIR/fail.err" || fail 'missing retry-limit message'

# 3. The real subprocess exit code is reported (not the result of `|| true`).
if PATH="$TMP_DIR/bin:$PATH" TASKMASTER_MAX=1 TASKMASTER_TEST_RC=42 \
    adapters/opencode-task.sh --task-id crash --prompt 'do work' \
    >"$TMP_DIR/crash.out" 2>"$TMP_DIR/crash.err"; then
  fail 'expected failure for a crashing stub'
else
  :
fi
grep -q 'failed with exit code 42' "$TMP_DIR/crash.err" \
  || fail 'subprocess exit code was lost'

# 4. Batch runner reports real failed task IDs and writes real newlines.
cat > "$TMP_DIR/tasks.json" <<'JSON'
{"tasks":[
  {"id":"t1","description":"emit TASKMASTER_DONE::t1",
   "requirements":["first requirement"],
   "acceptance_criteria":["first criterion"]},
  {"id":"t2","description":"no signal here"}
]}
JSON
if PATH="$TMP_DIR/bin:$PATH" TASKMASTER_MAX=1 \
    TASKMASTER_STUB_LOG="$TMP_DIR/stub.log" \
    adapters/task-run.sh "$TMP_DIR/tasks.json" --timeout 5 \
    >"$TMP_DIR/batch.out" 2>&1; then
  fail 'expected the batch runner to fail when one task fails'
else
  :
fi
grep -q 'Passed: 1 / 2' "$TMP_DIR/batch.out" || fail 'incorrect batch summary'
grep -q 'Failed tasks:' "$TMP_DIR/batch.out" || fail 'missing failed-tasks section'
grep -q '^  - t2$' "$TMP_DIR/batch.out" || fail 'failed task ID not listed'
grep -q '^Requirements:$' "$TMP_DIR/stub.log" || fail 'literal \\n used instead of a newline'
grep -q '^Acceptance criteria (verify each is met):$' "$TMP_DIR/stub.log" \
  || fail 'acceptance criteria header missing a real newline'

printf 'adapters smoke tests: OK\n'
