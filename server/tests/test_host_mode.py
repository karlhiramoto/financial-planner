"""Host-mode tests: Claude Code must never see the MCP App-only `app_*` tools.

Antigravity hides tools whose `_meta.ui.visibility` is `["app"]` from the model and only lets
the dashboard iframe call them. Claude Code does not render MCP Apps and would list those tools
to the model as ordinary tools (including `app_store_credential`), so in `claude-code` host mode
the server must not register them at all.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import financial_planner.main as main_mod
from financial_planner.main import APP_ONLY_META, create_server
from financial_planner.secrets import MemorySecretStore


def _is_app_only(tool: Any) -> bool:
    return tool.meta == APP_ONLY_META


async def test_default_host_mode_still_registers_app_only_tools(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    names = {t.name for t in await mcp.list_tools() if _is_app_only(t)}
    assert {"app_store_credential", "app_get_dashboard_state", "app_add_institution"} <= names


async def test_claude_code_host_mode_lists_no_app_only_tools(tmp_path: Path) -> None:
    default_mcp, _ = create_server(data_dir=tmp_path / "a", demo=True, secret_store=MemorySecretStore())
    claude_mcp, _ = create_server(
        data_dir=tmp_path / "b", demo=True, secret_store=MemorySecretStore(), host_mode="claude-code"
    )
    default_tools = await default_mcp.list_tools()
    claude_tools = await claude_mcp.list_tools()

    assert not [t.name for t in claude_tools if _is_app_only(t)]
    assert not [t.name for t in claude_tools if t.name.startswith("app_")]
    # Every model-facing tool is still there.
    assert {t.name for t in claude_tools} == {t.name for t in default_tools if not _is_app_only(t)}


async def test_claude_code_host_mode_rejects_calls_to_app_only_tools(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore(), host_mode="claude-code")
    with pytest.raises(Exception, match="app_store_credential"):
        await mcp.call_tool("app_store_credential", {"institution_id": "x", "key": "k", "value": "v"})


async def test_claude_code_host_mode_keeps_dashboard_entrypoint_tool(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore(), host_mode="claude-code")
    result = await mcp.call_tool("open_financial_dashboard", {})
    assert result.structured_content is not None
    assert result.structured_content["data_mode"] == "demo"


def test_unknown_host_mode_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="host_mode"):
        create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore(), host_mode="cursor")


@pytest.mark.parametrize(
    ("argv", "expected"),
    [([], "antigravity"), (["--host-mode", "claude-code"], "claude-code")],
)
def test_cli_passes_host_mode(monkeypatch: pytest.MonkeyPatch, argv: list[str], expected: str) -> None:
    captured: dict[str, Any] = {}

    class _FakeMcp:
        def run(self) -> None:
            captured["ran"] = True

    def _fake_create_server(**kwargs: Any) -> tuple[_FakeMcp, None]:
        captured.update(kwargs)
        return _FakeMcp(), None

    monkeypatch.setattr(main_mod, "create_server", _fake_create_server)
    main_mod.cli(["--demo", *argv])
    assert captured["host_mode"] == expected
    assert captured["ran"] is True


def test_cli_rejects_unknown_host_mode() -> None:
    with pytest.raises(SystemExit):
        main_mod.cli(["--host-mode", "cursor"])
