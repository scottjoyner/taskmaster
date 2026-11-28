#!/usr/bin/env bash
# Regression test: TASKMASTER_MAX=1 stops after exactly one opencode attempt.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/taskmaster-retry-bound.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT
mkdir -p "$TMP_DIR/bin"
: > "$TMP_DIR/calls.log"

# Stub opencode that never emits the done signal and records every invocation.
cat > "$TMP_DIR/bin/opencode" <<'STUB'
#!/usr/bin/env bash
printf 'call\n' >> "$TASKMASTER_CALLS_LOG"
printf 'stub: no done signal\n'
exit 1
STUB
chmod +x "$TMP_DIR/bin/opencode"

set +e
PATH="$TMP_DIR/bin:$PATH" TASKMASTER_MAX=1 \
  TASKMASTER_CALLS_LOG="$TMP_DIR/calls.log" \
  "$ROOT/adapters/opencode-task.sh" --task-id retry-bound --prompt 'never complete' \
  >"$TMP_DIR/out.log" 2>"$TMP_DIR/err.log"
rc=$?
set -e

[[ "$rc" -ne 0 ]] || { printf 'FAIL: expected a failing exit status\n' >&2; exit 1; }
calls="$(grep -c '^call$' "$TMP_DIR/calls.log" || true)"
[[ "$calls" -eq 1 ]] || { printf 'FAIL: expected 1 attempt, got %s\n' "$calls" >&2; exit 1; }
grep -q 'Running task retry-bound' "$TMP_DIR/err.log" \
  || { printf 'FAIL: missing attempt log\n' >&2; exit 1; }
grep -q 'exceeded max attempts (1)' "$TMP_DIR/err.log" \
  || { printf 'FAIL: missing retry-limit message\n' >&2; exit 1; }

printf 'opencode retry-bound regression test: OK\n'
