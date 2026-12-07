"""Tests for the Claude Code SessionStart hook that injects `rules/AGENTS.md` as context."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SESSION_RULES_SCRIPT = REPO_ROOT / "hooks" / "session_rules.py"
RULES_FILE = REPO_ROOT / "rules" / "AGENTS.md"

# Claude Code moves SessionStart additionalContext above this size into a file with a short preview.
CLAUDE_INLINE_CONTEXT_LIMIT = 10_000


def run_session_rules(cwd: Path) -> dict:
    proc = subprocess.run(
        [sys.executable, str(SESSION_RULES_SCRIPT)],
        input=b'{"hook_event_name": "SessionStart", "source": "startup"}',
        capture_output=True,
        check=True,
        cwd=cwd,
    )
    return json.loads(proc.stdout.decode("utf-8"))


def test_emits_rules_as_session_start_additional_context(tmp_path: Path) -> None:
    # Run from an unrelated cwd: Claude Code runs hooks in the user's project, not the plugin root.
    out = run_session_rules(tmp_path)
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "SessionStart"
    rules_text = RULES_FILE.read_text(encoding="utf-8").strip()
    assert rules_text in spec["additionalContext"]


def test_rules_fit_inline_in_claude_context() -> None:
    assert len(RULES_FILE.read_text(encoding="utf-8")) < CLAUDE_INLINE_CONTEXT_LIMIT


def test_rules_are_host_neutral() -> None:
    # `${PLUGIN_DATA}` is Antigravity-only and is not expanded in Claude Code context.
    assert "${PLUGIN_DATA}" not in RULES_FILE.read_text(encoding="utf-8")
