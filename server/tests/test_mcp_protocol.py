"""MCP protocol, isolated Demo Mode & Antigravity MCP App compliance tests."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from financial_planner.main import APP_URI, UI_DIST_HTML, create_server
from financial_planner.secrets import MemorySecretStore


async def test_mcp_server_exposes_dashboard_resource_and_entrypoint_tool(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}

    assert "open_financial_dashboard" in by_name
    dash_tool = by_name["open_financial_dashboard"]
    assert dash_tool.meta is not None
    assert dash_tool.meta["ui"]["resourceUri"] == APP_URI
    entrypoints = dash_tool.meta["com.google.antigravity/ui"]["entrypoints"]
    assert {e["type"] for e in entrypoints} == {"aux_pane", "global"}

    for app_tool_name in ("app_get_dashboard_state", "app_store_credential", "app_add_gdrive_folder"):
        assert app_tool_name in by_name
        assert by_name[app_tool_name].meta == {"ui": {"visibility": ["app"]}}

    # Invoke open_financial_dashboard with empty {} and confirm concise text summary + structured content
    result = await mcp.call_tool("open_financial_dashboard", {})
    assert result.content and len(result.content[0].text) < 600
    assert result.structured_content is not None
    assert result.structured_content["data_mode"] == "demo"

    resources = await mcp.list_resources()
    ui_res = next((r for r in resources if str(r.uri) == APP_URI), None)
    assert ui_res is not None
    assert ui_res.mime_type == "text/html;profile=mcp-app"


async def test_load_demo_data_never_wipes_live_ledger_or_profile(tmp_path: Path) -> None:
    secrets = MemorySecretStore()
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=secrets)

    # Seed a real live account & Drive folder into live ledger.db + profile.yaml
    runtime.live_repo.upsert_institution({"id": "real_bank", "name": "Real Bank", "connector_type": "manual", "country_group": "US"})
    runtime.live_repo.upsert_account({"id": "real_acct", "institution_id": "real_bank", "name": "Real Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 12345.0})
    await mcp.call_tool("app_add_gdrive_folder", {"folder_url_or_id": "1REALFOLDERID12345", "label": "Real Docs"})

    # Now invoke load_demo_data -> MUST switch to isolated demo_ledger.db and leave live data intact!
    demo_res = await mcp.call_tool("load_demo_data", {"reset": True})
    assert demo_res.structured_content["data_mode"] == "demo"
    assert demo_res.structured_content["live_ledger_untouched"] is True
    assert runtime.demo is True

    # Live DB and live profile.yaml MUST still contain real_acct and 1REALFOLDERID12345 (and NO demo folders!)
    live_accounts = {a["id"] for a in runtime.live_repo.list_accounts()}
    assert "real_acct" in live_accounts
    assert [f.folder_id for f in runtime.live_profile.gdrive_folders] == ["1REALFOLDERID12345"]

    # Switching back to live restores real account seamlessly
    await mcp.call_tool("switch_data_mode", {"mode": "live"})
    assert runtime.demo is False
    assert "real_acct" in {a["id"] for a in runtime.repo.list_accounts()}


async def test_app_tool_validation_rejects_bad_inputs(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())

    with pytest.raises(Exception):
        await mcp.call_tool("app_save_profile_settings", {"section": "general", "payload": {"tax_residency_pack": "INVALID"}})

    with pytest.raises(Exception):
        await mcp.call_tool(
            "app_add_institution",
            {"payload": {"id": "bad_inst", "name": "Bad", "connector_type": "ibkr_flex", "portal_url": "javascript:alert(1)"}},
        )


def test_singlefile_ui_bundle_is_csp_compliant_when_built() -> None:
    if not UI_DIST_HTML.is_file():
        return
    html = UI_DIST_HTML.read_text(encoding="utf-8")
    assert len(html.encode("utf-8")) < 2 * 1024 * 1024, "Single-file bundle should stay under 2 MiB"
    assert not re.search(r'<script[^>]+src=["\']https?://', html, re.IGNORECASE), "External CDN script violates CSP"
    assert not re.search(r'<link[^>]+href=["\']https?://', html, re.IGNORECASE), "External CDN stylesheet violates CSP"
