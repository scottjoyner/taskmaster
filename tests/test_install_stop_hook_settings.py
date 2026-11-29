"""Hermetic tests for the installer's Claude Stop-hook settings registration.

``install.sh`` embeds a small, deterministic JSON transformation: it merges a
``Stop`` command hook into ``~/.claude/settings.json``. Every run here is
sandboxed by pointing ``HOME`` (and ``TMPDIR``) at ``tmp_path``, so no real
Claude/Codex configuration is read or modified. No network or credentials are
involved.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL = REPO_ROOT / "install.sh"

HOOK_COMMAND = "~/.claude/hooks/taskmaster-check-completion.sh"


def run_install(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """Run the installer against a throwaway HOME; return its full result."""
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["TMPDIR"] = str(tmp_path)
    env["TASKMASTER_INSTALL_TARGET"] = "claude"
    return subprocess.run(
        ["bash", str(INSTALL)],
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )


def settings_file(tmp_path: Path) -> Path:
    return tmp_path / ".claude" / "settings.json"


def write_settings(tmp_path: Path, text: str) -> None:
    path = settings_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def read_settings(tmp_path: Path) -> dict:
    return json.loads(settings_file(tmp_path).read_text(encoding="utf-8"))


def stop_entries(data: dict) -> list:
    """Find the Stop list in either supported settings layout.

    A settings file that already contains a ``hooks`` object nests Stop there;
    a brand-new file currently receives a top-level Stop list. Both are
    accepted here so the tests assert the registration behavior, not the quirk
    of which container was chosen.
    """
    hooks = data.get("hooks")
    container = hooks if isinstance(hooks, dict) else data
    stop = container.get("Stop", [])
    return stop if isinstance(stop, list) else []


def taskmaster_commands(stop: list) -> list[str]:
    """Collect command-hook values from possibly malformed Stop entries."""
    found = []
    for entry in stop:
        if not isinstance(entry, dict):
            continue
        hooks = entry.get("hooks")
        if not isinstance(hooks, list):
            continue
        for hook in hooks:
            if isinstance(hook, dict) and hook.get("type") == "command":
                found.append(hook.get("command"))
    return found


def test_fresh_home_registers_exactly_one_stop_hook(tmp_path: Path) -> None:
    result = run_install(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "added Stop hook to settings" in result.stdout
    data = read_settings(tmp_path)
    stop = stop_entries(data)
    assert len(stop) == 1
    assert stop[0].get("matcher") == "*"
    assert taskmaster_commands(stop) == [HOOK_COMMAND]


def test_existing_settings_and_other_hooks_are_preserved(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        json.dumps(
            {
                "theme": "dark",
                "model": "sonnet",
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {"type": "command", "command": "echo other"}
                            ],
                        }
                    ]
                },
            }
        ),
    )

    result = run_install(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    data = read_settings(tmp_path)
    assert data["theme"] == "dark"
    assert data["model"] == "sonnet"
    pre = data["hooks"]["PreToolUse"]
    assert [h["command"] for h in pre[0]["hooks"]] == ["echo other"]
    # With a hooks object present, Stop must be nested under it.
    assert taskmaster_commands(data["hooks"]["Stop"]) == [HOOK_COMMAND]


def test_repeated_install_is_idempotent(tmp_path: Path) -> None:
    first = run_install(tmp_path)
    assert first.returncode == 0, first.stdout + first.stderr
    before = settings_file(tmp_path).read_text(encoding="utf-8")

    second = run_install(tmp_path)

    assert second.returncode == 0, second.stdout + second.stderr
    assert "Stop hook already configured" in second.stdout
    assert settings_file(tmp_path).read_text(encoding="utf-8") == before
    assert taskmaster_commands(stop_entries(read_settings(tmp_path))) == [
        HOOK_COMMAND
    ]


def test_hook_is_detected_when_nested_among_other_commands(tmp_path: Path) -> None:
    """Presence checks must scan every hook in every Stop entry, not just the first."""
    write_settings(
        tmp_path,
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {"type": "command", "command": "echo other"},
                                {"type": "command", "command": HOOK_COMMAND},
                            ],
                        }
                    ]
                }
            }
        ),
    )

    result = run_install(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Stop hook already configured" in result.stdout
    assert taskmaster_commands(stop_entries(read_settings(tmp_path))) == [
        "echo other",
        HOOK_COMMAND,
    ]


def test_malformed_stop_entries_do_not_prevent_registration(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        "not an object",
                        {"matcher": "*", "hooks": "not a list"},
                        {"matcher": "*", "hooks": [{"type": "prompt", "prompt": "x"}]},
                    ]
                }
            }
        ),
    )

    result = run_install(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    stop = stop_entries(read_settings(tmp_path))
    assert len(stop) == 4, "existing entries are kept and one valid entry is appended"
    assert taskmaster_commands(stop).count(HOOK_COMMAND) == 1


def test_invalid_json_settings_are_left_untouched(tmp_path: Path) -> None:
    original = "{not valid json"
    write_settings(tmp_path, original)

    result = run_install(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "not valid JSON" in result.stderr
    assert settings_file(tmp_path).read_text(encoding="utf-8") == original


def test_non_object_settings_root_is_left_untouched(tmp_path: Path) -> None:
    original = "[]"
    write_settings(tmp_path, original)

    result = run_install(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "root is not an object" in result.stderr
    assert settings_file(tmp_path).read_text(encoding="utf-8") == original
