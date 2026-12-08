"""Temporary guard for the Phase 5 `main.py` split: the MCP registry must not change.

Snapshots every tool (name, title, description, input/output schema, annotations, meta) and
resource that `create_server` registers in both host modes and compares them with
`tests/golden/mcp_tool_registry.json`. The `main.py` -> `runtime.py` / `tools/*.py` moves must
leave that file byte-for-byte unchanged, which proves no tool was dropped, renamed or re-typed.
The last Phase 5 PR deletes this test and its golden file.

If you intentionally add or change a tool before then, regenerate the golden file:
`FP_UPDATE_TOOL_SNAPSHOT=1 uv run pytest tests/test_tool_registry_snapshot.py`.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore

GOLDEN_PATH = Path(__file__).with_name("golden") / "mcp_tool_registry.json"


def _registry_snapshot(data_dir: Path, host_mode: str) -> dict[str, Any]:
    mcp, _ = create_server(data_dir=data_dir, demo=False, secret_store=MemorySecretStore(), host_mode=host_mode)
    tools = asyncio.run(mcp.list_tools())
    resources = asyncio.run(mcp.list_resources())
    templates = asyncio.run(mcp.list_resource_templates())
    return {
        "tools": {
            t.name: t.to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True)
            for t in sorted(tools, key=lambda t: t.name)
        },
        "resources": [
            r.to_mcp_resource().model_dump(mode="json", by_alias=True, exclude_none=True)
            for r in sorted(resources, key=lambda r: str(r.uri))
        ],
        "resource_templates": sorted(str(t.uri_template) for t in templates),
    }


def _current_registry(tmp_path: Path) -> str:
    snapshot = {
        mode: _registry_snapshot(tmp_path / mode, mode) for mode in ("antigravity", "claude-code")
    }
    return json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def test_mcp_tool_registry_matches_golden_snapshot(tmp_path: Path) -> None:
    current = _current_registry(tmp_path)
    if os.environ.get("FP_UPDATE_TOOL_SNAPSHOT") == "1":
        GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN_PATH.write_text(current, encoding="utf-8", newline="\n")
    golden = GOLDEN_PATH.read_text(encoding="utf-8")
    assert current == golden, (
        "MCP tool/resource registry changed. If intentional, regenerate with "
        "FP_UPDATE_TOOL_SNAPSHOT=1 (see module docstring)."
    )


def test_snapshot_is_independent_of_data_dir(tmp_path: Path) -> None:
    assert _current_registry(tmp_path / "a") == _current_registry(tmp_path / "b")
