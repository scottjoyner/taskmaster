"""Hermetic regression tests for the Taskmaster shell adapters.

Every CLI the adapters invoke (`opencode`, `codex`, `expect`, the codex hooks)
is replaced by a stub created under ``tmp_path``. No real agent, network, or
external service is used.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_ADAPTER = REPO_ROOT / "adapters" / "opencode-task.sh"
BATCH_ADAPTER = REPO_ROOT / "adapters" / "task-run.sh"
CODEX_WRAPPER = REPO_ROOT / "run-taskmaster-codex.sh"
CHECK_COMPLETION = REPO_ROOT / "check-completion.sh"
HOOK_CHECK_COMPLETION = REPO_ROOT / "hooks" / "check-completion.sh"

SKIP_ENV_KEYS = (
    "TASKMASTER_MAX",
    "TASKMASTER_STUB_DIR",
    "TASKMASTER_STUB_ID",
    "TASKMASTER_STUB_DONE_AFTER",
    "TASKMASTER_STUB_RC",
    "TASKMASTER_STUB_SLEEP",
    "TASKMASTER_REAL_CODEX_BIN",
    "TASKMASTER_REAL_RC",
    "TASKMASTER_BRIDGE_LOG",
    "TASKMASTER_INJECT_LOG",
    "TASKMASTER_REAL_LOG",
)


def write_script(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)


def base_env(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["TMPDIR"] = str(tmp_path)
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir(exist_ok=True)
    for key in SKIP_ENV_KEYS:
        env.pop(key, None)
    return env


def install_opencode_stub(tmp_path: Path) -> Path:
    """Log each argv/cwd, then honor done-token, delayed-done and rc knobs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub_dir = tmp_path / "opencode-calls"
    stub_dir.mkdir(exist_ok=True)

    write_script(
        bin_dir / "opencode",
        r"""
count_file="${TASKMASTER_STUB_DIR}/count"
n=$(cat "$count_file" 2>/dev/null || printf '0')
n=$((n + 1))
printf '%s\n' "$n" > "$count_file"
printf '%s\0' "$@" > "${TASKMASTER_STUB_DIR}/args.${n}"
pwd > "${TASKMASTER_STUB_DIR}/cwd.${n}"

# Only inspect the first prompt line: retry prompts contain a compliance
# guard which mentions the done token but is not a real completion.
first_line="${2:-}"
first_line="${first_line%%$'\n'*}"
if [[ "$first_line" =~ (TASKMASTER_DONE::[^[:space:]]+) ]]; then
  printf '%s\n' "${BASH_REMATCH[1]}"
  exit 0
fi
if [[ -n "${TASKMASTER_STUB_DONE_AFTER:-}" ]] && (( n > TASKMASTER_STUB_DONE_AFTER )); then
  printf 'TASKMASTER_DONE::%s\n' "${TASKMASTER_STUB_ID:-stub-done}"
  exit 0
fi
if [[ -n "${TASKMASTER_STUB_SLEEP:-}" ]]; then
  sleep "$TASKMASTER_STUB_SLEEP"
fi
exit "${TASKMASTER_STUB_RC:-1}"
""",
    )
    return stub_dir


def stub_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    env = base_env(tmp_path)
    stub_dir = install_opencode_stub(tmp_path)
    env["TASKMASTER_STUB_DIR"] = str(stub_dir)
    return env, stub_dir


def invocations(stub_dir: Path) -> list[list[str]]:
    files = sorted(stub_dir.glob("args.*"), key=lambda p: int(p.name.split(".")[1]))
    result = []
    for path in files:
        raw = path.read_bytes().rstrip(b"\0")
        result.append([part.decode() for part in raw.split(b"\0") if part])
    return result


def restricted_path(tmp_path: Path) -> str:
    """A PATH containing standard utilities but no opencode/codex binaries.

    The host has real opencode/codex installed, so the missing-CLI tests must
    not inherit the ambient PATH or they would launch the real tools.
    """
    clean_bin = tmp_path / "clean-bin"
    clean_bin.mkdir(exist_ok=True)
    for name in (
        "bash", "dirname", "pwd", "readlink", "cat", "grep", "timeout", "sleep",
        "which", "head", "date", "jq", "mktemp", "tail", "wc", "seq", "rm", "mkdir",
    ):
        source = shutil.which(name)
        if source:
            target = clean_bin / name
            if not target.exists():
                target.symlink_to(source)
    return str(clean_bin)


def run(args: list[object], env: dict[str, str], timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(arg) for arg in args],
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


@pytest.mark.parametrize(
    "script", [TASK_ADAPTER, BATCH_ADAPTER, CODEX_WRAPPER, CHECK_COMPLETION, HOOK_CHECK_COMPLETION]
)
def test_shell_syntax_and_executable_bit(script: Path) -> None:
    assert os.access(script, os.X_OK), f"{script.name} is not executable"
    checked = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert checked.returncode == 0, checked.stderr


def test_opencode_argv_is_an_array_and_prompt_stays_literal(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_STUB_ID"] = "args-task"
    env["TASKMASTER_STUB_DONE_AFTER"] = "0"

    pwned = tmp_path / "pwned"
    prompt = f"fix 'quotes' and $(touch {pwned}); echo 'done'\nsecond line"
    result = run(
        [
            TASK_ADAPTER,
            "--task-id", "args-task",
            "--prompt", prompt,
            "--variant", "high",
            "--model", "provider/model",
            "--timeout", "9",
        ],
        env,
    )

    assert result.returncode == 0, result.stderr
    assert "done signal detected" in result.stderr
    calls = invocations(stub_dir)
    assert calls == [["run", prompt, "--variant", "high", "--model", "provider/model"]]
    assert not pwned.exists()


def test_workdir_is_forwarded_and_default_variant_used(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_STUB_DONE_AFTER"] = "0"
    work = tmp_path / "work"
    work.mkdir()

    result = run(
        [TASK_ADAPTER, "--task-id", "cwd-task", "--prompt", "emit TASKMASTER_DONE::cwd-task",
         "--workdir", work],
        env,
    )

    assert result.returncode == 0, result.stderr
    assert invocations(stub_dir) == [["run", "emit TASKMASTER_DONE::cwd-task", "--variant", "minimal"]]
    assert (stub_dir / "cwd.1").read_text().strip() == str(work.resolve())


def test_default_retry_bound_is_three_with_no_infinite_loop(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)

    result = run([TASK_ADAPTER, "--task-id", "default-bound", "--prompt", "no done signal"], env)

    assert result.returncode == 1
    assert len(invocations(stub_dir)) == 3, "default TASKMASTER_MAX must cap attempts"
    for attempt in (1, 2, 3):
        assert f"({attempt}/3)" in result.stderr
    assert "exceeded max attempts (3)" in result.stderr


@pytest.mark.parametrize("max_attempts", [1, 2, 4])
def test_explicit_retry_bound_is_honored(tmp_path: Path, max_attempts: int) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = str(max_attempts)

    result = run([TASK_ADAPTER, "--task-id", f"bound-{max_attempts}", "--prompt", "no done"], env)

    assert result.returncode == 1
    assert len(invocations(stub_dir)) == max_attempts
    assert f"exceeded max attempts ({max_attempts})" in result.stderr
    assert f"({max_attempts}/{max_attempts})" in result.stderr


def test_zero_max_opts_into_unlimited_until_done(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = "0"
    env["TASKMASTER_STUB_ID"] = "late-done"
    env["TASKMASTER_STUB_DONE_AFTER"] = "4"

    result = run([TASK_ADAPTER, "--task-id", "late-done", "--prompt", "no early signal"], env)

    assert result.returncode == 0, result.stderr
    assert len(invocations(stub_dir)) == 5, "TASKMASTER_MAX=0 must not be capped at three"
    assert "Running task late-done (attempt 5)" in result.stderr
    assert "exceeded max attempts" not in result.stderr


def test_retry_injects_compliance_guard_on_second_attempt_only(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = "2"
    env["TASKMASTER_STUB_ID"] = "guard-task"

    result = run([TASK_ADAPTER, "--task-id", "guard-task", "--prompt", "original request"], env)

    assert result.returncode == 1
    calls = invocations(stub_dir)
    assert len(calls) == 2
    assert calls[0][1] == "original request"
    assert "GOAL CONFRONTATION" not in calls[0][1]
    assert "GOAL CONFRONTATION" in calls[1][1]
    assert "TASKMASTER_DONE::guard-task" in calls[1][1]
    assert "Injecting completion guard" in result.stderr


def test_real_subprocess_exit_code_is_reported(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = "1"
    env["TASKMASTER_STUB_RC"] = "42"

    result = run([TASK_ADAPTER, "--task-id", "crash", "--prompt", "do work"], env)

    assert result.returncode == 1
    assert len(invocations(stub_dir)) == 1
    assert "failed with exit code 42" in result.stderr


def test_timeout_exit_code_is_reported(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = "1"
    env["TASKMASTER_STUB_SLEEP"] = "3"

    result = run(
        [TASK_ADAPTER, "--task-id", "slow", "--prompt", "never finishes", "--timeout", "1"],
        env,
    )

    assert result.returncode == 1
    assert len(invocations(stub_dir)) == 1
    assert "timed out after 1s" in result.stderr


@pytest.mark.parametrize(
    "extra_args, expected_message",
    [
        ([], "Missing --task-id."),
        (["--task-id", "x"], "Missing --prompt."),
        (["--task-id", "x", "--prompt"], "Missing value for --prompt."),
        (["--task-id", "x", "--prompt", "p", "--bogus"], "Unknown argument: --bogus"),
    ],
)
def test_invalid_usage_exits_four(tmp_path: Path, extra_args: list[str], expected_message: str) -> None:
    env, _ = stub_env(tmp_path)
    result = run([TASK_ADAPTER, *extra_args], env)
    assert result.returncode == 4
    assert expected_message in result.stderr


@pytest.mark.parametrize("bad_value", ["abc", "-1", "08"])
def test_non_canonical_max_is_rejected(tmp_path: Path, bad_value: str) -> None:
    """Leading-zero values once slipped through validation and silently looped."""
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = bad_value
    result = run(
        [TASK_ADAPTER, "--task-id", "bad-max", "--prompt", "no done"], env, timeout=8
    )
    assert result.returncode == 4
    assert "TASKMASTER_MAX must be a non-negative integer" in result.stderr
    assert not invocations(stub_dir), "invalid max must be rejected before spawning opencode"


def test_missing_opencode_exits_one(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    env["PATH"] = restricted_path(tmp_path)
    result = run(
        [TASK_ADAPTER, "--task-id", "no-cli", "--prompt", "do work"], env, timeout=8
    )
    assert result.returncode == 1
    assert "opencode CLI not found in PATH." in result.stderr


def test_batch_runner_reports_actual_failed_task_ids(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = "1"
    env["TASKMASTER_STUB_RC"] = "7"
    tasks = {
        "tasks": [
            {
                "id": "t1",
                "description": "please emit TASKMASTER_DONE::t1",
                "requirements": ["first requirement"],
                "acceptance_criteria": ["first criterion"],
            },
            {"id": "t2", "description": "do work with no signal"},
        ]
    }
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps(tasks), encoding="utf-8")

    result = run(
        [BATCH_ADAPTER, tasks_path, "--timeout", "7", "--variant", "high",
         "--model", "fake/model"],
        env,
    )

    assert result.returncode == 1
    assert "Passed: 1 / 2" in result.stdout
    assert "Failed tasks:" in result.stdout
    assert "  - t2" in result.stdout
    assert "  - t1" not in result.stdout
    calls = invocations(stub_dir)
    assert len(calls) == 2
    assert calls[0][0] == "run"
    assert calls[0][1].startswith("please emit TASKMASTER_DONE::t1")
    assert calls[0][2:] == ["--variant", "high", "--model", "fake/model"]
    assert "\nRequirements:\nfirst requirement" in calls[0][1]
    assert "\nAcceptance criteria (verify each is met):\nfirst criterion" in calls[0][1]


def failure_bullets(stdout: str) -> list[str]:
    """Extract the ordered task IDs from the batch runner's summary section."""
    section = stdout.split("Failed tasks:", 1)[1]
    return [line[4:] for line in section.splitlines() if line.startswith("  - ")]


def test_batch_runner_continues_after_mid_batch_failure(tmp_path: Path) -> None:
    """A failing task must not abort the batch; later tasks still run and are tallied."""
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = "1"
    tasks = {
        "tasks": [
            {"id": "fail-first", "description": "no done signal here"},
            {"id": "pass-middle", "description": "emit TASKMASTER_DONE::pass-middle"},
            {"id": "fail-last", "description": "still no done signal"},
        ]
    }
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps(tasks), encoding="utf-8")

    result = run([BATCH_ADAPTER, tasks_path], env)

    assert result.returncode == 1
    assert "Passed: 1 / 3" in result.stdout
    status_lines = [
        line for line in result.stdout.splitlines()
        if "PASSED:" in line or "FAILED:" in line
    ]
    assert status_lines == [
        "✗ FAILED: fail-first",
        "✓ PASSED: pass-middle",
        "✗ FAILED: fail-last",
    ]
    assert failure_bullets(result.stdout) == ["fail-first", "fail-last"]
    assert len(invocations(stub_dir)) == 3, "every task must reach the adapter despite failures"


def test_batch_runner_failure_summary_keeps_order_and_verbatim_ids(tmp_path: Path) -> None:
    """Repeated IDs and IDs containing spaces are each reported exactly as given."""
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = "1"
    tasks = {
        "tasks": [
            {"id": "dup", "description": "no signal"},
            {"id": "id with spaces", "description": "no signal"},
            {"id": "dup", "description": "no signal"},
        ]
    }
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps(tasks), encoding="utf-8")

    result = run([BATCH_ADAPTER, tasks_path], env)

    assert result.returncode == 1
    assert "Passed: 0 / 3" in result.stdout
    assert failure_bullets(result.stdout) == ["dup", "id with spaces", "dup"]
    assert len(invocations(stub_dir)) == 3


@pytest.mark.parametrize(
    "tasks, expected_summary",
    [
        (
            {"tasks": [
                {"id": "a", "description": "emit TASKMASTER_DONE::a"},
                {"id": "b", "description": "emit TASKMASTER_DONE::b"},
            ]},
            "Passed: 2 / 2",
        ),
        ({"tasks": []}, "Passed: 0 / 0"),
    ],
)
def test_batch_runner_success_and_empty_cases(
    tmp_path: Path, tasks: dict, expected_summary: str
) -> None:
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = "1"
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps(tasks), encoding="utf-8")

    result = run([BATCH_ADAPTER, tasks_path], env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert expected_summary in result.stdout
    assert "Failed tasks:" not in result.stdout
    assert len(invocations(stub_dir)) == len(tasks["tasks"])


@pytest.mark.parametrize(
    "extra_args, expected_message",
    [
        ([], "Usage:"),
        (["--bogus"], "Unknown: --bogus"),
        (["--timeout"], "Missing value for --timeout."),
        (["--variant"], "Missing value for --variant."),
        (["--model"], "Missing value for --model."),
    ],
)
def test_batch_runner_rejects_bad_arguments_before_spawning(
    tmp_path: Path, extra_args: list[str], expected_message: str
) -> None:
    """Batch-runner usage errors must be clean exit 4, not shell unbound-variable failures."""
    env, stub_dir = stub_env(tmp_path)
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text('{"tasks": []}', encoding="utf-8")

    args = [BATCH_ADAPTER] if not extra_args else [BATCH_ADAPTER, tasks_path, *extra_args]
    result = run(args, env)

    assert result.returncode == 4
    assert expected_message in result.stderr
    assert not invocations(stub_dir), "invalid usage must not spawn the adapter"


def test_batch_runner_rejects_missing_task_file(tmp_path: Path) -> None:
    env, stub_dir = stub_env(tmp_path)
    missing = tmp_path / "does-not-exist.json"

    result = run([BATCH_ADAPTER, missing], env)

    assert result.returncode == 4
    assert f"Task file not found: {missing}" in result.stderr
    assert not invocations(stub_dir)


def test_batch_runner_forwards_each_tasks_workdir(tmp_path: Path) -> None:
    """A task's workdir reaches the adapter, which runs opencode inside it."""
    env, stub_dir = stub_env(tmp_path)
    env["TASKMASTER_MAX"] = "1"
    work1 = tmp_path / "work1"
    work2 = tmp_path / "work2"
    work1.mkdir()
    work2.mkdir()
    tasks = {
        "tasks": [
            {"id": "w1", "description": "emit TASKMASTER_DONE::w1", "workdir": str(work1)},
            {"id": "w2", "description": "emit TASKMASTER_DONE::w2", "workdir": str(work2)},
        ]
    }
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps(tasks), encoding="utf-8")

    result = run([BATCH_ADAPTER, tasks_path], env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Passed: 2 / 2" in result.stdout
    assert (stub_dir / "cwd.1").read_text().strip() == str(work1.resolve())
    assert (stub_dir / "cwd.2").read_text().strip() == str(work2.resolve())
    # workdir is consumed by the adapter, not appended to the opencode argv.
    assert invocations(stub_dir) == [
        ["run", "emit TASKMASTER_DONE::w1", "--variant", "minimal"],
        ["run", "emit TASKMASTER_DONE::w2", "--variant", "minimal"],
    ]


def install_codex_sandbox(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """Copy the wrapper into tmp_path so its hooks can be replaced by stubs."""
    env = base_env(tmp_path)
    bin_dir = tmp_path / "bin"
    skill = tmp_path / "skill"
    (skill / "hooks").mkdir(parents=True)

    wrapper = skill / "run-taskmaster-codex.sh"
    shutil.copy2(CODEX_WRAPPER, wrapper)
    wrapper.chmod(0o755)

    write_script(bin_dir / "codex", 'exit 0\n')
    write_script(bin_dir / "expect", 'exit 0\n')

    real_bin = bin_dir / "real-codex"
    write_script(
        real_bin,
        'printf \'real:%s\\n\' "$*" >> "$TASKMASTER_REAL_LOG"\n'
        'exit "${TASKMASTER_REAL_RC:-0}"\n',
    )

    write_script(
        skill / "hooks" / "inject-continue-codex.sh",
        'printf \'inject:%s\\n\' "$*" >> "$TASKMASTER_INJECT_LOG"\n'
        'while [[ $# -gt 0 ]]; do\n'
        '  if [[ "$1" == "--emit-dir" ]]; then mkdir -p "$2"; fi\n'
        '  shift\n'
        'done\n'
        'exit 0\n',
    )
    write_script(
        skill / "hooks" / "run-codex-expect-bridge.exp",
        'real_bin="$2"; shift 2  # drop queue dir and real-codex path\n'
        'printf \'bridge:%s\\n\' "$*" >> "$TASKMASTER_BRIDGE_LOG"\n'
        '"$real_bin" "$@"\n',
    )

    env["TASKMASTER_REAL_CODEX_BIN"] = str(real_bin)
    env["TASKMASTER_REAL_LOG"] = str(tmp_path / "real.log")
    env["TASKMASTER_BRIDGE_LOG"] = str(tmp_path / "bridge.log")
    env["TASKMASTER_INJECT_LOG"] = str(tmp_path / "inject.log")
    return wrapper, bin_dir, env


@pytest.mark.parametrize(
    "args, expected",
    [
        (["--help"], "--help"),
        (["-V"], "-V"),
        (["exec", "status"], "exec status"),
        (["mcp", "list"], "mcp list"),
    ],
)
def test_codex_passthrough_bypasses_expect_bridge(
    tmp_path: Path, args: list[str], expected: str
) -> None:
    wrapper, _, env = install_codex_sandbox(tmp_path)
    result = run([wrapper, *args], env)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "real.log").read_text().strip() == f"real:{expected}"
    assert not (tmp_path / "bridge.log").exists()


def test_codex_expect_mode_arguments_and_exit_code(tmp_path: Path) -> None:
    wrapper, _, env = install_codex_sandbox(tmp_path)
    env["TASKMASTER_REAL_RC"] = "23"

    result = run([wrapper, "resume", "session-123"], env)

    assert result.returncode == 23, result.stderr
    assert (tmp_path / "bridge.log").read_text().strip() == "bridge:resume session-123"
    assert (tmp_path / "real.log").read_text().strip() == "real:resume session-123"
    assert (tmp_path / "inject.log").exists()


def test_codex_missing_cli_exits_four(tmp_path: Path) -> None:
    wrapper, _, env = install_codex_sandbox(tmp_path)
    env["PATH"] = restricted_path(tmp_path)

    result = run([wrapper, "resume", "x"], env)

    assert result.returncode == 4
    assert "codex CLI not found in PATH." in result.stderr


def test_codex_rejects_script_wrapper_as_real_binary(tmp_path: Path) -> None:
    wrapper, bin_dir, env = install_codex_sandbox(tmp_path)
    env["PATH"] = f"{bin_dir}{os.pathsep}{restricted_path(tmp_path)}"
    env.pop("TASKMASTER_REAL_CODEX_BIN")

    result = run([wrapper, "resume", "x"], env)

    assert result.returncode == 4
    assert "Could not resolve real codex binary." in result.stderr


JQ_AVAILABLE = shutil.which("jq") is not None


def make_transcript(path: Path, token: str | None, errors: bool = False) -> None:
    rows = [json.dumps({"type": "event", "payload": {}}) for _ in range(28)]
    text = token if token is not None else "still working"
    rows.append(json.dumps({
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        },
    }))
    if errors:
        rows.append('{"is_error": true}')
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def hook_env(tmp_path: Path) -> dict[str, str]:
    env = base_env(tmp_path)
    env.pop("TASKMASTER_MAX", None)
    return env


def run_hook(
    payload: dict, env: dict[str, str], script: Path = CHECK_COMPLETION
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(script)],
        input=json.dumps(payload),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
def test_check_completion_allows_stop_on_done_signal(tmp_path: Path) -> None:
    env = hook_env(tmp_path)
    transcript = tmp_path / "transcript.jsonl"
    make_transcript(transcript, None)
    payload = {
        "session_id": "s1",
        "transcript_path": str(transcript),
        "last_assistant_message": "all done TASKMASTER_DONE::s1",
    }

    result = run_hook(payload, env)

    assert result.returncode == 0
    assert result.stdout.strip() == ""
    assert not (tmp_path / "taskmaster" / "s1").exists()


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
def test_check_completion_detects_done_in_transcript(tmp_path: Path) -> None:
    env = hook_env(tmp_path)
    transcript = tmp_path / "transcript.jsonl"
    make_transcript(transcript, "TASKMASTER_DONE::s2")
    payload = {
        "session_id": "s2",
        "transcript_path": str(transcript),
        "last_assistant_message": "",
    }

    result = run_hook(payload, env)

    assert result.returncode == 0
    assert result.stdout.strip() == ""


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
def test_check_completion_blocks_repeatedly_and_counts(tmp_path: Path) -> None:
    env = hook_env(tmp_path)
    transcript = tmp_path / "transcript.jsonl"
    make_transcript(transcript, None)
    payload = {
        "session_id": "s3",
        "transcript_path": str(transcript),
        "last_assistant_message": "not done",
    }

    for attempt in (1, 2, 3):
        result = run_hook(payload, env)
        decision = json.loads(result.stdout)
        assert decision["decision"] == "block"
        assert f"({attempt})" in decision["reason"]
        assert "Stop is blocked" in decision["reason"]
        assert (tmp_path / "taskmaster" / "s3").read_text().strip() == str(attempt)


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
def test_check_completion_honors_bounded_max(tmp_path: Path) -> None:
    env = hook_env(tmp_path)
    env["TASKMASTER_MAX"] = "2"
    transcript = tmp_path / "transcript.jsonl"
    make_transcript(transcript, None, errors=True)
    payload = {
        "session_id": "s4",
        "transcript_path": str(transcript),
        "last_assistant_message": "not done",
    }

    first = json.loads(run_hook(payload, env).stdout)
    assert first["decision"] == "block"
    assert "(1/2)" in first["reason"]
    assert "Recent tool errors were detected." in first["reason"]

    second = run_hook(payload, env)
    assert second.returncode == 0
    assert second.stdout.strip() == ""
    assert not (tmp_path / "taskmaster" / "s4").exists()


@pytest.mark.parametrize("bad_value", ["08", "abc", "-1", "1.5"])
def test_check_completion_rejects_non_canonical_max(tmp_path: Path, bad_value: str) -> None:
    """Leading-zero values once made the hook's block bound silently unlimited."""
    env = hook_env(tmp_path)
    env["TASKMASTER_MAX"] = bad_value
    transcript = tmp_path / "transcript.jsonl"
    make_transcript(transcript, None)
    payload = {
        "session_id": "bad-max",
        "transcript_path": str(transcript),
        "last_assistant_message": "not done",
    }

    result = run_hook(payload, env)

    assert result.returncode == 4
    assert "TASKMASTER_MAX must be a non-negative integer" in result.stderr
    assert result.stdout.strip() == ""
    assert not (tmp_path / "taskmaster").exists(), "invalid max must be rejected before any side effect"


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
def test_check_completion_zero_max_keeps_blocking(tmp_path: Path) -> None:
    env = hook_env(tmp_path)
    env["TASKMASTER_MAX"] = "0"
    transcript = tmp_path / "transcript.jsonl"
    make_transcript(transcript, None)
    payload = {
        "session_id": "unbounded",
        "transcript_path": str(transcript),
        "last_assistant_message": "not done",
    }

    for attempt in (1, 2, 3):
        decision = json.loads(run_hook(payload, env).stdout)
        assert decision["decision"] == "block"
        assert f"({attempt})" in decision["reason"]
        assert f"({attempt}/" not in decision["reason"]
        assert (tmp_path / "taskmaster" / "unbounded").read_text().strip() == str(attempt)


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("max_blocks", [1, 4])
def test_check_completion_canonical_max_bound_still_fires(tmp_path: Path, max_blocks: int) -> None:
    env = hook_env(tmp_path)
    env["TASKMASTER_MAX"] = str(max_blocks)
    transcript = tmp_path / "transcript.jsonl"
    make_transcript(transcript, None)
    payload = {
        "session_id": f"bounded-{max_blocks}",
        "transcript_path": str(transcript),
        "last_assistant_message": "not done",
    }

    for attempt in range(1, max_blocks):
        decision = json.loads(run_hook(payload, env).stdout)
        assert decision["decision"] == "block"
        assert f"({attempt}/{max_blocks})" in decision["reason"]

    final = run_hook(payload, env)
    assert final.returncode == 0
    assert final.stdout.strip() == ""
    assert not (tmp_path / "taskmaster" / f"bounded-{max_blocks}").exists()


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
def test_check_completion_skips_short_subagent_transcripts(tmp_path: Path) -> None:
    env = hook_env(tmp_path)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("\n".join(['{"type":"event"}'] * 5) + "\n", encoding="utf-8")
    payload = {
        "session_id": "sub",
        "transcript_path": str(transcript),
        "last_assistant_message": "no signal",
    }

    result = run_hook(payload, env)

    assert result.returncode == 0
    assert result.stdout.strip() == ""
    assert not (tmp_path / "taskmaster" / "sub").exists()


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
def test_check_completion_expands_tilde_in_transcript_path(tmp_path: Path) -> None:
    """A leading ~ in transcript_path must expand to HOME before the hook reads it."""
    env = hook_env(tmp_path)
    home = tmp_path / "home"
    transcript = home / "tilde-transcript.jsonl"
    make_transcript(transcript, "TASKMASTER_DONE::tilde")
    payload = {
        "session_id": "tilde",
        "transcript_path": "~/tilde-transcript.jsonl",
        "last_assistant_message": "",
    }

    result = run_hook(payload, env)

    # Without expansion the literal "~/..." path does not exist, so the done
    # signal in the transcript would never be seen and the hook would block.
    assert result.returncode == 0
    assert result.stdout.strip() == ""
    assert not (tmp_path / "taskmaster" / "tilde").exists()


def install_hook_variant(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """Copy the installed hook into a tmp skill tree with a stubbed prompt source."""
    env = base_env(tmp_path)
    skill = tmp_path / "installed-skill"
    (skill / "hooks").mkdir(parents=True)
    hook = skill / "hooks" / "check-completion.sh"
    shutil.copy2(HOOK_CHECK_COMPLETION, hook)
    hook.chmod(0o755)
    write_script(
        skill / "taskmaster-compliance-prompt.sh",
        "build_taskmaster_compliance_prompt() { printf 'stub guard\\n'; }\n",
    )
    return hook, env


@pytest.mark.parametrize("bad_value", ["08", "abc", "-1", "1.5"])
def test_installed_check_completion_rejects_non_canonical_max(
    tmp_path: Path, bad_value: str
) -> None:
    """The installed hook must fail before creating a counter or reading input."""
    hook, env = install_hook_variant(tmp_path)
    env["TASKMASTER_MAX"] = bad_value
    payload = {
        "session_id": "installed-bad-max",
        "transcript_path": str(tmp_path / "missing-transcript.jsonl"),
        "last_assistant_message": "not done",
    }

    result = run_hook(payload, env, hook)

    assert result.returncode == 4
    assert "TASKMASTER_MAX must be a non-negative integer" in result.stderr
    assert result.stdout.strip() == ""
    assert not (tmp_path / "taskmaster").exists(), "invalid max must be rejected before any side effect"


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
def test_installed_check_completion_zero_max_keeps_blocking(tmp_path: Path) -> None:
    hook, env = install_hook_variant(tmp_path)
    env["TASKMASTER_MAX"] = "0"
    transcript = tmp_path / "transcript.jsonl"
    make_transcript(transcript, None)
    payload = {
        "session_id": "installed-unbounded",
        "transcript_path": str(transcript),
        "last_assistant_message": "not done",
    }

    for attempt in (1, 2):
        decision = json.loads(run_hook(payload, env, hook).stdout)
        assert decision["decision"] == "block"
        assert f"({attempt})" in decision["reason"]
        assert f"({attempt}/" not in decision["reason"]
        assert (tmp_path / "taskmaster" / "installed-unbounded").read_text().strip() == str(attempt)


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("max_blocks", [1, 4])
def test_installed_check_completion_canonical_max_bound_still_fires(
    tmp_path: Path, max_blocks: int
) -> None:
    hook, env = install_hook_variant(tmp_path)
    env["TASKMASTER_MAX"] = str(max_blocks)
    transcript = tmp_path / "transcript.jsonl"
    make_transcript(transcript, None)
    payload = {
        "session_id": f"installed-bounded-{max_blocks}",
        "transcript_path": str(transcript),
        "last_assistant_message": "not done",
    }

    for attempt in range(1, max_blocks):
        decision = json.loads(run_hook(payload, env, hook).stdout)
        assert decision["decision"] == "block"
        assert f"({attempt}/{max_blocks})" in decision["reason"]

    final = run_hook(payload, env, hook)
    assert final.returncode == 0
    assert final.stdout.strip() == ""
    assert not (tmp_path / "taskmaster" / f"installed-bounded-{max_blocks}").exists()


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
def test_installed_check_completion_expands_tilde_in_transcript_path(tmp_path: Path) -> None:
    """The installed hook must read a ~-prefixed transcript_path from HOME."""
    hook, env = install_hook_variant(tmp_path)
    env["TASKMASTER_MAX"] = "2"
    home = tmp_path / "home"
    transcript = home / "installed-tilde.jsonl"
    make_transcript(transcript, None, errors=True)
    payload = {
        "session_id": "installed-tilde",
        "transcript_path": "~/installed-tilde.jsonl",
        "last_assistant_message": "not done",
    }

    decision = json.loads(run_hook(payload, env, hook).stdout)

    assert decision["decision"] == "block"
    assert "(1/2)" in decision["reason"]
    # The error preamble is derived from the transcript tail, so its presence
    # proves the ~-prefixed path was expanded and the file was actually read.
    assert "Recent tool errors were detected." in decision["reason"]
    assert (tmp_path / "taskmaster" / "installed-tilde").read_text().strip() == "1"
