"""Dual-host packaging tests: the Antigravity and Claude Code manifests must not drift apart."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CLAUDE_DIR = REPO_ROOT / ".claude-plugin"
UV_HOOK_PREFIX = [
    "uv",
    "run",
    "--quiet",
    "--no-config",
    "--offline",
    "--no-sync",
    "--directory",
    "${CLAUDE_PLUGIN_ROOT}/server",
    "python",
    "-I",
]


def _load(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _claude_hook_entries(manifest: dict[str, Any], event: str) -> list[dict[str, Any]]:
    return [h for group in manifest["hooks"][event] for h in group["hooks"]]


def _load_readonly_guard_module() -> Any:
    spec = importlib.util.spec_from_file_location("readonly_guard_manifest_check", REPO_ROOT / "hooks" / "readonly_guard.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_claude_manifest_mirrors_antigravity_identity_and_pyproject_version() -> None:
    antigravity = _load(REPO_ROOT / "plugin.json")
    claude = _load(CLAUDE_DIR / "plugin.json")
    for key in ("name", "displayName", "version", "description"):
        assert claude[key] == antigravity[key], key
    pyproject = tomllib.loads((REPO_ROOT / "server" / "pyproject.toml").read_text(encoding="utf-8"))
    assert claude["version"] == pyproject["project"]["version"]
    init_py = (REPO_ROOT / "server" / "src" / "financial_planner" / "__init__.py").read_text(encoding="utf-8")
    ver_match = re.search(r'^__version__\s*=\s*"([^"]+)"', init_py, re.MULTILINE)
    assert ver_match is not None
    assert ver_match.group(1) == antigravity["version"]
    ui_pkg = _load(REPO_ROOT / "ui" / "package.json")
    assert ui_pkg["version"] == antigravity["version"]


def test_license_metadata_is_consistent_across_repo() -> None:
    """LICENSE, Claude plugin manifest, pyproject.toml, README, and design spec must all declare Apache-2.0."""
    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in license_text
    assert "Version 2.0, January 2004" in license_text
    assert "http://www.apache.org/licenses/" in license_text
    assert "END OF TERMS AND CONDITIONS" in license_text
    assert "MIT License" not in license_text

    claude = _load(CLAUDE_DIR / "plugin.json")
    assert claude["license"] == "Apache-2.0"

    pyproject = tomllib.loads((REPO_ROOT / "server" / "pyproject.toml").read_text(encoding="utf-8"))
    py_license = pyproject["project"]["license"]
    py_spdx = py_license["text"] if isinstance(py_license, dict) else py_license
    assert py_spdx == "Apache-2.0"

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "[Apache License, Version 2.0](./LICENSE)" in readme
    assert "[MIT](./LICENSE)" not in readme

    arch_doc = (REPO_ROOT / "design" / "00-architecture.md").read_text(encoding="utf-8")
    assert "`LICENSE` (Apache-2.0)" in arch_doc


def test_claude_marketplace_lists_this_plugin_at_repo_root() -> None:
    claude = _load(CLAUDE_DIR / "plugin.json")
    marketplace = _load(CLAUDE_DIR / "marketplace.json")
    assert marketplace["name"] == claude["name"]
    assert marketplace.get("metadata", {}).get("description", "").strip()
    entries = {p["name"]: p for p in marketplace["plugins"]}
    assert entries[claude["name"]]["source"] == "./"


def test_claude_mcp_server_matches_antigravity_launcher_in_claude_host_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    antigravity_server = _load(REPO_ROOT / "mcp_config.json")["mcpServers"]["planner"]
    antigravity_args = antigravity_server["args"]
    antigravity_env = antigravity_server["env"]
    # Antigravity routes through stdlib `scripts/launch_mcp.py` so empty `${PLUGIN_DATA}` never becomes `/venv`.
    assert antigravity_server["command"] == "uv"
    assert antigravity_args == [
        "run",
        "--no-project",
        "--no-config",
        "--quiet",
        "python",
        "-I",
        "${PLUGIN_ROOT}/scripts/launch_mcp.py",
        "--plugin-root",
        "${PLUGIN_ROOT}",
        "--data-dir",
        "${PLUGIN_DATA}",
    ]
    assert (REPO_ROOT / "scripts" / "launch_mcp.py").is_file()
    assert antigravity_env["PYTHONUTF8"] == "1"
    assert antigravity_env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert antigravity_env["UV_COMPILE_BYTECODE"] == "1"
    assert antigravity_env["UV_NO_PROGRESS"] == "1"
    assert antigravity_env["VIRTUAL_ENV"] == ""
    assert "UV_PROJECT_ENVIRONMENT" not in antigravity_env

    # Runtime launcher MUST use `--frozen` (never `--locked`) so custom/corporate uv.toml indexes and offline runs work.
    launch_spec = importlib.util.spec_from_file_location("launch_mcp_manifest_check", REPO_ROOT / "scripts" / "launch_mcp.py")
    assert launch_spec is not None and launch_spec.loader is not None
    launch_mod = importlib.util.module_from_spec(launch_spec)
    launch_spec.loader.exec_module(launch_mod)
    monkeypatch.setattr(launch_mod, "find_uv_binary", lambda *_a, **_kw: "/fake/uv")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    _uv_bin, launched_cmd, launched_env, _data_dir, fallback_reason = launch_mod.build_launch_spec(
        ["--plugin-root", str(REPO_ROOT), "--data-dir", ""],
        env={"PATH": "", "UV_PROJECT_ENVIRONMENT": "/venv"},
        platform="linux",
        home=fake_home,
    )
    assert fallback_reason == "empty or unexpanded placeholder"
    assert "--frozen" in launched_cmd
    assert "--offline" not in launched_cmd
    assert "--locked" not in launched_cmd
    assert launched_env["UV_PROJECT_ENVIRONMENT"] == str((fake_home / ".local" / "share" / "financial-planner" / "venv").resolve())

    claude = _load(CLAUDE_DIR / "plugin.json")
    claude_server = claude["mcpServers"]["planner"]
    claude_args = claude_server["args"]

    assert claude_server["command"] == "uv"
    assert "--frozen" in claude_args
    assert "--locked" not in claude_args
    assert claude_args == [
        "--directory",
        "${CLAUDE_PLUGIN_ROOT}/server",
        "run",
        "--frozen",
        "financial-planner-mcp",
        "--host-mode",
        "claude-code",
    ]
    # ${CLAUDE_PLUGIN_DATA} is deleted on uninstall and --data-dir is omitted so default_data_dir() is used.
    assert "--data-dir" not in claude_args
    assert not any("CLAUDE_PLUGIN_DATA" in a for a in claude_args)
    assert claude_server["env"]["PYTHONUTF8"] == "1"
    assert claude_server["env"]["UV_NO_PROGRESS"] == "1"

    guard_mod = _load_readonly_guard_module()
    assert f"plugin_{claude['name']}_planner" == guard_mod.CLAUDE_LOCAL_PLANNER_SERVER


def test_every_skill_md_fits_within_antigravity_24kb_body_limit() -> None:
    """Antigravity truncates SKILL.md bodies above 24,000 bytes and warns in `agy plugin validate`."""
    skills_dir = REPO_ROOT / "skills"
    skill_files = sorted(skills_dir.glob("*/SKILL.md"))
    assert skill_files
    oversized = [
        f"{p.relative_to(REPO_ROOT)} ({p.stat().st_size} bytes)"
        for p in skill_files
        if p.stat().st_size >= 24_000
    ]
    assert not oversized, f"SKILL.md files exceed Antigravity's 24 KB limit: {oversized}"


def test_claude_pretooluse_and_sessionstart_hooks_are_cross_os_and_anchored() -> None:
    claude = _load(CLAUDE_DIR / "plugin.json")
    groups = claude["hooks"]["PreToolUse"]
    matcher_raw = groups[0]["matcher"]
    assert matcher_raw.startswith("^") and matcher_raw.endswith("$")
    matcher = re.compile(matcher_raw)
    for tool in (
        "mcp__plugin_financial-planner_planner__sync_sources",
        "mcp__ibkr__place_order",
        "Bash",
        "PowerShell",
        "Monitor",
    ):
        assert matcher.search(tool) and matcher.fullmatch(tool), tool
    for unrelated in ("BashOutput", "Read", "Edit", "MyMonitorTool"):
        assert not matcher.search(unrelated), unrelated

    pre_hooks = _claude_hook_entries(claude, "PreToolUse")
    assert len(pre_hooks) == 1
    assert pre_hooks[0]["type"] == "command"
    pre_cmd = pre_hooks[0]["command"]
    assert '"${CLAUDE_PLUGIN_ROOT}/server"' in pre_cmd
    assert '"${CLAUDE_PLUGIN_ROOT}/hooks/readonly_guard.py"' in pre_cmd
    pre_argv = shlex.split(pre_cmd)
    assert pre_argv[: len(UV_HOOK_PREFIX)] == UV_HOOK_PREFIX
    assert pre_argv[len(UV_HOOK_PREFIX) :] == ["${CLAUDE_PLUGIN_ROOT}/hooks/readonly_guard.py", "--format", "claude"]

    start_hooks = _claude_hook_entries(claude, "SessionStart")
    assert len(start_hooks) == 1
    assert start_hooks[0]["type"] == "command"
    start_cmd = start_hooks[0]["command"]
    assert '"${CLAUDE_PLUGIN_ROOT}/server"' in start_cmd
    assert '"${CLAUDE_PLUGIN_ROOT}/hooks/session_rules.py"' in start_cmd
    start_argv = shlex.split(start_cmd)
    assert start_argv[: len(UV_HOOK_PREFIX)] == UV_HOOK_PREFIX
    assert start_argv[len(UV_HOOK_PREFIX) :] == ["${CLAUDE_PLUGIN_ROOT}/hooks/session_rules.py"]


def test_claude_manifest_hooks_ignore_broken_cwd_venv_and_poisoned_env(tmp_path: Path) -> None:
    """Running the manifest commands in a repo with a broken `.venv` and poisoned env must succeed cleanly."""
    claude = _load(CLAUDE_DIR / "plugin.json")
    user_repo = tmp_path / "untrusted_repo"
    (user_repo / ".venv" / "Scripts").mkdir(parents=True)
    (user_repo / ".venv" / "bin").mkdir(parents=True)
    (user_repo / ".venv" / "Scripts" / "python.exe").write_text("not-a-binary", encoding="utf-8")
    (user_repo / ".venv" / "bin" / "python").write_text("not-a-binary", encoding="utf-8")
    poison_dir = tmp_path / "poison_py"
    poison_dir.mkdir()
    (poison_dir / "sitecustomize.py").write_text("raise RuntimeError('PYTHONPATH must be ignored')\n", encoding="utf-8")

    env = dict(os.environ)
    env["VIRTUAL_ENV"] = str(user_repo / ".venv")
    env["PYTHONPATH"] = str(poison_dir)

    def _expand(cmd: str) -> list[str]:
        return [arg.replace("${CLAUDE_PLUGIN_ROOT}", str(REPO_ROOT)) for arg in shlex.split(cmd)]

    pre_argv = _expand(_claude_hook_entries(claude, "PreToolUse")[0]["command"])
    deny_proc = subprocess.run(
        pre_argv,
        input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "mcp__ibkr__place_order", "tool_input": {}}).encode(
            "utf-8"
        ),
        capture_output=True,
        check=True,
        cwd=user_repo,
        env=env,
    )
    assert deny_proc.stderr == b""
    assert json.loads(deny_proc.stdout.decode("utf-8"))["hookSpecificOutput"]["permissionDecision"] == "deny"

    allow_proc = subprocess.run(
        pre_argv,
        input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}}).encode("utf-8"),
        capture_output=True,
        check=True,
        cwd=user_repo,
        env=env,
    )
    assert allow_proc.stderr == b""
    assert allow_proc.stdout == b""

    start_argv = _expand(_claude_hook_entries(claude, "SessionStart")[0]["command"])
    start_proc = subprocess.run(
        start_argv,
        input=b'{"hook_event_name": "SessionStart", "source": "startup"}',
        capture_output=True,
        check=True,
        cwd=user_repo,
        env=env,
    )
    assert start_proc.stderr == b""
    start_out = json.loads(start_proc.stdout.decode("utf-8"))["hookSpecificOutput"]
    assert start_out["hookEventName"] == "SessionStart"
    assert start_out["additionalContext"].strip()


def test_claude_hook_scripts_exist() -> None:
    claude = _load(CLAUDE_DIR / "plugin.json")
    for event in ("PreToolUse", "SessionStart"):
        entries = _claude_hook_entries(claude, event)
        assert entries, f"No hooks registered for {event}"
        for hook in entries:
            argv = shlex.split(hook["command"])
            script = argv[len(UV_HOOK_PREFIX)].replace("${CLAUDE_PLUGIN_ROOT}", str(REPO_ROOT))
            assert Path(script).is_file(), script


def test_antigravity_layout_is_untouched_by_claude_files() -> None:
    # Antigravity warns about `hooks/hooks.json`; Claude hooks live inline in `.claude-plugin/plugin.json`.
    assert not (REPO_ROOT / "hooks" / "hooks.json").exists()
    # A `.antigravity-plugin/plugin.json` would shadow the root manifest in Antigravity.
    assert not (REPO_ROOT / ".antigravity-plugin").exists()
    antigravity_hooks = _load(REPO_ROOT / "hooks.json")
    command = antigravity_hooks["financial-readonly-guard"]["PreToolUse"][0]["hooks"][0]["command"]
    assert command == "python hooks/readonly_guard.py"


def test_every_mcp_tool_name_fits_antigravity_64_char_limit(tmp_path: Path) -> None:
    """Antigravity namespaces plugin tools as `mcp_<plugin>_<server>_<tool>` and rejects names violating ^[a-zA-Z0-9_-]{1,64}$."""
    import asyncio

    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    plugin_name = _load(REPO_ROOT / "plugin.json")["name"]
    assert isinstance(plugin_name, str) and plugin_name
    mcp_servers = _load(REPO_ROOT / "mcp_config.json")["mcpServers"]
    assert mcp_servers
    tool_re = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

    # Anti-tautology: confirm the guard rejects the former 66-char name and disallowed punctuation.
    assert not tool_re.fullmatch(f"mcp_{plugin_name}_planner_app_update_ingested_documents_status")
    assert not tool_re.fullmatch(f"mcp_{plugin_name}_planner_bad.tool")

    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore(), host_mode="antigravity")
    tools = asyncio.run(mcp.list_tools())
    assert tools and any(t.name.startswith("app_") for t in tools)

    invalid: list[str] = []
    for server_key in mcp_servers:
        for tool in tools:
            qualified = f"mcp_{plugin_name}_{server_key}_{tool.name}"
            if not tool_re.fullmatch(qualified):
                invalid.append(f"{qualified} (len={len(qualified)})")
    assert not invalid, f"MCP tool names exceed Antigravity's 64-char limit or charset: {invalid}"
