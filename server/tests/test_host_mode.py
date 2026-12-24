"""Host-mode tests: `HOST_PROFILES` behaviour for Antigravity, Claude Code, and Claude Desktop.

Antigravity hides tools whose `_meta.ui.visibility` is `["app"]` from the model and only lets
the dashboard iframe call them. Claude Code does not render MCP Apps and would list those tools
to the model as ordinary tools (including `app_store_credential`), so in `claude-code` host mode
the server must not register them at all. Claude Desktop renders the dashboard from an extension, so
`claude-desktop` registers them behind a client-capability gate.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.apps.config import UI_EXTENSION_ID
from mcp.client import advertise

import financial_planner.main as main_mod
from financial_planner.constants import APP_URI, HOST_MODES, HOST_PROFILES
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore


def _is_app_only(tool: Any) -> bool:
    meta = tool.meta if isinstance(tool.meta, dict) else {}
    ui_meta = meta.get("ui") if isinstance(meta.get("ui"), dict) else {}
    return ui_meta.get("visibility") == ["app"]


async def test_default_host_mode_still_registers_app_only_tools_and_ui_resource(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    tools = await mcp.list_tools()
    names = {t.name for t in tools if _is_app_only(t)}
    assert {"app_store_credential", "app_get_dashboard_state", "app_add_institution"} <= names
    resources = await mcp.list_resources()
    assert any(str(r.uri) == "ui://financial-planner/dashboard.html" for r in resources)
    dashboard_tool = next(t for t in tools if t.name == "open_financial_dashboard")
    assert dashboard_tool.meta is not None
    assert "ui" in dashboard_tool.meta


async def test_claude_code_host_mode_lists_no_app_only_tools_or_ui_resource(tmp_path: Path) -> None:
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
    # Unrenderable MCP App resource and Antigravity entrypoint metadata are omitted.
    assert await claude_mcp.list_resources() == []
    dashboard_tool = next(t for t in claude_tools if t.name == "open_financial_dashboard")
    assert dashboard_tool.meta is None
    assert "needs Antigravity or the Claude Desktop extension" in (dashboard_tool.description or "")


@pytest.mark.parametrize("host_mode", sorted(HOST_MODES))
async def test_demo_and_live_modes_register_identical_tools_and_resources(
    tmp_path: Path, host_mode: str
) -> None:
    """Demo and live servers expose the exact same tool names and resource URIs for every host mode."""
    demo_mcp, _ = create_server(
        data_dir=tmp_path / "demo", demo=True, secret_store=MemorySecretStore(), host_mode=host_mode
    )
    live_mcp, _ = create_server(
        data_dir=tmp_path / "live", demo=False, secret_store=MemorySecretStore(), host_mode=host_mode
    )
    assert {t.name for t in await demo_mcp.list_tools()} == {t.name for t in await live_mcp.list_tools()}
    assert {str(r.uri) for r in await demo_mcp.list_resources()} == {
        str(r.uri) for r in await live_mcp.list_resources()
    }


async def test_claude_code_host_mode_rejects_valid_calls_to_app_only_tools(tmp_path: Path) -> None:
    secrets = MemorySecretStore()
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=secrets, host_mode="claude-code")
    # Use the real parameter signature so this test would fail if app_store_credential were registered.
    with pytest.raises(Exception, match=r"(?i)unknown tool.*app_store_credential"):
        await mcp.call_tool(
            "app_store_credential",
            {"connector_id": "ibkr_us", "field": "token", "value": "synthetic-secret"},
        )
    assert secrets.get_secret("ibkr_us", "token") is None
    with pytest.raises(Exception, match=r"(?i)unknown tool.*app_get_dashboard_state"):
        await mcp.call_tool("app_get_dashboard_state", {"tab": "overview"})


async def test_claude_code_host_mode_keeps_dashboard_entrypoint_with_truthful_copy_and_bounded_accounts(
    tmp_path: Path,
) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore(), host_mode="claude-code")
    result = await mcp.call_tool("open_financial_dashboard", {})
    assert result.structured_content is not None
    assert result.structured_content["data_mode"] == "demo"
    text_summary = " ".join(getattr(block, "text", "") for block in result.content)
    assert "opened on tab" not in text_summary
    assert "needs Antigravity or the Claude Desktop extension" in text_summary

    # Add >25 holdings to a demo broker account to prove tab="accounts" stays bounded in claude-code mode.
    accounts = runtime.repo.list_accounts(active_only=True)
    broker_acct = next(a for a in accounts if a["account_type"] in {"brokerage", "ira", "roth_ira", "401k"})
    for idx in range(30):
        ticker = f"SYN{idx:02d}"
        runtime.repo.upsert_holding(
            {
                "account_id": broker_acct["id"],
                "as_of_date": "2099-01-01",
                "ticker": ticker,
                "normalized_ticker": ticker,
                "name": f"Synthetic Holding {idx}",
                "asset_category": "US Equity",
                "quantity": 1.0,
                "cost_basis_local": 90.0,
                "market_price_local": 100.0,
                "market_value_local": 100.0,
                "market_value_usd": 100.0,
                "market_value_eur": 92.0,
                "currency": "USD",
            }
        )
    accounts_res = await mcp.call_tool("open_financial_dashboard", {"tab": "accounts"})
    assert accounts_res.structured_content is not None
    brokers = accounts_res.structured_content["accounts_overview"]["broker_institutions"]
    retirement = accounts_res.structured_content["accounts_overview"]["retirement_institutions"]
    acct_payload = next(
        acct
        for inst in (*brokers, *retirement)
        for acct in inst["accounts"]
        if acct["id"] == broker_acct["id"]
    )
    assert len(acct_payload["holdings"]) == 25
    assert acct_payload["holdings_truncated"] is True


def test_unknown_host_mode_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="host_mode"):
        create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore(), host_mode="cursor")


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], "antigravity"),
        (["--host-mode", "antigravity"], "antigravity"),
        (["--host-mode", "claude-code"], "claude-code"),
        (["--host-mode", "claude-desktop"], "claude-desktop"),
    ],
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
    with pytest.raises(SystemExit) as exc_info:
        main_mod.cli(["--host-mode", "cursor"])
    assert exc_info.value.code == 2


# ── Claude Desktop extension (`claude-desktop`) ─────────────────────────────


def _desktop_server(tmp_path: Path, secrets: MemorySecretStore | None = None) -> Any:
    mcp, _ = create_server(
        data_dir=tmp_path, demo=True, secret_store=secrets or MemorySecretStore(), host_mode="claude-desktop"
    )
    return mcp


def _ui_client(mcp: Any) -> Client[Any]:
    """MCP client declaring the MCP Apps extension exactly as Claude Desktop does."""
    return Client(mcp, extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": ["text/html;profile=mcp-app"]})])


def test_every_host_mode_has_exactly_one_profile() -> None:
    assert HOST_MODES == set(HOST_PROFILES) == {"antigravity", "claude-code", "claude-desktop"}


async def test_claude_desktop_ui_client_gets_full_app_parity_and_side_panel_preference(tmp_path: Path) -> None:
    antigravity, _ = create_server(data_dir=tmp_path / "a", demo=True, secret_store=MemorySecretStore())
    async with _ui_client(_desktop_server(tmp_path / "b")) as client:
        assert {t.name for t in await client.list_tools()} == {t.name for t in await antigravity.list_tools()}
        contents = await client.read_resource(APP_URI)
        state = await client.call_tool("app_get_dashboard_state", {"tab": "overview"})
    assert contents[0].mime_type == "text/html;profile=mcp-app"
    assert contents[0].meta["ui"]["preferredDisplayMode"] == "fullscreen"
    assert "net_worth" in state.structured_content


async def test_claude_desktop_hides_and_rejects_app_tools_without_ui_capability(tmp_path: Path) -> None:
    secrets = MemorySecretStore()
    async with Client(_desktop_server(tmp_path, secrets)) as client:
        names = {t.name for t in await client.list_tools()}
        assert "open_financial_dashboard" in names
        assert not [n for n in names if n.startswith("app_")]
        with pytest.raises(Exception, match=r"app_store_credential.*MCP Apps"):
            await client.call_tool(
                "app_store_credential",
                {"connector_id": "ibkr_us", "field": "token", "value": "synthetic-secret"},
            )
        # Model-facing tools keep working for text-only clients.
        assert (await client.call_tool("get_net_worth_summary", {})).content
    assert secrets.get_secret("ibkr_us", "token") is None


async def test_antigravity_does_not_require_ui_capability(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    async with Client(mcp) as client:
        assert "app_store_credential" in {t.name for t in await client.list_tools()}
        contents = await client.read_resource(APP_URI)
    assert "preferredDisplayMode" not in ((contents[0].meta or {}).get("ui") or {})


@pytest.mark.parametrize("tab", ["overview", "accounts", "planning", "connections"])
async def test_claude_desktop_dashboard_result_is_lean(tmp_path: Path, tab: str) -> None:
    result = await _desktop_server(tmp_path).call_tool("open_financial_dashboard", {"tab": tab})
    data = result.structured_content
    assert data is not None
    assert set(data) == {
        "lean", "active_tab", "currency", "data_mode", "server_api_version", "plugin_version", "summary", "totals",
        "fx_usd_per_eur", "fx_rates_usd",
    }
    assert data["lean"] is True
    assert data["active_tab"] == tab
    # Claude shows the model `structuredContent` instead of the text block, so the summary must be in both.
    assert data["summary"] == result.content[0].text
    assert "Net Worth" in data["summary"]
    assert "Antigravity" not in data["summary"]
    assert len(json.dumps(data)) < 4096


async def test_claude_desktop_tool_copy_never_mentions_antigravity(tmp_path: Path) -> None:
    tools = await _desktop_server(tmp_path).list_tools()
    dashboard = next(t for t in tools if t.name == "open_financial_dashboard")
    assert dashboard.meta is not None
    assert dashboard.meta["ui"]["resourceUri"] == APP_URI
    assert "Antigravity" not in (dashboard.description or "")


@pytest.mark.parametrize(
    ("host_mode", "expected"),
    [("claude-desktop", ".mcpb"), ("claude-code", "claude plugin update"), ("antigravity", "Antigravity Marketplace")],
)
async def test_managed_install_refuses_self_update_with_host_specific_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_mode: str, expected: str
) -> None:
    """An unpacked extension or marketplace folder is never rewritten; the reply says how to update instead."""
    monkeypatch.setattr("financial_planner.updater.detect_install_mode", lambda _root: "marketplace_readonly")
    mcp, _ = create_server(data_dir=tmp_path, secret_store=MemorySecretStore(), host_mode=host_mode)
    result = await mcp.call_tool("update_plugin", {"confirm": True})
    assert result.structured_content["status"] == "managed_by_marketplace"
    assert expected in result.content[0].text
    assert host_mode == "antigravity" or "Antigravity" not in result.content[0].text
