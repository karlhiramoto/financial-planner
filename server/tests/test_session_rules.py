"""Tests for the Claude Code SessionStart hook that injects `rules/AGENTS.md` as context."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SESSION_RULES_SCRIPT = REPO_ROOT / "hooks" / "session_rules.py"
RULES_FILE = REPO_ROOT / "rules" / "AGENTS.md"
SKILLS_DIR = REPO_ROOT / "skills"

# Claude Code moves SessionStart additionalContext above this size into a file with a short preview.
CLAUDE_INLINE_CONTEXT_LIMIT = 10_000


def run_session_rules(cwd: Path, *, script: Path = SESSION_RULES_SCRIPT) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(script)],
        input='{"hook_event_name": "SessionStart", "source": "startup", "note": "€100 → ok"}'.encode(),
        capture_output=True,
        check=True,
        cwd=cwd,
    )


def test_emits_rules_as_session_start_additional_context(tmp_path: Path) -> None:
    # Run from an unrelated cwd: Claude Code runs hooks in the user's project, not the plugin root.
    proc = run_session_rules(tmp_path)
    out = json.loads(proc.stdout.decode("utf-8"))
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "SessionStart"
    rules_text = RULES_FILE.read_text(encoding="utf-8").strip()
    assert rules_text
    assert spec["additionalContext"] == rules_text


def test_missing_rules_file_exits_cleanly_with_stderr_warning(tmp_path: Path) -> None:
    isolated_script = tmp_path / "hooks" / "session_rules.py"
    isolated_script.parent.mkdir(parents=True)
    shutil.copy2(SESSION_RULES_SCRIPT, isolated_script)

    proc = run_session_rules(tmp_path, script=isolated_script)
    assert proc.returncode == 0
    assert proc.stdout == b""
    assert "could not read runtime rules" in proc.stderr.decode("utf-8", errors="replace").lower()


def test_rules_fit_inline_in_claude_context() -> None:
    assert len(RULES_FILE.read_text(encoding="utf-8")) < CLAUDE_INLINE_CONTEXT_LIMIT


def test_rules_and_skills_are_host_neutral() -> None:
    # Host-specific env placeholders are not expanded consistently across Antigravity and Claude Code.
    forbidden_placeholders = ("${PLUGIN_DATA}", "${PLUGIN_ROOT}", "${CLAUDE_PLUGIN_DATA}", "${CLAUDE_PLUGIN_ROOT}")
    files = [RULES_FILE, *sorted(SKILLS_DIR.glob("*/SKILL.md"))]
    assert len(files) >= 2
    for path in files:
        text = path.read_text(encoding="utf-8")
        for token in forbidden_placeholders:
            assert token not in text, f"{path.relative_to(REPO_ROOT)} contains host-specific placeholder {token}"
