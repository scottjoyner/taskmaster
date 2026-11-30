"""Hermetic tests for the injector's persisted follow-state.

A restarted injector must resume from the offset saved in --state-dir instead
of replaying turns it already handled. Synthetic JSONL logs, emit queues and
state directories all live under ``tmp_path``; no real Codex, network or shared
temp state is used.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INJECTOR = REPO_ROOT / "hooks" / "inject-continue-codex.sh"
JQ_AVAILABLE = shutil.which("jq") is not None


def codex(msg_type: str, **fields: str) -> dict:
    return {"kind": "codex_event", "payload": {"msg": {"type": msg_type, **fields}}}


def write_log(path: Path, events: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )


def run_injector(
    tmp_path: Path,
    log: Path,
    emit: Path,
    state: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[Path]]:
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir(exist_ok=True)
    command = [
        str(INJECTOR),
        "--log",
        str(log),
        "--emit-dir",
        str(emit),
        "--quiet",
    ]
    if state is not None:
        command += ["--state-dir", str(state)]
    result = subprocess.run(
        command, env=env, text=True, capture_output=True, timeout=10
    )
    return result, sorted(emit.glob("inject.*.txt"))


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_restart_resumes_from_saved_offset_without_replaying_old_turns(
    tmp_path: Path,
) -> None:
    log = tmp_path / "session.jsonl"
    emit = tmp_path / "emit"
    state = tmp_path / "state"
    write_log(
        log,
        [
            codex("session_configured", session_id="resume-sid"),
            codex(
                "task_complete",
                turn_id="turn-1",
                last_agent_message="still working",
            ),
        ],
    )

    first, first_files = run_injector(tmp_path, log, emit, state)
    assert first.returncode == 2, first.stderr
    assert len(first_files) == 1

    # Clear the emitted prompt so a replay of turn-1 would be visible.
    for prompt in first_files:
        prompt.unlink()

    with log.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                codex(
                    "task_complete",
                    turn_id="turn-2",
                    last_agent_message="TASKMASTER_DONE::resume-sid",
                )
            )
            + "\n"
        )

    second, second_files = run_injector(tmp_path, log, emit, state)
    assert second.returncode == 2, second.stderr  # cumulative injections remain
    assert second_files == [], "turn-1 must not be re-injected after a restart"
    saved = (state / "injector-state.env").read_text(encoding="utf-8")
    assert "DONE_FOUND=1" in saved
    assert "TASK_COMPLETE_COUNT=2" in saved
    assert "LAST_HANDLED_TURN_ID=turn-2" in saved


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_without_state_dir_a_restart_replays_the_whole_log(tmp_path: Path) -> None:
    """Contrast case: the resume guarantee comes from --state-dir itself."""
    log = tmp_path / "session.jsonl"
    emit = tmp_path / "emit"
    state = tmp_path / "state"
    write_log(
        log,
        [
            codex("session_configured", session_id="replay-sid"),
            codex(
                "turn_complete",
                turn_id="turn-1",
                last_agent_message="still working",
            ),
        ],
    )

    first, first_files = run_injector(tmp_path, log, emit, state)
    assert first.returncode == 2, first.stderr
    assert len(first_files) == 1
    for prompt in first_files:
        prompt.unlink()

    second, second_files = run_injector(tmp_path, log, emit)
    assert second.returncode == 2, second.stderr
    assert len(second_files) == 1, "no saved offset means turn-1 is handled again"
    assert "TASKMASTER_DONE::replay-sid" in second_files[0].read_text(encoding="utf-8")


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_shrunk_log_resets_saved_offset_and_replays_from_start(tmp_path: Path) -> None:
    log = tmp_path / "session.jsonl"
    emit = tmp_path / "emit"
    state = tmp_path / "state"
    write_log(
        log,
        [
            codex("session_configured", session_id="rotate-sid"),
            codex(
                "task_complete",
                turn_id="turn-old",
                last_agent_message="still working",
            ),
        ],
    )

    first, first_files = run_injector(tmp_path, log, emit, state)
    assert first.returncode == 2, first.stderr
    assert len(first_files) == 1
    for prompt in first_files:
        prompt.unlink()
    saved_offset = (state / "injector-state.env").read_text(encoding="utf-8")
    assert "OFFSET=" in saved_offset

    # A shorter log cannot honor the previous offset; the injector must replay
    # it from byte zero rather than silently skipping the new done token.
    write_log(
        log,
        [
            codex(
                "task_complete",
                turn_id="turn-new",
                last_agent_message="TASKMASTER_DONE::rotate-sid",
            )
        ],
    )
    assert log.stat().st_size < int(
        next(
            line.split("=", 1)[1]
            for line in saved_offset.splitlines()
            if line.startswith("OFFSET=")
        )
    )

    second, second_files = run_injector(tmp_path, log, emit, state)
    assert second.returncode == 2, second.stderr
    assert second_files == [], "the done token in the replacement log must be seen"
    saved = (state / "injector-state.env").read_text(encoding="utf-8")
    assert "DONE_FOUND=1" in saved


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_saved_session_id_with_shell_metacharacters_round_trips(tmp_path: Path) -> None:
    emit = tmp_path / "emit"
    state = tmp_path / "state"
    marker = tmp_path / "pwned"
    sid = "sid with spaces $(touch " + str(marker) + ")"

    # One very long line keeps the subagent/transcript heuristics out of play;
    # this injector does not inspect transcripts, but padding future-proofs it.
    log = tmp_path / "session.jsonl"
    write_log(
        log,
        [
            codex("session_configured", session_id=sid),
            codex(
                "task_complete",
                turn_id="turn-1",
                last_agent_message="still working",
            ),
        ],
    )

    first, first_files = run_injector(tmp_path, log, emit, state)
    assert first.returncode == 2, first.stderr
    assert first_files[0].read_text(encoding="utf-8").count(
        "TASKMASTER_DONE::" + sid
    ) == 1
    for prompt in first_files:
        prompt.unlink()

    with log.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                codex(
                    "task_complete",
                    turn_id="turn-2",
                    last_agent_message="TASKMASTER_DONE::" + sid,
                )
            )
            + "\n"
        )

    second, second_files = run_injector(tmp_path, log, emit, state)
    assert second.returncode == 2, second.stderr
    assert second_files == [], "the restored session id must scope the done token"
    assert not marker.exists(), "saved state must be sourced as data, not executed"
