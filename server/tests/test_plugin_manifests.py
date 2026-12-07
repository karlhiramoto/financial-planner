"""Dual-host packaging tests: the Antigravity and Claude Code manifests must not drift apart."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CLAUDE_DIR = REPO_ROOT / ".claude-plugin"


def _load(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _claude_hook_commands(manifest: dict[str, Any], event: str) -> list[str]:
    return [h["command"] for group in manifest["hooks"][event] for h in group["hooks"]]


def test_claude_manifest_mirrors_antigravity_identity() -> None:
    antigravity = _load(REPO_ROOT / "plugin.json")
    claude = _load(CLAUDE_DIR / "plugin.json")
    for key in ("name", "displayName", "version", "description"):
        assert claude[key] == antigravity[key], key


def test_claude_marketplace_lists_this_plugin_at_repo_root() -> None:
    marketplace = _load(CLAUDE_DIR / "marketplace.json")
    entries = {p["name"]: p for p in marketplace["plugins"]}
    assert entries["financial-planner"]["source"] == "./"


def test_claude_mcp_server_matches_antigravity_launcher_in_claude_host_mode() -> None:
    antigravity_args = _load(REPO_ROOT / "mcp_config.json")["mcpServers"]["planner"]["args"]
    claude_server = _load(CLAUDE_DIR / "plugin.json")["mcpServers"]["planner"]
    claude_args = claude_server["args"]

    assert claude_server["command"] == "uv"
    assert claude_args[:4] == [a.replace("${PLUGIN_ROOT}", "${CLAUDE_PLUGIN_ROOT}") for a in antigravity_args[:4]]
    assert claude_args[claude_args.index("--host-mode") + 1] == "claude-code"
    # ${CLAUDE_PLUGIN_DATA} is deleted on uninstall; personal ledger data must not live there.
    assert not any("CLAUDE_PLUGIN_DATA" in a for a in claude_args)
    assert claude_server["env"]["PYTHONUTF8"] == "1"


def test_claude_pretooluse_hook_runs_guard_in_claude_format_for_mcp_and_shell_tools() -> None:
    claude = _load(CLAUDE_DIR / "plugin.json")
    groups = claude["hooks"]["PreToolUse"]
    matcher = re.compile(groups[0]["matcher"])
    for tool in ("mcp__plugin_financial-planner_planner__sync_sources", "mcp__ibkr__place_order", "Bash", "PowerShell"):
        assert matcher.fullmatch(tool), tool

    commands = _claude_hook_commands(claude, "PreToolUse")
    assert len(commands) == 1
    argv = shlex.split(commands[0])
    assert argv[1] == "${CLAUDE_PLUGIN_ROOT}/hooks/readonly_guard.py"
    assert argv[2:] == ["--format", "claude"]


def test_claude_hook_scripts_exist() -> None:
    claude = _load(CLAUDE_DIR / "plugin.json")
    for event in ("PreToolUse", "SessionStart"):
        for command in _claude_hook_commands(claude, event):
            script = shlex.split(command)[1].replace("${CLAUDE_PLUGIN_ROOT}", str(REPO_ROOT))
            assert Path(script).is_file(), script


def test_antigravity_layout_is_untouched_by_claude_files() -> None:
    # Antigravity warns about `hooks/hooks.json`; Claude hooks live inline in `.claude-plugin/plugin.json`.
    assert not (REPO_ROOT / "hooks" / "hooks.json").exists()
    # A `.antigravity-plugin/plugin.json` would shadow the root manifest in Antigravity.
    assert not (REPO_ROOT / ".antigravity-plugin").exists()
    antigravity_hooks = _load(REPO_ROOT / "hooks.json")
    command = antigravity_hooks["financial-readonly-guard"]["PreToolUse"][0]["hooks"][0]["command"]
    assert command == "python hooks/readonly_guard.py"
