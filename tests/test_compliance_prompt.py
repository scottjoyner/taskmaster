"""Hermetic tests for the shared Taskmaster compliance prompt.

The prompt builder is sourced directly from disk; the three consumers (stop
hook, codex injector, OpenCode retry adapter) are driven with scratch state and
stubbed CLIs under ``tmp_path``. No real agent, network, or shared temp state.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPT_SOURCE = REPO_ROOT / "taskmaster-compliance-prompt.sh"
CHECK_COMPLETION = REPO_ROOT / "check-completion.sh"
HOOK_CHECK_COMPLETION = REPO_ROOT / "hooks" / "check-completion.sh"
INJECTOR = REPO_ROOT / "hooks" / "inject-continue-codex.sh"
TASK_ADAPTER = REPO_ROOT / "adapters" / "opencode-task.sh"

JQ_AVAILABLE = shutil.which("jq") is not None


def built(signal: str) -> str:
    """Build the prompt in a clean bash, mirroring $(...) newline stripping."""
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; build_taskmaster_compliance_prompt "$2"',
            "bash",
            str(PROMPT_SOURCE),
            signal,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.rstrip("\n")


def scratch_env(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir(exist_ok=True)
    env.pop("TASKMASTER_MAX", None)
    return env


def test_builder_is_pure_and_signal_is_the_only_variable() -> None:
    first = built("TASKMASTER_DONE::alpha")
    assert first == built("TASKMASTER_DONE::alpha")
    assert first.replace("::alpha", "::beta") == built("TASKMASTER_DONE::beta")


def test_prompt_contains_canonical_checks_in_order() -> None:
    prompt = built("TASKMASTER_DONE::checks")
    markers = [
        "1. GOAL CONFRONTATION",
        "Write it out verbatim",
        'Answer "yes" or "no"',
        "2. RE-READ THE ORIGINAL USER MESSAGE",
        "3. CHECK THE TASK LIST",
        "4. CHECK THE PLAN",
        "5. CHECK FOR ERRORS OR INCOMPLETE WORK",
        "6. CHECK FOR LOOSE ENDS",
        "7. CHECK FOR BLOCKERS",
        "DO NOT NARRATE — EXECUTE",
        "PROGRESS IS NOT COMPLETION",
        "HONESTY CHECK",
    ]
    positions = [prompt.index(marker) for marker in markers]
    assert positions == sorted(positions), "checklist sections must stay in canonical order"


def test_done_signal_is_a_single_exact_standalone_line() -> None:
    signal = "TASKMASTER_DONE::prompt-sid"
    lines = built(signal).splitlines()
    assert lines.count(signal) == 1
    index = lines.index(signal)
    assert "include this exact line in your final response on its own line:" in lines[index - 1]
    assert sum(signal in line for line in lines) == 1


def test_signal_metacharacters_are_embedded_literally(tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    signal = f"TASKMASTER_DONE::x$(touch {marker})`touch {marker}`$HOME"
    prompt = built(signal)
    assert signal in prompt
    assert not marker.exists(), "the signal must not be re-expanded by the builder"


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the stop hooks")
@pytest.mark.parametrize("script", [CHECK_COMPLETION, HOOK_CHECK_COMPLETION])
def test_stop_hook_block_reason_embeds_shared_prompt(tmp_path: Path, script: Path) -> None:
    env = scratch_env(tmp_path)
    payload = {
        "session_id": "prompt-sid",
        "transcript_path": str(tmp_path / "missing-transcript.jsonl"),
        "last_assistant_message": "not done yet",
    }
    result = subprocess.run(
        [str(script)],
        input=json.dumps(payload),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )

    decision = json.loads(result.stdout)
    assert decision["decision"] == "block"
    assert decision["reason"].endswith(built("TASKMASTER_DONE::prompt-sid"))


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_injector_queues_shared_prompt_verbatim(tmp_path: Path) -> None:
    env = scratch_env(tmp_path)
    log = tmp_path / "session.jsonl"
    emit_dir = tmp_path / "emit"
    log.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "kind": "codex_event",
                        "payload": {
                            "msg": {
                                "type": "session_configured",
                                "session_id": "inject-sid",
                            }
                        },
                    }
                ),
                json.dumps(
                    {
                        "kind": "codex_event",
                        "payload": {
                            "msg": {
                                "type": "task_complete",
                                "session_id": "inject-sid",
                                "turn_id": "turn-1",
                                "last_agent_message": "still working",
                            }
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [str(INJECTOR), "--log", str(log), "--emit-dir", str(emit_dir), "--quiet"],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )

    assert result.returncode == 2, result.stderr
    queued = sorted(emit_dir.glob("inject.*.txt"))
    assert len(queued) == 1
    expected = (
        "TASKMASTER: Stop is blocked until completion is explicitly confirmed.\n\n"
        + built("TASKMASTER_DONE::inject-sid")
    )
    assert queued[0].read_text(encoding="utf-8") == expected


def test_adapter_retry_prompt_embeds_shared_prompt_verbatim(tmp_path: Path) -> None:
    env = scratch_env(tmp_path)
    env["TASKMASTER_MAX"] = "2"
    bin_dir = tmp_path / "bin"
    calls = tmp_path / "calls"
    bin_dir.mkdir()
    calls.mkdir()
    stub = bin_dir / "opencode"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'n=$(cat "{calls}/count" 2>/dev/null || printf 0)\n'
        f'n=$((n + 1)); printf "%s\\n" "$n" > "{calls}/count"\n'
        f'printf "%s\\0" "$@" > "{calls}/args.$n"\n'
        "exit 1\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

    result = subprocess.run(
        [
            str(TASK_ADAPTER),
            "--task-id",
            "retry-sid",
            "--prompt",
            "original request",
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
    )

    assert result.returncode == 1
    files = sorted(calls.glob("args.*"), key=lambda p: int(p.name.split(".")[1]))
    assert len(files) == 2
    argv = [
        [part.decode() for part in path.read_bytes().rstrip(b"\0").split(b"\0") if part]
        for path in files
    ]
    guard = built("TASKMASTER_DONE::retry-sid")
    assert argv[0] == ["run", "original request", "--variant", "minimal"]
    assert argv[1] == [
        "run",
        "original request\n\n" + guard,
        "--variant",
        "minimal",
    ]
