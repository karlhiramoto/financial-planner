"""MCP protocol, isolated Demo Mode & Antigravity MCP App compliance tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
import json
import re
import threading
from pathlib import Path

import httpx
import pytest

import financial_planner.main as main_mod
import financial_planner.pending_auth as pending_auth_mod
import financial_planner.runtime as runtime_mod
from factories import build_minimal_pdf, generate_ephemeral_rsa_keypair

from financial_planner.connectors.enable_banking import EnableBankingConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import DEMO_SEED_VERSION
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
        {"timeframe": "1Y", "benchmarks": ["^GSPC", "60/40"], "currency": "USD", "primary_benchmark": "60/40"},
    )
    assert perf_res.structured_content["timeframe"] == "1Y"
    assert perf_res.structured_content["primary_benchmark"] == "60/40"
    assert perf_res.structured_content["rolling_benchmark"] == "60/40"
    assert perf_res.structured_content["metrics"]["twr_pct"] is not None

    # Direct MCP tool enforces the same adversarial bounds, strict numeric types, C1/BiDi control chars, and reserved-key checks
    for bad_direct in (
        {"risk_free_rate": True},
        {"risk_free_rate": False},
        {"benchmarks": ["^GSPC"] * 13},
        {"benchmarks": ["date"]},
        {"benchmarks": ["bad\x00sym"]},
        {"benchmarks": ["csi\x9bsym"]},
        {"benchmarks": ["bidi\u202esym"]},
        {"primary_benchmark": "Portfolio"},
        {"primary_benchmark": "line\u2028sep"},
        {"custom_benchmark": {"VT": True}},
        {"custom_benchmark": {"drawdown_pct": 1.0}},
        {"custom_benchmark": {"bidi\u2066sym": 1.0}},
        {"custom_benchmark": {f"S{i}": 1.0 for i in range(11)}},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("analyze_portfolio_performance", bad_direct)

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
        build_minimal_pdf(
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
    novel_pdf.write_bytes(build_minimal_pdf(["General Account Notice", "No tax or mortgage figures."]))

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
    assert len(forms) == 3  # 2 demo seed forms (1099-DIV, 1098) + 1 test-ingested 2026 1099-DIV
    test_form = next(f for f in forms if f["filename"] == tax_pdf.name)
    assert test_form["form_type"] == "1099-DIV"
    assert test_form["totals"]["ordinary_dividends_usd"] == pytest.approx(1250.0)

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
        await mcp.call_tool("analyze_spending", {"currency": "CAD"})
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


async def test_phase5_real_estate_planning_tools_dashboard_and_owner_pdf_ingestion(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    # 1. get_real_estate_summary separates Primary Residence from Rentals
    re_res = await mcp.call_tool("get_real_estate_summary", {"currency": "USD"})
    re_data = re_res.structured_content
    assert re_data["summary"]["primary_residence_count"] == 1
    assert re_data["summary"]["rental_count"] == 2
    assert re_data["primary_residences"][0]["excluded_from_rental_noi"] is True
    assert re_data["summary"]["rental_annual_noi_usd"] > 0.0

    # 2. simulate_working_years_plan
    acc_res = await mcp.call_tool(
        "simulate_working_years_plan",
        {"monthly_surplus_usd": 4000.0, "horizon_years": 10, "extra_mortgage_usd": 500.0},
    )
    acc = acc_res.structured_content
    assert sum(step["monthly_usd"] for step in acc["waterfall"]) == pytest.approx(4000.0, abs=0.05)
    assert len(acc["trajectory"]) == 11
    assert "advisory_disclaimer" in acc

    # 3. simulate_retirement_drawdown (seeded reproducibility + stress tests + mortgage payoffs)
    dd_args = {
        "retirement_age": 55,
        "life_expectancy": 92,
        "annual_spend_usd": 45000.0,
        "annual_spend_eur": 42000.0,
        "strategy": "guardrails",
        "runs": 500,
        "seed": 42,
        "fx_stress_pct": 10.0,
    }
    dd1 = (await mcp.call_tool("simulate_retirement_drawdown", dd_args)).structured_content
    dd2 = (await mcp.call_tool("simulate_retirement_drawdown", dd_args)).structured_content
    assert dd1["summary"]["success_probability_pct"] == dd2["summary"]["success_probability_pct"]
    assert dd1["summary"]["median_ending_balance_usd"] == dd2["summary"]["median_ending_balance_usd"]
    assert len(dd1["historical_stress"]) == 4
    assert len(dd1["summary"]["mortgage_payoff_events"]) >= 1

    # Omitting annual_spend / life_expectancy defaults to profile.planning_assumptions (matches dashboard)
    dd_default = (await mcp.call_tool("simulate_retirement_drawdown", {"runs": 200, "seed": 42})).structured_content
    assert dd_default["inputs"]["annual_spend"] == pytest.approx(runtime.profile.planning_assumptions.annual_spend)
    assert dd_default["inputs"]["annual_spend_currency"] == runtime.profile.planning_assumptions.annual_spend_currency
    assert dd_default["inputs"]["life_expectancy"] == runtime.profile.planning_assumptions.life_expectancy

    # 4. app_get_dashboard_state for real_estate and planning + open_financial_dashboard
    re_state = (await mcp.call_tool("app_get_dashboard_state", {"tab": "real_estate", "currency": "EUR"})).structured_content
    assert re_state["real_estate"]["display_currency"] == "EUR"

    plan_state = (
        await mcp.call_tool(
            "app_get_dashboard_state",
            {
                "tab": "planning",
                "currency": "EUR",
                "filters": {
                    "monthly_surplus_usd": 5000,
                    "horizon_years": 12,
                    "extra_mortgage_usd": 300,
                    "retirement_age": 58,
                    "life_expectancy": 90,
                    "annual_spend_usd": 40000,
                    "annual_spend_eur": 35000,
                    "strategy": "vpw",
                    "runs": 500,
                    "fx_stress_pct": -10,
                },
            },
        )
    ).structured_content
    assert plan_state["accumulation"]["summary"]["monthly_surplus_usd"] == pytest.approx(5000.0)
    assert plan_state["drawdown"]["inputs"]["strategy"] == "vpw"
    assert plan_state["drawdown"]["inputs"]["retirement_age"] == 58

    dash_re = (await mcp.call_tool("open_financial_dashboard", {"tab": "real_estate"})).structured_content
    assert "real_estate" in dash_re
    dash_pl = (await mcp.call_tool("open_financial_dashboard", {"tab": "planning"})).structured_content
    assert "accumulation" in dash_pl and "drawdown" in dash_pl

    # 5. AppFolio & Propertyware owner statement PDFs dispatch lazily through registry.py and persist to property_cashflows
    appfolio_pdf = runtime.imports_dir / "2025-08_AppFolio_Owner_Statement.pdf"
    appfolio_pdf.write_bytes(
        build_minimal_pdf(
            [
                "AppFolio Property Manager - Owner Statement",
                "Statement Period: 2025-08",
                "Property: Demo Sunbelt Single-Family Rental",
                "Beginning Reserve Balance: $500.00",
                "Rent Income: $2,000.00",
                "Management Fee: $200.00",
                "Repairs & Maintenance: $150.00",
                "Owner Draw: $1,650.00",
                "Ending Reserve Balance: $500.00",
            ]
        )
    )
    # Propertyware marker ("Portfolio Balance Summary" + "Owner Statement") MUST short-circuit to propertyware_pdf
    # before AppFolio runs on parser_hint="auto" (zero duplicate upserts!)
    propware_pdf = runtime.imports_dir / "2025-09_Portfolio_Owner_Statement.pdf"
    propware_pdf.write_bytes(
        build_minimal_pdf(
            [
                "Owner Statement - Portfolio Balance Summary",
                "Statement Period: 2025-09",
                "Property: Demo Sunbelt Single-Family Rental",
                "Beginning Reserve Balance: $500.00",
                "Gross Rent: $2,100.00",
                "Management Fee: $210.00",
                "Repairs & Maintenance: $90.00",
                "Owner Draw: $1,800.00",
                "Ending Reserve Balance: $500.00",
            ]
        )
    )
    ing_res = await mcp.call_tool(
        "ingest_documents",
        {
            "source": "gdrive",
            "manifest": [
                {
                    "file_id": "DRIVE_APPFOLIO_2025_08",
                    "filename": appfolio_pdf.name,
                    "mime_type": "application/pdf",
                    "local_path": str(appfolio_pdf),
                    "parser_hint": "auto",
                    "property_id": "demo_us_rental_1",
                },
                {
                    "file_id": "DRIVE_PROPWARE_2025_09",
                    "filename": propware_pdf.name,
                    "mime_type": "application/pdf",
                    "local_path": str(propware_pdf),
                    "parser_hint": "auto",
                    "property_id": "demo_us_rental_1",
                },
            ],
        },
    )
    assert ing_res.structured_content["parsed"] == 2
    assert ing_res.structured_content["errors"] == []
    docs = {d["external_id"]: d for d in runtime.repo.list_ingested_documents(limit=20)}
    assert docs["DRIVE_APPFOLIO_2025_08"]["parser_used"] == "appfolio_pdf"
    assert docs["DRIVE_APPFOLIO_2025_08"]["extracted_summary"]["persisted_to_cashflows"] is True
    assert docs["DRIVE_PROPWARE_2025_09"]["parser_used"] == "propertyware_pdf"
    assert docs["DRIVE_PROPWARE_2025_09"]["extracted_summary"]["persisted_to_cashflows"] is True

    # Verify zero duplicate upserts on 2025-09 (strictly 1 row) and total months_observed == 3 on demo_us_rental_1
    with runtime.repo.connect() as conn:
        sept_rows = conn.execute(
            "SELECT source FROM property_cashflows WHERE property_id = 'demo_us_rental_1' AND month = '2025-09'"
        ).fetchall()
    assert [r["source"] for r in sept_rows] == ["propertyware_pdf"]

    re_after_all = (
        await mcp.call_tool("get_real_estate_summary", {"property_id": "demo_us_rental_1", "period": "ALL"})
    ).structured_content
    assert re_after_all["rentals"][0]["months_observed"] == 5
    re_after_2025 = (
        await mcp.call_tool("get_real_estate_summary", {"property_id": "demo_us_rental_1", "period": "2025"})
    ).structured_content
    assert re_after_2025["rentals"][0]["months_observed"] == 2

    # 6. Invalid Phase 5 inputs rejected cleanly
    for bad_filters in (
        {"runs": 10},
        {"strategy": "bogus"},
        {"fx_stress_pct": 99},
        {"retirement_age": 95, "life_expectancy": 90},
        {"monthly_surplus_usd": -100},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("app_get_dashboard_state", {"tab": "planning", "filters": bad_filters})


async def test_demo_mode_auto_refreshes_outdated_seed_and_preserves_current_seed(tmp_path: Path) -> None:
    # Pre-populate a legacy Phase-1-like demo_ledger.db (user_version == 0, missing AGG benchmark)
    legacy_demo_repo = LedgerRepository(tmp_path / "demo_ledger.db")
    legacy_demo_repo.upsert_institution(
        {"id": "legacy_inst", "name": "Legacy Demo", "connector_type": "manual", "country_group": "US"}
    )
    legacy_demo_repo.upsert_account(
        {
            "id": "legacy_acct",
            "institution_id": "legacy_inst",
            "name": "Legacy Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 100.0,
        }
    )
    assert legacy_demo_repo.get_user_version() == 0
    assert legacy_demo_repo.list_available_benchmarks() == []

    # Also seed a live account in live ledger.db to verify zero cross-contamination
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    runtime.live_repo.upsert_institution(
        {"id": "live_bank", "name": "Live Bank", "connector_type": "manual", "country_group": "US"}
    )
    runtime.live_repo.upsert_account(
        {
            "id": "live_acct",
            "institution_id": "live_bank",
            "name": "Live Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 54321.0,
        }
    )

    # Switching to demo mode MUST detect user_version < DEMO_SEED_VERSION and auto-re-seed
    sw_res = await mcp.call_tool("switch_data_mode", {"mode": "demo"})
    assert sw_res.structured_content == {"status": "switched", "data_mode": "demo"}
    assert runtime.repo.get_user_version() == DEMO_SEED_VERSION
    assert "AGG" in runtime.repo.list_available_benchmarks()
    assert len(runtime.repo.list_benchmark_prices("^GSPC")) == 73
    assert [f.folder_id for f in runtime.profile.gdrive_folders] == ["DEMO_FOLDER_RENTALS"]
    assert "legacy_acct" not in {a["id"] for a in runtime.repo.list_accounts(active_only=False)}
    # Live ledger remains strictly untouched (user_version still 0 and live_acct intact)
    assert runtime.live_repo.get_user_version() == 0
    assert "live_acct" in {a["id"] for a in runtime.live_repo.list_accounts()}

    # User customizations on a current demo DB are preserved across live <-> demo toggles
    await mcp.call_tool("app_update_category_rule", {"pattern": "Demo Coffee", "category": "Dining"})
    await mcp.call_tool("app_remove_gdrive_folder", {"folder_id": "DEMO_FOLDER_RENTALS"})
    await mcp.call_tool("switch_data_mode", {"mode": "live"})
    await mcp.call_tool("switch_data_mode", {"mode": "demo"})
    with runtime.repo.connect() as conn:
        rule_row = conn.execute("SELECT category FROM category_rules WHERE pattern = 'Demo Coffee'").fetchone()
    assert rule_row is not None and rule_row["category"] == "Dining"
    assert runtime.profile.gdrive_folders == []

    # A fresh server attaching to the already-current demo_ledger.db initializes demo Drive defaults
    # without wiping persisted demo DB rows
    mcp2, runtime2 = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    await mcp2.call_tool("switch_data_mode", {"mode": "demo"})
    assert runtime2.repo.get_user_version() == DEMO_SEED_VERSION
    assert [f.folder_id for f in runtime2.profile.gdrive_folders] == ["DEMO_FOLDER_RENTALS"]
    with runtime2.repo.connect() as conn:
        rule_row2 = conn.execute("SELECT category FROM category_rules WHERE pattern = 'Demo Coffee'").fetchone()
    assert rule_row2 is not None and rule_row2["category"] == "Dining"

    # Repository user_version validation and clear_all_data reset
    with pytest.raises(ValueError):
        runtime2.repo.set_user_version(-1)
    with pytest.raises(ValueError):
        runtime2.repo.set_user_version(2_147_483_648)
    with pytest.raises(ValueError):
        runtime2.repo.set_user_version("2")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        runtime2.repo.set_user_version(True)  # type: ignore[arg-type]

    # load_demo_data(reset=False) preserves customizations on current DB; reset=True wipes & restores defaults
    await mcp2.call_tool("app_remove_gdrive_folder", {"folder_id": "DEMO_FOLDER_RENTALS"})
    await mcp2.call_tool("load_demo_data", {"reset": False})
    with runtime2.repo.connect() as conn:
        preserved_rule = conn.execute("SELECT category FROM category_rules WHERE pattern = 'Demo Coffee'").fetchone()
    assert preserved_rule is not None and preserved_rule["category"] == "Dining"
    assert runtime2.profile.gdrive_folders == []

    await mcp2.call_tool("load_demo_data", {"reset": True})
    with runtime2.repo.connect() as conn:
        wiped_rule = conn.execute("SELECT category FROM category_rules WHERE pattern = 'Demo Coffee'").fetchone()
    assert wiped_rule is None
    assert [f.folder_id for f in runtime2.profile.gdrive_folders] == ["DEMO_FOLDER_RENTALS"]

    # Newer user_version (e.g. another build sharing ${PLUGIN_DATA}) is preserved on reset=False;
    # older user_version (< DEMO_SEED_VERSION) or empty accounts auto-re-seed cleanly
    await mcp2.call_tool("app_update_category_rule", {"pattern": "Newer Build Rule", "category": "Travel"})
    runtime2.repo.set_user_version(DEMO_SEED_VERSION + 1)
    mcp3, runtime3 = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    assert runtime3.repo.get_user_version() == DEMO_SEED_VERSION + 1
    with runtime3.repo.connect() as conn:
        newer_rule = conn.execute("SELECT category FROM category_rules WHERE pattern = 'Newer Build Rule'").fetchone()
    assert newer_rule is not None and newer_rule["category"] == "Travel"

    runtime3.repo.set_user_version(DEMO_SEED_VERSION - 1)
    mcp4, runtime4 = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    assert runtime4.repo.get_user_version() == DEMO_SEED_VERSION
    assert "AGG" in runtime4.repo.list_available_benchmarks()
    with runtime4.repo.connect() as conn:
        wiped_older = conn.execute("SELECT category FROM category_rules WHERE pattern = 'Newer Build Rule'").fetchone()
    assert wiped_older is None

    runtime4.repo.clear_all_data()
    assert runtime4.repo.get_user_version() == 0
    runtime4.repo.set_user_version(DEMO_SEED_VERSION)
    assert runtime4.repo.list_accounts(active_only=False) == []
    await mcp4.call_tool("load_demo_data", {"reset": False})
    assert len(runtime4.repo.list_accounts(active_only=False)) == 11
    assert runtime4.repo.get_user_version() == DEMO_SEED_VERSION


def test_demo_seed_immediate_transaction_rollback_and_concurrent_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Mid-seed failure after clear_all_data() rolls back both DB rows & user_version and leaves runtime untouched
    rb_dir = tmp_path / "rollback"
    _, rb_runtime = create_server(data_dir=rb_dir, demo=False, secret_store=MemorySecretStore())
    pre_repo = LedgerRepository(rb_dir / "demo_ledger.db")
    pre_repo.upsert_institution(
        {"id": "pre_inst", "name": "Preexisting", "connector_type": "manual", "country_group": "US"}
    )
    pre_repo.upsert_account(
        {
            "id": "pre_acct",
            "institution_id": "pre_inst",
            "name": "Preexisting Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 77.0,
        }
    )

    real_seed = runtime_mod.seed_demo_data

    def _failing_seed(repo: LedgerRepository, profile: object | None = None) -> dict[str, int]:
        with repo.immediate_transaction():
            repo.clear_all_data()
            repo.upsert_institution(
                {"id": "half_inst", "name": "Half", "connector_type": "manual", "country_group": "US"}
            )
            repo.set_user_version(DEMO_SEED_VERSION)
            raise RuntimeError("simulated mid-seed crash")

    monkeypatch.setattr(runtime_mod, "seed_demo_data", _failing_seed)
    with pytest.raises(RuntimeError, match="simulated mid-seed crash"):
        rb_runtime.activate_demo_mode(reset=False)
    monkeypatch.setattr(runtime_mod, "seed_demo_data", real_seed)

    assert rb_runtime.demo is False
    assert rb_runtime._demo_repo is None
    assert rb_runtime._demo_profile is None
    assert pre_repo.get_user_version() == 0
    assert {a["id"] for a in pre_repo.list_accounts(active_only=False)} == {"pre_acct"}

    # 2. Concurrent runtimes activating an outdated v1 demo_ledger.db serialize via BEGIN IMMEDIATE (exactly 1 seed)
    legacy_dir = tmp_path / "concurrent"
    # Initialize an existing v1 ${PLUGIN_DATA} directory (live profile + legacy demo_ledger.db)
    create_server(data_dir=legacy_dir, demo=False, secret_store=MemorySecretStore())
    legacy_repo = LedgerRepository(legacy_dir / "demo_ledger.db")
    legacy_repo.upsert_institution(
        {"id": "legacy_inst", "name": "Legacy", "connector_type": "manual", "country_group": "US"}
    )
    legacy_repo.upsert_account(
        {
            "id": "legacy_acct",
            "institution_id": "legacy_inst",
            "name": "Legacy Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 50.0,
        }
    )

    seed_counter_lock = threading.Lock()
    seed_calls = 0

    def _counting_seed(repo: LedgerRepository, profile: object | None = None) -> dict[str, int]:
        nonlocal seed_calls
        with seed_counter_lock:
            seed_calls += 1
        return real_seed(repo, profile)  # type: ignore[arg-type]

    monkeypatch.setattr(runtime_mod, "seed_demo_data", _counting_seed)

    runtimes = [create_server(data_dir=legacy_dir, demo=False, secret_store=MemorySecretStore())[1] for _ in range(4)]
    barrier = threading.Barrier(len(runtimes))

    def _activate_worker(idx: int) -> tuple[int, int, bool]:
        rt = runtimes[idx]
        barrier.wait(timeout=5.0)
        rt.activate_demo_mode(reset=False)
        acct_ids = {a["id"] for a in rt.repo.list_accounts(active_only=False)}
        return rt.repo.get_user_version(), len(acct_ids), "legacy_acct" not in acct_ids

    with ThreadPoolExecutor(max_workers=len(runtimes)) as pool:
        results = list(pool.map(_activate_worker, range(len(runtimes))))

    assert results == [(DEMO_SEED_VERSION, 11, True)] * len(runtimes)
    assert seed_calls == 1


async def test_institution_edit_delete_and_enable_banking_sca_mcp_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    priv_pem, _ = generate_ephemeral_rsa_keypair()

    captured_state: dict[str, str] = {}
    captured_auth_bodies: list[dict[str, object]] = []
    omit_session_valid_until = {"flag": False}

    def eb_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/aspsps":
            return httpx.Response(
                200,
                json={"aspsps": [{"name": "Openbank", "country": "ES", "maximum_consent_validity": 180 * 86400}]},
            )
        if request.method == "POST" and request.url.path == "/auth":
            body = json.loads(request.content.decode("utf-8"))
            captured_state["state"] = body["state"]
            captured_auth_bodies.append(body)
            return httpx.Response(200, json={"url": "https://tilasto.enablebanking.example/sca/ob"})
        if request.method == "POST" and request.url.path == "/sessions":
            payload: dict[str, object] = {
                "session_id": "sess-ob-live-1",
                "accounts": [
                    {"uid": "u1", "account_id": {"iban": "ES1800000000000000007296"}, "currency": "EUR", "cash_account_type": "CACC"}
                ],
            }
            if not omit_session_valid_until["flag"]:
                payload["access"] = {"valid_until": "2027-05-15T00:00:00Z"}
            return httpx.Response(200, json=payload)
        return httpx.Response(404)

    secrets = MemorySecretStore()
    eb_conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(eb_handler))
    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=secrets,
        connector_overrides=[eb_conn],
    )

    # 1. Invalid Enable Banking application_id, string booleans (S12), and control chars rejected
    with pytest.raises(Exception, match="unexpected characters"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "id": "openbank_es",
                    "name": "Openbank Spain",
                    "connector_type": "enable_banking",
                    "country_group": "ES",
                    "config": {"application_id": "app-uuid-123)"},
                }
            },
        )
    with pytest.raises(Exception, match="unexpected characters"):
        await mcp.call_tool(
            "app_store_credential",
            {"connector_id": "enable_banking", "field": "app_id", "value": "app-uuid-123)"},
        )
    with pytest.raises(Exception, match="boolean"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "id": "openbank_es",
                    "name": "Openbank",
                    "connector_type": "enable_banking",
                    "country_group": "ES",
                    "enabled": "false",
                }
            },
        )
    with pytest.raises(Exception, match="control characters"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "id": "openbank_es",
                    "name": "Openbank",
                    "connector_type": "enable_banking",
                    "country_group": "ES",
                    "config": {"aspsp_name": "Openbank\x07"},
                }
            },
        )

    # 2. Store shared Enable Banking credentials ONCE under slug 'enable_banking'
    await mcp.call_tool(
        "app_store_credential",
        {"connector_id": "enable_banking", "field": "private_key_pem", "value": priv_pem},
    )
    await mcp.call_tool(
        "app_store_credential",
        {"connector_id": "enable_banking", "field": "app_id", "value": "app-uuid-123"},
    )
    await mcp.call_tool(
        "app_store_credential",
        {"connector_id": "enable_banking", "field": "redirect_url", "value": "https://callback.example/"},
    )

    # 3. Create mode rejects EU & invalid ISO codes; legacy EU rows remain updatable (and S5 guards Enable Banking)
    with pytest.raises(Exception, match="Invalid country_group 'EU'"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "mode": "create",
                    "id": "rejected_eu",
                    "name": "Rejected EU",
                    "connector_type": "enable_banking",
                    "country_group": "EU",
                }
            },
        )
    with pytest.raises(Exception, match="Invalid country_group 'XX'"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "mode": "create",
                    "id": "rejected_xx",
                    "name": "Rejected XX",
                    "connector_type": "manual",
                    "country_group": "XX",
                }
            },
        )
    # Valid 2-letter ISO 3166-1 alpha-2 codes (e.g. 'de' -> 'DE') are accepted
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "mode": "create",
                "id": "demo_de_bank",
                "name": "Demo Germany Bank",
                "connector_type": "manual",
                "country_group": "de",
                "require_vpn_match": True,
            }
        },
    )
    de_row = runtime.repo.get_institution("demo_de_bank")
    assert de_row is not None and de_row["country_group"] == "DE"
    await mcp.call_tool("app_delete_institution", {"institution_id": "demo_de_bank"})

    # Verify legacy EU VPN pre-flight fallback works even when default profile omits EU from country_groups
    from financial_planner.connectors.base import IpCountryChecker, SyncOrchestrator
    from financial_planner.profile import UserProfile, resolve_expected_ip_countries

    default_profile = UserProfile()
    assert "EU" not in default_profile.country_groups
    assert "ES" in resolve_expected_ip_countries(default_profile.country_groups, "EU")

    class _StaticIpChecker(IpCountryChecker):
        def __init__(self, country: str) -> None:
            super().__init__()
            self._country = country

        async def detect_country(self) -> str | None:
            return self._country

    runtime.repo.upsert_institution(
        {
            "id": "legacy_eu_vpn_check",
            "name": "Legacy EU VPN Check",
            "connector_type": "enable_banking",
            "country_group": "EU",
            "require_vpn_match": True,
            "enabled": True,
        }
    )
    orch_es = SyncOrchestrator(runtime.repo, default_profile, ip_checker=_StaticIpChecker("ES"))
    res_es = await orch_es.run_sync(country="EU", force=True)
    assert all(r["status"] != "vpn_mismatch" for r in res_es["results"])
    orch_us = SyncOrchestrator(runtime.repo, default_profile, ip_checker=_StaticIpChecker("US"))
    res_us = await orch_us.run_sync(country="EU", force=True)
    assert any(r["institution_id"] == "legacy_eu_vpn_check" and r["status"] == "vpn_mismatch" for r in res_us["results"])
    await mcp.call_tool("app_delete_institution", {"institution_id": "legacy_eu_vpn_check"})

    # Seed a legacy EU row directly in SQLite to test S5 (EU must NOT be passed to Enable Banking as country code)
    # and verify mode="create" rejects duplicates (S8), mode="update" preserves legacy EU and merges server config (S7)
    runtime.repo.upsert_institution(
        {
            "id": "openbank_es",
            "name": "Openbank Draft",
            "connector_type": "enable_banking",
            "country_group": "EU",
            "require_vpn_match": True,
            "portal_url": "https://www.openbank.es",
            "config_json": json.dumps({"aspsp_name": "Openbank", "tx_lookback_days": 120}),
        }
    )
    with pytest.raises(Exception, match="already exists"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "mode": "create",
                    "id": "openbank_es",
                    "name": "Duplicate",
                    "connector_type": "enable_banking",
                    "country_group": "ES",
                }
            },
        )
    with pytest.raises(Exception, match="Cannot change connector_type"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "mode": "update",
                    "id": "openbank_es",
                    "name": "Openbank Spain",
                    "connector_type": "simplefin",
                    "country_group": "ES",
                }
            },
        )
    # Even when mode is omitted, changing connector_type of an existing row is rejected
    with pytest.raises(Exception, match="Cannot change connector_type"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "id": "openbank_es",
                    "name": "Openbank Spain",
                    "connector_type": "simplefin",
                    "country_group": "ES",
                }
            },
        )
    # sync_cadence_hours rejects booleans and string ints
    for bad_cadence in (True, "5", 0):
        with pytest.raises(Exception, match="sync_cadence_hours"):
            await mcp.call_tool(
                "app_add_institution",
                {
                    "payload": {
                        "mode": "update",
                        "id": "openbank_es",
                        "name": "Openbank Spain",
                        "connector_type": "enable_banking",
                        "country_group": "ES",
                        "sync_cadence_hours": bad_cadence,
                    }
                },
            )

    await mcp.call_tool("app_toggle_institution", {"institution_id": "openbank_es", "enabled": False})
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "mode": "update",
                "id": "openbank_es",
                "name": "Openbank Spain",
                "connector_type": "enable_banking",
                "country_group": "EU",
                "require_vpn_match": False,
                "portal_url": None,
                "config": {},  # Empty diff preserves existing aspsp_name & tx_lookback_days via server merge!
            }
        },
    )
    edited = runtime.repo.get_institution("openbank_es")
    assert edited is not None
    assert edited["name"] == "Openbank Spain"
    assert edited["enabled"] is False
    assert edited["portal_url"] is None
    assert edited["config"]["aspsp_name"] == "Openbank"
    assert edited["config"]["tx_lookback_days"] == 120

    # 4. B3: Bare code rejected BOTH before and after start_auth; S2: keyring redirect_url NOT copied to config_json;
    #    S5: country_group="EU" defaults aspsp_country to "ES"
    with pytest.raises(Exception, match="full redirect callback URL"):
        await mcp.call_tool(
            "app_enable_banking_complete_auth",
            {"institution_id": "openbank_es", "callback_url_or_code": "bareCodeNoPending"},
        )

    list_res = await mcp.call_tool("app_enable_banking_list_aspsps", {"country": "ES", "institution_id": "openbank_es"})
    assert list_res.structured_content["aspsps"][0]["name"] == "Openbank"

    start_res = await mcp.call_tool(
        "app_enable_banking_start_auth",
        {"institution_id": "openbank_es", "aspsp_name": "Openbank"},
    )
    assert start_res.structured_content["auth_url"].startswith("https://")
    assert start_res.structured_content["aspsp_country"] == "ES"  # S5: defaulted from EU -> ES!
    assert "state" not in start_res.structured_content
    assert captured_auth_bodies[-1]["aspsp"] == {"name": "Openbank", "country": "ES"}
    # S2: keyring-sourced redirect_url MUST NOT be copied into plaintext SQLite config_json!
    inst_after_start = runtime.repo.get_institution("openbank_es")
    assert inst_after_start is not None
    assert "redirect_url" not in inst_after_start["config"]

    # Bare code AFTER start_auth is still rejected (B3), along with mismatched/missing state
    with pytest.raises(Exception, match="full redirect callback URL"):
        await mcp.call_tool(
            "app_enable_banking_complete_auth",
            {"institution_id": "openbank_es", "callback_url_or_code": "bareCodeAfterStart"},
        )
    with pytest.raises(Exception, match="state"):
        await mcp.call_tool(
            "app_enable_banking_complete_auth",
            {"institution_id": "openbank_es", "callback_url_or_code": "https://callback.example/?code=abc&state=wrong"},
        )
    with pytest.raises(Exception, match="missing the 'state'"):
        await mcp.call_tool(
            "app_enable_banking_complete_auth",
            {"institution_id": "openbank_es", "callback_url_or_code": "https://callback.example/?code=abc"},
        )

    # S6: Renewal when /sessions omits valid_until falls back to start_auth valid_until AND clears needs_consent!
    runtime.repo.update_institution_sync_state(
        "openbank_es",
        status="needs_consent",
        error="Consent expired",
        consent_expires_at="2020-01-01T00:00:00Z",
    )
    omit_session_valid_until["flag"] = True
    comp_res = await mcp.call_tool(
        "app_enable_banking_complete_auth",
        {
            "institution_id": "openbank_es",
            "callback_url_or_code": f"https://callback.example/?code=validCode&state={captured_state['state']}",
        },
    )
    assert comp_res.structured_content["status"] == "authorized"
    assert comp_res.structured_content["accounts_authorized"] == 1
    assert comp_res.structured_content["consent_expires_at"] == start_res.structured_content["valid_until"]
    assert "ES1800000000000000007296" not in json.dumps(comp_res.structured_content)
    assert secrets.get_secret("openbank_es", "session_id") == "sess-ob-live-1"

    refreshed_ob = runtime.repo.get_institution("openbank_es")
    assert refreshed_ob is not None
    assert refreshed_ob["last_sync_status"] is None
    assert refreshed_ob["last_sync_error"] is None
    assert refreshed_ob["consent_expires_at"] == start_res.structured_content["valid_until"]

    # S2: Model-facing get_connections_status allowlists config keys (no redirect_url/application_id/unknown);
    #     App-only app_get_dashboard_state(tab="connections") includes UI-editable config keys.
    with runtime.repo.connect() as conn:
        conn.execute(
            "UPDATE institutions SET config_json = ? WHERE id = ?",
            (json.dumps({"aspsp_name": "Openbank", "aspsp_country": "ES", "application_id": "app-uuid-123", "redirect_url": "https://callback.example/", "custom_secret_like": "hidden"}), "openbank_es"),
        )
    st_model = await mcp.call_tool("get_connections_status", {})
    assert st_model.structured_content["shared_enable_banking"]["ready"] is True
    model_ob = {i["id"]: i for i in st_model.structured_content["institutions"]}["openbank_es"]
    assert model_ob["has_credentials"] is True
    assert set(model_ob["config"].keys()) <= {"aspsp_name", "aspsp_country", "query_id", "tx_lookback_days"}
    assert "redirect_url" not in model_ob["config"]
    assert "custom_secret_like" not in model_ob["config"]

    st_ui = await mcp.call_tool("app_get_dashboard_state", {"tab": "connections"})
    ui_ob = {i["id"]: i for i in st_ui.structured_content["connections"]["institutions"]}["openbank_es"]
    assert ui_ob["config"]["application_id"] == "app-uuid-123"
    assert ui_ob["config"]["redirect_url"] == "https://callback.example/"
    assert "custom_secret_like" not in ui_ob["config"]

    # 5. consume_pending_eb_auth TTL expiry, mode scoping (live vs demo), and 64-entry bounded eviction
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(pending_auth_mod.time, "monotonic", lambda: fake_now["t"])
    runtime.store_pending_eb_auth("mode_scoped_bank", "live_st_1", "2027-01-01T00:00:00Z")
    runtime.demo = True
    with pytest.raises(ValueError, match="No active Enable Banking authorization session"):
        runtime.consume_pending_eb_auth("mode_scoped_bank", "live_st_1")
    runtime.demo = False
    assert runtime.consume_pending_eb_auth("mode_scoped_bank", "live_st_1") == "2027-01-01T00:00:00Z"

    for idx in range(70):
        fake_now["t"] += 0.1
        runtime.store_pending_eb_auth(f"bank_{idx}", f"st_{idx}", "2027-01-01T00:00:00Z")
    assert len(runtime._pending_eb_auth) == main_mod.MAX_PENDING_EB_AUTH_ENTRIES
    assert (False, "bank_0") not in runtime._pending_eb_auth
    assert (False, "bank_69") in runtime._pending_eb_auth
    fake_now["t"] += main_mod.PENDING_EB_AUTH_TTL_SECONDS + 5.0
    with pytest.raises(ValueError, match="expired"):
        runtime.consume_pending_eb_auth("bank_69", "st_69")

    # 6. Delete institution: protects market_data_global, cascades accounts+holdings+transactions,
    #    promotes dedup_group primary (S9), clears session_id even when delete_credentials=False (S4) while preserving other keys
    with pytest.raises(Exception, match="market_data_global"):
        await mcp.call_tool("app_delete_institution", {"institution_id": "market_data_global"})

    # Seed another institution sharing a dedup_group (openbank_es is primary, shadow_bank is secondary)
    await mcp.call_tool(
        "app_add_institution",
        {"payload": {"mode": "create", "id": "shadow_bank", "name": "Shadow Bank", "connector_type": "manual", "country_group": "ES"}},
    )
    runtime.repo.upsert_account(
        {
            "id": "openbank_es:ob_7296",
            "institution_id": "openbank_es",
            "name": "Openbank Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 1000.0,
            "dedup_group": "shared_cash_grp",
            "is_dedup_primary": True,
        }
    )
    runtime.repo.upsert_account(
        {
            "id": "shadow_bank:sh_7296",
            "institution_id": "shadow_bank",
            "name": "Shadow Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 1000.0,
            "dedup_group": "shared_cash_grp",
            "is_dedup_primary": False,
        }
    )
    runtime.repo.upsert_holding(
        {
            "account_id": "openbank_es:ob_7296",
            "as_of_date": "2026-06-15",
            "ticker": "CASH:EUR",
            "normalized_ticker": "CASH:EUR",
            "name": "Euro Cash",
            "asset_category": "Cash",
            "currency": "EUR",
            "quantity": 1000.0,
            "cost_basis_local": 1000.0,
            "market_price_local": 1.0,
            "market_value_local": 1000.0,
            "market_value_usd": 1150.0,
            "market_value_eur": 1000.0,
            "source": "test",
        }
    )
    runtime.repo.upsert_transaction(
        {
            "account_id": "openbank_es:ob_7296",
            "external_tx_id": "tx_ob_cascade_1",
            "booking_date": "2026-06-14",
            "amount_local": -25.0,
            "currency": "EUR",
            "merchant": "Coffee",
            "source": "test",
        }
    )
    secrets.set_secret("openbank_es", "token", "keep-when-false")

    del_keep = await mcp.call_tool(
        "app_delete_institution",
        {"institution_id": "openbank_es", "delete_credentials": False},
    )
    assert del_keep.structured_content["status"] == "deleted"
    assert del_keep.structured_content["deleted_accounts"] == 1
    assert del_keep.structured_content["session_cleared"] is True
    assert del_keep.structured_content["credentials_deleted"] is False
    assert runtime.repo.get_institution("openbank_es") is None
    # S4: session_id cleared, while other keyring secrets preserved when delete_credentials=False!
    assert not secrets.has_secret("openbank_es", "session_id")
    assert secrets.get_secret("openbank_es", "token") == "keep-when-false"
    # Verify cascaded removal of holdings and transactions rows
    with runtime.repo.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM holdings WHERE account_id = 'openbank_es:ob_7296'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id = 'openbank_es:ob_7296'").fetchone()[0] == 0
    # S9: Remaining dedup_group member promoted to primary and counted in net worth!
    promoted = [a for a in runtime.repo.list_accounts() if a["id"] == "shadow_bank:sh_7296"][0]
    assert promoted["is_dedup_primary"] is True
    nw = (await mcp.call_tool("get_net_worth_summary", {"currency": "EUR"})).structured_content
    assert nw["totals"]["total_eur"] > 0.0

    # Delete with delete_credentials=True removes standard fields for that slug, leaving shared enable_banking intact
    secrets.set_secret("shadow_bank", "token", "remove-me")
    del_wipe = await mcp.call_tool(
        "app_delete_institution",
        {"institution_id": "shadow_bank", "delete_credentials": True},
    )
    assert del_wipe.structured_content["credentials_deleted"] is True
    assert not secrets.has_secret("shadow_bank", "token")
    assert secrets.has_secret("enable_banking", "private_key_pem")
    assert secrets.has_secret("enable_banking", "app_id")


async def test_legacy_config_session_id_migration_and_demo_mode_keyring_isolation(tmp_path: Path) -> None:
    """Regression test for B4 (legacy SQLite config.session_id preserved/migrated on startup & edit) and S1 (demo mode never touches live keyring)."""

    class SpyLiveSecretStore:
        """Non-MemorySecretStore stand-in for OS Keyring to assert zero writes/deletes during Demo Mode."""

        def __init__(self) -> None:
            self.data: dict[tuple[str, str], str] = {}
            self.mutations: list[tuple[str, str, str]] = []

        def set_secret(self, connector_id: str, field: str, value: str) -> None:
            self.mutations.append(("set", connector_id, field))
            self.data[(connector_id, field)] = value

        def get_secret(self, connector_id: str, field: str) -> str | None:
            return self.data.get((connector_id, field))

        def delete_secret(self, connector_id: str, field: str) -> None:
            self.mutations.append(("delete", connector_id, field))
            self.data.pop((connector_id, field), None)

        def has_secret(self, connector_id: str, field: str) -> bool:
            return bool(self.data.get((connector_id, field)))

    # 1. Pre-seed legacy SQLite row with plaintext config.session_id BEFORE server startup
    pre_repo = LedgerRepository(tmp_path / "ledger.db")
    pre_repo.upsert_institution(
        {
            "id": "legacy_eb_startup",
            "name": "Legacy Startup Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "config_json": {"application_id": "app-legacy-1", "session_id": "sess-legacy-startup"},
        }
    )

    spy_live = SpyLiveSecretStore()
    spy_live.data[("enable_banking", "private_key_pem")] = "synthetic-pem"
    spy_live.data[("demo_ibkr", "token")] = "real-live-token-never-touch"

    # Launching directly in --demo mode MUST NOT touch live_secrets at all (zero mutations!)
    _, demo_boot_rt = create_server(data_dir=tmp_path, demo=True, secret_store=spy_live)
    assert spy_live.mutations == []
    assert demo_boot_rt.live_secrets is spy_live
    assert demo_boot_rt.secrets is not spy_live

    # Launching in live mode migrates legacy_eb_startup config.session_id into live_secrets and strips SQLite
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=spy_live)
    assert spy_live.get_secret("legacy_eb_startup", "session_id") == "sess-legacy-startup"
    startup_row = runtime.live_repo.get_institution("legacy_eb_startup")
    assert startup_row is not None
    assert "session_id" not in startup_row["config"]

    # 2. B4: Even if a legacy config.session_id row is inserted mid-run, editing it migrates & preserves session!
    runtime.live_repo.upsert_institution(
        {
            "id": "legacy_eb_edit",
            "name": "Legacy Edit Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "config_json": {"application_id": "app-legacy-2", "session_id": "sess-legacy-edit"},
        }
    )
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "mode": "update",
                "id": "legacy_eb_edit",
                "name": "Legacy Edit Bank Renamed",
                "connector_type": "enable_banking",
                "country_group": "ES",
                "config": {},
            }
        },
    )
    assert spy_live.get_secret("legacy_eb_edit", "session_id") == "sess-legacy-edit"
    edited_row = runtime.live_repo.get_institution("legacy_eb_edit")
    assert edited_row is not None
    assert "session_id" not in edited_row["config"]
    st = await mcp.call_tool("get_connections_status", {})
    by_id = {i["id"]: i for i in st.structured_content["institutions"]}
    assert by_id["legacy_eb_edit"]["has_credentials"] is True

    # 3. S1: Switching to Demo Mode isolates secrets completely — storing & deleting credentials NEVER touches live_secrets!
    spy_live.mutations.clear()
    await mcp.call_tool("load_demo_data", {"reset": True})
    await mcp.call_tool("app_store_credential", {"connector_id": "demo_ibkr", "field": "token", "value": "demo-only-tok"})
    await mcp.call_tool("app_delete_institution", {"institution_id": "demo_ibkr", "delete_credentials": True})
    assert spy_live.mutations == []
    assert spy_live.get_secret("demo_ibkr", "token") == "real-live-token-never-touch"


async def test_deep_review_api_base_pinning_config_allowlist_reserved_slugs_and_retryable_csrf(
    tmp_path: Path,
) -> None:
    """Regression tests for H1 (api_base_url pinning + config allowlist), M6 (save-time validation), H6 (reserved slugs), M11 (retryable /sessions 503)."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()

    captured_state: dict[str, str] = {}
    session_attempts = {"n": 0}

    def eb_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/aspsps":
            return httpx.Response(200, json={"aspsps": [{"name": "Openbank", "country": "ES"}]})
        if request.method == "POST" and request.url.path == "/auth":
            body = json.loads(request.content.decode("utf-8"))
            captured_state["state"] = body["state"]
            return httpx.Response(200, json={"url": "https://tilasto.enablebanking.example/sca/ob"})
        if request.method == "POST" and request.url.path == "/sessions":
            session_attempts["n"] += 1
            if session_attempts["n"] == 1:
                return httpx.Response(503, text="Upstream bank timeout")
            return httpx.Response(
                200,
                json={
                    "session_id": "sess-retry-ok",
                    "access": {"valid_until": "2027-07-01T00:00:00.987654321+00:00"},
                    "accounts": [],
                },
            )
        return httpx.Response(404)

    secrets = MemorySecretStore()
    eb_conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(eb_handler))
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=secrets, connector_overrides=[eb_conn])
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "app-pin-1")
    secrets.set_secret("enable_banking", "redirect_url", "https://callback.example/")

    # H1: Reject attacker api_base_url & unknown config keys; M6: reject bad tx_lookback_days at save time
    with pytest.raises(Exception, match="not permitted"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "mode": "create",
                    "id": "openbank_es",
                    "name": "Openbank",
                    "connector_type": "enable_banking",
                    "country_group": "ES",
                    "config": {"api_base_url": "https://attacker.example"},
                }
            },
        )
    with pytest.raises(Exception, match="Unsupported config key"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "mode": "create",
                    "id": "openbank_es",
                    "name": "Openbank",
                    "connector_type": "enable_banking",
                    "country_group": "ES",
                    "config": {"evil_unknown_key": "x"},
                }
            },
        )
    with pytest.raises(Exception, match="tx_lookback_days"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "mode": "create",
                    "id": "openbank_es",
                    "name": "Openbank",
                    "connector_type": "enable_banking",
                    "country_group": "ES",
                    "config": {"tx_lookback_days": "abc"},
                }
            },
        )

    # H6: Cannot create new institution with reserved shared keyring slug `enable_banking` or `gdrive_oauth`
    with pytest.raises(Exception, match="reserved"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "mode": "create",
                    "id": "enable_banking",
                    "name": "Shared Draft",
                    "connector_type": "enable_banking",
                    "country_group": "ES",
                }
            },
        )

    # Create valid bank + a non-EB bank, plus pre-seed a legacy `enable_banking` row directly in SQLite
    await mcp.call_tool(
        "app_add_institution",
        {"payload": {"mode": "create", "id": "openbank_es", "name": "Openbank", "connector_type": "enable_banking", "country_group": "ES"}},
    )
    await mcp.call_tool(
        "app_add_institution",
        {"payload": {"mode": "create", "id": "us_manual", "name": "US Manual", "connector_type": "manual", "country_group": "US"}},
    )
    # H1: list_aspsps rejects non-enable_banking institution_id
    with pytest.raises(Exception, match="not 'enable_banking'"):
        await mcp.call_tool("app_enable_banking_list_aspsps", {"country": "ES", "institution_id": "us_manual"})

    # H6: Deleting legacy `enable_banking` row with delete_credentials=True is REFUSED while `openbank_es` exists!
    runtime.repo.upsert_institution(
        {"id": "enable_banking", "name": "Old Draft", "connector_type": "enable_banking", "country_group": "ES"}
    )
    with pytest.raises(Exception, match="Cannot delete shared 'enable_banking'"):
        await mcp.call_tool("app_delete_institution", {"institution_id": "enable_banking", "delete_credentials": True})
    assert secrets.has_secret("enable_banking", "private_key_pem")  # Shared key protected!
    # Deleting legacy draft with delete_credentials=False succeeds cleanly and keeps shared key intact!
    del_draft = await mcp.call_tool("app_delete_institution", {"institution_id": "enable_banking", "delete_credentials": False})
    assert del_draft.structured_content["status"] == "deleted"
    assert secrets.has_secret("enable_banking", "private_key_pem")

    # M11 + M8: Transient HTTP 503 on /sessions releases pending CSRF state so immediate retry succeeds!
    await mcp.call_tool("app_enable_banking_start_auth", {"institution_id": "openbank_es", "aspsp_name": "Openbank"})
    cb_url = f"https://callback.example/?code=retryCode1&state={captured_state['state']}"
    with pytest.raises(Exception, match="503"):
        await mcp.call_tool("app_enable_banking_complete_auth", {"institution_id": "openbank_es", "callback_url_or_code": cb_url})
    retry_res = await mcp.call_tool("app_enable_banking_complete_auth", {"institution_id": "openbank_es", "callback_url_or_code": cb_url})
    assert retry_res.structured_content["status"] == "authorized"
    assert retry_res.structured_content["consent_expires_at"] == "2027-07-01T00:00:00Z"
    assert secrets.get_secret("openbank_es", "session_id") == "sess-retry-ok"


async def test_server_api_version_app_tools_and_live_profile_reload(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    tools = await mcp.list_tools()
    expected_app_tools = sorted(t.name for t in tools if t.name.startswith("app_"))

    # 1. open_financial_dashboard exposes server_api_version without leaking hidden app-only tool names
    dash_res = await mcp.call_tool("open_financial_dashboard", {})
    assert dash_res.structured_content["server_api_version"] == main_mod.SERVER_API_VERSION
    assert "server_app_tools" not in dash_res.structured_content

    # 2. app_get_dashboard_state exposes server_api_version and exact registered app-only tool list
    state_res = await mcp.call_tool("app_get_dashboard_state", {"tab": "overview"})
    assert state_res.structured_content["server_api_version"] == main_mod.SERVER_API_VERSION
    assert state_res.structured_content["server_app_tools"] == expected_app_tools
    assert state_res.structured_content["currency"] == "USD"
    assert "profile_reload_warning" not in state_res.structured_content

    # 3. External same-length edit to live profile.yaml (USD -> EUR) reloads cleanly on Refresh
    profile_path = tmp_path / "profile.yaml"
    original_text = profile_path.read_text(encoding="utf-8")
    assert "base_currency: USD" in original_text
    profile_path.write_text(original_text.replace("base_currency: USD", "base_currency: EUR", 1), encoding="utf-8")

    refreshed = await mcp.call_tool("app_get_dashboard_state", {"tab": "overview"})
    assert refreshed.structured_content["currency"] == "EUR"
    assert refreshed.structured_content["profile"]["base_currency"] == "EUR"
    assert "profile_reload_warning" not in refreshed.structured_content

    # 4. B2: Empty, comment-only, and invalid profile.yaml writes MUST NOT reset live profile to defaults
    for bad_content in ("", "   \n# editor truncating file\n", ":::not valid yaml::: ["):
        profile_path.write_text(bad_content, encoding="utf-8")
        still_ok = await mcp.call_tool("app_get_dashboard_state", {"tab": "overview"})
        assert still_ok.structured_content["currency"] == "EUR"
        assert "profile_reload_warning" in still_ok.structured_content
        assert "keeping last valid profile" in still_ok.structured_content["profile_reload_warning"]

    # Refuses UI save while profile.yaml on disk is invalid/empty instead of overwriting it
    with pytest.raises(Exception, match="invalid or empty"):
        await mcp.call_tool("app_save_profile_settings", {"section": "general", "payload": {"tax_residency_pack": "US"}})

    # 5. UTF-16LE BOM and UTF-8 BOM encoded edits reload cleanly (Windows PowerShell Out-File compatibility)
    utf16_text = original_text.replace("tax_residency_pack: US_ES", "tax_residency_pack: ES", 1)
    profile_path.write_bytes(b"\xff\xfe" + utf16_text.encode("utf-16-le"))
    reloaded_u16 = await mcp.call_tool("app_get_dashboard_state", {"tab": "overview"})
    assert reloaded_u16.structured_content["profile"]["tax_residency_pack"] == "ES"
    assert "profile_reload_warning" not in reloaded_u16.structured_content

    # 6. B1: UI save AFTER an external edit (without clicking Refresh first) MUST preserve the external edit!
    ext_edit = original_text.replace("base_currency: USD", "base_currency: EUR", 1)
    profile_path.write_bytes(b"\xef\xbb\xbf" + ext_edit.encode("utf-8"))
    await mcp.call_tool("app_add_gdrive_folder", {"folder_url_or_id": "1EXTERNALPRESERVED123", "label": "External Test"})
    assert runtime.live_profile.base_currency == "EUR"
    assert [f.folder_id for f in runtime.live_profile.gdrive_folders] == ["1EXTERNALPRESERVED123"]
    # Server's own save must NOT trigger a spurious reload on the next check
    assert runtime.reload_live_profile_if_changed() is False

    # 7. B3: External edit to allocation_targets syncs SQLite targets used by rebalancer
    updated_targets_text = (
        profile_path.read_text(encoding="utf-8").replace("target_pct: 25.0", "target_pct: 30.0", 1).replace(
            "target_pct: 15.0", "target_pct: 10.0", 1
        )
    )
    profile_path.write_text(updated_targets_text, encoding="utf-8")
    alloc_state = await mcp.call_tool("app_get_dashboard_state", {"tab": "allocation"})
    cats = {c["category"]: c["target_pct"] for c in alloc_state.structured_content["rebalancing"]["categories"]}
    assert cats["S&P 500"] == 30.0
    assert cats["International Equity"] == 10.0

    # 8. Restoring original valid profile.yaml reloads via open_financial_dashboard too
    profile_path.write_text(original_text, encoding="utf-8")
    restored = await mcp.call_tool("open_financial_dashboard", {})
    assert restored.structured_content["currency"] == "USD"

    # 9. Demo mode remains isolated from live profile.yaml edits
    await mcp.call_tool("load_demo_data", {"reset": True})
    profile_path.write_text(original_text.replace("base_currency: USD", "base_currency: EUR", 1), encoding="utf-8")
    demo_state = await mcp.call_tool("app_get_dashboard_state", {"tab": "overview"})
    assert demo_state.structured_content["data_mode"] == "demo"
    assert demo_state.structured_content["profile"]["base_currency"] == "USD"
    assert runtime.reload_live_profile_if_changed() is False


async def test_spending_categorization_app_tools_validation_and_brokerage_protection(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    # Insert synthetic uncategorized banking rows + a pending row into isolated demo DB
    runtime.repo.upsert_transaction(
        {
            "account_id": "demo_eu_checking",
            "external_tx_id": "test_uncat_1",
            "booking_date": "2026-11-20",
            "amount_local": -75.0,
            "currency": "EUR",
            "merchant": "COMPRA TARJ. 1111 Demo Ceramic Studio #10",
            "category": "Uncategorized",
            "tx_type": "spend",
            "source": "test",
        }
    )
    runtime.repo.upsert_transaction(
        {
            "account_id": "demo_eu_checking",
            "external_tx_id": "test_uncat_pend",
            "booking_date": "2026-11-21",
            "amount_local": -35.0,
            "currency": "EUR",
            "merchant": "Demo Pending Merchant",
            "category": "Uncategorized",
            "tx_type": "pending",
            "source": "test",
        }
    )
    tx_by_ext = {t["external_tx_id"]: t for t in runtime.repo.list_transactions()}
    uncat_id = int(tx_by_ext["test_uncat_1"]["id"])
    pend_id = int(tx_by_ext["test_uncat_pend"]["id"])
    brokerage_buy_id = int(tx_by_ext["demo_ira_bnd_drip"]["id"])

    # 1. Brokerage buy transaction MUST be strictly rejected by app_categorize_transactions
    with pytest.raises(Exception, match="protected brokerage"):
        await mcp.call_tool(
            "app_categorize_transactions",
            {"transaction_ids": [brokerage_buy_id], "category": "Shopping"},
        )

    # 2. Invalid args rejected cleanly
    for bad_cat_args in (
        {"transaction_ids": [], "category": "Dining"},
        {"transaction_ids": [True], "category": "Dining"},
        {"transaction_ids": [999999], "category": "Dining"},
        {"transaction_ids": [uncat_id], "category": "   "},
        {"transaction_ids": [uncat_id], "category": "Bad\nCat"},
        {"transaction_ids": [uncat_id], "category": "Dining", "tx_type": "buy"},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("app_categorize_transactions", bad_cat_args)

    # 3. Categorizing pending row preserves tx_type='pending' even when tx_type='spend' is passed
    pend_res = await mcp.call_tool(
        "app_categorize_transactions",
        {"transaction_ids": [pend_id], "category": "Shopping", "tx_type": "spend", "lock": True},
    )
    assert pend_res.structured_content["updated_count"] == 1
    assert pend_res.structured_content["skipped_pending_tx_type_count"] == 1
    refreshed_pend = next(t for t in runtime.repo.list_transactions() if int(t["id"]) == pend_id)
    assert refreshed_pend["category"] == "Shopping"
    assert refreshed_pend["tx_type"] == "pending"
    assert refreshed_pend["category_locked"] == 1

    # 4. Preview + Save rule + Edit rule (pattern change resets stale match) + Delete rule (recategorize)
    prev = (
        await mcp.call_tool("app_preview_category_rule", {"pattern": "Demo Ceramic Studio", "window": "ALL"})
    ).structured_content
    assert prev["valid"] is True
    assert prev["match_count"] == 1
    assert prev["uncategorized_match_count"] == 1

    saved = (
        await mcp.call_tool(
            "app_update_category_rule",
            {"pattern": "Demo Ceramic Studio", "category": "Home Improvement"},
        )
    ).structured_content
    assert saved["status"] == "saved"
    assert saved["categorized_count"] >= 1
    rule_id = int(saved["rule_id"])

    # Edit rule to a different pattern -> old matched non-locked row resets to Uncategorized
    edited = (
        await mcp.call_tool(
            "app_update_category_rule",
            {"rule_id": rule_id, "pattern": "Different Merchant XYZ", "category": "Home Improvement"},
        )
    ).structured_content
    assert edited["rule_id"] == rule_id
    after_edit = next(t for t in runtime.repo.list_transactions() if int(t["id"]) == uncat_id)
    assert after_edit["category"] == "Uncategorized"

    # Re-edit back, then delete with recategorize=True
    await mcp.call_tool(
        "app_update_category_rule",
        {"rule_id": rule_id, "pattern": "Demo Ceramic Studio", "category": "Home Improvement"},
    )
    deleted = (
        await mcp.call_tool("app_delete_category_rule", {"rule_id": rule_id, "recategorize": True})
    ).structured_content
    assert deleted["status"] == "deleted"
    assert deleted["reset_count"] == 1
    after_del = next(t for t in runtime.repo.list_transactions() if int(t["id"]) == uncat_id)
    assert after_del["category"] == "Uncategorized"

    # Missing rule_id rejected cleanly
    with pytest.raises(Exception, match="not found"):
        await mcp.call_tool("app_delete_category_rule", {"rule_id": 99999})

    # 5. Manual categorize + unlock lets new rule reclaim the transaction
    await mcp.call_tool(
        "app_categorize_transactions",
        {"transaction_ids": [uncat_id], "category": "Gifts & Donations", "lock": True},
    )
    await mcp.call_tool(
        "app_update_category_rule",
        {"pattern": "Demo Ceramic Studio", "category": "Home Improvement"},
    )
    locked_row = next(t for t in runtime.repo.list_transactions() if int(t["id"]) == uncat_id)
    assert locked_row["category"] == "Gifts & Donations"

    unlock_res = (
        await mcp.call_tool(
            "app_categorize_transactions",
            {"transaction_ids": [uncat_id], "category": "Uncategorized", "lock": False},
        )
    ).structured_content
    assert unlock_res["locked"] is False
    assert unlock_res["recategorized_count"] >= 1
    unlocked_row = next(t for t in runtime.repo.list_transactions() if int(t["id"]) == uncat_id)
    assert unlocked_row["category"] == "Home Improvement"
    assert unlocked_row["category_locked"] == 0

    # 6. app_get_dashboard_state(tab="spending", filters={"category": "Home Improvement"}) works cleanly
    state = (
        await mcp.call_tool(
            "app_get_dashboard_state",
            {"tab": "spending", "filters": {"window": "ALL", "category": "Home Improvement"}},
        )
    ).structured_content
    assert state["spending"]["active_category_filter"] == "Home Improvement"
    assert state["spending"]["transactions_filtered_count"] == 1
    assert state["spending"]["transactions"][0]["id"] == uncat_id

    # 7. Locking 'Uncategorized' rejected; Transfer -> Restore (lock=False) -> Save Rule works seamlessly
    with pytest.raises(Exception, match="Cannot lock 'Uncategorized'"):
        await mcp.call_tool(
            "app_categorize_transactions",
            {"transaction_ids": [uncat_id], "category": "Uncategorized", "lock": True},
        )

    await mcp.call_tool(
        "app_categorize_transactions",
        {"transaction_ids": [uncat_id], "category": "Transfer", "tx_type": "transfer", "lock": True},
    )
    # Restore with lock=False allows existing rule to reclaim it immediately
    await mcp.call_tool(
        "app_categorize_transactions",
        {"transaction_ids": [uncat_id], "category": "Uncategorized", "tx_type": "spend", "lock": False},
    )
    restored_row = next(t for t in runtime.repo.list_transactions() if int(t["id"]) == uncat_id)
    assert restored_row["tx_type"] == "spend"
    assert restored_row["category"] == "Home Improvement"
    assert restored_row["category_locked"] == 0

    # 8. Mixed valid + brokerage batch rolls back atomically; > 500 IDs rejected
    with pytest.raises(Exception, match="protected brokerage"):
        await mcp.call_tool(
            "app_categorize_transactions",
            {"transaction_ids": [uncat_id, brokerage_buy_id], "category": "Dining", "lock": True},
        )
    still_home = next(t for t in runtime.repo.list_transactions() if int(t["id"]) == uncat_id)
    assert still_home["category"] == "Home Improvement"

    with pytest.raises(Exception, match="500"):
        await mcp.call_tool(
            "app_categorize_transactions",
            {"transaction_ids": list(range(1, 502)), "category": "Dining"},
        )

    # 9. Case-insensitive rule upsert preserves custom priority; edit conflict & ReDoS rejected
    pri_res = (
        await mcp.call_tool(
            "app_update_category_rule",
            {"pattern": "priority_pattern", "category": "Dining", "priority": 15},
        )
    ).structured_content
    pri_rule_id = int(pri_res["rule_id"])
    upsert_ci = (
        await mcp.call_tool(
            "app_update_category_rule",
            {"pattern": "PRIORITY_PATTERN", "category": "Groceries"},
        )
    ).structured_content
    assert upsert_ci["rule_id"] == pri_rule_id
    saved_rule = runtime.repo.get_category_rule(pri_rule_id)
    assert saved_rule is not None
    assert saved_rule["priority"] == 15
    assert saved_rule["category"] == "Groceries"

    other_rule_id = int(
        (
            await mcp.call_tool(
                "app_update_category_rule",
                {"pattern": "another_pattern", "category": "Travel"},
            )
        ).structured_content["rule_id"]
    )
    with pytest.raises(Exception, match="already exists"):
        await mcp.call_tool(
            "app_update_category_rule",
            {"rule_id": other_rule_id, "pattern": "priority_pattern", "category": "Travel"},
        )
    with pytest.raises(Exception, match="Nested quantifiers"):
        await mcp.call_tool(
            "app_update_category_rule",
            {"pattern": "(a+)+b", "category": "Dining"},
        )
    for bad_priority in (0, 10001):
        with pytest.raises(Exception, match="priority"):
            await mcp.call_tool(
                "app_update_category_rule",
                {"pattern": "valid_pat", "category": "Dining", "priority": bad_priority},
            )

    # 10. Reserved '__custom__' sentinel rejected; whitespace spending window defaults to 90D
    with pytest.raises(Exception, match="reserved"):
        await mcp.call_tool(
            "app_update_category_rule",
            {"pattern": "valid_pat", "category": "__custom__"},
        )
    with pytest.raises(Exception, match="reserved"):
        await mcp.call_tool(
            "app_categorize_transactions",
            {"transaction_ids": [uncat_id], "category": "__custom__"},
        )
    ws_preview = (
        await mcp.call_tool(
            "app_preview_category_rule",
            {"pattern": "Mercadona", "window": "   "},
        )
    ).structured_content
    assert ws_preview["valid"] is True

    # 11. 64-bit integer overflow bounds, StrictBool guards, canonical 'Uncategorized' handling,
    #     and legacy disabled+enabled duplicate-case rule cleanup
    with pytest.raises(Exception, match="64-bit"):
        await mcp.call_tool("app_delete_category_rule", {"rule_id": 10**25})
    with pytest.raises(Exception, match="64-bit"):
        await mcp.call_tool("app_categorize_transactions", {"transaction_ids": [10**25], "category": "Dining"})
    with pytest.raises(Exception):
        await mcp.call_tool("app_categorize_transactions", {"transaction_ids": [uncat_id], "category": "Dining", "lock": "false"})
    with pytest.raises(Exception):
        await mcp.call_tool("app_update_category_rule", {"pattern": "valid_pat", "category": "Dining", "enabled": 1})
    with pytest.raises(Exception, match="cannot target 'Uncategorized'"):
        await mcp.call_tool("app_update_category_rule", {"pattern": "valid_pat", "category": "uncategorized"})

    # Lowercase 'uncategorized' unlock canonicalizes and re-runs categorization
    unlock_lc = (
        await mcp.call_tool(
            "app_categorize_transactions",
            {"transaction_ids": [uncat_id], "category": "uncategorized", "lock": False},
        )
    ).structured_content
    assert unlock_lc["category"] == "Uncategorized"
    assert "skipped_internal_transfer_tx_type_count" in unlock_lc

    # Legacy disabled + enabled duplicate-case rules: upsert prefers enabled rule & resets replaced duplicate property_id
    runtime.repo.upsert_property({"id": "p_dup", "name": "Dup Rental", "property_role": "self_managed_rental", "country": "US", "currency": "USD", "estimated_value": 200000.0})
    runtime.repo.upsert_transaction({"account_id": "demo_eu_checking", "external_tx_id": "dup_tx_1", "booking_date": "2026-04-21", "amount_local": -50.0, "currency": "EUR", "merchant": "Acme Legacy Co", "category": "Dining", "tx_type": "transfer", "property_id": "p_dup", "source": "test"})
    with runtime.repo.connect() as conn:
        conn.execute("INSERT INTO category_rules(pattern, category, tx_type, priority, enabled) VALUES ('acme legacy', 'Shopping', 'transfer', 10, 0)")
        conn.execute("INSERT INTO category_rules(pattern, category, tx_type, property_id, priority, enabled) VALUES ('ACME LEGACY', 'Dining', 'transfer', 'p_dup', 20, 1)")
    await mcp.call_tool("app_update_category_rule", {"pattern": "Acme Legacy", "category": "Dining", "tx_type": "spend", "enabled": True})
    dup_row = next(t for t in runtime.repo.list_transactions() if t["external_tx_id"] == "dup_tx_1")
    assert dup_row["property_id"] is None
    assert dup_row["tx_type"] == "spend"


async def test_get_accounts_overview_profile_base_currency_and_holdings_limit_cap(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    runtime.live_repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.10, "test")
    runtime.live_repo.upsert_institution(
        {"id": "demo_big_broker", "name": "Demo Big Broker", "connector_type": "ibkr_flex", "country_group": "US"}
    )
    runtime.live_repo.upsert_account(
        {
            "id": "big_taxable",
            "institution_id": "demo_big_broker",
            "name": "Big Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 1000.0,
        }
    )
    for idx in range(1, 31):
        mv = float((31 - idx) * 1000)
        runtime.live_repo.upsert_holding(
            {
                "account_id": "big_taxable",
                "as_of_date": "2026-11-27",
                "ticker": f"TICK{idx:02d}",
                "normalized_ticker": f"TICK{idx:02d}",
                "name": f"Synthetic ETF {idx:02d}",
                "asset_category": "US Equity",
                "currency": "USD",
                "quantity": 10.0,
                "cost_basis_local": mv * 0.9,
                "market_price_local": mv / 10.0,
                "market_value_local": mv,
                "market_value_usd": mv,
                "market_value_eur": round(mv / 1.10, 2),
                "source": "test",
            }
        )

    # Modify live profile.yaml directly on disk to base_currency: EUR -> get_accounts_overview reloads & defaults to EUR
    profile_path = tmp_path / "profile.yaml"
    raw_yaml = profile_path.read_text(encoding="utf-8")
    profile_path.write_text(raw_yaml.replace("base_currency: USD", "base_currency: EUR"), encoding="utf-8")

    # 1. Default call: defaults to profile base_currency (EUR) & caps holdings per account at 25
    default_ov = (await mcp.call_tool("get_accounts_overview", {})).structured_content
    assert default_ov["display_currency"] == "EUR"
    acct_default = default_ov["broker_institutions"][0]["accounts"][0]
    assert acct_default["holdings_count"] == 30
    assert len(acct_default["holdings"]) == 25
    assert acct_default["holdings_truncated"] is True
    assert acct_default["holdings"][0]["ticker"] == "TICK01"
    assert acct_default["holdings"][-1]["ticker"] == "TICK25"

    # 2. Explicit holdings_limit_per_account=None returns all 30 holdings without truncation
    unbounded_ov = (
        await mcp.call_tool("get_accounts_overview", {"currency": "USD", "holdings_limit_per_account": None})
    ).structured_content
    assert unbounded_ov["display_currency"] == "USD"
    acct_unbounded = unbounded_ov["broker_institutions"][0]["accounts"][0]
    assert acct_unbounded["holdings_count"] == 30
    assert len(acct_unbounded["holdings"]) == 30
    assert acct_unbounded["holdings_truncated"] is False

    # 3. Custom bounded limit (e.g. 5) truncates cleanly while preserving full holdings_count
    small_ov = (await mcp.call_tool("get_accounts_overview", {"holdings_limit_per_account": 5})).structured_content
    acct_small = small_ov["broker_institutions"][0]["accounts"][0]
    assert acct_small["holdings_count"] == 30
    assert len(acct_small["holdings"]) == 5
    assert acct_small["holdings_truncated"] is True

    # 4. UI dashboard tools keep holdings unlimited (holdings_limit_per_account=None)
    dash_ov = (await mcp.call_tool("open_financial_dashboard", {"tab": "accounts"})).structured_content[
        "accounts_overview"
    ]
    assert dash_ov["display_currency"] == "EUR"
    dash_acct = dash_ov["broker_institutions"][0]["accounts"][0]
    assert len(dash_acct["holdings"]) == 30
    assert dash_acct["holdings_truncated"] is False

    state_ov = (await mcp.call_tool("app_get_dashboard_state", {"tab": "accounts"})).structured_content[
        "accounts_overview"
    ]
    assert state_ov["display_currency"] == "EUR"
    state_acct = state_ov["broker_institutions"][0]["accounts"][0]
    assert len(state_acct["holdings"]) == 30
    assert state_acct["holdings_truncated"] is False

    # 5. Reject invalid holdings_limit_per_account values (bools, 0, negative, >500, strings, floats) and bad currency
    for bad_args in (
        {"holdings_limit_per_account": True},
        {"holdings_limit_per_account": False},
        {"holdings_limit_per_account": 0},
        {"holdings_limit_per_account": -5},
        {"holdings_limit_per_account": 501},
        {"holdings_limit_per_account": "10"},
        {"holdings_limit_per_account": 2.5},
        {"currency": "CAD"},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("get_accounts_overview", bad_args)


async def test_investment_category_app_tools_and_allocation_targets_hardening(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    assert main_mod.SERVER_API_VERSION == 18

    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}
    for name in ("app_set_ticker_category", "app_import_ticker_categories", "app_reclassify_holdings"):
        assert name in by_name
        assert by_name[name].meta == {"ui": {"visibility": ["app"]}}

    # Seed synthetic broker accounts with stale legacy "S&P 500" labels across multiple asset classes
    runtime.live_repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.10, "test")
    runtime.live_repo.upsert_institution(
        {"id": "demo_broker", "name": "Demo Broker", "connector_type": "schwab_api", "country_group": "US"}
    )
    runtime.live_repo.upsert_account(
        {
            "id": "broker_tax",
            "institution_id": "demo_broker",
            "name": "Demo Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )
    runtime.live_repo.upsert_account(
        {
            "id": "broker_ira",
            "institution_id": "demo_broker",
            "name": "Demo IRA",
            "account_type": "traditional_ira",
            "tax_bucket": "tax_deferred",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )
    seed_holdings = [
        ("broker_tax", "VOO", "Vanguard S&P 500 ETF", "S&P 500", 20_000.0),
        ("broker_tax", "QQQ", "Invesco QQQ Trust", "S&P 500", 15_000.0),
        ("broker_tax", "VBR", "Vanguard Small-Cap Value ETF", "S&P 500", 10_000.0),
        ("broker_tax", "ACME", "Acme Synthetic Corp", "S&P 500", 5_000.0),
        ("broker_ira", "BND", "Vanguard Total Bond Market ETF", "S&P 500", 10_000.0),
        ("broker_ira", "VTWO", "Vanguard Russell 2000 ETF", "S&P 500", 5_000.0),
    ]
    for aid, sym, nm, cat, mv in seed_holdings:
        runtime.live_repo.upsert_holding(
            {
                "account_id": aid,
                "as_of_date": "2026-11-27",
                "ticker": sym,
                "normalized_ticker": sym,
                "name": nm,
                "asset_category": cat,
                "currency": "USD",
                "quantity": mv / 100.0,
                "cost_basis_local": mv * 0.9,
                "market_price_local": 100.0,
                "market_value_local": mv,
                "market_value_usd": mv,
                "market_value_eur": round(mv / 1.10, 2),
                "source": "test",
            }
        )

    # 1. app_get_dashboard_state on accounts & allocation includes ticker_categories and available_categories
    for tab_name in ("accounts", "allocation"):
        st = (await mcp.call_tool("app_get_dashboard_state", {"tab": tab_name})).structured_content
        assert st["server_api_version"] == 18
        assert st["ticker_categories"] == []
        assert "Tech" in st["available_categories"]
        dash = (await mcp.call_tool("open_financial_dashboard", {"tab": tab_name})).structured_content
        assert "ticker_categories" in dash and "available_categories" in dash

    # 2. app_set_ticker_category sets custom override + locks holding + refreshes accounts & rebalancing
    set_res = (
        await mcp.call_tool(
            "app_set_ticker_category",
            {
                "ticker": "ACME",
                "category": "Core Innovators",
                "currency": "EUR",
                "allocation_filters": {"contribution_usd": 5000.0, "mode": "cash_only"},
            },
        )
    ).structured_content
    assert set_res["status"] == "ok"
    assert set_res["mapping"]["normalized_ticker"] == "ACME"
    assert set_res["mapping"]["category"] == "Core Innovators"
    assert set_res["mapping"]["holdings_updated"] == 1
    assert set_res["accounts_overview"]["display_currency"] == "EUR"
    assert set_res["rebalancing"]["contribution_usd"] == pytest.approx(5000.0)
    assert "Core Innovators" in set_res["available_categories"]
    assert any(m["normalized_ticker"] == "ACME" and m["category"] == "Core Innovators" for m in set_res["ticker_categories"])

    tax_h = {
        h["ticker"]: h
        for a in set_res["accounts_overview"]["broker_institutions"][0]["accounts"]
        if a["id"] == "broker_tax"
        for h in a["holdings"]
    }
    assert tax_h["ACME"]["asset_category"] == "Core Innovators"
    assert tax_h["ACME"]["category_locked"] is True
    assert tax_h["QQQ"]["category_locked"] is False

    # 3. app_reclassify_holdings fixes legacy unlocked holdings while preserving locked ACME override
    reclass = (
        await mcp.call_tool(
            "app_reclassify_holdings",
            {"currency": "USD", "allocation_filters": {"contribution_usd": 1000.0, "mode": "cash_only"}},
        )
    ).structured_content
    assert reclass["status"] == "ok"
    assert reclass["locked_count"] == 1
    assert reclass["updated_count"] == 4  # QQQ->Tech, VBR->Value, BND->US Fixed Income, VTWO->Small Cap
    assert reclass["unchanged_count"] == 2  # VOO stays S&P 500, locked ACME stays Core Innovators
    rebal_by_cat = {c["category"]: c for c in reclass["rebalancing"]["categories"]}
    assert [h["normalized_ticker"] for h in rebal_by_cat["Tech"]["holdings"]] == ["QQQ"]
    assert [h["normalized_ticker"] for h in rebal_by_cat["Value"]["holdings"]] == ["VBR"]
    assert [h["normalized_ticker"] for h in rebal_by_cat["Small Cap"]["holdings"]] == ["VTWO"]
    assert [h["normalized_ticker"] for h in rebal_by_cat["US Fixed Income"]["holdings"]] == ["BND"]
    assert [h["normalized_ticker"] for h in rebal_by_cat["Core Innovators"]["holdings"]] == ["ACME"]
    assert rebal_by_cat["Core Innovators"]["holdings"][0]["category_locked"] is True

    # 4. app_set_ticker_category(reset_to_auto=True) unlocks ACME and re-infers US Equity
    reset_res = (
        await mcp.call_tool("app_set_ticker_category", {"ticker": "ACME", "reset_to_auto": True})
    ).structured_content
    assert reset_res["status"] == "ok"
    assert reset_res["mapping"]["deleted"] is True
    assert reset_res["mapping"]["new_category"] == "US Equity"
    assert reset_res["ticker_categories"] == []
    reset_cats = {c["category"]: c for c in reset_res["rebalancing"]["categories"]}
    assert [h["normalized_ticker"] for h in reset_cats["US Equity"]["holdings"]] == ["ACME"]
    assert reset_cats["US Equity"]["holdings"][0]["category_locked"] is False

    # 5. app_import_ticker_categories supports pasted TSV + structured mappings + apply_auto_reclassify
    # Corrupt BND back to S&P 500 first to verify apply_auto_reclassify fixes unlocked rows in the same call
    with runtime.live_repo.connect() as conn:
        conn.execute("UPDATE holdings SET asset_category = 'S&P 500' WHERE normalized_ticker = 'BND'")

    imp_res = (
        await mcp.call_tool(
            "app_import_ticker_categories",
            {
                "raw_text": "Ticker\tCurrency\tCategory\nNASDAQ:QQQ\tUSD\tGrowth\nNYSEARCA:VBR\tUSD\tValue\n",
                "mappings": [{"ticker": "QQQ", "category": "Tech"}, {"ticker": "ACME", "category": "Focus Equity"}],
                "apply_auto_reclassify": True,
                "currency": "USD",
            },
        )
    ).structured_content
    assert imp_res["status"] == "ok"
    assert imp_res["imported_count"] == 3  # QQQ, VBR, ACME
    assert imp_res["reclassified_count"] >= 1  # BND reclassified back to US Fixed Income
    assert any("QQQ" in w for w in imp_res["warnings"])  # Conflict between raw_text Growth vs mappings Tech
    imp_map = {m["normalized_ticker"]: m["category"] for m in imp_res["ticker_categories"]}
    assert imp_map == {"ACME": "Focus Equity", "QQQ": "Tech", "VBR": "Value"}

    # 6. Validation errors for ticker category tools
    for bad_set in (
        {"ticker": "   ", "category": "Tech"},
        {"ticker": ":", "category": "Tech"},
        {"ticker": "A" * 65, "category": "Tech"},
        {"ticker": "QQQ", "category": None, "reset_to_auto": False},
        {"ticker": "QQQ", "category": "Uncategorized"},
        {"ticker": "QQQ", "category": "__custom__"},
        {"ticker": "QQQ", "category": "X" * 81},
        {"ticker": "QQQ", "category": "Tech", "reset_to_auto": "true"},
        {"ticker": "QQQ", "category": "Tech", "currency": "CAD"},
        {"ticker": "QQQ", "category": "Tech", "allocation_filters": {"mode": "invalid_mode"}},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("app_set_ticker_category", bad_set)

    for bad_imp in (
        {},
        {"raw_text": "   "},
        {"raw_text": "Ticker\tCategory\n"},  # Header only -> no valid mappings
        {"raw_text": "VOO,S&P 500\n" * 30_000},  # > 256 KB
        {"mappings": [{"ticker": f"T{i}", "category": "Tech"} for i in range(1001)]},  # > 1000
        {"mappings": [{"ticker": "QQQ", "category": "Uncategorized"}]},
        {"mappings": [{"ticker": "QQQ", "category": "Tech"}], "apply_auto_reclassify": "true"},
        {"mappings": [{"ticker": "QQQ", "category": "Tech"}], "currency": "CAD"},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("app_import_ticker_categories", bad_imp)

    # 7. Hardened app_save_profile_settings(section="allocation_targets")
    # Force SQLite divergence from profile.yaml first (clear SQLite directly) and save exact same targets -> must still sync!
    runtime.live_repo.replace_allocation_targets([])
    assert runtime.live_repo.list_allocation_targets() == []

    save_targets_res = (
        await mcp.call_tool(
            "app_save_profile_settings",
            {
                "section": "allocation_targets",
                "payload": {
                    "targets": [
                        {
                            "category": "s&p 500",
                            "target_pct": 40.0,
                            "drift_band_abs_pct": 2.5,
                            "drift_band_rel_pct": 20.0,
                            "preferred_ticker": "  VOO  ",
                        },
                        {
                            "category": "Tech",
                            "target_pct": 25.0,
                            "drift_band_abs_pct": 2.0,
                            "drift_band_rel_pct": 20.0,
                            "preferred_ticker": "   ",
                        },
                        {
                            "category": "US Fixed Income",
                            "target_pct": 35.0,
                            "drift_band_abs_pct": 2.0,
                            "drift_band_rel_pct": 20.0,
                            "preferred_ticker": "BND",
                        },
                    ],
                    "allocation_filters": {"contribution_usd": 2000.0, "mode": "cash_only"},
                },
            },
        )
    ).structured_content
    assert save_targets_res["status"] == "saved"
    assert save_targets_res["section"] == "allocation_targets"
    assert save_targets_res["rebalancing"]["contribution_usd"] == pytest.approx(2000.0)
    assert save_targets_res["rebalancing"]["target_sum_pct"] == pytest.approx(100.0)
    assert "available_categories" in save_targets_res
    assert "ticker_categories" in save_targets_res

    db_targets = {t["category"]: t for t in runtime.live_repo.list_allocation_targets()}
    assert set(db_targets.keys()) == {"S&P 500", "Tech", "US Fixed Income"}
    assert db_targets["S&P 500"]["preferred_ticker"] == "VOO"
    assert db_targets["Tech"]["preferred_ticker"] is None
    assert [t.category for t in runtime.live_profile.allocation_targets] == ["S&P 500", "Tech", "US Fixed Income"]

    # Reject invalid allocation_targets payloads
    for bad_payload in (
        {"targets": "not-a-list"},
        {"targets": [{"category": "   ", "target_pct": 50.0}]},
        {"targets": [{"category": "Uncategorized", "target_pct": 50.0}]},
        {"targets": [{"category": "__custom__", "target_pct": 50.0}]},
        {"targets": [{"category": "Bad\nCat", "target_pct": 50.0}]},
        {"targets": [{"category": "A" * 81, "target_pct": 50.0}]},
        {"targets": [{"category": "Tech", "target_pct": 50.0}, {"category": "tech", "target_pct": 50.0}]},
        {"targets": [{"category": "Tech", "target_pct": 120.0}]},
        {"targets": [{"category": "Tech", "target_pct": True}]},
        {"targets": [{"category": "Tech", "target_pct": float("nan")}]},
        {"targets": [{"category": "Tech", "target_pct": 50.0, "drift_band_abs_pct": 60.0}]},
        {"targets": [{"category": "Tech", "target_pct": 50.0, "drift_band_rel_pct": 250.0}]},
        {"targets": [{"category": "Tech", "target_pct": 50.0, "preferred_ticker": "X" * 33}]},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool(
                "app_save_profile_settings",
                {"section": "allocation_targets", "payload": bad_payload},
            )


async def test_import_sheets_bootstrap_setup_and_standalone_rebalancing_profile_sync(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())

    # Requiring at least one of the 4 JSON paths
    with pytest.raises(Exception):
        await mcp.call_tool("import_sheets_bootstrap", {})

    # 1. Standalone rebalancing_json_path syncs targets into BOTH SQLite AND live profile.yaml
    rebal_path = runtime.imports_dir / "rebal_targets.json"
    rebal_path.write_text(
        json.dumps(
            {
                "values": [
                    ["Investment Category", "Target Asset Allocation"],
                    ["S&P 500", "50%"],
                    ["International Equity", "30%"],
                    ["US Fixed Income", "20%"],
                    ["Total", "100%"],
                ]
            }
        ),
        encoding="utf-8",
    )
    rebal_res = (
        await mcp.call_tool("import_sheets_bootstrap", {"rebalancing_json_path": str(rebal_path)})
    ).structured_content
    assert rebal_res["status"] == "ok"
    assert rebal_res["rebalancing_targets"]["targets_imported"] == 3
    assert [t["category"] for t in runtime.live_repo.list_allocation_targets()] == [
        "S&P 500",
        "International Equity",
        "US Fixed Income",
    ]
    assert [t.category for t in runtime.live_profile.allocation_targets] == [
        "S&P 500",
        "International Equity",
        "US Fixed Income",
    ]
    # Persisted to profile.yaml on disk as well
    profile_text = (tmp_path / "profile.yaml").read_text(encoding="utf-8")
    assert "International Equity" in profile_text
    assert "target_pct: 50.0" in profile_text

    # 2. Standalone setup_json_path + combined tmoap_json_path applies Setup overrides during import
    setup_path = runtime.imports_dir / "setup_tab.json"
    setup_path.write_text(
        json.dumps(
            {
                "values": [
                    ["Ticker", "Currency", "Category"],
                    ["VOO", "USD", "S&P 500"],
                    ["QQQ", "USD", "Tech"],
                    ["BND", "USD", "US Fixed Income"],
                ]
            }
        ),
        encoding="utf-8",
    )
    tmoap_path = runtime.imports_dir / "tmoap_holdings.json"
    tmoap_path.write_text(
        json.dumps(
            {
                "values": [
                    ["Ticker", "Currency", "Category", "Quantity", "Cost Base", "Google Finance", "Manual"],
                    ["VOO", "USD", "S&P 500", "10", "450", "500", ""],
                    ["QQQ", "USD", "S&P 500", "20", "400", "450", ""],
                    ["BND", "USD", "S&P 500", "100", "72", "75", ""],
                ]
            }
        ),
        encoding="utf-8",
    )

    combo_res = (
        await mcp.call_tool(
            "import_sheets_bootstrap",
            {
                "setup_json_path": str(setup_path),
                "tmoap_json_path": str(tmoap_path),
                "rebalancing_json_path": str(rebal_path),
            },
        )
    ).structured_content
    assert combo_res["status"] == "ok"
    assert combo_res["setup"]["mappings_imported"] == 3
    assert combo_res["portfolio"]["holdings_imported"] == 3
    assert combo_res["portfolio"]["targets_imported"] == 3

    holdings_by_sym = {h["normalized_ticker"]: h["asset_category"] for h in runtime.live_repo.list_latest_holdings()}
    # Setup tab overrides MUST have won over stale S&P 500 column values in TMOAP sheet!
    assert holdings_by_sym == {"VOO": "S&P 500", "QQQ": "Tech", "BND": "US Fixed Income"}

    # 3. Path traversal outside imports_dir is rejected
    outside = tmp_path / "outside_setup.json"
    outside.write_text('{"values": [["Ticker", "Category"], ["VOO", "S&P 500"]]}', encoding="utf-8")
    with pytest.raises(Exception):
        await mcp.call_tool("import_sheets_bootstrap", {"setup_json_path": str(outside)})

    # 4. Corrupt profile.yaml prevents partial SQLite mutation during import_sheets_bootstrap(rebalancing_json_path=...)
    before_targets = runtime.live_repo.list_allocation_targets()
    profile_path = tmp_path / "profile.yaml"
    original_profile = profile_path.read_text(encoding="utf-8")
    profile_path.write_text(":::invalid yaml:: [", encoding="utf-8")
    rebal_alt = runtime.imports_dir / "rebal_alt.json"
    rebal_alt.write_text(
        json.dumps(
            {
                "values": [
                    ["Investment Category", "Target Asset Allocation"],
                    ["Tech", "100%"],
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(Exception, match="invalid or empty"):
        await mcp.call_tool("import_sheets_bootstrap", {"rebalancing_json_path": str(rebal_alt)})
    assert runtime.live_repo.list_allocation_targets() == before_targets
    profile_path.write_text(original_profile, encoding="utf-8")


async def test_loop1_review_regressions_control_chars_custom_case_rebal_reload_and_drift_bands(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())

    runtime.live_repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.10, "test")
    runtime.live_repo.upsert_institution(
        {"id": "b1", "name": "Demo Broker", "connector_type": "ibkr_flex", "country_group": "US"}
    )
    runtime.live_repo.upsert_account(
        {
            "id": "b1_tax",
            "institution_id": "b1",
            "name": "Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )
    runtime.live_repo.upsert_holding(
        {
            "account_id": "b1_tax",
            "as_of_date": "2026-11-27",
            "ticker": "ACME",
            "normalized_ticker": "ACME",
            "name": "Acme Corp",
            "asset_category": "US Equity",
            "currency": "USD",
            "quantity": 100.0,
            "cost_basis_local": 9_000.0,
            "market_price_local": 100.0,
            "market_value_local": 10_000.0,
            "market_value_usd": 10_000.0,
            "market_value_eur": 9_090.91,
            "source": "test",
        }
    )

    # 1. Control chars rejected BEFORE .strip() on ticker and preferred_ticker (e.g. trailing newline or tab)
    for bad_ticker in ("VOO\n", "\tVOO", "VOO\r\n", "VO\x00O"):
        with pytest.raises(Exception, match="control"):
            await mcp.call_tool("app_set_ticker_category", {"ticker": bad_ticker, "category": "S&P 500"})
        with pytest.raises(Exception, match="control"):
            await mcp.call_tool(
                "app_import_ticker_categories",
                {"mappings": [{"ticker": bad_ticker, "category": "S&P 500"}]},
            )
        with pytest.raises(Exception, match="control"):
            await mcp.call_tool(
                "app_save_profile_settings",
                {
                    "section": "allocation_targets",
                    "payload": {
                        "targets": [
                            {"category": "S&P 500", "target_pct": 100.0, "preferred_ticker": bad_ticker}
                        ]
                    },
                },
            )

    # 2. Custom category case-consistency across app_set_ticker_category -> app_import_ticker_categories
    await mcp.call_tool("app_set_ticker_category", {"ticker": "ACME", "category": "Core Innovators"})
    imp = (
        await mcp.call_tool(
            "app_import_ticker_categories",
            {"raw_text": "SYNTH1,core innovators\n"},
        )
    ).structured_content
    by_sym = {m["normalized_ticker"]: m["category"] for m in imp["ticker_categories"]}
    assert by_sym["ACME"] == "Core Innovators"
    assert by_sym["SYNTH1"] == "Core Innovators"

    # 3. open_financial_dashboard(tab="overview") includes ticker_categories and available_categories
    dash_ov = (await mcp.call_tool("open_financial_dashboard", {"tab": "overview"})).structured_content
    assert any(m["normalized_ticker"] == "ACME" for m in dash_ov["ticker_categories"])
    assert "Core Innovators" in dash_ov["available_categories"]

    # 4. app_save_profile_settings preserves custom drift bands and 0% targets (has_target=True) and clears cleanly
    saved = (
        await mcp.call_tool(
            "app_save_profile_settings",
            {
                "section": "allocation_targets",
                "payload": {
                    "targets": [
                        {
                            "category": "S&P 500",
                            "target_pct": 100.0,
                            "drift_band_abs_pct": 1.25,
                            "drift_band_rel_pct": 12.5,
                            "preferred_ticker": "VOO",
                        },
                        {
                            "category": "Tech",
                            "target_pct": 0.0,
                            "drift_band_abs_pct": 3.5,
                            "drift_band_rel_pct": 30.0,
                            "preferred_ticker": "QQQ",
                        },
                    ]
                },
            },
        )
    ).structured_content
    cats = {c["category"]: c for c in saved["rebalancing"]["categories"]}
    assert cats["S&P 500"]["has_target"] is True
    assert cats["S&P 500"]["drift_band_abs_pct"] == pytest.approx(1.25)
    assert cats["S&P 500"]["drift_band_rel_pct"] == pytest.approx(12.5)
    assert cats["Tech"]["has_target"] is True
    assert cats["Tech"]["target_pct"] == 0.0
    assert cats["Tech"]["drift_band_abs_pct"] == pytest.approx(3.5)
    assert cats["Core Innovators"]["has_target"] is False

    # 5. analyze_rebalancing reloads externally edited profile.yaml before computing plan
    profile_path = tmp_path / "profile.yaml"
    raw_yaml = profile_path.read_text(encoding="utf-8")
    profile_path.write_text(raw_yaml.replace("target_pct: 100.0", "target_pct: 85.0", 1), encoding="utf-8")
    rebal = (await mcp.call_tool("analyze_rebalancing", {})).structured_content
    rebal_cats = {c["category"]: c for c in rebal["categories"]}
    assert rebal_cats["S&P 500"]["target_pct"] == pytest.approx(85.0)

    # 6. Clearing targets with targets=[] empties BOTH profile.yaml and SQLite (live and demo modes)
    cleared = (
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "allocation_targets", "payload": {"targets": []}},
        )
    ).structured_content
    assert cleared["status"] == "saved"
    assert runtime.live_repo.list_allocation_targets() == []
    assert runtime.live_profile.allocation_targets == []

    await mcp.call_tool("load_demo_data", {"reset": True})
    assert len(runtime.repo.list_allocation_targets()) > 0
    await mcp.call_tool(
        "app_save_profile_settings",
        {"section": "allocation_targets", "payload": {"targets": []}},
    )
    assert runtime.repo.list_allocation_targets() == []
    assert runtime.profile.allocation_targets == []


async def test_loop2_review_regressions_intra_batch_custom_case_and_bootstrap_precheck(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())

    # 1. Intra-batch custom category case consistency across raw_text, mappings, and combined batches
    res_raw = (
        await mcp.call_tool(
            "app_import_ticker_categories",
            {"raw_text": "SYNTH1,Alpha Compounders\nSYNTH2,alpha compounders\n"},
        )
    ).structured_content
    map_raw = {m["normalized_ticker"]: m["category"] for m in res_raw["ticker_categories"]}
    assert map_raw["SYNTH1"] == "Alpha Compounders"
    assert map_raw["SYNTH2"] == "Alpha Compounders"

    res_map = (
        await mcp.call_tool(
            "app_import_ticker_categories",
            {
                "mappings": [
                    {"ticker": "SYNTH3", "category": "Beta Leaders"},
                    {"ticker": "SYNTH4", "category": "beta leaders"},
                ]
            },
        )
    ).structured_content
    map_struct = {m["normalized_ticker"]: m["category"] for m in res_map["ticker_categories"]}
    assert map_struct["SYNTH3"] == "Beta Leaders"
    assert map_struct["SYNTH4"] == "Beta Leaders"

    res_mix = (
        await mcp.call_tool(
            "app_import_ticker_categories",
            {
                "raw_text": "SYNTH5,Gamma Theme\n",
                "mappings": [{"ticker": "SYNTH6", "category": "gamma theme"}],
            },
        )
    ).structured_content
    map_mix = {m["normalized_ticker"]: m["category"] for m in res_mix["ticker_categories"]}
    assert map_mix["SYNTH5"] == "Gamma Theme"
    assert map_mix["SYNTH6"] == "Gamma Theme"

    # 2. import_sheets_bootstrap pre-validates confinement/readability of ALL paths before mutating profile.yaml or SQLite
    rebal_valid = runtime.imports_dir / "rebal_precheck.json"
    rebal_valid.write_text(
        json.dumps(
            {
                "values": [
                    ["Investment Category", "Target Asset Allocation"],
                    ["Tech", "100%"],
                ]
            }
        ),
        encoding="utf-8",
    )
    outside_setup = tmp_path / "outside_precheck_setup.json"
    outside_setup.write_text('{"values": [["Ticker", "Category"], ["VOO", "S&P 500"]]}', encoding="utf-8")
    corrupt_nw = runtime.imports_dir / "corrupt_nw.json"
    corrupt_nw.write_text("{not valid json", encoding="utf-8")
    missing_tmoap = runtime.imports_dir / "does_not_exist.json"
    null_values_setup = runtime.imports_dir / "null_values_setup.json"
    null_values_setup.write_text('{"values": null}', encoding="utf-8")
    int_values_setup = runtime.imports_dir / "int_values_setup.json"
    int_values_setup.write_text('{"values": 123}', encoding="utf-8")
    str_values_setup = runtime.imports_dir / "str_values_setup.json"
    str_values_setup.write_text('{"values": "abc"}', encoding="utf-8")

    profile_path = tmp_path / "profile.yaml"
    orig_profile_text = profile_path.read_text(encoding="utf-8")
    orig_db_targets = runtime.live_repo.list_allocation_targets()
    orig_profile_targets = [t.model_dump() for t in runtime.live_profile.allocation_targets]

    for bad_call in (
        {"rebalancing_json_path": str(rebal_valid), "setup_json_path": str(outside_setup)},
        {"rebalancing_json_path": str(rebal_valid), "net_worth_json_path": str(corrupt_nw)},
        {"rebalancing_json_path": str(rebal_valid), "tmoap_json_path": str(missing_tmoap)},
        {"rebalancing_json_path": str(rebal_valid), "setup_json_path": str(null_values_setup)},
        {"rebalancing_json_path": str(rebal_valid), "setup_json_path": str(int_values_setup)},
        {"rebalancing_json_path": str(rebal_valid), "setup_json_path": str(str_values_setup)},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("import_sheets_bootstrap", bad_call)
        assert runtime.live_repo.list_allocation_targets() == orig_db_targets
        assert [t.model_dump() for t in runtime.live_profile.allocation_targets] == orig_profile_targets
        assert profile_path.read_text(encoding="utf-8") == orig_profile_text


async def test_import_sheets_bootstrap_row_warnings_targets_last_and_demo_source_categories(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    profile_path = tmp_path / "profile.yaml"

    # 1. Invalid `Uncategorized: 2%` row in rebalancing.json is skipped with a warning without aborting bootstrap
    rebal_with_bad_row = runtime.imports_dir / "rebal_with_uncat.json"
    rebal_with_bad_row.write_text(
        json.dumps(
            {
                "values": [
                    ["Investment Category", "Target Asset Allocation"],
                    ["S&P 500", "60%"],
                    ["Uncategorized", "2%"],
                    ["US Fixed Income", "40%"],
                    ["Total", "102%"],
                ]
            }
        ),
        encoding="utf-8",
    )
    warn_res = (
        await mcp.call_tool("import_sheets_bootstrap", {"rebalancing_json_path": str(rebal_with_bad_row)})
    ).structured_content
    assert warn_res["status"] == "ok"
    assert warn_res["targets_imported"] == 2
    assert warn_res["rebalancing_targets"]["targets_imported"] == 2
    assert any("Uncategorized" in w for w in warn_res["warnings"])
    assert any("Uncategorized" in w for w in warn_res["rebalancing_warnings"])
    assert [t["category"] for t in runtime.live_repo.list_allocation_targets()] == ["S&P 500", "US Fixed Income"]
    assert [t.category for t in runtime.live_profile.allocation_targets] == ["S&P 500", "US Fixed Income"]

    # 2. Targets commit LAST: valid rebalancing.json paired with valid-JSON-but-malformed holdings/net_worth
    #    leaves existing allocation_targets untouched in BOTH profile.yaml and SQLite!
    orig_profile_text = profile_path.read_text(encoding="utf-8")
    orig_db_targets = runtime.live_repo.list_allocation_targets()
    orig_profile_targets = [t.model_dump() for t in runtime.live_profile.allocation_targets]

    rebal_new = runtime.imports_dir / "rebal_new.json"
    rebal_new.write_text(
        json.dumps(
            {
                "values": [
                    ["Investment Category", "Target Asset Allocation"],
                    ["Tech", "100%"],
                ]
            }
        ),
        encoding="utf-8",
    )
    malformed_tmoap = runtime.imports_dir / "malformed_tmoap.json"
    malformed_tmoap.write_text(
        json.dumps({"values": [["WrongHeader1", "WrongHeader2"], ["VOO", "10"]]}),
        encoding="utf-8",
    )
    malformed_nw = runtime.imports_dir / "malformed_nw.json"
    malformed_nw.write_text(
        json.dumps({"values": [["NotDate", "NotTotal"], ["2026-01-01", "100"]]}),
        encoding="utf-8",
    )

    for bad_combo in (
        {"rebalancing_json_path": str(rebal_new), "tmoap_json_path": str(malformed_tmoap)},
        {"rebalancing_json_path": str(rebal_new), "net_worth_json_path": str(malformed_nw)},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("import_sheets_bootstrap", bad_combo)
        assert runtime.live_repo.list_allocation_targets() == orig_db_targets
        assert [t.model_dump() for t in runtime.live_profile.allocation_targets] == orig_profile_targets
        assert profile_path.read_text(encoding="utf-8") == orig_profile_text

    # 3. Corrupt profile.yaml fails fast BEFORE net_worth_json_path mutates SQLite
    valid_nw = runtime.imports_dir / "valid_nw.json"
    valid_nw.write_text(
        json.dumps(
            {
                "values": [
                    ["Date", "Total USD", "Total EUR", "USD/EUR", "Stock Brokers", "Cash"],
                    ["2026-01-31", "100000", "90909", "1.10", "80000", "20000"],
                ]
            }
        ),
        encoding="utf-8",
    )
    before_snaps = runtime.live_repo.list_net_worth_snapshots()
    profile_path.write_text(":::corrupt yaml:: [", encoding="utf-8")
    with pytest.raises(Exception, match="invalid or empty"):
        await mcp.call_tool(
            "import_sheets_bootstrap",
            {"rebalancing_json_path": str(rebal_new), "net_worth_json_path": str(valid_nw)},
        )
    assert runtime.live_repo.list_net_worth_snapshots() == before_snaps
    assert runtime.live_repo.list_allocation_targets() == orig_db_targets
    profile_path.write_text(orig_profile_text, encoding="utf-8")

    # 4. Demo mode keeps its explicit 6 targets (in both demo_ledger.db and fresh-attach demo_profile)
    #    and preserves demo holdings' explicit source_category across Auto-Categorize!
    await mcp.call_tool("load_demo_data", {"reset": True})
    expected_demo_targets = {
        "S&P 500": 30.0,
        "US Fixed Income": 15.0,
        "International Equity": 20.0,
        "European Equity": 15.0,
        "Growth": 10.0,
        "REIT": 10.0,
    }
    assert {t["category"]: t["target_pct"] for t in runtime.repo.list_allocation_targets()} == expected_demo_targets
    assert {t.category: t.target_pct for t in runtime.profile.allocation_targets} == expected_demo_targets

    demo_reclass = (await mcp.call_tool("app_reclassify_holdings", {})).structured_content
    assert demo_reclass["updated_count"] == 0
    demo_holdings = {h["normalized_ticker"]: h["asset_category"] for h in runtime.repo.list_latest_holdings()}
    assert demo_holdings["ACME"] == "Growth"
    assert demo_holdings["QQQ"] == "Growth"
    assert demo_holdings["AGGH"] == "US Fixed Income"

    # Fresh server attaching to already-seeded demo_ledger.db keeps the 6 demo profile targets too
    mcp2, runtime2 = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    assert {t.category: t.target_pct for t in runtime2.profile.allocation_targets} == expected_demo_targets

    # 5. All-invalid rebalancing_json_path (0 valid targets + warnings) preserves existing live targets untouched
    await mcp.call_tool("switch_data_mode", {"mode": "live"})
    before_all_bad_db = runtime.live_repo.list_allocation_targets()
    before_all_bad_profile = [t.model_dump() for t in runtime.live_profile.allocation_targets]
    before_all_bad_yaml = profile_path.read_text(encoding="utf-8")

    rebal_all_invalid = runtime.imports_dir / "rebal_all_invalid.json"
    rebal_all_invalid.write_text(
        json.dumps(
            {
                "values": [
                    ["Investment Category", "Target Asset Allocation"],
                    ["Uncategorized", "100%"],
                ]
            }
        ),
        encoding="utf-8",
    )
    all_bad_res = (
        await mcp.call_tool("import_sheets_bootstrap", {"rebalancing_json_path": str(rebal_all_invalid)})
    ).structured_content
    assert all_bad_res["status"] == "ok"
    assert all_bad_res["targets_imported"] == 0
    assert all_bad_res["rebalancing_targets"]["targets_imported"] == 0
    assert any("Uncategorized" in w for w in all_bad_res["warnings"])
    assert any("Uncategorized" in w for w in all_bad_res["rebalancing_warnings"])
    assert runtime.live_repo.list_allocation_targets() == before_all_bad_db
    assert [t.model_dump() for t in runtime.live_profile.allocation_targets] == before_all_bad_profile
    assert profile_path.read_text(encoding="utf-8") == before_all_bad_yaml

    # 6. Post-setup/tmoap custom-category target re-canonicalization matches setup's custom label casing
    setup_custom = runtime.imports_dir / "setup_custom_case.json"
    setup_custom.write_text(
        json.dumps(
            {
                "values": [
                    ["Ticker", "Currency", "Category"],
                    ["SYNTH1", "USD", "Core Compounders"],
                ]
            }
        ),
        encoding="utf-8",
    )
    rebal_custom = runtime.imports_dir / "rebal_custom_case.json"
    rebal_custom.write_text(
        json.dumps(
            {
                "values": [
                    ["Investment Category", "Target Asset Allocation"],
                    ["S&P 500", "80%"],
                    ["core compounders", "20%"],
                ]
            }
        ),
        encoding="utf-8",
    )
    custom_res = (
        await mcp.call_tool(
            "import_sheets_bootstrap",
            {"setup_json_path": str(setup_custom), "rebalancing_json_path": str(rebal_custom)},
        )
    ).structured_content
    assert custom_res["status"] == "ok"
    assert custom_res["targets_imported"] == 2
    assert {t["category"] for t in runtime.live_repo.list_allocation_targets()} == {"S&P 500", "Core Compounders"}
    assert [t.category for t in runtime.live_profile.allocation_targets] == ["S&P 500", "Core Compounders"]
    assert "Core Compounders" in profile_path.read_text(encoding="utf-8")


async def test_ingestion_and_reviewed_holding_auto_unblock_prices(tmp_path: Path) -> None:
    """ingest_documents, record_parsed_statement, and import_sheets_bootstrap auto-unblock unpriced holdings via market_data_global."""
    from datetime import datetime

    from financial_planner.connectors.market_data import MarketDataConnector

    today_str = datetime.now(UTC).strftime("%Y-%m-%d")
    quoted: list[str] = []
    md_mock = MarketDataConnector(
        benchmarks=["^GSPC"],
        price_fetcher=lambda s: quoted.append(s) or {"VTWO": 112.0, "IWM": 220.0, "VEA": 52.0, "EURUSD=X": 1.10}.get(s),
        benchmark_fetcher=lambda _: [("2026-12-01", 6000.0)],
    )
    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=MemorySecretStore(),
        connector_overrides=[md_mock],
    )
    runtime.live_repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")

    # 1. ingest_documents with an unpriced broker CSV automatically quotes VTWO and updates Net Worth
    csv_path = runtime.imports_dir / "unpriced_positions.csv"
    csv_path.write_text(
        "Ticker,Currency,Category,Quantity,Price,Account\n"
        "VTWO,USD,Small Cap,10,0,demo_broker\n",
        encoding="utf-8",
    )
    ing = (
        await mcp.call_tool(
            "ingest_documents",
            {"source": "local_import", "manifest": [{"local_path": str(csv_path), "filename": csv_path.name}]},
        )
    ).structured_content
    assert ing["parsed"] == 1
    assert ing["price_resolution"]["holdings_updated"] == 1
    assert "VTWO" in quoted
    nw = (await mcp.call_tool("get_net_worth_summary", {})).structured_content
    assert nw["totals"]["brokers_usd"] == pytest.approx(1120.0, abs=0.05)

    # 2. record_parsed_statement(holding_snapshot) omitting price auto-quotes IWM
    quoted.clear()
    txt_path = runtime.imports_dir / "manual_stmt.txt"
    txt_path.write_text("Manual Broker Statement\nHolding: IWM 5 shares\n", encoding="utf-8")
    needs_rev = (
        await mcp.call_tool(
            "ingest_documents",
            {"source": "local_import", "manifest": [{"local_path": str(txt_path), "filename": txt_path.name}]},
        )
    ).structured_content
    assert needs_rev["needs_review_count"] == 1
    doc_id = needs_rev["needs_review"][0]["document_id"]
    acct_id = runtime.live_repo.list_accounts()[0]["id"]
    rec = (
        await mcp.call_tool(
            "record_parsed_statement",
            {
                "document_id": doc_id,
                "record_type": "holding_snapshot",
                "payload": {
                    "account_id": acct_id,
                    "ticker": "IWM",
                    "as_of_date": today_str,
                    "quantity": 5.0,
                    "currency": "USD",
                },
            },
        )
    ).structured_content
    assert rec["status"] == "parsed"
    assert rec["price_resolution"]["holdings_updated"] == 1
    assert quoted == ["IWM"]
    latest = {h["normalized_ticker"]: h for h in runtime.live_repo.list_latest_holdings()}
    assert latest["IWM"]["market_value_usd"] == pytest.approx(1100.0)

    # 3. import_sheets_bootstrap(tmoap_json_path=...) with an unpriced holding auto-quotes VEA and updates Net Worth
    quoted.clear()
    tmoap_json = runtime.imports_dir / "tmoap_unpriced.json"
    tmoap_json.write_text(
        json.dumps(
            [
                ["Stock / ETF Ticker Symbol", "Currency", "Investment Category", "Quantity of Units", "Cost Base", "Market Value (from Google Finance)", "Market Value (MANUAL INPUT)"],
                ["VEA", "USD", "International Equity", "20", "900.00", "0.00", ""],
            ]
        ),
        encoding="utf-8",
    )
    boot = (
        await mcp.call_tool("import_sheets_bootstrap", {"tmoap_json_path": str(tmoap_json)})
    ).structured_content
    assert boot["status"] == "ok"
    assert boot["price_resolution"]["holdings_updated"] == 1
    assert quoted == ["VEA"]
    latest_after_boot = {h["normalized_ticker"]: h for h in runtime.live_repo.list_latest_holdings()}
    assert latest_after_boot["VEA"]["market_value_usd"] == pytest.approx(1040.0)


async def test_post_write_price_unblock_lifecycle_demo_scoping_and_recommit_regressions(tmp_path: Path) -> None:
    """PR #33 deep-review MCP regressions: async lifecycle lock, Demo Mode zero-network guard, record_parsed_statement summary refresh & re-commit, reprocessed needs_review scoping, and offline bootstrap warning merge."""
    import asyncio
    from datetime import datetime
    from typing import Any

    from financial_planner.connectors.market_data import MarketDataConnector

    today_str = datetime.now(UTC).strftime("%Y-%m-%d")

    # 1. Lifecycle concurrency guard: switch_data_mode / load_demo_data blocked while ingest_documents awaits Yahoo!
    in_flight = asyncio.Event()
    release_quote = asyncio.Event()

    class _SlowMdConnector:
        connector_type = "market_data"
        uses_live_network = False

        async def check_health(self, institution: dict) -> Any:
            from financial_planner.connectors.base import HealthStatus

            return HealthStatus(institution_id=institution["id"], ok=True, has_credentials=True)

        async def sync(self, institution: dict, repo: Any, force: bool = False) -> Any:
            del institution, repo, force
            raise AssertionError("Expected targeted resolve_unpriced_holdings")

        async def resolve_unpriced_holdings(
            self,
            institution: dict,
            repo: Any,
            *,
            unpriced_holdings: list[dict[str, Any]],
            fallback_prices: Any = None,
        ) -> Any:
            in_flight.set()
            await release_quote.wait()
            inner = MarketDataConnector(price_fetcher=lambda s: {"VTWO": 115.0, "IWM": 225.0, "EURUSD=X": 1.10}.get(s))
            return await inner.resolve_unpriced_holdings(
                institution,
                repo,
                unpriced_holdings=unpriced_holdings,
                fallback_prices=fallback_prices,
            )

    mcp, runtime = create_server(
        data_dir=tmp_path / "live_case",
        demo=False,
        secret_store=MemorySecretStore(),
        connector_overrides=[_SlowMdConnector()],
    )
    runtime.live_repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")

    # Pre-seed an unrelated unpriced holding in the same account to prove exact doc-scoped targeting!
    runtime.live_repo.upsert_institution(
        {"id": "statement_imports", "name": "Statement Imports", "connector_type": "browser_fallback", "country_group": "GLOBAL"}
    )
    runtime.live_repo.upsert_account(
        {"id": "demo_broker", "institution_id": "statement_imports", "name": "Demo Broker", "account_type": "taxable", "currency": "USD"}
    )
    runtime.live_repo.upsert_holding(
        {
            "account_id": "demo_broker", "as_of_date": today_str, "ticker": "UNRELATED", "normalized_ticker": "UNRELATED",
            "asset_category": "Single Stock", "currency": "USD", "quantity": 1.0,
            "market_price_local": 0.0, "market_value_local": 0.0, "market_value_usd": 0.0, "market_value_eur": 0.0, "source": "manual",
        }
    )

    csv_path = runtime.imports_dir / "slow_positions.csv"
    csv_path.write_text("Ticker,Currency,Category,Quantity,Price,Account\nVTWO,USD,Small Cap,10,0,demo_broker\n", encoding="utf-8")

    ingest_task = asyncio.create_task(
        mcp.call_tool(
            "ingest_documents",
            {"source": "local_import", "manifest": [{"local_path": str(csv_path), "filename": csv_path.name}]},
        )
    )
    await asyncio.wait_for(in_flight.wait(), timeout=5.0)
    with pytest.raises(Exception, match="in progress"):
        await mcp.call_tool("switch_data_mode", {"mode": "demo"})
    with pytest.raises(Exception, match="in progress"):
        await mcp.call_tool("load_demo_data", {"reset": False})
    release_quote.set()
    ing_res = (await ingest_task).structured_content
    assert ing_res["price_resolution"]["holdings_updated"] == 1
    latest_live = {h["normalized_ticker"]: h for h in runtime.live_repo.list_latest_holdings() if h["account_id"] == "demo_broker"}
    assert latest_live["VTWO"]["market_value_usd"] == pytest.approx(1150.0)
    # Unrelated pre-existing unpriced holding in the same account MUST NOT be touched!
    assert latest_live["UNRELATED"]["market_price_local"] == 0.0

    # 2. record_parsed_statement(holding_snapshot): re-committing an already-unpriced key enters scope,
    #    refreshes res["summary"]["market_value_local"] and extracted_summary_json, and rejects negative prices!
    in_flight.clear()
    release_quote.set()
    runtime.live_repo.upsert_holding(
        {
            "account_id": "demo_broker", "as_of_date": today_str, "ticker": "IWM", "normalized_ticker": "IWM",
            "asset_category": "Small Cap", "currency": "USD", "quantity": 4.0,
            "market_price_local": 0.0, "market_value_local": 0.0, "market_value_usd": 0.0, "market_value_eur": 0.0, "source": "manual",
        }
    )
    doc_id = runtime.live_repo.record_ingested_document(
        {
            "source_type": "local_import",
            "filename": "recommit_iwm.txt",
            "file_hash_sha256": "b" * 64,
            "status": "needs_review",
        }
    )
    rec = (
        await mcp.call_tool(
            "record_parsed_statement",
            {
                "document_id": doc_id,
                "record_type": "holding_snapshot",
                "payload": {
                    "account_id": "demo_broker",
                    "ticker": "IWM",
                    "as_of_date": today_str,
                    "quantity": 4.0,
                    "currency": "USD",
                },
            },
        )
    ).structured_content
    assert rec["price_resolution"]["holdings_updated"] == 1
    assert rec["summary"]["market_value_local"] == pytest.approx(900.0)
    assert rec["summary"]["market_price_local"] == pytest.approx(225.0)
    with runtime.live_repo.connect() as conn:
        stored_sum = json.loads(
            conn.execute("SELECT extracted_summary_json FROM ingested_documents WHERE id = ?", (doc_id,)).fetchone()[0]
        )
    assert stored_sum["market_value_local"] == pytest.approx(900.0)

    # Negative price on holding_snapshot still raises ValueError
    with pytest.raises(Exception, match="between"):
        await mcp.call_tool(
            "record_parsed_statement",
            {
                "document_id": doc_id,
                "record_type": "holding_snapshot",
                "payload": {
                    "account_id": "demo_broker",
                    "ticker": "IWM",
                    "as_of_date": today_str,
                    "quantity": 4.0,
                    "market_price_local": -10.0,
                },
            },
        )

    # 3. Reprocessed needs_review document (doc_id <= max_doc_id_before) still resolves unpriced holding!
    reproc_csv = runtime.imports_dir / "reproc_vtwo.csv"
    reproc_csv.write_text("Ticker,Currency,Category,Quantity,Price,Account\nVTWO,USD,Small Cap,8,0,demo_broker\n", encoding="utf-8")
    import hashlib

    reproc_hash = hashlib.sha256(reproc_csv.read_bytes()).hexdigest()
    # Record a pre-existing needs_review doc with an older id, then create a newer doc so existing_id < max_doc_id_before
    older_doc_id = runtime.live_repo.record_ingested_document(
        {
            "source_type": "local_import",
            "filename": reproc_csv.name,
            "file_hash_sha256": reproc_hash,
            "status": "needs_review",
        }
    )
    newer_doc_id = runtime.live_repo.record_ingested_document(
        {
            "source_type": "local_import",
            "filename": "later_dummy.pdf",
            "file_hash_sha256": "c" * 64,
            "status": "parsed",
        }
    )
    assert older_doc_id < newer_doc_id
    # Put VTWO back to 0 so it's in pre_unpriced_keys before reprocess
    runtime.live_repo.upsert_holding(
        {
            "account_id": "demo_broker", "as_of_date": today_str, "ticker": "VTWO", "normalized_ticker": "VTWO",
            "asset_category": "Small Cap", "currency": "USD", "quantity": 8.0,
            "market_price_local": 0.0, "market_value_local": 0.0, "market_value_usd": 0.0, "market_value_eur": 0.0, "source": "csv_statement",
        }
    )
    reproc_res = (
        await mcp.call_tool(
            "ingest_documents",
            {
                "source": "local_import",
                "manifest": [{"local_path": str(reproc_csv), "filename": reproc_csv.name}],
                "reprocess_needs_review": True,
            },
        )
    ).structured_content
    assert reproc_res["parsed"] == 1
    assert reproc_res["price_resolution"]["holdings_updated"] == 1
    assert {h["normalized_ticker"]: h["market_price_local"] for h in runtime.live_repo.list_latest_holdings() if h["account_id"] == "demo_broker"}["VTWO"] == pytest.approx(115.0)

    # 4. Disabled market_data_global during import_sheets_bootstrap falls back offline & merges warnings
    with runtime.live_repo.connect() as conn:
        conn.execute("UPDATE institutions SET enabled = 0 WHERE id = 'market_data_global'")
    tmoap_json = runtime.imports_dir / "tmoap_offline.json"
    tmoap_json.write_text(
        json.dumps(
            [
                ["Stock / ETF Ticker Symbol", "Currency", "Investment Category", "Quantity of Units", "Cost Base", "Market Value (from Google Finance)", "Market Value (MANUAL INPUT)"],
                ["VTWO", "USD", "Small Cap", "5", "400.00", "0.00", ""],
            ]
        ),
        encoding="utf-8",
    )
    boot_off = (await mcp.call_tool("import_sheets_bootstrap", {"tmoap_json_path": str(tmoap_json)})).structured_content
    assert boot_off["price_resolution"]["source"] == "last_known_price"
    assert boot_off["price_resolution"]["holdings_updated"] == 1
    assert any("fell back to last known price" in w for w in boot_off.get("warnings", []))

    # 5. Demo Mode with default live MarketDataConnector MUST NEVER make outbound Yahoo network calls
    mcp_demo, runtime_demo = create_server(
        data_dir=tmp_path / "demo_case",
        demo=True,
        secret_store=MemorySecretStore(),
    )
    demo_acct = runtime_demo.repo.list_accounts()[0]["id"]
    demo_doc_id = runtime_demo.repo.record_ingested_document(
        {
            "source_type": "local_import",
            "filename": "demo_unpriced.txt",
            "file_hash_sha256": "d" * 64,
            "status": "needs_review",
        }
    )
    # Without connector_overrides, default MarketDataConnector.uses_live_network is True -> Demo Mode MUST run offline fallback!
    demo_rec = (
        await mcp_demo.call_tool(
            "record_parsed_statement",
            {
                "document_id": demo_doc_id,
                "record_type": "holding_snapshot",
                "payload": {
                    "account_id": demo_acct,
                    "ticker": "VTI",
                    "as_of_date": today_str,
                    "quantity": 2.0,
                    "currency": "USD",
                },
            },
        )
    ).structured_content
    assert demo_rec["price_resolution"]["source"] == "last_known_price"
    assert any("demo mode offline fallback" in w for w in demo_rec["price_resolution"]["warnings"])


def test_mcp_server_cli_exits_zero_on_sigterm(tmp_path: Path) -> None:
    """POSIX SIGTERM during stdio MCP execution must exit 0 instead of 143 so hosts reload cleanly."""
    import select
    import signal
    import subprocess
    import sys

    if not hasattr(signal, "SIGTERM") or sys.platform == "win32":
        pytest.skip("POSIX SIGTERM clean-exit test only applies on Unix")

    proc = subprocess.Popen(
        [sys.executable, "-m", "financial_planner.main", "--data-dir", str(tmp_path / "sigterm_data")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        # Send MCP initialize over stdio so we verify SIGTERM after FastMCP's event loop is actively serving.
        init_req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "sigterm-test", "version": "1.0"},
                },
            }
        )
        proc.stdin.write((init_req + "\n").encode("utf-8"))
        proc.stdin.flush()
        ready, _, _ = select.select([proc.stdout], [], [], 15.0)
        assert ready, "Timed out waiting for MCP initialize response over stdio"
        response_line = proc.stdout.readline().decode("utf-8", errors="replace")
        assert '"result"' in response_line, f"Expected MCP initialize response, got: {response_line!r}"

        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10)
        assert rc == 0, f"Expected exit code 0 on SIGTERM (not 143), got {rc}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()


def test_mcp_server_cli_exits_zero_on_sigterm_after_stdin_eof(tmp_path: Path) -> None:
    """Closing stdin (EOF) followed by SIGTERM during Python teardown must exit 0, not -15/143."""
    import select
    import signal
    import subprocess
    import sys
    import time

    if not hasattr(signal, "SIGTERM") or sys.platform == "win32":
        pytest.skip("POSIX SIGTERM clean-exit test only applies on Unix")

    proc = subprocess.Popen(
        [sys.executable, "-m", "financial_planner.main", "--data-dir", str(tmp_path / "sigterm_eof_data")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        init_req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "sigterm-eof-test", "version": "1.0"},
                },
            }
        )
        proc.stdin.write((init_req + "\n").encode("utf-8"))
        proc.stdin.flush()
        ready, _, _ = select.select([proc.stdout], [], [], 15.0)
        assert ready, "Timed out waiting for MCP initialize response over stdio"
        response_line = proc.stdout.readline().decode("utf-8", errors="replace")
        assert '"result"' in response_line, f"Expected MCP initialize response, got: {response_line!r}"

        # Mirror MCP host shutdown: close stdin so mcp.run() returns cleanly, then send SIGTERM
        # repeatedly during Py_FinalizeEx teardown to verify SIG_IGN prevents -15 / 143.
        proc.stdin.close()
        deadline = time.monotonic() + 10.0
        time.sleep(0.02)
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        rc = proc.wait(timeout=10)
        assert rc == 0, f"Expected exit code 0 on SIGTERM after stdin EOF (not -15/143), got {rc}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()


def test_cli_sigterm_disposition_standalone_vs_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standalone `cli()` (argv=None) leaves SIG_IGN on clean exit; in-process/error calls restore prior handler."""
    import signal
    import sys

    from financial_planner import main as fp_main

    if not hasattr(signal, "SIGTERM") or sys.platform == "win32":
        pytest.skip("POSIX SIGTERM disposition test only applies on Unix")

    class _FakeMcp:
        def __init__(self, *, fail: bool = False) -> None:
            self._fail = fail

        def run(self) -> None:
            if self._fail:
                raise RuntimeError("boom")

    orig = signal.getsignal(signal.SIGTERM)
    try:
        # 1. Explicit argv (in-process caller): restores prior handler on clean exit
        monkeypatch.setattr(fp_main, "create_server", lambda **_kw: (_FakeMcp(), None))
        fp_main.cli(["--data-dir", str(tmp_path / "inproc")])
        assert signal.getsignal(signal.SIGTERM) == orig

        # 2. Standalone process (argv=None) on clean exit: leaves SIG_IGN for Py_FinalizeEx
        monkeypatch.setattr(sys, "argv", ["financial-planner-mcp", "--data-dir", str(tmp_path / "standalone")])
        fp_main.cli()
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN

        # Reset and verify unhandled exception restores prior handler even when argv=None
        signal.signal(signal.SIGTERM, orig)
        monkeypatch.setattr(fp_main, "create_server", lambda **_kw: (_FakeMcp(fail=True), None))
        with pytest.raises(RuntimeError, match="boom"):
            fp_main.cli()
        assert signal.getsignal(signal.SIGTERM) == orig
    finally:
        signal.signal(signal.SIGTERM, orig)


async def test_analyst_dashboard_state_filters_and_validation(tmp_path: Path) -> None:
    """`app_get_dashboard_state(tab='analyst')` honors risk_free_rate, primary_benchmark & custom_benchmark and rejects malformed filters."""
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    res = await mcp.call_tool(
        "app_get_dashboard_state",
        {
            "tab": "analyst",
            "currency": "USD",
            "filters": {
                "timeframe": "3Y",
                "benchmarks": ["^GSPC", "60/40"],
                "risk_free_rate": 0.035,
                "primary_benchmark": "CUSTOM",
                "custom_benchmark": {"VT": 0.7, "AGG": 0.3},
            },
        },
    )
    analyst = res.structured_content["analyst"]
    assert analyst["timeframe"] == "3Y"
    assert analyst["risk_free_rate_pct"] == 3.5
    assert analyst["primary_benchmark"] == "CUSTOM"
    assert analyst["xray"]["holdings_risk"]["benchmark_symbol"] == "CUSTOM"
    by_sym = {b["symbol"]: b for b in analyst["benchmarks"]}
    assert "CUSTOM" in by_sym and by_sym["CUSTOM"]["available"] is True
    assert by_sym["CUSTOM"]["r_squared_pct"] is not None

    # Empty custom_benchmark / blank risk_free_rate / empty benchmarks fall back cleanly
    norm_res = await mcp.call_tool(
        "app_get_dashboard_state",
        {
            "tab": "analyst",
            "currency": "USD",
            "filters": {"benchmarks": [], "risk_free_rate": "", "custom_benchmark": {}},
        },
    )
    assert norm_res.structured_content["analyst"]["risk_free_rate_pct"] == 4.0
    assert len(norm_res.structured_content["analyst"]["benchmarks"]) == 2

    for bad_filters in (
        {"risk_free_rate": True},
        {"risk_free_rate": False},
        {"risk_free_rate": 2.5},
        {"risk_free_rate": "nan"},
        {"primary_benchmark": "bad\x00sym"},
        {"primary_benchmark": "csi\x9bsym"},
        {"primary_benchmark": "bidi\u202esym"},
        {"primary_benchmark": "line\u2028sep"},
        {"primary_benchmark": "A" * 25},
        {"primary_benchmark": "Portfolio"},
        {"primary_benchmark": 123},
        {"benchmarks": "not-a-list"},
        {"benchmarks": ["^GSPC"] * 13},
        {"benchmarks": ["bad\x00sym"]},
        {"benchmarks": ["A" * 25]},
        {"benchmarks": ["date"]},
        {"benchmarks": [123]},
        {"custom_benchmark": "not-a-dict"},
        {"custom_benchmark": {"": 1.0}},
        {"custom_benchmark": {"bad\x00": 1.0}},
        {"custom_benchmark": {"A" * 25: 1.0}},
        {"custom_benchmark": {"year": 1.0}},
        {"custom_benchmark": {"VT": 0.0}},
        {"custom_benchmark": {"VT": -0.5}},
        {"custom_benchmark": {"VT": 2e6}},
        {"custom_benchmark": {"VT": True}},
        {"custom_benchmark": {f"S{i}": 1.0 for i in range(11)}},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool(
                "app_get_dashboard_state",
                {"tab": "analyst", "currency": "USD", "filters": bad_filters},
            )



