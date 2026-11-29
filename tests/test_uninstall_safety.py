"""Hermetic tests for the uninstaller's conservative cleanup behavior.

``uninstall.sh`` only removes symlinks that resolve to a Taskmaster-managed
target, and only strips Taskmaster command hooks from Claude's settings. Every
run is sandboxed by pointing ``HOME`` (and ``TMPDIR``) at ``tmp_path``; all
symlinks and settings files are scratch files there. No real Codex/Claude
configuration, network, or credentials are involved.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
UNINSTALL = REPO_ROOT / "uninstall.sh"

SHIM_COMMAND = "~/.claude/hooks/taskmaster-check-completion.sh"
SKILL_COMMAND = "~/.claude/skills/taskmaster/check-completion.sh"


def run_uninstall(tmp_path: Path, target: str) -> subprocess.CompletedProcess[str]:
    """Run the uninstaller against a throwaway HOME with an explicit target."""
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["TMPDIR"] = str(tmp_path)
    env["TASKMASTER_UNINSTALL_TARGET"] = target
    return subprocess.run(
        ["bash", str(UNINSTALL)],
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )


def codex_tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create the scratch Codex bin/skill tree and the runner it manages."""
    codex = tmp_path / ".codex"
    bin_dir = codex / "bin"
    skill = codex / "skills" / "taskmaster"
    bin_dir.mkdir(parents=True)
    skill.mkdir(parents=True)
    runner = skill / "run-taskmaster-codex.sh"
    runner.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    return bin_dir, skill, runner


def settings_file(tmp_path: Path) -> Path:
    return tmp_path / ".claude" / "settings.json"


def write_settings(tmp_path: Path, data: object) -> None:
    path = settings_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def read_settings(tmp_path: Path) -> dict:
    return json.loads(settings_file(tmp_path).read_text(encoding="utf-8"))


def commands_in(entries: list) -> list[str]:
    """Collect command-hook values from a Stop list."""
    return [
        hook["command"]
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("hooks"), list)
        for hook in entry["hooks"]
        if isinstance(hook, dict) and hook.get("type") == "command"
    ]


def test_codex_symlinks_to_managed_targets_are_removed(tmp_path: Path) -> None:
    bin_dir, _, runner = codex_tree(tmp_path)
    shim = bin_dir / "codex"
    launcher = bin_dir / "codex-taskmaster"
    shim.symlink_to(runner)
    launcher.symlink_to(runner)

    result = run_uninstall(tmp_path, "codex")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not shim.exists() and not shim.is_symlink()
    assert not launcher.exists() and not launcher.is_symlink()
    assert "Removed" in result.stdout
    assert "Skipped" not in result.stdout


def test_relative_symlink_target_is_resolved_before_removal(tmp_path: Path) -> None:
    bin_dir, _, _ = codex_tree(tmp_path)
    shim = bin_dir / "codex"
    shim.symlink_to("../skills/taskmaster/run-taskmaster-codex.sh")

    result = run_uninstall(tmp_path, "codex")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not shim.is_symlink(), "relative target must resolve to the managed runner"
    assert f"Removed {shim}" in result.stdout
    assert "not a Taskmaster link" not in result.stdout


def test_foreign_symlink_and_regular_file_are_preserved(tmp_path: Path) -> None:
    bin_dir, _, _ = codex_tree(tmp_path)
    foreign = tmp_path / "other-codex"
    foreign.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    shim = bin_dir / "codex"
    shim.symlink_to(foreign)
    launcher = bin_dir / "codex-taskmaster"
    launcher.write_text("user-managed launcher\n", encoding="utf-8")

    result = run_uninstall(tmp_path, "codex")

    assert result.returncode == 0, result.stdout + result.stderr
    assert shim.is_symlink() and shim.resolve() == foreign.resolve()
    assert launcher.read_text(encoding="utf-8") == "user-managed launcher\n"
    assert "not a Taskmaster link" in result.stdout
    assert "not a symlink" in result.stdout


def test_missing_symlink_is_a_noop(tmp_path: Path) -> None:
    bin_dir, _, _ = codex_tree(tmp_path)
    shim = bin_dir / "codex"
    shim.symlink_to(tmp_path / "nonexistent-target")
    shim.unlink()

    result = run_uninstall(tmp_path, "codex")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Link not found (already removed)" in result.stdout


def test_claude_stop_hook_removal_is_selective(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "theme": "dark",
            "hooks": {
                "Stop": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {"type": "command", "command": SHIM_COMMAND},
                            {"type": "command", "command": "echo keep-me"},
                            {"type": "prompt", "prompt": "keep this too"},
                        ],
                    },
                    {
                        "matcher": "other",
                        "hooks": [{"type": "command", "command": "echo another"}],
                    },
                ],
                "PreToolUse": [
                    {"hooks": [{"type": "command", "command": "echo pre-tool"}]}
                ],
            },
        },
    )

    result = run_uninstall(tmp_path, "claude")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "removed Taskmaster Stop hook" in result.stdout
    data = read_settings(tmp_path)
    assert data["theme"] == "dark"
    stop = data["hooks"]["Stop"]
    assert commands_in(stop) == ["echo keep-me", "echo another"]
    assert stop[0]["hooks"][-1] == {"type": "prompt", "prompt": "keep this too"}
    assert commands_in(data["hooks"]["PreToolUse"]) == ["echo pre-tool"]


def test_claude_removal_handles_both_hook_command_variants(tmp_path: Path) -> None:
    """The skill-root command must be stripped just like the hooks-dir one."""
    write_settings(
        tmp_path,
        {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {"type": "command", "command": SHIM_COMMAND},
                            {"type": "command", "command": SKILL_COMMAND},
                            {"type": "command", "command": "echo user"},
                        ]
                    }
                ]
            }
        },
    )

    result = run_uninstall(tmp_path, "claude")

    assert result.returncode == 0, result.stdout + result.stderr
    assert commands_in(read_settings(tmp_path)["hooks"]["Stop"]) == ["echo user"]


def test_claude_empty_containers_are_cleaned_up(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "theme": "dark",
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": SHIM_COMMAND}]}]},
            "Stop": [{"hooks": [{"type": "command", "command": SKILL_COMMAND}]}],
        },
    )

    result = run_uninstall(tmp_path, "claude")

    assert result.returncode == 0, result.stdout + result.stderr
    assert read_settings(tmp_path) == {"theme": "dark"}


def test_claude_no_taskmaster_hook_leaves_settings_unchanged(tmp_path: Path) -> None:
    original = {
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo user"}]}]}
    }
    write_settings(tmp_path, original)

    result = run_uninstall(tmp_path, "claude")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Stop hook not found in settings" in result.stdout
    assert read_settings(tmp_path) == original


def test_claude_invalid_json_settings_are_left_untouched(tmp_path: Path) -> None:
    path = settings_file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    original = "{not valid json"
    path.write_text(original, encoding="utf-8")

    result = run_uninstall(tmp_path, "claude")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "not valid JSON" in result.stderr
    assert path.read_text(encoding="utf-8") == original


def test_invalid_target_exits_four(tmp_path: Path) -> None:
    result = run_uninstall(tmp_path, "bogus")
    assert result.returncode == 4
    assert "Invalid TASKMASTER_UNINSTALL_TARGET" in result.stderr
