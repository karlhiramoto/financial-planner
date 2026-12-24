"""Per-tab payloads of `open_financial_dashboard` and `app_get_dashboard_state`.

Both tools must return the same keys (in order), values and defaults for a tab, except where they
differ on purpose: chat-only hosts cap holdings per account, the `open_financial_dashboard` snapshot
returns shorter spending lists, and `claude-desktop` returns headline totals only. Expected values come
from direct engine calls with every default spelled out here, on a synthetic demo ledger holding more
holdings, transactions and uncategorized merchants than any of those limits.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP

from financial_planner.engines.accounts import compute_accounts_overview
from financial_planner.engines.accumulation import simulate_working_years_plan
from financial_planner.engines.analyst import analyze_portfolio_performance
from financial_planner.engines.drawdown import simulate_retirement_drawdown
from financial_planner.engines.net_worth import compute_net_worth_summary
from financial_planner.engines.real_estate import get_real_estate_summary
from financial_planner.engines.rebalancer import compute_rebalancing_plan
from financial_planner.engines.spending import analyze_spending
from financial_planner.engines.tax_planner import analyze_tax_loss_harvesting, simulate_tax_plan
from financial_planner.main import create_server
from financial_planner.runtime import AppRuntime
from financial_planner.secrets import MemorySecretStore

TABS = [
    "overview",
    "accounts",
    "allocation",
    "analyst",
    "tax",
    "spending",
    "real_estate",
    "planning",
    "connections",
    "unknown-tab",
]

OPEN_BASE_KEYS = [
    "active_tab",
    "currency",
    "data_mode",
    "server_api_version",
    "plugin_version",
    "plugin_update",
    "net_worth",
    "rebalancing",
    "connections",
    "profile",
    "ticker_categories",
    "available_categories",
]
# Keys `open_financial_dashboard` adds for a tab; other tabs return the base snapshot only.
OPEN_TAB_KEYS = {
    "accounts": ["accounts_overview"],
    "analyst": ["analyst"],
    "tax": ["tlh", "tax_plan"],
    "spending": ["spending"],
    "real_estate": ["real_estate"],
    "planning": ["accumulation", "drawdown"],
}
LEAN_KEYS = [
    "lean",
    "active_tab",
    "currency",
    "data_mode",
    "server_api_version",
    "plugin_version",
    "summary",
    "totals",
    "fx_usd_per_eur",
    "fx_rates_usd",
    "fx_as_of",
    "fx_warnings",
    "stale_sources",
]
APP_BASE_KEYS = [
    "tab",
    "currency",
    "data_mode",
    "server_api_version",
    "plugin_version",
    "server_app_tools",
    "profile",
]
APP_TAB_KEYS = {
    "overview": ["net_worth", "holdings_count", "properties", "plugin_update"],
    "accounts": ["accounts_overview", "ticker_categories", "available_categories", "plugin_update"],
    "allocation": ["rebalancing", "holdings", "ticker_categories", "available_categories", "plugin_update"],
    "analyst": ["analyst", "plugin_update"],
    "tax": ["tlh", "tax_plan", "plugin_update"],
    "spending": ["spending", "plugin_update"],
    "real_estate": ["real_estate", "plugin_update"],
    "planning": ["accumulation", "drawdown", "plugin_update"],
    "connections": ["connections", "plugin_update"],
    "unknown-tab": ["net_worth", "properties", "benchmarks_available", "tax_lots_count", "plugin_update"],
}

SEEDED_HOLDINGS = 30
SEEDED_TRANSACTIONS = 260
SEEDED_MERCHANTS = 60


def _seed_beyond_every_limit(runtime: AppRuntime) -> None:
    accounts = runtime.repo.list_accounts(active_only=True)
    broker = next(a for a in accounts if a["account_type"] == "taxable")
    checking = next(a for a in accounts if a["account_type"] == "checking" and a["currency"] == "USD")
    today = date.today()
    for idx in range(SEEDED_HOLDINGS):
        runtime.repo.upsert_holding(
            {
                "account_id": broker["id"],
                "as_of_date": "2099-01-01",
                "ticker": f"SYN{idx:02d}",
                "normalized_ticker": f"SYN{idx:02d}",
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
    for idx in range(SEEDED_TRANSACTIONS):
        merchant_no = idx % SEEDED_MERCHANTS
        letters = chr(ord("A") + merchant_no // 26) + chr(ord("A") + merchant_no % 26)
        runtime.repo.upsert_transaction(
            {
                "account_id": checking["id"],
                "external_tx_id": f"syn-tx-{idx}",
                "booking_date": (today - timedelta(days=1 + idx % 60)).isoformat(),
                "amount_local": -(10.0 + idx),
                "currency": "USD",
                "amount_usd": -(10.0 + idx),
                "merchant": f"Zyx{letters} Synthetic",
                "description": f"Zyx{letters} Synthetic",
            }
        )


def _create(tmp_path: Path, host_mode: str) -> tuple[FastMCP, AppRuntime]:
    mcp, runtime = create_server(
        data_dir=tmp_path, demo=True, secret_store=MemorySecretStore(), host_mode=host_mode
    )
    _seed_beyond_every_limit(runtime)
    return mcp, runtime


async def _call(mcp: FastMCP, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = (await mcp.call_tool(tool, args)).structured_content
    assert result is not None
    return result


def _expected_shared(
    runtime: AppRuntime,
    tab: str,
    currency: str,
    *,
    holdings_limit_per_account: int | None,
    transaction_limit: int,
    uncategorized_group_limit: int,
) -> dict[str, Any]:
    """Tab values common to both tools, computed with their documented defaults."""
    repo, profile = runtime.repo, runtime.profile
    if tab == "accounts":
        return {
            "accounts_overview": compute_accounts_overview(
                repo,
                currency=currency,
                group="all",
                institution_id=None,
                include_holdings=True,
                include_zero_balance=True,
                holdings_limit_per_account=holdings_limit_per_account,
            )
        }
    if tab == "analyst":
        return {
            "analyst": analyze_portfolio_performance(
                repo, timeframe="1Y", benchmarks=["^GSPC", "^NDX"], currency=currency
            )
        }
    if tab == "tax":
        return {
            "tlh": analyze_tax_loss_harvesting(
                repo, profile, min_loss_usd=500.0, min_loss_pct=5.0, tax_residency_pack=None
            ),
            "tax_plan": simulate_tax_plan(
                repo,
                profile,
                tax_year=None,
                roth_conversion_usd=0.0,
                gain_harvest_target_usd=0.0,
                tax_residency_pack=None,
            ),
        }
    if tab == "spending":
        today = date.today()
        return {
            "spending": analyze_spending(
                repo,
                start_date=(today - timedelta(days=90)).isoformat(),
                end_date=today.isoformat(),
                currency=currency,
                include_pending=False,
                run_pipeline=True,
                transaction_limit=transaction_limit,
                category_filter=None,
                uncategorized_group_limit=uncategorized_group_limit,
            )
        }
    if tab == "real_estate":
        return {
            "real_estate": get_real_estate_summary(repo, property_id=None, currency=currency, period="TTM")
        }
    if tab == "planning":
        pa = profile.planning_assumptions
        return {
            "accumulation": simulate_working_years_plan(
                repo, profile, monthly_surplus_usd=3500.0, horizon_years=10, extra_mortgage_usd=0.0
            ),
            "drawdown": simulate_retirement_drawdown(
                repo,
                profile,
                retirement_age=None,
                life_expectancy=int(pa.life_expectancy),
                annual_spend=float(pa.annual_spend),
                annual_spend_currency=pa.annual_spend_currency,
                strategy=pa.withdrawal_strategy,
                runs=2000,
                seed=42,
                fx_stress_pct=0.0,
            ),
        }
    return {}


def _holding_counts(overview: dict[str, Any]) -> list[int]:
    return [
        len(acct["holdings"])
        for inst in (*overview["broker_institutions"], *overview["retirement_institutions"])
        for acct in inst["accounts"]
    ]


@pytest.mark.parametrize("tab", TABS)
@pytest.mark.parametrize(("host_mode", "holdings_limit"), [("antigravity", None), ("claude-code", 25)])
async def test_open_dashboard_tab_payload(
    tmp_path: Path, host_mode: str, holdings_limit: int | None, tab: str
) -> None:
    mcp, runtime = _create(tmp_path, host_mode)
    res = await _call(mcp, "open_financial_dashboard", {"tab": tab, "currency": "EUR"})

    assert list(res) == OPEN_BASE_KEYS + OPEN_TAB_KEYS.get(tab, [])
    assert (res["active_tab"], res["currency"], res["data_mode"]) == (tab, "EUR", "demo")
    assert res["net_worth"] == compute_net_worth_summary(runtime.repo, currency="EUR")
    assert res["rebalancing"] == compute_rebalancing_plan(runtime.repo, contribution_usd=0.0, mode="cash_only")
    assert res["profile"] == runtime.profile.model_dump(mode="json")
    assert res["ticker_categories"] == runtime.repo.list_ticker_categories()
    assert res["available_categories"] == runtime.repo.list_available_investment_categories()

    expected = _expected_shared(
        runtime,
        tab,
        "EUR",
        holdings_limit_per_account=holdings_limit,
        transaction_limit=100,
        uncategorized_group_limit=25,
    )
    assert {key: res[key] for key in OPEN_TAB_KEYS.get(tab, [])} == expected
    if tab == "accounts":
        largest = max(_holding_counts(res["accounts_overview"]))
        assert largest == 25 if holdings_limit else largest >= SEEDED_HOLDINGS
    if tab == "spending":
        assert len(res["spending"]["transactions"]) == 100
        assert len(res["spending"]["uncategorized_groups"]) == 25


@pytest.mark.parametrize("tab", TABS)
async def test_open_dashboard_stays_lean_in_claude_desktop(tmp_path: Path, tab: str) -> None:
    mcp, runtime = _create(tmp_path, "claude-desktop")
    res = await _call(mcp, "open_financial_dashboard", {"tab": tab, "currency": "EUR"})

    nw = compute_net_worth_summary(runtime.repo, currency="EUR")
    assert list(res) == LEAN_KEYS
    assert (res["lean"], res["active_tab"], res["currency"]) == (True, tab, "EUR")
    assert res["totals"] == nw["totals"]
    assert res["fx_usd_per_eur"] == nw["fx_usd_per_eur"]
    assert res["fx_rates_usd"] == nw["fx_rates_usd"]
    assert res["fx_as_of"] == nw["fx_as_of"]
    assert res["fx_warnings"] == nw["fx_warnings"]
    assert res["stale_sources"] == nw["stale_sources"]


@pytest.mark.parametrize("tab", TABS)
async def test_app_dashboard_state_tab_payload(tmp_path: Path, tab: str) -> None:
    mcp, runtime = _create(tmp_path, "antigravity")
    repo = runtime.repo
    res = await _call(mcp, "app_get_dashboard_state", {"tab": tab, "currency": "EUR"})

    assert list(res) == APP_BASE_KEYS + APP_TAB_KEYS[tab]
    assert (res["tab"], res["currency"], res["data_mode"]) == (tab, "EUR", "demo")
    assert res["profile"] == runtime.profile.model_dump(mode="json")

    expected = _expected_shared(
        runtime,
        tab,
        "EUR",
        holdings_limit_per_account=None,
        transaction_limit=250,
        uncategorized_group_limit=50,
    )
    if tab in {"overview", "unknown-tab"}:
        expected["net_worth"] = compute_net_worth_summary(repo, currency="EUR")
        expected["properties"] = repo.list_properties_with_mortgages()
    if tab == "overview":
        expected["holdings_count"] = len(repo.list_latest_holdings())
    if tab == "unknown-tab":
        expected["benchmarks_available"] = ["^GSPC", "^NDX", "VT", "VGK", "AGG"]
        expected["tax_lots_count"] = len(repo.list_open_tax_lots())
    if tab == "allocation":
        expected["rebalancing"] = compute_rebalancing_plan(
            repo, contribution_usd=0.0, mode="cash_only", max_drift_pct=None
        )
        expected["holdings"] = repo.list_latest_holdings()
    if tab in {"accounts", "allocation"}:
        expected["ticker_categories"] = repo.list_ticker_categories()
        expected["available_categories"] = repo.list_available_investment_categories()
    if tab == "connections":
        # Only the app tool includes the editable institution config used by the settings forms.
        assert any("config" in inst for inst in res["connections"]["institutions"])
        assert res["plugin_update"] == res["connections"]["plugin_update"]
    assert {key: res[key] for key in APP_TAB_KEYS[tab] if key not in {"plugin_update", "connections"}} == expected

    if tab == "accounts":
        assert max(_holding_counts(res["accounts_overview"])) >= SEEDED_HOLDINGS
    if tab == "spending":
        assert len(res["spending"]["transactions"]) == 250
        assert len(res["spending"]["uncategorized_groups"]) == 50


async def test_app_dashboard_state_passes_filters_to_the_engines(tmp_path: Path) -> None:
    """Each filtered tab returns what the engine computes for the same (non-default) arguments."""
    mcp, runtime = _create(tmp_path, "antigravity")
    repo, profile = runtime.repo, runtime.profile

    async def state(tab: str, filters: dict[str, Any]) -> dict[str, Any]:
        return await _call(mcp, "app_get_dashboard_state", {"tab": tab, "currency": "USD", "filters": filters})

    accounts = await state("accounts", {"group": " Banks ", "include_holdings": False, "include_zero_balance": False})
    assert accounts["accounts_overview"] == compute_accounts_overview(
        repo, currency="USD", group="banks", include_holdings=False, include_zero_balance=False
    )
    allocation = await state(
        "allocation", {"contribution_usd": "2500", "mode": "tax_advantaged_first", "max_drift_pct": "3.5"}
    )
    assert allocation["rebalancing"] == compute_rebalancing_plan(
        repo, contribution_usd=2500.0, mode="tax_advantaged_first", max_drift_pct=3.5
    )
    analyst = await state("analyst", {"timeframe": "3m", "benchmarks": ["VT"]})
    assert analyst["analyst"] == analyze_portfolio_performance(repo, timeframe="3M", benchmarks=["VT"], currency="USD")
    tax = await state(
        "tax",
        {
            "min_loss_usd": "10",
            "min_loss_pct": 1,
            "tax_residency_pack": " es ",
            "roth_conversion_usd": 9000,
            "gain_harvest_target_usd": 5000,
            "tax_year": "2025",
        },
    )
    assert tax["tlh"] == analyze_tax_loss_harvesting(
        repo, profile, min_loss_usd=10.0, min_loss_pct=1.0, tax_residency_pack="ES"
    )
    assert tax["tax_plan"] == simulate_tax_plan(
        repo,
        profile,
        tax_year=2025,
        roth_conversion_usd=9000.0,
        gain_harvest_target_usd=5000.0,
        tax_residency_pack="ES",
    )
    spending = await state(
        "spending",
        {"start_date": "2026-01-01", "end_date": "2026-06-30", "include_pending": True, "category": " Groceries "},
    )
    assert spending["spending"] == analyze_spending(
        repo,
        start_date="2026-01-01",
        end_date="2026-06-30",
        currency="USD",
        include_pending=True,
        transaction_limit=250,
        category_filter="Groceries",
        uncategorized_group_limit=50,
    )
    prop_id = repo.list_properties_with_mortgages()[0]["id"]
    real_estate = await state("real_estate", {"property_id": f" {prop_id} ", "period": "YTD"})
    assert real_estate["real_estate"] == get_real_estate_summary(
        repo, property_id=prop_id, currency="USD", period="YTD"
    )
    planning = await state(
        "planning",
        {
            "monthly_surplus_usd": "100",
            "horizon_years": 5,
            "extra_mortgage_usd": 200,
            "retirement_age": "60",
            "life_expectancy": 90,
            "annual_spend": "50000",
            "annual_spend_currency": "EUR",
            "strategy": " VPW ",
            "runs": 300,
            "seed": 7,
            "fx_stress_pct": -10,
        },
    )
    assert planning["accumulation"] == simulate_working_years_plan(
        repo, profile, monthly_surplus_usd=100.0, horizon_years=5, extra_mortgage_usd=200.0
    )
    assert planning["drawdown"] == simulate_retirement_drawdown(
        repo,
        profile,
        retirement_age=60,
        life_expectancy=90,
        annual_spend=50000.0,
        annual_spend_currency="EUR",
        strategy="vpw",
        runs=300,
        seed=7,
        fx_stress_pct=-10.0,
    )


@pytest.mark.parametrize("tool", ["open_financial_dashboard", "app_get_dashboard_state"])
async def test_spending_tab_holds_the_ledger_locks_under_the_tool_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    """The spending pipeline writes, so it runs under `_lifecycle_lock` and a shared ledger lock."""
    mcp, runtime = _create(tmp_path, "antigravity")
    real_shared_ledger = runtime.shared_ledger
    real_list_transactions = runtime.repo.list_transactions
    held: list[str] = []
    seen: list[tuple[list[str], bool]] = []

    @contextmanager
    def shared_ledger(operation: str, db_path: Path | None = None) -> Iterator[None]:
        with real_shared_ledger(operation, db_path):
            held.append(operation)
            try:
                yield
            finally:
                held.pop()

    def list_transactions(*args: Any, **kwargs: Any) -> Any:
        seen.append((list(held), runtime._lifecycle_lock._is_owned()))  # type: ignore[attr-defined]
        return real_list_transactions(*args, **kwargs)

    monkeypatch.setattr(runtime, "shared_ledger", shared_ledger)
    monkeypatch.setattr(runtime.repo, "list_transactions", list_transactions)
    await _call(mcp, tool, {"tab": "spending", "currency": "USD"})

    assert seen
    assert all(entry == ([tool], True) for entry in seen)


@pytest.mark.parametrize("tool", ["open_financial_dashboard", "app_get_dashboard_state"])
async def test_spending_tab_is_refused_while_another_process_restores(tmp_path: Path, tool: str) -> None:
    mcp, runtime = _create(tmp_path, "antigravity")
    other = AppRuntime(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    with other.exclusive_ledger("import_database_backup", runtime.repo.db_path):
        with pytest.raises(Exception, match=f"Cannot run {tool} .*another Financial Planner window"):
            await _call(mcp, tool, {"tab": "spending", "currency": "USD"})
    assert "spending" in await _call(mcp, tool, {"tab": "spending", "currency": "USD"})
