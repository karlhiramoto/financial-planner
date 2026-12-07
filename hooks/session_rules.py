#!/usr/bin/env python3
"""Claude Code SessionStart hook: inject the plugin's runtime guardrails as session context.

Antigravity loads `rules/AGENTS.md` itself whenever the plugin is enabled. Claude Code has no
plugin rules folder, so this hook reads the same file and returns it as `additionalContext`.
Uses the Python standard library only. See `design/00-architecture.md`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

RULES_FILE = Path(__file__).resolve().parents[1] / "rules" / "AGENTS.md"


def build_output(rules_text: str) -> dict[str, dict[str, str]]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": rules_text.strip(),
        }
    }


def main() -> int:
    # Drain stdin so the host never blocks on a full pipe; the payload itself is not needed.
    sys.stdin.buffer.read()
    try:
        rules_text = RULES_FILE.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Financial Planner: could not read runtime rules ({exc}).\n"
        sys.stderr.buffer.write(msg.encode("utf-8", errors="replace"))
        sys.stderr.buffer.flush()
        return 0
    sys.stdout.buffer.write((json.dumps(build_output(rules_text)) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
