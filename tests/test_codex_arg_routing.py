"""Hermetic tests for run-taskmaster-codex.sh argument routing.

The wrapper must decide deterministically between handing argv straight to the
real codex binary and routing it through the expect bridge. This module focuses
on that routing decision: the ``--`` terminator, generic help/version flags in
any position, options preceding a subcommand, and the known-subcommand set.
Every CLI is a stub created under ``tmp_path``; no real agent or network is used.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "run-taskmaster-codex.sh"

SKIP_ENV_KEYS = (
    "TASKMASTER_MAX",
    "TASKMASTER_REAL_CODEX_BIN",
    "TASKMASTER_REAL_RC",
    "TASKMASTER_REAL_LOG",
    "TASKMASTER_BRIDGE_LOG",
    "TASKMASTER_INJECT_LOG",
)


def write_script(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)


def run_wrapper(root: Path, args: list[str]) -> tuple[int, str, str]:
    """Drive a fresh stubbed wrapper in ``root`` and return (rc, real log, bridge log)."""
    bin_dir = root / "bin"
    home = root / "home"
    skill = root / "skill"
    (skill / "hooks").mkdir(parents=True)
    bin_dir.mkdir()
    home.mkdir()

    wrapper = skill / "run-taskmaster-codex.sh"
    shutil.copy2(WRAPPER, wrapper)
    wrapper.chmod(0o755)

    # `codex`/`expect` only need to be discoverable; resolution is overridden.
    write_script(bin_dir / "codex", "exit 0\n")
    write_script(bin_dir / "expect", "exit 0\n")

    real = bin_dir / "real-codex"
    write_script(
        real,
        'printf \'real:%s\\n\' "$*" >> "$TASKMASTER_REAL_LOG"\n'
        'exit "${TASKMASTER_REAL_RC:-0}"\n',
    )
    write_script(
        skill / "hooks" / "inject-continue-codex.sh",
        "while [[ $# -gt 0 ]]; do\n"
        "  if [[ \"$1\" == \"--emit-dir\" ]]; then mkdir -p \"$2\"; fi\n"
        "  shift\n"
        "done\n"
        "exit 0\n",
    )
    write_script(
        skill / "hooks" / "run-codex-expect-bridge.exp",
        'real_bin="$2"; shift 2  # drop queue dir and real-codex path\n'
        'printf \'bridge:%s\\n\' "$*" >> "$TASKMASTER_BRIDGE_LOG"\n'
        '"$real_bin" "$@"\n',
    )

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["HOME"] = str(home)
    env["TMPDIR"] = str(root)
    for key in SKIP_ENV_KEYS:
        env.pop(key, None)
    env["TASKMASTER_REAL_CODEX_BIN"] = str(real)
    env["TASKMASTER_REAL_LOG"] = str(root / "real.log")
    env["TASKMASTER_BRIDGE_LOG"] = str(root / "bridge.log")

    result = subprocess.run(
        [str(wrapper), *args],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    real_log = (root / "real.log").read_text().strip() if (root / "real.log").exists() else ""
    bridge_log = (root / "bridge.log").read_text().strip() if (root / "bridge.log").exists() else ""
    return result.returncode, real_log, bridge_log


def test_double_dash_terminator_forces_bridge_for_known_subcommand(tmp_path: Path) -> None:
    """Without `--`, `exec` is known and bypasses the bridge; with `--` first it must not."""
    rc, real_log, bridge_log = run_wrapper(tmp_path / "direct", ["exec", "status"])
    assert rc == 0
    assert real_log == "real:exec status"
    assert bridge_log == "", "a known subcommand must not use the bridge"

    rc, real_log, bridge_log = run_wrapper(tmp_path / "terminated", ["--", "exec", "status"])
    assert rc == 0
    assert bridge_log == "bridge:exec status"
    assert real_log == "real:exec status", "the bridge must still reach the real binary"


def test_double_dash_after_subcommand_keeps_passthrough(tmp_path: Path) -> None:
    """A terminator *after* a known subcommand does not trigger expect mode."""
    rc, real_log, bridge_log = run_wrapper(tmp_path / "case", ["exec", "--", "status"])
    assert rc == 0
    assert bridge_log == ""
    assert real_log == "real:exec -- status", "all original args must be preserved verbatim"


@pytest.mark.parametrize(
    "args, expected",
    [
        (["--version"], "--version"),
        (["-h"], "-h"),
        (["resume", "--help"], "resume --help"),
    ],
)
def test_generic_flags_bypass_bridge_from_any_position(
    tmp_path: Path, args: list[str], expected: str
) -> None:
    rc, real_log, bridge_log = run_wrapper(tmp_path / "case", args)
    assert rc == 0
    assert bridge_log == ""
    assert real_log == f"real:{expected}"


@pytest.mark.parametrize(
    "subcommand",
    ["review", "apply", "mcp-server", "completion", "sandbox", "help"],
)
def test_known_subcommands_bypass_bridge(tmp_path: Path, subcommand: str) -> None:
    rc, real_log, bridge_log = run_wrapper(tmp_path / "case", [subcommand, "arg"])
    assert rc == 0
    assert bridge_log == ""
    assert real_log == f"real:{subcommand} arg"


def test_options_before_unknown_subcommand_are_preserved(tmp_path: Path) -> None:
    """Non-option detection skips leading options; all of them reach the bridge."""
    rc, real_log, bridge_log = run_wrapper(
        tmp_path / "case", ["--color", "always", "resume", "session-9"]
    )
    assert rc == 0
    assert bridge_log == "bridge:--color always resume session-9"
    assert real_log == "real:--color always resume session-9"


def test_unknown_subcommand_with_no_options_uses_bridge(tmp_path: Path) -> None:
    rc, real_log, bridge_log = run_wrapper(tmp_path / "case", ["resume", "session-9"])
    assert rc == 0
    assert bridge_log == "bridge:resume session-9"
    assert real_log == "real:resume session-9"
