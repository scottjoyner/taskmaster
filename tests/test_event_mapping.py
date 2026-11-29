"""Hermetic tests for the injector's codex event-type mapping.

The injector is driven with synthetic JSONL session logs and scratch emit/state
directories under ``tmp_path``. No real Codex process, network, or shared temp
state is involved. These tests pin which event kinds/types count as completion
events, how the session id used in the done token is derived, and how repeated
completion turns are deduplicated.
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
    """Build a `codex_event` log record with the given msg type and fields."""
    return {"kind": "codex_event", "payload": {"msg": {"type": msg_type, **fields}}}


def run_injector(
    tmp_path: Path,
    events: list[dict],
    *,
    follow: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[Path]]:
    """Run the injector over a synthetic log; return its result and queued files."""
    log = tmp_path / "session.jsonl"
    log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    emit = tmp_path / "emit"
    state = tmp_path / "state"
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    command = [
        str(INJECTOR),
        "--log",
        str(log),
        "--emit-dir",
        str(emit),
        "--state-dir",
        str(state),
        "--quiet",
    ]
    if follow:
        command.append("--follow")
    result = subprocess.run(
        command,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    return result, sorted(emit.glob("inject.*.txt"))


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_unknown_event_kinds_and_msg_types_are_ignored(tmp_path: Path) -> None:
    result, queued = run_injector(
        tmp_path,
        [
            {
                "kind": "not_codex_event",
                "payload": {"msg": {"type": "task_complete", "turn_id": "t-1"}},
            },
            codex("session_configured", session_id="sid-x"),
            codex("heartbeat", turn_id="t-2", last_agent_message="still working"),
            {"kind": "session_end"},
        ],
    )
    assert result.returncode == 3, result.stderr
    assert queued == []


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
@pytest.mark.parametrize("msg_type", ["task_complete", "turn_complete"])
def test_both_completion_event_types_queue_one_injection(
    tmp_path: Path, msg_type: str
) -> None:
    result, queued = run_injector(
        tmp_path,
        [
            codex("session_configured", session_id="sid-a"),
            codex(msg_type, turn_id="t-1", last_agent_message="still working"),
            {"kind": "session_end"},
        ],
    )
    assert result.returncode == 2, result.stderr
    assert len(queued) == 1
    assert "TASKMASTER_DONE::sid-a" in queued[0].read_text(encoding="utf-8")


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_session_configured_scopes_the_done_token(tmp_path: Path) -> None:
    result, queued = run_injector(
        tmp_path,
        [
            codex("session_configured", session_id="sid-b"),
            codex(
                "task_complete",
                turn_id="t-1",
                last_agent_message="OK\nTASKMASTER_DONE::sid-b",
            ),
            {"kind": "session_end"},
        ],
    )
    assert result.returncode == 0, result.stderr
    assert queued == []


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_done_token_for_another_session_does_not_count(tmp_path: Path) -> None:
    result, queued = run_injector(
        tmp_path,
        [
            codex("session_configured", session_id="sid-b"),
            codex(
                "task_complete",
                turn_id="t-1",
                last_agent_message="OK\nTASKMASTER_DONE::other-session",
            ),
            {"kind": "session_end"},
        ],
    )
    assert result.returncode == 2, result.stderr
    assert len(queued) == 1
    assert "TASKMASTER_DONE::sid-b" in queued[0].read_text(encoding="utf-8")


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_thread_id_is_session_fallback_when_none_configured(tmp_path: Path) -> None:
    result, queued = run_injector(
        tmp_path,
        [
            codex(
                "task_complete",
                thread_id="thread-7",
                turn_id="t-1",
                last_agent_message="still working",
            ),
            {"kind": "session_end"},
        ],
    )
    assert result.returncode == 2, result.stderr
    assert len(queued) == 1
    assert "TASKMASTER_DONE::thread-7" in queued[0].read_text(encoding="utf-8")


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_repeated_turn_id_is_deduped(tmp_path: Path) -> None:
    result, queued = run_injector(
        tmp_path,
        [
            codex("session_configured", session_id="sid-c"),
            codex("task_complete", turn_id="same", last_agent_message="first"),
            codex("turn_complete", turn_id="same", last_agent_message="second"),
            codex("task_complete", turn_id="next", last_agent_message="third"),
            {"kind": "session_end"},
        ],
    )
    assert result.returncode == 2, result.stderr
    assert len(queued) == 2


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_missing_turn_id_dedupes_by_message_signature(tmp_path: Path) -> None:
    result, queued = run_injector(
        tmp_path,
        [
            codex("session_configured", session_id="sid-d"),
            codex("task_complete", last_agent_message="identical"),
            codex("task_complete", last_agent_message="identical"),
            codex("task_complete", last_agent_message="changed"),
            {"kind": "session_end"},
        ],
    )
    assert result.returncode == 2, result.stderr
    assert len(queued) == 2


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by the injector")
def test_session_end_stops_follow_mode(tmp_path: Path) -> None:
    result, queued = run_injector(
        tmp_path,
        [
            codex("session_configured", session_id="sid-e"),
            codex("task_complete", turn_id="t-1", last_agent_message="still working"),
            {"kind": "session_end"},
        ],
        follow=True,
    )
    assert result.returncode == 2, result.stderr
    assert len(queued) == 1
