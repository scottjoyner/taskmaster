"""Hermetic regression tests for task-id normalization in the OpenCode adapter.

The task id is embedded verbatim in ``TASKMASTER_DONE::<id>``. Surrounding
whitespace would make the token differ from the canonical id the agent echoes,
and embedded ``::``/line breaks make ``grep -F`` matching ambiguous. All agent
calls are replaced by a stub under ``tmp_path``; no external tool is launched.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_ADAPTER = REPO_ROOT / "adapters" / "opencode-task.sh"

SKIP_ENV_KEYS = (
    "TASKMASTER_MAX",
    "TASKMASTER_STUB_DIR",
    "TASKMASTER_STUB_ID",
    "TASKMASTER_STUB_DONE_AFTER",
    "TASKMASTER_STUB_RC",
    "TASKMASTER_RETRY_DELAY",
    "TASKMASTER_RETRY_MAX_DELAY",
)


def write_script(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)


def stub_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    env = os.environ.copy()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub_dir = tmp_path / "opencode-calls"
    stub_dir.mkdir(exist_ok=True)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["TMPDIR"] = str(tmp_path)
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir(exist_ok=True)
    for key in SKIP_ENV_KEYS:
        env.pop(key, None)
    env["TASKMASTER_STUB_DIR"] = str(stub_dir)

    write_script(
        bin_dir / "opencode",
        r"""
count_file="${TASKMASTER_STUB_DIR}/count"
n=$(cat "$count_file" 2>/dev/null || printf '0')
n=$((n + 1))
printf '%s\n' "$n" > "$count_file"
printf '%s\0' "$@" > "${TASKMASTER_STUB_DIR}/args.${n}"

# Emit the configured canonical token once the done-after threshold is passed.
if [[ -n "${TASKMASTER_STUB_DONE_AFTER:-}" ]] && (( n > TASKMASTER_STUB_DONE_AFTER )); then
  printf 'TASKMASTER_DONE::%s\n' "${TASKMASTER_STUB_ID:-stub-done}"
  exit 0
fi
exit "${TASKMASTER_STUB_RC:-1}"
""",
    )
    return env, stub_dir


def invocations(stub_dir: Path) -> list[list[str]]:
    files = sorted(stub_dir.glob("args.*"), key=lambda p: int(p.name.split(".")[1]))
    result: list[list[str]] = []
    for path in files:
        raw = path.read_bytes().rstrip(b"\0")
        result.append([part.decode() for part in raw.split(b"\0") if part])
    return result


def run(args: list[object], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(arg) for arg in args],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )


def test_surrounding_whitespace_is_trimmed_before_building_done_signal(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_STUB_ID"] = "build-42"
    env["TASKMASTER_STUB_DONE_AFTER"] = "0"

    result = run([TASK_ADAPTER, "--task-id", "  build-42\t ", "--prompt", "do work"], env)

    assert result.returncode == 0, result.stderr
    assert "Task build-42: done signal detected." in result.stderr
    assert "TASKMASTER_DONE::  build-42" not in result.stderr
    assert len(invocations(stub_dir)) == 1


def test_normalized_id_reaches_the_retry_compliance_guard(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_STUB_ID"] = "build-42"
    env["TASKMASTER_STUB_DONE_AFTER"] = "1"

    result = run([TASK_ADAPTER, "--task-id", "\tbuild-42\n", "--prompt", "do work"], env)

    assert result.returncode == 0, result.stderr
    calls = invocations(stub_dir)
    assert len(calls) == 2
    retry_prompt = calls[1][1]
    assert "TASKMASTER_DONE::build-42" in retry_prompt
    assert "TASKMASTER_DONE::\tbuild-42" not in retry_prompt


def test_inner_whitespace_in_an_id_is_preserved(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_STUB_ID"] = "task 42"
    env["TASKMASTER_STUB_DONE_AFTER"] = "0"

    result = run([TASK_ADAPTER, "--task-id", " task 42 ", "--prompt", "do work"], env)

    assert result.returncode == 0, result.stderr
    assert "Task task 42: done signal detected." in result.stderr


def test_whitespace_only_id_is_rejected_before_spawning(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)

    result = run([TASK_ADAPTER, "--task-id", "  \t ", "--prompt", "do work"], env)

    assert result.returncode == 4
    assert "Missing --task-id." in result.stderr
    assert not invocations(stub_dir)


@pytest.mark.parametrize("bad_id", ["a::b", "a\nb", "a\rb"])
def test_ambiguous_id_is_rejected_before_spawning(tmp_path: Path, bad_id: str) -> None:
    env, stub_dir = stub_env(tmp_path)

    result = run([TASK_ADAPTER, "--task-id", bad_id, "--prompt", "do work"], env)

    assert result.returncode == 4
    assert 'Task id must not contain "::" or line breaks.' in result.stderr
    assert not invocations(stub_dir)
