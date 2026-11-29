"""Hermetic tests for batch-runner task-contract validation.

The batch runner must reject a malformed ``tasks.json`` before it spawns any
adapter. Tasks files, the stubbed ``opencode`` CLI and all scratch state live
under ``tmp_path``; no agent, network, or shared temp state is involved.

This covers contract-shape validation only. Argument parsing, per-task workdir
forwarding and failure aggregation are covered in ``test_adapters.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BATCH_ADAPTER = REPO_ROOT / "adapters" / "task-run.sh"
JQ_AVAILABLE = shutil.which("jq") is not None


def contract_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """Return an isolated environment and a directory recording stub invocations."""
    env = os.environ.copy()
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls"
    bin_dir.mkdir()
    calls.mkdir()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["HOME"] = str(tmp_path / "home")
    env["TMPDIR"] = str(tmp_path)
    env["TASKMASTER_STUB_DIR"] = str(calls)
    env["TASKMASTER_MAX"] = "1"
    stub = bin_dir / "opencode"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        r"""
count_file="${TASKMASTER_STUB_DIR}/count"
n=$(cat "$count_file" 2>/dev/null || printf '0')
n=$((n + 1))
printf '%s\n' "$n" > "$count_file"
printf '%s\0' "$@" > "${TASKMASTER_STUB_DIR}/args.${n}"
first="${2:-}"
first="${first%%$'\n'*}"
if [[ "$first" =~ (TASKMASTER_DONE::[^[:space:]]+) ]]; then
  printf '%s\n' "${BASH_REMATCH[1]}"
fi
exit 0
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    (tmp_path / "home").mkdir(exist_ok=True)
    return env, calls


def write_tasks(tmp_path: Path, payload: Any) -> Path:
    path = tmp_path / "tasks.json"
    path.write_text(
        payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8"
    )
    return path


def run_batch(tmp_path: Path, tasks_path: Path) -> subprocess.CompletedProcess[str]:
    env, _ = contract_env(tmp_path)
    return subprocess.run(
        [str(BATCH_ADAPTER), str(tasks_path)],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )


def recorded_calls(calls: Path) -> list[list[str]]:
    files = sorted(calls.glob("args.*"), key=lambda p: int(p.name.split(".")[1]))
    return [
        [part.decode() for part in path.read_bytes().rstrip(b"\0").split(b"\0") if part]
        for path in files
    ]


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by task-run.sh")
def test_valid_contract_with_all_fields_is_accepted(tmp_path: Path) -> None:
    env, calls = contract_env(tmp_path)
    tasks_path = write_tasks(
        tmp_path,
        {
            "tasks": [
                {
                    "id": "valid",
                    "description": "emit TASKMASTER_DONE::valid",
                    "requirements": ["one", "two"],
                    "acceptance_criteria": ["checks pass"],
                    "workdir": str(tmp_path),
                }
            ]
        },
    )

    result = subprocess.run(
        [str(BATCH_ADAPTER), str(tasks_path)],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Passed: 1 / 1" in result.stdout
    assert len(recorded_calls(calls)) == 1


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by task-run.sh")
@pytest.mark.parametrize(
    "payload, expected_message",
    [
        ("{not json", "tasks file is not valid JSON"),
        ({"tasks": None}, "tasks must be an array"),
        ({"tasks": {"id": "x"}}, "tasks must be an array"),
        ([{"id": "x"}], "tasks file root must be an object"),
        ({"tasks": ["not-an-object"]}, "tasks[0] must be an object"),
        ({"tasks": [{"description": "no id"}]}, "tasks[0].id must be a non-empty string"),
        ({"tasks": [{"id": "", "description": "empty id"}]}, "tasks[0].id must be a non-empty string"),
        ({"tasks": [{"id": 7, "description": "numeric id"}]}, "tasks[0].id must be a non-empty string"),
        ({"tasks": [{"id": "x"}]}, "tasks[0].description must be a non-empty string"),
        (
            {"tasks": [{"id": "x", "description": "", "requirements": []}]},
            "tasks[0].description must be a non-empty string",
        ),
        (
            {"tasks": [{"id": "x", "description": "d", "requirements": "not an array"}]},
            "tasks[0].requirements must be an array of strings",
        ),
        (
            {"tasks": [{"id": "x", "description": "d", "requirements": [3]}]},
            "tasks[0].requirements must be an array of strings",
        ),
        (
            {"tasks": [{"id": "x", "description": "d", "acceptance_criteria": {}}]},
            "tasks[0].acceptance_criteria must be an array of strings",
        ),
        (
            {"tasks": [{"id": "x", "description": "d", "workdir": 42}]},
            "tasks[0].workdir must be a string",
        ),
    ],
)
def test_invalid_contract_rejected_before_any_adapter_spawns(
    tmp_path: Path, payload: Any, expected_message: str
) -> None:
    env, calls = contract_env(tmp_path)
    tasks_path = write_tasks(tmp_path, payload)

    result = subprocess.run(
        [str(BATCH_ADAPTER), str(tasks_path)],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )

    assert result.returncode == 4, result.stdout + result.stderr
    assert f"Invalid task contract: {expected_message}" in result.stderr
    assert "=== Taskmaster OpenCode Runner ===" not in result.stdout
    assert not recorded_calls(calls), "no adapter may run for an invalid contract"


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by task-run.sh")
def test_later_invalid_task_blocks_earlier_valid_task(tmp_path: Path) -> None:
    """Validation is a whole-file preflight, not a per-task check mid-loop."""
    env, calls = contract_env(tmp_path)
    tasks_path = write_tasks(
        tmp_path,
        {
            "tasks": [
                {"id": "good", "description": "emit TASKMASTER_DONE::good"},
                {"id": "bad", "description": "d", "acceptance_criteria": ["ok", 9]},
            ]
        },
    )

    result = subprocess.run(
        [str(BATCH_ADAPTER), str(tasks_path)],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )

    assert result.returncode == 4
    assert "tasks[1].acceptance_criteria must be an array of strings" in result.stderr
    assert "── Task good ──" not in result.stdout
    assert not recorded_calls(calls)


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by task-run.sh")
def test_empty_task_list_is_a_valid_contract(tmp_path: Path) -> None:
    env, calls = contract_env(tmp_path)
    tasks_path = write_tasks(tmp_path, {"tasks": []})

    result = subprocess.run(
        [str(BATCH_ADAPTER), str(tasks_path)],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Passed: 0 / 0" in result.stdout
    assert not recorded_calls(calls)
