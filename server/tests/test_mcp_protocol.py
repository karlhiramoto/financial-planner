"""MCP protocol, isolated Demo Mode & Antigravity MCP App compliance tests."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from financial_planner.main import APP_URI, UI_DIST_HTML, create_server, default_data_dir, resolve_data_dir_arg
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


async def test_phase2_analyst_tool_and_dashboard_state(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    perf_res = await mcp.call_tool(
        "analyze_portfolio_performance",
        {"timeframe": "1Y", "benchmarks": ["^GSPC", "60/40"], "currency": "USD"},
    )
    assert perf_res.structured_content["timeframe"] == "1Y"
    assert perf_res.structured_content["metrics"]["twr_pct"] is not None

    state_res = await mcp.call_tool(
        "app_get_dashboard_state",
        {"tab": "analyst", "currency": "EUR", "filters": {"timeframe": "3Y", "benchmarks": ["^GSPC", "^NDX"]}},
    )
    assert state_res.structured_content["analyst"]["currency"] == "EUR"
    assert state_res.structured_content["analyst"]["timeframe"] == "3Y"

    dash_res = await mcp.call_tool("open_financial_dashboard", {"tab": "analyst", "currency": "USD"})
    assert "analyst" in dash_res.structured_content


def test_resolve_data_dir_arg_guards_against_empty_plugin_data() -> None:
    expected = default_data_dir()
    assert resolve_data_dir_arg(None) == expected
    assert resolve_data_dir_arg("") == expected
    assert resolve_data_dir_arg("   ") == expected
    assert resolve_data_dir_arg(".") == expected
    assert resolve_data_dir_arg("${PLUGIN_DATA}") == expected
    repo_server_dir = Path(__file__).resolve().parents[1]
    assert resolve_data_dir_arg(repo_server_dir) == expected


async def test_institution_config_url_validation_and_credentials_readiness(tmp_path: Path) -> None:
    secrets = MemorySecretStore()
    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=secrets)

    # Spoofed localhost MCP URL MUST be rejected
    with pytest.raises(Exception):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "id": "bad_mcp",
                    "name": "Bad MCP",
                    "connector_type": "schwab_mcp",
                    "config": {"mcp_url": "http://localhost.attacker.com/mcp"},
                }
            },
        )

    # ibkr_flex without query_id reports has_credentials=False even when token exists (S12)
    await mcp.call_tool(
        "app_add_institution",
        {"payload": {"id": "ibkr_no_q", "name": "IBKR Missing Q", "connector_type": "ibkr_flex", "country_group": "US"}},
    )
    secrets.set_secret("ibkr_no_q", "token", "tok123")
    status = await mcp.call_tool("get_connections_status", {})
    inst = next(i for i in status.structured_content["institutions"] if i["id"] == "ibkr_no_q")
    assert inst["has_credentials"] is False


def _make_minimal_pdf_bytes(lines: list[str]) -> bytes:
    """Build a valid single-page PDF 1.4 document with Helvetica text for offline registry E2E testing."""
    stream_lines = ["BT", "/F1 11 Tf", "50 760 Td", "15 TL"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream_lines.append(f"({escaped}) Tj" if idx == 0 else f"T* ({escaped}) Tj")
    stream_lines.append("ET")
    stream_bytes = "\n".join(stream_lines).encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        ),
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(buf)


async def test_phase3_tax_tools_dashboard_state_and_pdf_ingestion(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    # 1. analyze_tax_loss_harvesting MCP tool
    tlh_res = await mcp.call_tool(
        "analyze_tax_loss_harvesting",
        {"min_loss_usd": 500.0, "min_loss_pct": 5.0, "tax_residency_pack": "US_ES"},
    )
    tlh = tlh_res.structured_content
    assert tlh["tax_residency_pack"] == "US_ES"
    assert tlh["summary"]["clean_harvestable_count"] == 1
    assert tlh["summary"]["wash_sale_blocked_count"] == 1
    by_ticker = {o["ticker"]: o for o in tlh["opportunities"]}
    assert by_ticker["VNQ"]["status"] == "ready"
    assert by_ticker["BND"]["status"] == "wash_sale_blocked"
    assert by_ticker["BND"]["wash_sale_risk"] is True
    assert by_ticker["BND"]["regla_antiaplicacion_risk"] is True

    # 2. Ingest a real 1099-DIV PDF + an unrecognized PDF via ingest_documents -> registry.py dispatch
    tax_pdf = runtime.imports_dir / "2026_Demo_1099-DIV.pdf"
    tax_pdf.write_bytes(
        _make_minimal_pdf_bytes(
            [
                "Form 1099-DIV Dividends and Distributions",
                "Tax Year: 2026",
                "Payer Name: Synthetic Clearing Corp",
                "Box 1a Total ordinary dividends: $1,250.00",
                "Box 1b Qualified dividends: $1,050.00",
            ]
        )
    )
    novel_pdf = runtime.imports_dir / "unrecognized_notice.pdf"
    novel_pdf.write_bytes(_make_minimal_pdf_bytes(["General Account Notice", "No tax or mortgage figures."]))

    ingest_res = await mcp.call_tool(
        "ingest_documents",
        {
            "source": "gdrive",
            "manifest": [
                {
                    "file_id": "DRIVE_1099_DIV_2026",
                    "filename": tax_pdf.name,
                    "mime_type": "application/pdf",
                    "local_path": str(tax_pdf),
                    "parser_hint": "auto",
                },
                {
                    "file_id": "DRIVE_NOVEL_PDF",
                    "filename": novel_pdf.name,
                    "mime_type": "application/pdf",
                    "local_path": str(novel_pdf),
                    "parser_hint": "auto",
                },
            ],
        },
    )
    assert ingest_res.structured_content["parsed"] == 1
    assert ingest_res.structured_content["needs_review_count"] == 1
    assert ingest_res.structured_content["errors"] == []

    # 3. simulate_tax_plan MCP tool reflects the ingested 1099-DIV PDF and Roth conversion ladder
    plan_res = await mcp.call_tool(
        "simulate_tax_plan",
        {"tax_year": 2026, "roth_conversion_usd": 25000.0, "gain_harvest_target_usd": 10000.0},
    )
    plan = plan_res.structured_content
    assert plan["tax_year"] == 2026
    assert plan["roth_conversion_plan"]["requested_conversion_usd"] == pytest.approx(25000.0)
    assert len(plan["roth_conversion_plan"]["projected_annual_schedule"]) >= 1
    forms = plan["ytd_summary"]["ingested_tax_forms"]
    assert len(forms) == 1
    assert forms[0]["form_type"] == "1099-DIV"
    assert forms[0]["totals"]["ordinary_dividends_usd"] == pytest.approx(1250.0)

    # 4. app_get_dashboard_state(tab="tax") forwards all tax filters cleanly
    state_res = await mcp.call_tool(
        "app_get_dashboard_state",
        {
            "tab": "tax",
            "currency": "EUR",
            "filters": {
                "min_loss_usd": 500.0,
                "min_loss_pct": 5.0,
                "tax_residency_pack": "US",
                "roth_conversion_usd": 20000.0,
                "gain_harvest_target_usd": 5000.0,
            },
        },
    )
    state = state_res.structured_content
    assert state["currency"] == "EUR"
    assert state["tlh"]["tax_residency_pack"] == "US"
    assert state["tax_plan"]["tax_residency_pack"] == "US"
    assert state["tax_plan"]["roth_conversion_plan"]["requested_conversion_usd"] == pytest.approx(20000.0)

    # 5. open_financial_dashboard(tab="tax") returns both tlh and tax_plan
    dash_res = await mcp.call_tool("open_financial_dashboard", {"tab": "tax", "currency": "USD"})
    assert "tlh" in dash_res.structured_content
    assert "tax_plan" in dash_res.structured_content


async def test_phase3_tax_tools_and_dashboard_reject_invalid_inputs(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    for bad_tlh_args in (
        {"min_loss_usd": -500.0},
        {"min_loss_pct": -1.0},
        {"min_loss_pct": 105.0},
        {"min_loss_usd": float("nan")},
        {"tax_residency_pack": "INVALID"},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("analyze_tax_loss_harvesting", bad_tlh_args)

    for bad_plan_args in (
        {"tax_year": -5},
        {"tax_year": 99999},
        {"roth_conversion_usd": -25000.0},
        {"gain_harvest_target_usd": -10000.0},
        {"roth_conversion_usd": float("inf")},
        {"tax_residency_pack": "BAD_PACK"},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("simulate_tax_plan", bad_plan_args)

    for bad_filters in (
        {"min_loss_usd": -100},
        {"min_loss_pct": 120},
        {"roth_conversion_usd": -500},
        {"gain_harvest_target_usd": -1},
        {"tax_year": 1800},
        {"tax_year": "not-a-year"},
        {"tax_residency_pack": "BOGUS"},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("app_get_dashboard_state", {"tab": "tax", "filters": bad_filters})


async def test_phase4_banking_connectors_spending_tool_and_dashboard_state(tmp_path: Path) -> None:
    secrets = MemorySecretStore()
    mcp, runtime = create_server(data_dir=tmp_path, demo=True, secret_store=secrets)

    # 1. All Phase 4 banking connectors registered on orchestrator
    registered = set(runtime.orchestrator.connectors.keys())
    assert {"enable_banking", "simplefin", "teller"} <= registered

    # 2. _credentials_present matches check_health() for enable_banking, simplefin, teller
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "id": "eb_es",
                "name": "Enable Banking ES",
                "connector_type": "enable_banking",
                "country_group": "ES",
                "config": {"application_id": "app-uuid-1"},
            }
        },
    )
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "id": "sf_us",
                "name": "SimpleFIN US",
                "connector_type": "simplefin",
                "country_group": "US",
            }
        },
    )
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "id": "tl_us",
                "name": "Teller US",
                "connector_type": "teller",
                "country_group": "US",
            }
        },
    )

    # Partial creds -> False
    secrets.set_secret("eb_es", "private_key_pem", "synthetic-pem-placeholder")
    secrets.set_secret("tl_us", "access_token", "tok")
    secrets.set_secret("tl_us", "cert_pem", "cert")
    st1 = await mcp.call_tool("get_connections_status", {})
    by_id1 = {i["id"]: i for i in st1.structured_content["institutions"]}
    assert by_id1["eb_es"]["has_credentials"] is False  # Missing session_id
    assert by_id1["sf_us"]["has_credentials"] is False
    assert by_id1["tl_us"]["has_credentials"] is False  # Missing key_pem

    # Complete creds -> True
    secrets.set_secret("eb_es", "session_id", "sess-123")
    secrets.set_secret("sf_us", "setup_token", "c2V0dXA=")
    secrets.set_secret("tl_us", "key_pem", "key")
    st2 = await mcp.call_tool("get_connections_status", {})
    by_id2 = {i["id"]: i for i in st2.structured_content["institutions"]}
    assert by_id2["eb_es"]["has_credentials"] is True
    assert by_id2["sf_us"]["has_credentials"] is True
    assert by_id2["tl_us"]["has_credentials"] is True

    # 3. analyze_spending MCP tool (respects transaction_limit=25 cap)
    sp_res = await mcp.call_tool("analyze_spending", {"currency": "USD", "include_pending": False})
    sp = sp_res.structured_content
    assert sp["display_currency"] == "USD"
    assert sp["summary"]["total_spend_usd"] > 0.0
    assert sp["summary"]["internal_transfers_excluded_count"] >= 2
    assert len(sp["transactions"]) <= 25
    assert "advisory_disclaimer" in sp

    # 4. app_get_dashboard_state(tab="spending") translates window & forwards include_pending
    state_res = await mcp.call_tool(
        "app_get_dashboard_state",
        {"tab": "spending", "currency": "EUR", "filters": {"window": "6M", "include_pending": True}},
    )
    state_sp = state_res.structured_content["spending"]
    assert state_sp["display_currency"] == "EUR"
    assert state_sp["include_pending"] is True

    # 5. open_financial_dashboard(tab="spending") includes spending payload
    dash_res = await mcp.call_tool("open_financial_dashboard", {"tab": "spending", "currency": "USD"})
    assert "spending" in dash_res.structured_content

    # 6. Validation errors rejected cleanly
    with pytest.raises(Exception):
        await mcp.call_tool("app_get_dashboard_state", {"tab": "spending", "filters": {"window": "INVALID"}})
    with pytest.raises(Exception):
        await mcp.call_tool("analyze_spending", {"currency": "GBP"})
    with pytest.raises(Exception):
        await mcp.call_tool("app_update_category_rule", {"pattern": "[unclosed", "category": "Groceries"})
    with pytest.raises(Exception):
        await mcp.call_tool("app_update_category_rule", {"pattern": "a" * 201, "category": "Groceries"})
    for forbidden_tx_type in ("buy", "sell", "dividend", "interest", "pending", "invalid"):
        with pytest.raises(Exception):
            await mcp.call_tool(
                "app_update_category_rule",
                {"pattern": "Demo", "category": "Groceries", "tx_type": forbidden_tx_type},
            )
    valid_rule = await mcp.call_tool(
        "app_update_category_rule",
        {"pattern": "Demo Transfer", "category": "Transfer", "tx_type": "transfer"},
    )
    assert valid_rule.structured_content["status"] == "saved"





