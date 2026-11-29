"""Hermetic tests for the stop-hook done-signal contract.

The transcript fallback must accept TASKMASTER_DONE::<session_id> only when it
appears as output_text of a parseable assistant response_item, and only inside
the 400-line tail window. Transcripts are plain files under ``tmp_path``; no
agent, network, or external service is used.

Both hook copies are exercised: the repo root script (installed for Claude,
runs under ``set -o pipefail``) and hooks/check-completion.sh.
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
HOOKS = [
    pytest.param(REPO_ROOT / "check-completion.sh", id="root-hook"),
    pytest.param(REPO_ROOT / "hooks" / "check-completion.sh", id="installed-hook"),
]
JQ_AVAILABLE = shutil.which("jq") is not None

ENV_KEYS_TO_CLEAR = (
    "TASKMASTER_MAX",
    "TASKMASTER_DONE_PREFIX",
    "TASKMASTER_RUNTIME_LOG",
    "TASKMASTER_STUB_DIR",
)

SID = "contract-session"
TOKEN = f"TASKMASTER_DONE::{SID}"


def hook_env(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env["HOME"] = str(home)
    env["TMPDIR"] = str(tmp_path)
    for key in ENV_KEYS_TO_CLEAR:
        env.pop(key, None)
    return env


def write_transcript(path: Path, rows: list[Any]) -> None:
    lines = [row if isinstance(row, str) else json.dumps(row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def filler(count: int) -> list[dict[str, Any]]:
    return [{"type": "event", "payload": {}} for _ in range(count)]


def assistant_message(text: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }
    payload.update(overrides)
    return {"type": "response_item", "payload": payload}


def run_hook(script: Path, transcript: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    payload = {
        "session_id": SID,
        "transcript_path": str(transcript),
        "last_assistant_message": "",
    }
    return subprocess.run(
        [str(script)],
        input=json.dumps(payload),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )


def assert_blocked(result: subprocess.CompletedProcess[str]) -> None:
    decision = json.loads(result.stdout)
    assert decision["decision"] == "block"
    assert "Stop is blocked" in decision["reason"]


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("script", HOOKS)
@pytest.mark.parametrize(
    "carrier",
    [
        pytest.param(TOKEN, id="plain-text-line"),
        pytest.param(
            '{"type":"response_item","payload":{"text":"' + TOKEN + '"',
            id="malformed-json",
        ),
        pytest.param({"type": "event", "payload": {"text": TOKEN}}, id="event-not-response-item"),
        pytest.param(
            assistant_message(TOKEN, type="function_call_output"),
            id="wrong-payload-type",
        ),
        pytest.param(assistant_message(TOKEN, role="user"), id="wrong-role"),
        pytest.param(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "input_text", "text": TOKEN}],
                },
            },
            id="wrong-content-type",
        ),
    ],
)
def test_done_token_outside_assistant_output_text_is_not_a_contract_match(
    tmp_path: Path, script: Path, carrier: Any
) -> None:
    """A raw or wrongly-shaped carrier must not satisfy the completion contract."""
    transcript = tmp_path / "transcript.jsonl"
    write_transcript(transcript, [*filler(28), carrier])
    env = hook_env(tmp_path)

    result = run_hook(script, transcript, env)

    assert result.returncode == 0
    assert_blocked(result)
    assert (tmp_path / "taskmaster" / SID).read_text().strip() == "1"


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("script", HOOKS)
def test_parseable_assistant_output_text_satisfies_the_contract(tmp_path: Path, script: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    write_transcript(transcript, [*filler(28), assistant_message(TOKEN)])
    env = hook_env(tmp_path)

    result = run_hook(script, transcript, env)

    assert result.returncode == 0
    assert result.stdout.strip() == ""
    assert not (tmp_path / "taskmaster" / SID).exists()


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("script", HOOKS)
def test_done_token_for_another_session_does_not_satisfy_the_contract(
    tmp_path: Path, script: Path
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    write_transcript(
        transcript,
        [*filler(28), assistant_message("TASKMASTER_DONE::someone-else")],
    )
    env = hook_env(tmp_path)

    result = run_hook(script, transcript, env)

    assert result.returncode == 0
    assert_blocked(result)


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("script", HOOKS)
def test_done_token_older_than_transcript_tail_window_is_ignored(
    tmp_path: Path, script: Path
) -> None:
    """Only the most recent 400 transcript lines are contract evidence."""
    transcript = tmp_path / "transcript.jsonl"
    write_transcript(transcript, [assistant_message(TOKEN), *filler(499)])
    env = hook_env(tmp_path)

    result = run_hook(script, transcript, env)

    assert result.returncode == 0
    assert_blocked(result)


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("script", HOOKS)
def test_done_token_survives_pipefail_with_many_later_assistant_messages(
    tmp_path: Path, script: Path
) -> None:
    """grep -q must not SIGPIPE jq and hide a valid token under pipefail."""
    transcript = tmp_path / "transcript.jsonl"
    rows = [assistant_message(f"filler output {i}") for i in range(500)]
    rows[100] = assistant_message(TOKEN)
    write_transcript(transcript, rows)
    env = hook_env(tmp_path)

    result = run_hook(script, transcript, env)

    assert result.returncode == 0
    assert result.stdout.strip() == ""
    assert not (tmp_path / "taskmaster" / SID).exists()
