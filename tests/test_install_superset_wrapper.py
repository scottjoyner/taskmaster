"""Hermetic tests for the installer's Superset codex-wrapper rewrite.

``install.sh`` performs a small, deterministic text transformation on
``~/.superset/bin/codex``: when it recognises the wrapper's
``REAL_BIN="$(find_real_binary "codex")"`` line, it inserts a helper that
prefers ``codex-taskmaster`` and updates the "codex not found" hint. Each run
here points ``HOME`` and ``TMPDIR`` at ``tmp_path``; no real Superset, Codex or
network state is touched.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL = REPO_ROOT / "install.sh"

NEEDLE = 'REAL_BIN="$(find_real_binary "codex")"'
HELPER_SIGNATURE = "find_taskmaster_or_real_binary()"
PREFER_LINE = 'REAL_BIN="$(find_taskmaster_or_real_binary)"'
OLD_HINT = "Superset: codex not found in PATH. Install it and ensure it is on PATH, then retry."
NEW_HINT = (
    "Superset: codex or codex-taskmaster not found in PATH. "
    "Install it and ensure it is on PATH, then retry."
)


def wrapper_path(tmp_path: Path) -> Path:
    return tmp_path / ".superset" / "bin" / "codex"


def write_wrapper(tmp_path: Path, text: str) -> Path:
    path = wrapper_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def recognised_wrapper() -> str:
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            'find_real_binary() { printf "/opt/bin/%s\\n" "$1"; }',
            NEEDLE,
            'echo "using $REAL_BIN"',
            OLD_HINT,
            'MARKER="keep-me"',
            "",
        ]
    )


def run_install(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["TMPDIR"] = str(tmp_path)
    env["TASKMASTER_INSTALL_TARGET"] = "codex"
    return subprocess.run(
        ["bash", str(INSTALL)],
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )


def test_recognised_wrapper_is_rewritten_to_prefer_taskmaster(tmp_path: Path) -> None:
    wrapper = write_wrapper(tmp_path, recognised_wrapper())

    result = run_install(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "updated Superset wrapper to prefer codex-taskmaster" in result.stdout
    text = wrapper.read_text(encoding="utf-8")
    assert HELPER_SIGNATURE in text
    assert PREFER_LINE in text
    assert NEEDLE not in text
    assert 'find_real_binary "codex-taskmaster"' in text
    assert NEW_HINT in text
    assert OLD_HINT not in text
    # Unrelated lines survive the surgical rewrite.
    assert 'echo "using $REAL_BIN"' in text
    assert 'MARKER="keep-me"' in text
    # The helper must be defined before it is used.
    assert text.index(HELPER_SIGNATURE) < text.index(PREFER_LINE)


def test_second_install_does_not_duplicate_the_helper(tmp_path: Path) -> None:
    wrapper = write_wrapper(tmp_path, recognised_wrapper())

    first = run_install(tmp_path)
    assert first.returncode == 0, first.stdout + first.stderr
    after_first = wrapper.read_text(encoding="utf-8")

    second = run_install(tmp_path)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "already prefers codex-taskmaster" in second.stdout
    after_second = wrapper.read_text(encoding="utf-8")

    assert after_second == after_first
    assert after_second.count(HELPER_SIGNATURE) == 1


def test_unrecognised_wrapper_is_left_byte_for_byte_unchanged(tmp_path: Path) -> None:
    original = "#!/usr/bin/env bash\nexec /custom/codex \"$@\"\nMARKER=\"keep-me\"\n"
    wrapper = write_wrapper(tmp_path, original)

    result = run_install(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "format not recognized" in result.stderr
    assert wrapper.read_text(encoding="utf-8") == original


def test_missing_superset_wrapper_is_a_noop(tmp_path: Path) -> None:
    result = run_install(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not wrapper_path(tmp_path).exists()
