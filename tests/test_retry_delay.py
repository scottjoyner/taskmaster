"""Hermetic tests for the OpenCode adapter's retry backoff math.

The adapter's ``sleep`` is replaced by a stub that records its argument instead
of waiting, so the exponential delay sequence can be asserted exactly and the
tests stay fast. The ``opencode`` CLI is a stub under ``tmp_path`` that either
always fails or emits the done token after a chosen attempt. No real agent,
network, or shared temp state is involved.

The retry bound, guard injection and result summary are covered elsewhere; this
module covers only the timing between attempts.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_ADAPTER = REPO_ROOT / "adapters" / "opencode-task.sh"


def write_script(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)


def backoff_env(tmp_path: Path) -> tuple[dict[str, str], Path, Path]:
    """Return an isolated env, an opencode call dir and the sleep log path."""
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
    for key in (
        "TASKMASTER_MAX",
        "TASKMASTER_RETRY_DELAY",
        "TASKMASTER_RETRY_MAX_DELAY",
        "TASKMASTER_STUB_DIR",
        "TASKMASTER_SLEEP_LOG",
        "TASKMASTER_STUB_DONE_AFTER",
        "TASKMASTER_STUB_ID",
    ):
        env.pop(key, None)

    env["TASKMASTER_STUB_DIR"] = str(calls)
    env["TASKMASTER_SLEEP_LOG"] = str(tmp_path / "sleep.log")

    # Record the requested delay but never actually sleep.
    write_script(
        bin_dir / "sleep",
        'printf \'%s\\n\' "$1" >> "$TASKMASTER_SLEEP_LOG"\nexit 0\n',
    )
    write_script(
        bin_dir / "opencode",
        r"""
count_file="${TASKMASTER_STUB_DIR}/count"
n=$(cat "$count_file" 2>/dev/null || printf '0')
n=$((n + 1))
printf '%s\n' "$n" > "$count_file"
printf '%s\0' "$@" > "${TASKMASTER_STUB_DIR}/args.${n}"
if [[ -n "${TASKMASTER_STUB_DONE_AFTER:-}" ]] && (( n > TASKMASTER_STUB_DONE_AFTER )); then
  printf 'TASKMASTER_DONE::%s\n' "${TASKMASTER_STUB_ID:-backoff-task}"
  exit 0
fi
exit 1
""",
    )
    return env, calls, tmp_path / "sleep.log"


def run_adapter(env: dict[str, str], task_id: str = "backoff-task") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(TASK_ADAPTER), "--task-id", task_id, "--prompt", "do work"],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )


def recorded_sleeps(sleep_log: Path) -> list[int]:
    if not sleep_log.exists():
        return []
    return [int(line) for line in sleep_log.read_text(encoding="utf-8").splitlines() if line]


def attempt_count(calls: Path) -> int:
    return len(list(calls.glob("args.*")))


def test_default_retry_delay_is_zero(tmp_path: Path) -> None:
    """Existing no-wait behavior is preserved when no knobs are set."""
    env, calls, sleep_log = backoff_env(tmp_path)
    env["TASKMASTER_MAX"] = "3"

    result = run_adapter(env)

    assert result.returncode == 1
    assert attempt_count(calls) == 3
    assert recorded_sleeps(sleep_log) == []
    assert "Backing off" not in result.stderr


def test_backoff_doubles_each_retry_and_is_capped(tmp_path: Path) -> None:
    """With base 1 and cap 10 the delays are 1,2,4,8,10,10 for six retries."""
    env, calls, sleep_log = backoff_env(tmp_path)
    env["TASKMASTER_MAX"] = "7"
    env["TASKMASTER_RETRY_DELAY"] = "1"
    env["TASKMASTER_RETRY_MAX_DELAY"] = "10"

    result = run_adapter(env)

    assert result.returncode == 1
    assert attempt_count(calls) == 7
    assert recorded_sleeps(sleep_log) == [1, 2, 4, 8, 10, 10]
    assert "Backing off 1s before retry 2." in result.stderr
    assert "Backing off 8s before retry 5." in result.stderr
    assert "Backing off 10s before retry 7." in result.stderr


def test_base_delay_applies_to_first_retry_not_first_attempt(tmp_path: Path) -> None:
    env, calls, sleep_log = backoff_env(tmp_path)
    env["TASKMASTER_MAX"] = "4"
    env["TASKMASTER_RETRY_DELAY"] = "3"
    env["TASKMASTER_RETRY_MAX_DELAY"] = "100"

    result = run_adapter(env)

    assert result.returncode == 1
    assert attempt_count(calls) == 4
    assert recorded_sleeps(sleep_log) == [3, 6, 12]
    lines = result.stderr.splitlines()
    first_run = next(i for i, line in enumerate(lines) if "Running task" in line)
    first_backoff = next(i for i, line in enumerate(lines) if "Backing off" in line)
    assert first_run < first_backoff, "no delay may precede the first attempt"


def test_zero_cap_disables_backoff(tmp_path: Path) -> None:
    env, calls, sleep_log = backoff_env(tmp_path)
    env["TASKMASTER_MAX"] = "3"
    env["TASKMASTER_RETRY_DELAY"] = "5"
    env["TASKMASTER_RETRY_MAX_DELAY"] = "0"

    result = run_adapter(env)

    assert result.returncode == 1
    assert attempt_count(calls) == 3
    assert recorded_sleeps(sleep_log) == []


def test_backoff_runs_before_a_successful_retry(tmp_path: Path) -> None:
    env, calls, sleep_log = backoff_env(tmp_path)
    env["TASKMASTER_MAX"] = "3"
    env["TASKMASTER_RETRY_DELAY"] = "2"
    env["TASKMASTER_RETRY_MAX_DELAY"] = "10"
    env["TASKMASTER_STUB_DONE_AFTER"] = "1"

    result = run_adapter(env)

    assert result.returncode == 0, result.stderr
    assert "done signal detected" in result.stderr
    assert attempt_count(calls) == 2
    assert recorded_sleeps(sleep_log) == [2]


@pytest.mark.parametrize(
    "name, bad_value",
    [
        ("TASKMASTER_RETRY_DELAY", "08"),
        ("TASKMASTER_RETRY_DELAY", "-1"),
        ("TASKMASTER_RETRY_DELAY", "1.5"),
        ("TASKMASTER_RETRY_MAX_DELAY", "08"),
        ("TASKMASTER_RETRY_MAX_DELAY", "abc"),
    ],
)
def test_invalid_backoff_values_rejected_before_spawning(
    tmp_path: Path, name: str, bad_value: str
) -> None:
    env, calls, sleep_log = backoff_env(tmp_path)
    env["TASKMASTER_MAX"] = "1"
    env[name] = bad_value

    result = run_adapter(env)

    assert result.returncode == 4
    assert f"{name} must be a non-negative integer (got: {bad_value})." in result.stderr
    assert attempt_count(calls) == 0
    assert recorded_sleeps(sleep_log) == []
