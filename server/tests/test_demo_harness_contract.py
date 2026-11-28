"""Offline Python contract & ASGI test suite for the Demo-Data All-Tabs Test Harness.

Verifies:
1. All 8 dashboard tabs x (USD, EUR) for both `open_financial_dashboard` and
   `app_get_dashboard_state` in isolated demo mode: strict JSON (`allow_nan=False`),
   payload byte-size budgets (<200 KB entrypoint, <1 MiB app state), and exact
   nested schema keys matching `ui/src/types.ts` with non-empty demo values.
2. Interactive filter matrix round-trips across Allocation, Analyst, Tax,
   Spending, and Planning tabs.
3. ASGI contract tests for `create_harness_app()` via `httpx.AsyncClient(ASGITransport)`:
   health probe, host shell HTML, strict CSP & 503 guard on `/app/dashboard.html`,
   wire-format `structuredContent` + app visibility enforcement + error envelopes,
   ephemeral reset (`demo`, `empty_live`, `seed_extras=True`), offline VPN stubs,
   and loopback host validation.
"""

from __future__ import annotations

import asyncio
import atexit
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from httpx import ASGITransport

from financial_planner.harness import (
    DASHBOARD_CSP,
    HarnessState,
    _format_harness_url,
    _is_tool_visible_to_app,
    _validate_loopback_host,
    create_harness_app,
)
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore

ALL_TABS = (
    "overview",
    "allocation",
    "connections",
    "analyst",
    "tax",
    "spending",
    "real_estate",
    "planning",
)
CURRENCIES = ("USD", "EUR")

ENTRYPOINT_BUDGET_BYTES = 200 * 1024
APP_STATE_BUDGET_BYTES = 1024 * 1024


def _assert_keys(obj: dict[str, Any], required: set[str], label: str) -> None:
    missing = sorted(required - set(obj.keys()))
    assert not missing, f"{label} missing required keys: {missing}"


def _assert_tab_payload_contract(tab: str, currency: str, payload: dict[str, Any]) -> None:
    """Validate nested domain schemas matching `ui/src/types.ts` and non-empty demo data."""
    assert payload["currency"] == currency
    assert payload["data_mode"] == "demo"

    if tab == "overview":
        nw = payload["net_worth"]
        _assert_keys(
            nw,
            {
                "as_of_date",
                "display_currency",
                "fx_usd_per_eur",
                "fx_as_of",
                "totals",
                "tax_buckets_usd",
                "dedup_excluded_accounts",
                "stale_sources",
                "history",
            },
            "net_worth",
        )
        assert nw["display_currency"] == currency
        assert nw["fx_usd_per_eur"] > 0
        _assert_keys(
            nw["totals"],
            {
                "total_usd",
                "total_eur",
                "display_total",
                "brokers_usd",
                "cash_usd",
                "primary_residence_net_usd",
                "rental_real_estate_net_usd",
                "total_debt_usd",
            },
            "net_worth.totals",
        )
        assert nw["totals"]["total_usd"] > 1_000_000
        assert nw["totals"]["total_eur"] > 1_000_000
        assert len(nw["dedup_excluded_accounts"]) >= 1
        assert len(nw["history"]) >= 23

    elif tab == "allocation":
        rebal = payload["rebalancing"]
        _assert_keys(
            rebal,
            {
                "read_only_notice",
                "mode",
                "fx_usd_per_eur",
                "fx_as_of",
                "total_value_usd",
                "contribution_usd",
                "post_trade_total_usd",
                "target_sum_pct",
                "drift_alerts",
                "concentration_alerts",
                "residual_drift_notes",
                "currency_exposure_pct",
                "categories",
            },
            "rebalancing",
        )
        assert rebal["total_value_usd"] > 0
        assert rebal["target_sum_pct"] == pytest.approx(100.0)
        assert len(rebal["categories"]) == 6
        assert len(rebal["drift_alerts"]) >= 1
        assert any(ca["ticker"] == "ACME" for ca in rebal["concentration_alerts"])
        for cat in rebal["categories"]:
            _assert_keys(
                cat,
                {
                    "category",
                    "current_value_usd",
                    "current_pct",
                    "target_pct",
                    "drift_abs_pct",
                    "drift_rel_pct",
                    "drift_breached",
                    "action",
                    "trade_amount_usd",
                    "preferred_ticker",
                    "estimated_shares",
                    "post_trade_value_usd",
                    "post_trade_pct",
                    "tax_note",
                },
                f"rebalancing.categories[{cat.get('category')}]",
            )

    elif tab == "connections":
        conns = payload["connections"]
        _assert_keys(
            conns,
            {
                "data_mode",
                "imports_dir",
                "ip_preflight_enabled",
                "country_groups",
                "institutions",
                "institutions_by_country",
                "gdrive_folders",
                "gdrive_standalone_oauth_configured",
                "recent_documents",
            },
            "connections",
        )
        assert conns["data_mode"] == "demo"
        assert len(conns["institutions"]) == 7
        for inst in conns["institutions"]:
            _assert_keys(
                inst,
                {
                    "id",
                    "name",
                    "connector_type",
                    "country_group",
                    "require_vpn_match",
                    "enabled",
                    "sync_cadence_hours",
                    "last_synced_at",
                    "last_sync_status",
                    "last_sync_error",
                    "consent_expires_at",
                    "portal_url",
                    "is_fresh_24h",
                    "has_credentials",
                },
                f"connections.institutions[{inst.get('id')}]",
            )
        assert any(f["folder_id"] == "DEMO_FOLDER_RENTALS" for f in conns["gdrive_folders"])
        assert len(conns["recent_documents"]) >= 1

    elif tab == "analyst":
        perf = payload["analyst"]
        _assert_keys(
            perf,
            {
                "timeframe",
                "currency",
                "fx_usd_per_eur",
                "fx_as_of",
                "start_date",
                "end_date",
                "data_points",
                "series_frequency",
                "risk_free_rate_pct",
                "metrics",
                "benchmarks",
                "available_benchmarks",
                "growth_series",
                "underwater_series",
                "correlation_matrix",
                "xray",
                "warnings",
                "advisory_disclaimer",
            },
            "analyst",
        )
        assert perf["currency"] == currency
        assert perf["data_points"] > 0
        _assert_keys(
            perf["metrics"],
            {
                "twr_pct",
                "xirr_pct",
                "cagr_pct",
                "volatility_pct",
                "sharpe_ratio",
                "sortino_ratio",
                "max_drawdown_pct",
                "drawdown_detail",
            },
            "analyst.metrics",
        )
        assert perf["metrics"]["twr_pct"] is not None
        assert len(perf["benchmarks"]) >= 2
        assert len(perf["growth_series"]) >= 2
        assert len(perf["underwater_series"]) >= 2
        _assert_keys(
            perf["xray"],
            {
                "total_investable_usd",
                "total_investable_eur",
                "holdings_count",
                "weighted_expense_ratio_bps",
                "estimated_annual_fee_usd",
                "weighted_dividend_yield_pct",
                "estimated_annual_dividends_usd",
                "currency_breakdown",
                "geography_breakdown",
                "sector_breakdown",
                "asset_category_breakdown",
                "concentration_alerts",
                "top_holdings",
            },
            "analyst.xray",
        )
        assert perf["xray"]["total_investable_usd"] > 0
        assert perf["xray"]["holdings_count"] > 0
        assert len(perf["xray"]["top_holdings"]) > 0

    elif tab == "tax":
        tlh = payload["tlh"]
        _assert_keys(
            tlh,
            {
                "as_of_date",
                "tax_residency_pack",
                "fx_usd_per_eur",
                "min_loss_usd",
                "min_loss_pct",
                "read_only_notice",
                "summary",
                "opportunities",
                "warnings",
                "advisory_disclaimer",
            },
            "tlh",
        )
        _assert_keys(
            tlh["summary"],
            {
                "total_taxable_lots",
                "harvestable_lots_count",
                "clean_harvestable_count",
                "wash_sale_blocked_count",
                "total_harvestable_loss_usd",
                "clean_harvestable_loss_usd",
                "estimated_tax_savings_usd",
            },
            "tlh.summary",
        )
        assert tlh["summary"]["clean_harvestable_count"] == 1
        assert tlh["summary"]["wash_sale_blocked_count"] == 1
        by_ticker = {o["ticker"]: o for o in tlh["opportunities"]}
        assert by_ticker["VNQ"]["status"] == "ready"
        assert by_ticker["BND"]["status"] == "wash_sale_blocked"

        plan = payload["tax_plan"]
        _assert_keys(
            plan,
            {
                "tax_year",
                "tax_residency_pack",
                "fx_usd_per_eur",
                "ytd_summary",
                "gain_harvest_candidates",
                "roth_conversion_plan",
                "asset_location_audit",
                "cross_border_watchpoints",
                "advisory_disclaimer",
            },
            "tax_plan",
        )
        _assert_keys(
            plan["ytd_summary"],
            {
                "realized_st_gain_usd",
                "realized_lt_gain_usd",
                "dividends_usd",
                "interest_usd",
                "taxes_withheld_usd",
                "ingested_tax_forms",
            },
            "tax_plan.ytd_summary",
        )
        assert len(plan["asset_location_audit"]) > 0
        triggered_codes = {w["code"] for w in plan["cross_border_watchpoints"] if w["triggered"]}
        assert {"FBAR", "PFIC", "MODELO_720"} <= triggered_codes

    elif tab == "spending":
        sp = payload["spending"]
        _assert_keys(
            sp,
            {
                "start_date",
                "end_date",
                "months_covered",
                "display_currency",
                "fx_usd_per_eur",
                "fx_as_of",
                "include_pending",
                "summary",
                "by_category",
                "by_currency",
                "monthly_trend",
                "recurring_charges",
                "transactions",
                "transactions_total_count",
                "category_rules",
                "warnings",
                "advisory_disclaimer",
            },
            "spending",
        )
        assert sp["display_currency"] == currency
        _assert_keys(
            sp["summary"],
            {
                "total_spend_usd",
                "total_spend_eur",
                "total_income_usd",
                "total_income_eur",
                "net_savings_usd",
                "monthly_burn_usd",
                "monthly_burn_eur",
                "monthly_income_usd",
                "savings_rate_pct",
                "internal_transfers_excluded_count",
                "internal_transfers_excluded_usd",
                "recurring_monthly_usd",
            },
            "spending.summary",
        )
        assert sp["summary"]["total_spend_usd"] > 0
        assert sp["summary"]["internal_transfers_excluded_count"] >= 2
        assert len(sp["by_category"]) >= 1
        assert len(sp["by_currency"]) >= 2
        assert len(sp["monthly_trend"]) >= 1
        assert len(sp["recurring_charges"]) >= 1
        assert len(sp["transactions"]) >= 1

    elif tab == "real_estate":
        re_data = payload["real_estate"]
        _assert_keys(
            re_data,
            {
                "display_currency",
                "fx_usd_per_eur",
                "fx_as_of",
                "summary",
                "primary_residences",
                "rentals",
                "warnings",
                "advisory_disclaimer",
            },
            "real_estate",
        )
        assert re_data["display_currency"] == currency
        _assert_keys(
            re_data["summary"],
            {
                "total_real_estate_value_usd",
                "total_mortgage_debt_usd",
                "primary_residence_equity_usd",
                "rental_equity_usd",
                "rental_annual_noi_usd",
                "rental_annual_debt_service_usd",
                "rental_annual_net_cashflow_usd",
                "portfolio_cap_rate_pct",
                "portfolio_roe_pct",
                "rental_count",
                "primary_residence_count",
            },
            "real_estate.summary",
        )
        assert re_data["summary"]["primary_residence_count"] == 1
        assert re_data["summary"]["rental_count"] == 2
        assert re_data["primary_residences"][0]["excluded_from_rental_noi"] is True
        assert len(re_data["primary_residences"][0]["mortgages"]) == 1
        managed = next(r for r in re_data["rentals"] if r["property_role"] == "managed_rental")
        assert len(managed["recent_statements"]) >= 1
        assert managed["recent_statements"][0]["checksum_verified"] is True
        assert managed["recent_statements"][0]["source_url"] is not None

    elif tab == "planning":
        acc = payload["accumulation"]
        _assert_keys(
            acc,
            {
                "inputs",
                "summary",
                "waterfall",
                "mortgage_vs_invest",
                "diversification_schedule",
                "trajectory",
                "warnings",
                "advisory_disclaimer",
            },
            "accumulation",
        )
        _assert_keys(
            acc["summary"],
            {
                "current_investable_usd",
                "monthly_surplus_usd",
                "annual_spend_usd",
                "rental_offset_annual_usd",
                "fi_target_usd",
                "coast_fi_target_usd",
                "years_to_fi",
                "fi_age",
                "emergency_fund_target_usd",
                "emergency_fund_current_usd",
                "emergency_fund_gap_usd",
            },
            "accumulation.summary",
        )
        assert acc["summary"]["current_investable_usd"] > 0
        assert len(acc["waterfall"]) >= 1
        assert len(acc["trajectory"]) >= 2
        assert any(item["ticker"] == "ACME" for item in acc["diversification_schedule"])

        dd = payload["drawdown"]
        _assert_keys(
            dd,
            {
                "inputs",
                "summary",
                "trajectories",
                "cashflow_bridge",
                "historical_stress",
                "warnings",
                "advisory_disclaimer",
            },
            "drawdown",
        )
        _assert_keys(
            dd["summary"],
            {
                "success_probability_pct",
                "median_ending_balance_usd",
                "p10_ending_balance_usd",
                "p90_ending_balance_usd",
                "starting_portfolio_at_retirement_usd",
                "initial_withdrawal_rate_pct",
                "fx_usd_per_eur_stressed",
                "mortgage_payoff_events",
            },
            "drawdown.summary",
        )
        assert 0.0 <= dd["summary"]["success_probability_pct"] <= 100.0
        assert len(dd["summary"]["mortgage_payoff_events"]) >= 1
        assert len(dd["trajectories"]) >= 2
        assert len(dd["cashflow_bridge"]) >= 2
        assert len(dd["historical_stress"]) == 4


@pytest.fixture(scope="module")
def demo_server(tmp_path_factory: pytest.TempPathFactory):
    data_dir = tmp_path_factory.mktemp("demo_contract")
    mcp, runtime = create_server(data_dir=data_dir, demo=True, secret_store=MemorySecretStore())
    return mcp, runtime


@pytest.mark.parametrize("tab", ALL_TABS)
@pytest.mark.parametrize("currency", CURRENCIES)
async def test_open_financial_dashboard_contract_all_tabs_and_currencies(
    demo_server,
    tab: str,
    currency: str,
) -> None:
    mcp, _ = demo_server
    res = await mcp.call_tool("open_financial_dashboard", {"tab": tab, "currency": currency})
    assert res.content and len(res.content[0].text) < 1000
    structured = res.structured_content
    assert isinstance(structured, dict)

    # Strict JSON check (forbids NaN / Infinity) + 200 KB entrypoint budget
    encoded = json.dumps(structured, allow_nan=False).encode("utf-8")
    assert len(encoded) < ENTRYPOINT_BUDGET_BYTES, f"open_financial_dashboard({tab}, {currency}) exceeded 200 KB"
    assert structured["active_tab"] == tab
    _assert_tab_payload_contract(tab, currency, structured)


@pytest.mark.parametrize("tab", ALL_TABS)
@pytest.mark.parametrize("currency", CURRENCIES)
async def test_app_get_dashboard_state_contract_all_tabs_and_currencies(
    demo_server,
    tab: str,
    currency: str,
) -> None:
    mcp, _ = demo_server
    res = await mcp.call_tool("app_get_dashboard_state", {"tab": tab, "currency": currency, "filters": {}})
    structured = res.structured_content
    assert isinstance(structured, dict)

    # Strict JSON check (forbids NaN / Infinity) + 1 MiB trajectory cap
    encoded = json.dumps(structured, allow_nan=False).encode("utf-8")
    assert len(encoded) < APP_STATE_BUDGET_BYTES, f"app_get_dashboard_state({tab}, {currency}) exceeded 1 MiB"
    assert structured["tab"] == tab
    _assert_tab_payload_contract(tab, currency, structured)


async def test_interactive_filter_matrix_across_all_filterable_tabs(demo_server) -> None:
    mcp, _ = demo_server

    # 1. Allocation: all 3 modes with contribution_usd
    for mode in ("cash_only", "tax_advantaged_first", "full_tax_aware"):
        res = await mcp.call_tool(
            "app_get_dashboard_state",
            {"tab": "allocation", "currency": "USD", "filters": {"contribution_usd": 15000.0, "mode": mode}},
        )
        rebal = res.structured_content["rebalancing"]
        assert rebal["mode"] == mode
        assert rebal["contribution_usd"] == pytest.approx(15000.0)
        assert rebal["post_trade_total_usd"] > rebal["total_value_usd"]
        json.dumps(rebal, allow_nan=False)

    # 2. Analyst: timeframes + custom benchmark mix
    for tf in ("1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"):
        res = await mcp.call_tool(
            "app_get_dashboard_state",
            {
                "tab": "analyst",
                "currency": "EUR",
                "filters": {"timeframe": tf, "benchmarks": ["^GSPC", "60/40", "VT"]},
            },
        )
        perf = res.structured_content["analyst"]
        assert perf["timeframe"] == tf
        assert perf["currency"] == "EUR"
        assert {b["symbol"] for b in perf["benchmarks"]} == {"^GSPC", "60/40", "VT"}
        json.dumps(perf, allow_nan=False)

    # 3. Tax: all 4 residency packs + Roth conversion + gain harvest target
    for pack in ("US_ES", "US", "ES", "EU_GENERIC"):
        res = await mcp.call_tool(
            "app_get_dashboard_state",
            {
                "tab": "tax",
                "currency": "USD",
                "filters": {
                    "min_loss_usd": 250.0,
                    "min_loss_pct": 2.0,
                    "tax_residency_pack": pack,
                    "roth_conversion_usd": 25000.0,
                    "gain_harvest_target_usd": 10000.0,
                },
            },
        )
        data = res.structured_content
        assert data["tlh"]["tax_residency_pack"] == pack
        assert data["tax_plan"]["tax_residency_pack"] == pack
        assert data["tax_plan"]["roth_conversion_plan"]["requested_conversion_usd"] == pytest.approx(25000.0)
        json.dumps(data, allow_nan=False)

    # 4. Spending: all 5 windows + include_pending toggle
    for window in ("30D", "90D", "6M", "12M", "ALL"):
        for include_pending in (False, True):
            res = await mcp.call_tool(
                "app_get_dashboard_state",
                {
                    "tab": "spending",
                    "currency": "EUR",
                    "filters": {"window": window, "include_pending": include_pending},
                },
            )
            sp = res.structured_content["spending"]
            assert sp["display_currency"] == "EUR"
            assert sp["include_pending"] is include_pending
            json.dumps(sp, allow_nan=False)

    # 5. Planning: accumulation + all 3 drawdown strategies + FX stress
    for strategy in ("fixed_real", "guardrails", "vpw"):
        res = await mcp.call_tool(
            "app_get_dashboard_state",
            {
                "tab": "planning",
                "currency": "USD",
                "filters": {
                    "monthly_surplus_usd": 4500.0,
                    "horizon_years": 12,
                    "extra_mortgage_usd": 500.0,
                    "retirement_age": 56,
                    "life_expectancy": 92,
                    "annual_spend_usd": 46000.0,
                    "annual_spend_eur": 40000.0,
                    "strategy": strategy,
                    "runs": 500,
                    "fx_stress_pct": -10.0,
                },
            },
        )
        data = res.structured_content
        assert data["accumulation"]["summary"]["monthly_surplus_usd"] == pytest.approx(4500.0)
        assert data["drawdown"]["inputs"]["strategy"] == strategy
        assert data["drawdown"]["inputs"]["fx_stress_pct"] == pytest.approx(-10.0)
        assert data["drawdown"]["inputs"]["runs"] == 500
        json.dumps(data, allow_nan=False)


def test_harness_loopback_host_validation() -> None:
    assert _validate_loopback_host("127.0.0.1") == "127.0.0.1"
    assert _validate_loopback_host("localhost") == "localhost"
    assert _validate_loopback_host("::1") == "::1"
    assert _format_harness_url("127.0.0.1", 8765) == "http://127.0.0.1:8765/"
    assert _format_harness_url("localhost", 8765) == "http://localhost:8765/"
    assert _format_harness_url("::1", 8765) == "http://[::1]:8765/"
    for bad_host in ("0.0.0.0", "192.168.1.10", "example.com", ""):
        with pytest.raises(ValueError):
            _validate_loopback_host(bad_host)


async def test_harness_asgi_health_shell_csp_and_503_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 1. Force missing UI bundle via missing path override -> 503 when allow_fallback=False
    missing_html = tmp_path / "nonexistent_dashboard.html"
    monkeypatch.delenv("FINANCIAL_PLANNER_UI_HTML", raising=False)
    monkeypatch.setattr("financial_planner.main.UI_DIST_HTML", missing_html)

    app_strict, state_strict = create_harness_app(allow_fallback=False)
    try:
        async with httpx.AsyncClient(transport=ASGITransport(app=app_strict), base_url="http://127.0.0.1:8765") as client:
            health_resp = await client.get("/api/harness/health")
            assert health_resp.status_code == 200
            health = health_resp.json()
            assert health["status"] == "ok"
            assert health["data_mode"] == "demo"
            assert health["ui_built"] is False
            assert health["ui_bytes"] > 0
            assert health["tools_count"] >= 25

            dash_503 = await client.get("/app/dashboard.html")
            assert dash_503.status_code == 503
            assert "npm run build" in dash_503.text

            shell_resp = await client.get("/?surface=aux_pane&theme=dark&launch=push")
            assert shell_resp.status_code == 200
            assert 'id="fp-app-frame"' in shell_resp.text
            assert 'sandbox="allow-scripts allow-forms"' in shell_resp.text
            assert "window.__FP_HARNESS__" in shell_resp.text
            assert "ui/initialize" in shell_resp.text
            assert "ui/notifications/host-context-changed" in shell_resp.text
            assert "ui/update-model-context (blocked in global)" in shell_resp.text
    finally:
        state_strict.close()

    assert not state_strict.data_dir.exists(), "Harness temp dir must be cleaned up on close()"

    # 2. Point FINANCIAL_PLANNER_UI_HTML at a valid HTML file -> 200 + strict CSP header
    built_html = tmp_path / "built_dashboard.html"
    built_html.write_text("<!doctype html><html><body><div id='root'>Built Bundle</div></body></html>", encoding="utf-8")
    monkeypatch.setenv("FINANCIAL_PLANNER_UI_HTML", str(built_html))

    app_built, state_built = create_harness_app(allow_fallback=False)
    try:
        async with httpx.AsyncClient(transport=ASGITransport(app=app_built), base_url="http://127.0.0.1:8765") as client:
            health = (await client.get("/api/harness/health")).json()
            assert health["ui_built"] is True
            assert health["ui_bytes"] == len(built_html.read_bytes())

            dash_ok = await client.get("/app/dashboard.html")
            assert dash_ok.status_code == 200
            assert "Built Bundle" in dash_ok.text
            assert dash_ok.headers["content-security-policy"] == DASHBOARD_CSP
            assert "default-src 'none'" in dash_ok.headers["content-security-policy"]
            assert "connect-src 'none'" in dash_ok.headers["content-security-policy"]
            assert "frame-ancestors 'self'" in dash_ok.headers["content-security-policy"]
    finally:
        state_built.close()


async def test_harness_asgi_call_tool_wire_format_visibility_and_errors() -> None:
    app, state = create_harness_app(allow_fallback=True)
    # Register a temporary model-only tool to verify app-caller visibility enforcement
    @state.mcp.tool(name="_test_model_only_tool", meta={"ui": {"visibility": ["model"]}})
    def _test_model_only_tool() -> dict[str, Any]:
        return {"secret_model_only": True}

    try:
        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
            # 1. Host caller -> open_financial_dashboard
            host_resp = await client.post(
                "/api/mcp/call-tool",
                json={"name": "open_financial_dashboard", "arguments": {}, "caller": "host"},
            )
            assert host_resp.status_code == 200
            payload_bytes = int(host_resp.headers["x-fp-payload-bytes"])
            assert 0 < payload_bytes < ENTRYPOINT_BUDGET_BYTES
            host_body = host_resp.json()
            assert host_body["isError"] is False
            assert isinstance(host_body["content"], list) and host_body["content"][0]["type"] == "text"
            assert host_body["structuredContent"]["data_mode"] == "demo"

            # 2. App caller -> app-only tool succeeds with camelCase structuredContent
            app_resp = await client.post(
                "/api/mcp/call-tool",
                json={"name": "app_get_dashboard_state", "arguments": {"tab": "overview", "currency": "EUR"}},
            )
            assert app_resp.status_code == 200
            app_body = app_resp.json()
            assert app_body["isError"] is False
            assert app_body["structuredContent"]["currency"] == "EUR"
            assert app_body["structuredContent"]["net_worth"]["totals"]["total_eur"] > 1_000_000

            # 3. App caller -> model-only tool rejected with 403
            denied = await client.post(
                "/api/mcp/call-tool",
                json={"name": "_test_model_only_tool", "arguments": {}, "caller": "app"},
            )
            assert denied.status_code == 403
            assert denied.json()["isError"] is True

            # 4. Host caller -> model-only tool permitted
            allowed = await client.post(
                "/api/mcp/call-tool",
                json={"name": "_test_model_only_tool", "arguments": {}, "caller": "host"},
            )
            assert allowed.status_code == 200
            assert allowed.json()["structuredContent"]["secret_model_only"] is True

            # 5. Unknown tool -> 404
            unknown = await client.post(
                "/api/mcp/call-tool",
                json={"name": "nonexistent_tool_xyz", "arguments": {}},
            )
            assert unknown.status_code == 404
            assert unknown.json()["isError"] is True

            # 6. Tool runtime/validation error -> 200 with isError=True envelope
            err_resp = await client.post(
                "/api/mcp/call-tool",
                json={"name": "app_get_dashboard_state", "arguments": {"tab": "spending", "filters": {"window": "BAD"}}},
            )
            assert err_resp.status_code == 200
            err_body = err_resp.json()
            assert err_body["isError"] is True
            assert "Unsupported spending window" in err_body["content"][0]["text"]
    finally:
        state.close()


async def test_harness_asgi_reset_isolation_extras_and_offline_vpn_stubs() -> None:
    app, state = create_harness_app(allow_fallback=True)
    assert isinstance(state, HarnessState)
    try:
        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
            # 1. Store a credential -> hits MemorySecretStore only, never OS Keyring
            cred_resp = await client.post(
                "/api/mcp/call-tool",
                json={
                    "name": "app_store_credential",
                    "arguments": {"connector_id": "demo_ibkr", "field": "token", "value": "synthetic-harness-tok"},
                },
            )
            assert cred_resp.status_code == 200
            assert cred_resp.json()["isError"] is False
            assert state.secrets.get_secret("demo_ibkr", "token") == "synthetic-harness-tok"

            # 2. Reset to empty_live -> clears secrets and switches to empty live ledger
            live_reset = await client.post("/api/harness/reset", json={"mode": "empty_live"})
            assert live_reset.status_code == 200
            assert live_reset.json() == {
                "status": "reset",
                "data_mode": "live",
                "seed_extras": False,
                "ip_country": "US",
            }
            assert state.secrets.get_secret("demo_ibkr", "token") is None
            live_nw = (
                await client.post(
                    "/api/mcp/call-tool",
                    json={"name": "app_get_dashboard_state", "arguments": {"tab": "overview"}},
                )
            ).json()["structuredContent"]
            assert live_nw["data_mode"] == "live"
            assert live_nw["net_worth"]["totals"]["total_usd"] == 0.0
            assert live_nw["net_worth"]["history"] == []

            # 3. Reset to demo with seed_extras=True -> 1099-DIV PDF + spending rule seeded
            extras_reset = await client.post(
                "/api/harness/reset",
                json={"mode": "demo", "seed_extras": True, "ip_country": "US"},
            )
            assert extras_reset.status_code == 200
            assert extras_reset.json() == {
                "status": "reset",
                "data_mode": "demo",
                "seed_extras": True,
                "ip_country": "US",
            }

            tax_state = (
                await client.post(
                    "/api/mcp/call-tool",
                    json={"name": "app_get_dashboard_state", "arguments": {"tab": "tax"}},
                )
            ).json()["structuredContent"]
            forms = tax_state["tax_plan"]["ytd_summary"]["ingested_tax_forms"]
            assert len(forms) == 1
            assert forms[0]["form_type"] == "1099-DIV"
            assert forms[0]["tax_year"] == 2026
            assert forms[0]["source_url"] == "https://drive.google.com/file/d/DEMO_DRIVE_1099_DIV/view"
            assert forms[0]["totals"]["ordinary_dividends_usd"] == pytest.approx(1250.0)
            assert forms[0]["totals"]["qualified_dividends_usd"] == pytest.approx(1050.0)

            spending_state = (
                await client.post(
                    "/api/mcp/call-tool",
                    json={"name": "app_get_dashboard_state", "arguments": {"tab": "spending"}},
                )
            ).json()["structuredContent"]
            rules = spending_state["spending"]["category_rules"]
            assert any(
                r["pattern"] == "Demo Supermarket" and r["category"] == "Groceries" and r["tx_type"] == "spend"
                for r in rules
            )

            # 4. Reset demo without extras -> sparse sections clean again
            clean_reset = await client.post("/api/harness/reset", json={"mode": "demo", "seed_extras": False})
            assert clean_reset.status_code == 200
            tax_clean = (
                await client.post(
                    "/api/mcp/call-tool",
                    json={"name": "app_get_dashboard_state", "arguments": {"tab": "tax"}},
                )
            ).json()["structuredContent"]
            assert tax_clean["tax_plan"]["ytd_summary"]["ingested_tax_forms"] == []

            # 5. Offline VPN pre-flight mismatch ("DE") vs match ("US") + null config
            cfg_de = await client.post("/api/harness/config", json={"ip_country": "DE"})
            assert cfg_de.status_code == 200
            assert cfg_de.json() == {"status": "updated", "ip_country": "DE"}

            sync_blocked = (
                await client.post(
                    "/api/mcp/call-tool",
                    json={"name": "sync_sources", "arguments": {"country": "US", "force": True}},
                )
            ).json()["structuredContent"]
            assert sync_blocked["overall_status"] == "blocked_vpn"
            assert sync_blocked["detected_ip_country"] == "DE"
            assert all(r["status"] == "vpn_mismatch" for r in sync_blocked["results"])

            cfg_us = await client.post("/api/harness/config", json={"ip_country": "US"})
            assert cfg_us.status_code == 200
            assert cfg_us.json() == {"status": "updated", "ip_country": "US"}

            sync_ok = (
                await client.post(
                    "/api/mcp/call-tool",
                    json={"name": "sync_sources", "arguments": {"country": "US", "force": True}},
                )
            ).json()["structuredContent"]
            assert sync_ok["overall_status"] == "ok"
            assert sync_ok["detected_ip_country"] == "US"
            assert len(sync_ok["results"]) == 4
            assert all(r["status"] == "ok" for r in sync_ok["results"])

            cfg_none = await client.post("/api/harness/config", json={"ip_country": None})
            assert cfg_none.status_code == 200
            assert cfg_none.json() == {"status": "updated", "ip_country": None}
    finally:
        state.close()


async def test_harness_empty_visibility_list_rejected_for_app_caller() -> None:
    assert _is_tool_visible_to_app(SimpleNamespace(meta=None)) is True
    assert _is_tool_visible_to_app(SimpleNamespace(meta={"ui": {}})) is True
    assert _is_tool_visible_to_app(SimpleNamespace(meta={"ui": {"visibility": ["app"]}})) is True
    assert _is_tool_visible_to_app(SimpleNamespace(meta={"ui": {"visibility": ["model"]}})) is False
    assert _is_tool_visible_to_app(SimpleNamespace(meta={"ui": {"visibility": []}})) is False

    app, state = create_harness_app(allow_fallback=True)

    @state.mcp.tool(name="_test_empty_visibility_tool", meta={"ui": {"visibility": []}})
    def _test_empty_visibility_tool() -> dict[str, Any]:
        return {"ok": True}

    try:
        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
            denied = await client.post(
                "/api/mcp/call-tool",
                json={"name": "_test_empty_visibility_tool", "arguments": {}, "caller": "app"},
            )
            assert denied.status_code == 403
            assert denied.json()["isError"] is True

            allowed = await client.post(
                "/api/mcp/call-tool",
                json={"name": "_test_empty_visibility_tool", "arguments": {}, "caller": "host"},
            )
            assert allowed.status_code == 200
            assert allowed.json()["structuredContent"]["ok"] is True
    finally:
        state.close()


async def test_harness_state_lock_serializes_concurrent_tool_and_reset() -> None:
    app, state = create_harness_app(allow_fallback=True)
    active = 0
    max_active = 0
    tool_started = asyncio.Event()

    @state.mcp.tool(name="_test_slow_serialized_tool")
    async def _test_slow_serialized_tool() -> dict[str, Any]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        tool_started.set()
        try:
            await asyncio.sleep(0.05)
            return {"serialized": True}
        finally:
            active -= 1

    try:
        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
            t1 = asyncio.create_task(
                client.post("/api/mcp/call-tool", json={"name": "_test_slow_serialized_tool", "arguments": {}})
            )
            await tool_started.wait()
            t2 = asyncio.create_task(
                client.post("/api/mcp/call-tool", json={"name": "_test_slow_serialized_tool", "arguments": {}})
            )
            t3 = asyncio.create_task(client.post("/api/harness/reset", json={"mode": "demo", "seed_extras": False}))
            t4 = asyncio.create_task(client.post("/api/harness/config", json={"ip_country": "ES"}))
            r1, r2, r3, r4 = await asyncio.gather(t1, t2, t3, t4)

            assert r1.status_code == 200 and r1.json()["isError"] is False
            assert r2.status_code == 200 and r2.json()["isError"] is False
            assert r3.status_code == 200 and r3.json()["status"] == "reset"
            assert r4.status_code == 200 and r4.json()["status"] == "updated"
            assert max_active == 1, "state_lock must strictly serialize concurrent tool/reset operations"
    finally:
        state.close()


def test_harness_close_unregisters_atexit_and_startup_failure_cleans_temp_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    registered: list[Any] = []
    unregistered: list[Any] = []
    orig_register = atexit.register
    orig_unregister = atexit.unregister

    def _spy_register(fn: Any, *args: Any, **kwargs: Any) -> Any:
        registered.append(fn)
        return orig_register(fn, *args, **kwargs)

    def _spy_unregister(fn: Any) -> None:
        unregistered.append(fn)
        orig_unregister(fn)

    monkeypatch.setattr(atexit, "register", _spy_register)
    monkeypatch.setattr(atexit, "unregister", _spy_unregister)

    _, state = create_harness_app(allow_fallback=True)
    temp_path = state.data_dir
    assert temp_path.exists()
    assert state.close in registered

    state.close()
    assert not temp_path.exists()
    assert state.close in unregistered

    # Startup failure: isolation mismatch must clean up ephemeral temp dir and raise RuntimeError
    created_dirs: list[Path] = []
    orig_tempdir = __import__("tempfile").TemporaryDirectory

    def _tracking_tempdir(*args: Any, **kwargs: Any) -> Any:
        td = orig_tempdir(*args, **kwargs)
        created_dirs.append(Path(td.name))
        return td

    monkeypatch.setattr("financial_planner.harness.tempfile.TemporaryDirectory", _tracking_tempdir)

    wrong_dir = tmp_path / "wrong_live_fallback"
    wrong_dir.mkdir()

    def _bad_create_server(*args: Any, **kwargs: Any) -> tuple[Any, Any]:
        return SimpleNamespace(), SimpleNamespace(data_dir=wrong_dir)

    monkeypatch.setattr("financial_planner.harness.create_server", _bad_create_server)

    with pytest.raises(RuntimeError, match="Harness isolation violation"):
        create_harness_app(allow_fallback=True)

    assert len(created_dirs) == 1
    assert not created_dirs[0].exists(), "Ephemeral temp dir must be cleaned up if startup fails"
