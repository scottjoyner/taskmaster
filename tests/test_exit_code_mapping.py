"""Hermetic tests for how the OpenCode adapter maps agent outcomes to exit codes.

Two invariants define the adapter's result contract:

* ``opencode`` exiting 0 is *not* enough to pass a task. Only the exact
  ``TASKMASTER_DONE::<task-id>`` signal marks success; a clean exit without the
  token must be retried and ultimately fail.
* The done token is authoritative over the agent's own status: when it appears,
  the adapter exits 0 even when ``opencode`` itself exited non-zero.

The ``opencode`` CLI is a stub under ``tmp_path`` with explicit knobs for its
exit status and the token it prints, so every case is isolated and fast. Retry
backoff, guard injection, MAX parsing and batch summary formatting are covered
in other modules; this file covers only the outcome-to-exit-code mapping.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_ADAPTER = REPO_ROOT / "adapters" / "opencode-task.sh"

ENV_KEYS_TO_CLEAR = (
    "TASKMASTER_MAX",
    "TASKMASTER_RETRY_DELAY",
    "TASKMASTER_RETRY_MAX_DELAY",
    "TASKMASTER_STUB_DIR",
    "TASKMASTER_STUB_RC",
    "TASKMASTER_STUB_DONE_ID",
)


def write_script(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)


def outcome_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Return an isolated env plus the stub call-log dir.

    The stub records every argv and can be told, via env knobs, to print a
    done token and/or exit with a chosen status. By default it exits 0 and
    prints nothing, which models a cleanly exiting but incomplete agent.
    """
    env = os.environ.copy()
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls"
    bin_dir.mkdir()
    calls.mkdir()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["TMPDIR"] = str(tmp_path)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env["HOME"] = str(home)
    for key in ENV_KEYS_TO_CLEAR:
        env.pop(key, None)
    env["TASKMASTER_STUB_DIR"] = str(calls)

    write_script(
        bin_dir / "opencode",
        r"""
count_file="${TASKMASTER_STUB_DIR}/count"
n=$(cat "$count_file" 2>/dev/null || printf '0')
n=$((n + 1))
printf '%s\n' "$n" > "$count_file"
printf '%s\0' "$@" > "${TASKMASTER_STUB_DIR}/args.${n}"
if [[ -n "${TASKMASTER_STUB_DONE_ID:-}" ]]; then
  printf 'TASKMASTER_DONE::%s\n' "$TASKMASTER_STUB_DONE_ID"
fi
exit "${TASKMASTER_STUB_RC:-0}"
""",
    )
    return env, calls


def run_task(env: dict[str, str], task_id: str = "alpha") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(TASK_ADAPTER), "--task-id", task_id, "--prompt", "do work"],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )


def attempt_count(calls: Path) -> int:
    return len(list(calls.glob("args.*")))


def test_clean_zero_exit_without_done_token_is_not_success(tmp_path: Path) -> None:
    """A zero agent status alone must not short-circuit the retry loop."""
    env, calls = outcome_env(tmp_path)
    env["TASKMASTER_MAX"] = "2"
    env["TASKMASTER_STUB_RC"] = "0"

    result = run_task(env)

    assert result.returncode == 1
    assert attempt_count(calls) == 2
    assert "exceeded max attempts (2)" in result.stderr
    assert "done signal detected" not in result.stderr
    # A zero agent status never earns a "failed with exit code" diagnostic.
    assert "failed with exit code" not in result.stderr


def test_done_token_overrides_nonzero_agent_exit(tmp_path: Path) -> None:
    """The done token is authoritative even when the agent process crashed."""
    env, calls = outcome_env(tmp_path)
    env["TASKMASTER_MAX"] = "2"
    env["TASKMASTER_STUB_RC"] = "42"
    env["TASKMASTER_STUB_DONE_ID"] = "alpha"

    result = run_task(env)

    assert result.returncode == 0, result.stderr
    assert attempt_count(calls) == 1, "no retry once the done token is seen"
    assert "done signal detected" in result.stderr
    assert "failed with exit code 42" not in result.stderr
    assert "exceeded max attempts" not in result.stderr


def test_token_for_another_task_does_not_map_to_success(tmp_path: Path) -> None:
    """Even a clean exit is a failure if the token names a different task."""
    env, calls = outcome_env(tmp_path)
    env["TASKMASTER_MAX"] = "1"
    env["TASKMASTER_STUB_RC"] = "0"
    env["TASKMASTER_STUB_DONE_ID"] = "beta"

    result = run_task(env, task_id="alpha")

    assert result.returncode == 1
    assert attempt_count(calls) == 1
    assert "done signal detected" not in result.stderr
    assert "exceeded max attempts (1)" in result.stderr
