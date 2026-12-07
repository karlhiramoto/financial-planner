"""Rebuildability & documentation integrity checks for AGENTS.md and design/."""

from __future__ import annotations

import asyncio
import importlib.util
import re
from pathlib import Path

from financial_planner.main import SERVER_API_VERSION, create_server
from financial_planner.secrets import MemorySecretStore

REPO_ROOT = Path(__file__).resolve().parents[2]
DESIGN_DIR = REPO_ROOT / "design"
SCHEMA_PATH = REPO_ROOT / "server" / "src" / "financial_planner" / "db" / "schema.sql"


def test_agents_md_files_respect_antigravity_24kb_limit() -> None:
    root_agents = REPO_ROOT / "AGENTS.md"
    plugin_rules = REPO_ROOT / "rules" / "AGENTS.md"

    assert root_agents.is_file()
    assert plugin_rules.is_file()
    assert root_agents.stat().st_size < 24_000, "Root AGENTS.md exceeds Antigravity 24 KB rule cap"
    assert plugin_rules.stat().st_size < 6_000, "Runtime rules/AGENTS.md should stay lean (< 6 KB)"


def test_all_relative_links_in_root_agents_md_resolve() -> None:
    content = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(\./([^)#]+)", content)
    assert links, "Root AGENTS.md should link to design/ documents"
    missing = [rel for rel in links if not (REPO_ROOT / rel).exists()]
    assert not missing, f"Broken links in AGENTS.md: {missing}"


def test_every_sql_table_is_documented_in_design_02() -> None:
    ddl = SCHEMA_PATH.read_text(encoding="utf-8")
    tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+([a-zA-Z0-9_]+)", ddl))
    design_02 = (DESIGN_DIR / "02-data-model.md").read_text(encoding="utf-8")
    missing = sorted(t for t in tables if t not in design_02)
    assert not missing, f"Undocumented SQLite tables in design/02-data-model.md: {missing}"


def test_every_registered_mcp_tool_is_documented_in_design_05(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    tools = asyncio.run(mcp.list_tools())
    tool_names = {t.name for t in tools}
    design_05 = (DESIGN_DIR / "05-mcp-contracts-and-ui.md").read_text(encoding="utf-8")
    missing = sorted(name for name in tool_names if f"`{name}`" not in design_05 and f"`{name}(" not in design_05)
    assert not missing, f"Undocumented MCP tools in design/05-mcp-contracts-and-ui.md: {missing}"


def test_ui_server_api_version_and_required_app_tools_match_server(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    tools = asyncio.run(mcp.list_tools())
    registered_app_tools = sorted(t.name for t in tools if t.name.startswith("app_"))

    app_tsx = (REPO_ROOT / "ui" / "src" / "App.tsx").read_text(encoding="utf-8")
    ver_match = re.search(r"export const EXPECTED_SERVER_API_VERSION\s*=\s*(\d+)\s*;", app_tsx)
    assert ver_match is not None, "EXPECTED_SERVER_API_VERSION missing from ui/src/App.tsx"
    assert int(ver_match.group(1)) == SERVER_API_VERSION

    tools_block = re.search(
        r"export const REQUIRED_APP_TOOLS\s*:\s*readonly string\[\]\s*=\s*\[([^\]]+)\];",
        app_tsx,
        re.DOTALL,
    )
    assert tools_block is not None, "REQUIRED_APP_TOOLS missing from ui/src/App.tsx"
    ui_tools = sorted(re.findall(r"['\"](app_[a-z0-9_]+)['\"]", tools_block.group(1)))
    assert ui_tools == registered_app_tools

    # Also verify KNOWN_LOCAL_TOOL_RE stays synchronized with every non-app_* MCP tool
    local_re_match = re.search(r"const KNOWN_LOCAL_TOOL_RE\s*=\s*/([^/]+)/;", app_tsx)
    assert local_re_match is not None, "KNOWN_LOCAL_TOOL_RE missing from ui/src/App.tsx"
    local_re = re.compile(local_re_match.group(1))
    unmatched = sorted(t.name for t in tools if not local_re.match(t.name))
    assert not unmatched, f"MCP tools missing from KNOWN_LOCAL_TOOL_RE in ui/src/App.tsx: {unmatched}"


def test_readonly_guard_local_safe_tools_matches_server(tmp_path: Path) -> None:
    guard_path = REPO_ROOT / "hooks" / "readonly_guard.py"
    spec = importlib.util.spec_from_file_location("readonly_guard_integrity_check", guard_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    local_safe = set(mod.LOCAL_SAFE_TOOLS)
    local_force_ask = set(mod.LOCAL_FORCE_ASK_TOOLS)
    assert local_safe.isdisjoint(local_force_ask), (
        f"LOCAL_SAFE_TOOLS and LOCAL_FORCE_ASK_TOOLS overlap: {sorted(local_safe & local_force_ask)}"
    )
    local_known = local_safe | local_force_ask

    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    tools = asyncio.run(mcp.list_tools())
    registered = {t.name for t in tools}

    missing = sorted(registered - local_known)
    extra = sorted(local_known - registered)
    assert not missing, f"Registered MCP tools missing from hooks/readonly_guard.py allow/gate sets: {missing}"
    assert not extra, f"Stale entries in hooks/readonly_guard.py allow/gate sets not registered by server: {extra}"
    assert local_known == registered
