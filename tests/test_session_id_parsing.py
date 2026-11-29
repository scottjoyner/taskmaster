"""Hermetic tests for stop-hook session-id parsing.

Both hook copies parse ``session_id`` from the Stop-hook JSON payload, fall back
to the canonical ``unknown-session`` marker when it is absent/null/empty, and
use the parsed value as both the counter filename and the done-token scope.
Each hook is copied into a scratch skill tree under ``tmp_path`` with a stubbed
compliance-prompt source, so the emitted reason is short and deterministic.
No real agent, network, or shared temp state is involved.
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
ROOT_HOOK = REPO_ROOT / "check-completion.sh"
INSTALLED_HOOK = REPO_ROOT / "hooks" / "check-completion.sh"

HOOKS = [
    pytest.param(ROOT_HOOK, "check-completion.sh", id="root-hook"),
    pytest.param(INSTALLED_HOOK, "hooks/check-completion.sh", id="installed-hook"),
]

JQ_AVAILABLE = shutil.which("jq") is not None
FALLBACK_SID = "unknown-session"
FALLBACK_TOKEN = f"TASKMASTER_DONE::{FALLBACK_SID}"


def install_hook(tmp_path: Path, source: Path, relative_path: str) -> tuple[Path, dict[str, str]]:
    """Copy a hook into a scratch skill tree with a stubbed prompt source."""
    skill = tmp_path / "skill"
    hook = skill / relative_path
    hook.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, hook)
    hook.chmod(0o755)

    # Both hook copies source the prompt from the skill root: the root hook via
    # $SCRIPT_DIR/..., the installed hook via $SCRIPT_DIR/../... .
    stub = tmp_path / "stub-prompt.sh"
    stub.write_text(
        "build_taskmaster_compliance_prompt() "
        "{ printf 'STUB_GUARD token=%s\\n' \"$1\"; }\n",
        encoding="utf-8",
    )
    (skill / "taskmaster-compliance-prompt.sh").write_bytes(stub.read_bytes())

    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir(exist_ok=True)
    env.pop("TASKMASTER_MAX", None)
    return hook, env


def run_hook(hook: Path, env: dict[str, str], payload: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(hook)],
        input=json.dumps(payload),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )


def payload_for(tmp_path: Path, session_id: Any = "sid", message: str = "not done") -> dict[str, Any]:
    """Build a payload with a non-existent transcript (so no subagent skip)."""
    payload: dict[str, Any] = {
        "transcript_path": str(tmp_path / "missing-transcript.jsonl"),
        "last_assistant_message": message,
    }
    if session_id is not ...:
        payload["session_id"] = session_id
    return payload


def assert_blocked(result: subprocess.CompletedProcess[str], token: str) -> dict[str, Any]:
    assert result.returncode == 0, result.stderr
    decision = json.loads(result.stdout)
    assert decision["decision"] == "block"
    assert f"STUB_GUARD token={token}" in decision["reason"]
    assert "Stop is blocked" in decision["reason"]
    return decision


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("hook_source, relative_path", HOOKS)
@pytest.mark.parametrize("session_id", [..., None, ""], ids=["absent", "null", "empty"])
def test_missing_session_id_falls_back_to_unknown_session(
    tmp_path: Path, hook_source: Path, relative_path: str, session_id: Any
) -> None:
    """Absent, null, or empty session ids must all scope the guard identically."""
    hook, env = install_hook(tmp_path / f"case-{repr(session_id)}", hook_source, relative_path)
    result = run_hook(hook, env, payload_for(tmp_path / f"case-{repr(session_id)}", session_id))

    assert_blocked(result, FALLBACK_TOKEN)
    counter = tmp_path / f"case-{repr(session_id)}" / "taskmaster" / FALLBACK_SID
    assert counter.read_text().strip() == "1"


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("hook_source, relative_path", HOOKS)
def test_fallback_token_is_the_accepted_done_scope(
    tmp_path: Path, hook_source: Path, relative_path: str
) -> None:
    """With no session id, only the fallback-scoped token may release the stop."""
    hook, env = install_hook(tmp_path, hook_source, relative_path)

    other = run_hook(
        hook, env,
        payload_for(tmp_path, ..., message=f"finished TASKMASTER_DONE::some-other-session"),
    )
    assert_blocked(other, FALLBACK_TOKEN)
    assert (tmp_path / "taskmaster" / FALLBACK_SID).read_text().strip() == "1"

    matching = run_hook(
        hook, env,
        payload_for(tmp_path, ..., message=f"finished {FALLBACK_TOKEN}"),
    )
    assert matching.returncode == 0, matching.stderr
    assert matching.stdout.strip() == ""
    assert not (tmp_path / "taskmaster" / FALLBACK_SID).exists()


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("hook_source, relative_path", HOOKS)
def test_parsed_session_id_is_used_verbatim_for_counter_and_token(
    tmp_path: Path, hook_source: Path, relative_path: str
) -> None:
    """A session id with spaces stays literal in both the filename and token."""
    hook, env = install_hook(tmp_path, hook_source, relative_path)
    sid = "session with spaces"

    assert_blocked(run_hook(hook, env, payload_for(tmp_path, sid)), f"TASKMASTER_DONE::{sid}")
    assert_blocked(run_hook(hook, env, payload_for(tmp_path, sid)), f"TASKMASTER_DONE::{sid}")

    counter = tmp_path / "taskmaster" / sid
    assert counter.read_text().strip() == "2"
    assert not (tmp_path / "taskmaster" / FALLBACK_SID).exists()


@pytest.mark.skipif(not JQ_AVAILABLE, reason="jq required by check-completion.sh")
@pytest.mark.parametrize("hook_source, relative_path", HOOKS)
def test_counters_are_isolated_per_parsed_session_id(
    tmp_path: Path, hook_source: Path, relative_path: str
) -> None:
    """Different session ids keep independent counters and done-token scopes."""
    hook, env = install_hook(tmp_path, hook_source, relative_path)

    assert_blocked(run_hook(hook, env, payload_for(tmp_path, "alpha")), "TASKMASTER_DONE::alpha")
    assert_blocked(run_hook(hook, env, payload_for(tmp_path, "alpha")), "TASKMASTER_DONE::alpha")
    beta = run_hook(hook, env, payload_for(tmp_path, "beta"))
    assert_blocked(beta, "TASKMASTER_DONE::beta")
    assert "(1)" in json.loads(beta.stdout)["reason"]

    counters = tmp_path / "taskmaster"
    assert (counters / "alpha").read_text().strip() == "2"
    assert (counters / "beta").read_text().strip() == "1"
