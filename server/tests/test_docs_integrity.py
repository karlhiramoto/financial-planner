"""Rebuildability & documentation integrity checks for AGENTS.md and design/."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from financial_planner.main import create_server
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
