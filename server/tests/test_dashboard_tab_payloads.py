"""Per-tab payloads of `open_financial_dashboard` and `app_get_dashboard_state`.

Both tools must return the same keys (in order), values and defaults for a tab, except where they
differ on purpose: chat-only hosts cap holdings per account, the `open_financial_dashboard` snapshot
returns shorter spending lists, and `claude-desktop` returns headline totals only. Expected values come
from direct engine calls with every default spelled out here, on a synthetic demo ledger holding more
holdings, transactions and uncategorized merchants than any of those limits.
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP

from financial_planner import tool_args
from financial_planner.dashboard_tabs import build_dashboard_tab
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
UI_ONLY_CONNECTION_KEYS = {"backups", "credential_setup_checklist", "credential_setup_summary"}


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve spending windows against one date, so a run across midnight cannot differ."""
    today = date.today()

    class _FixedDate(date):
        @classmethod
        def today(cls) -> date:  # type: ignore[override]
            return today

    monkeypatch.setattr(tool_args, "date", _FixedDate)


def _seed_beyond_every_limit(runtime: AppRuntime) -> None:
    accounts = runtime.repo.list_accounts(active_only=True)
    broker = next(a for a in accounts if a["account_type"] == "taxable")
    checking = next(a for a in accounts if a["account_type"] == "checking" and a["currency"] == "USD")
    today = tool_args.date.today()
    # Share the demo holdings' snapshot date: a later one would hide them.
    as_of = max(h["as_of_date"] for h in runtime.repo.list_latest_holdings() if h["account_id"] == broker["id"])
    for idx in range(SEEDED_HOLDINGS):
        runtime.repo.upsert_holding(
            {
                "account_id": broker["id"],
                "as_of_date": as_of,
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
        today = tool_args.date.today()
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
    if tab == "connections":
        _add_institution_with_redirect_url(runtime)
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
        assert set(res["connections"]) >= UI_ONLY_CONNECTION_KEYS
        assert _connection_configs(res)["syn_eb"] == {"redirect_url": "https://example.com/callback"}
        assert res["plugin_update"] == res["connections"]["plugin_update"]
    assert {key: res[key] for key in APP_TAB_KEYS[tab] if key not in {"plugin_update", "connections"}} == expected

    if tab == "accounts":
        assert max(_holding_counts(res["accounts_overview"])) >= SEEDED_HOLDINGS
    if tab == "spending":
        assert len(res["spending"]["transactions"]) == 250
        assert len(res["spending"]["uncategorized_groups"]) == 50


def _add_institution_with_redirect_url(runtime: AppRuntime) -> None:
    runtime.repo.upsert_institution(
        {
            "id": "syn_eb",
            "name": "Synthetic Bank",
            "connector_type": "enable_banking",
            "country_group": "EU",
            "config_json": {"redirect_url": "https://example.com/callback"},
        }
    )


def _connection_configs(res: dict[str, Any]) -> dict[str, Any]:
    return {inst["id"]: inst["config"] for inst in res["connections"]["institutions"]}


async def test_open_dashboard_never_returns_ui_only_connection_config(tmp_path: Path) -> None:
    mcp, runtime = _create(tmp_path, "antigravity")
    _add_institution_with_redirect_url(runtime)
    for tab in TABS:
        res = await _call(mcp, "open_financial_dashboard", {"tab": tab, "currency": "EUR"})
        assert not UI_ONLY_CONNECTION_KEYS & set(res["connections"])
        assert _connection_configs(res)["syn_eb"] == {}


def _build_directly(runtime: AppRuntime, tab: str, filters: Any) -> dict[str, Any]:
    return build_dashboard_tab(
        runtime,
        None,
        tab,
        "USD",
        operation="test",
        filters=filters,
        include_category_lists=False,
        holdings_limit_per_account=None,
        transaction_limit=1,
        uncategorized_group_limit=1,
    )


def test_builder_refuses_connections_without_a_ui_builder(tmp_path: Path) -> None:
    _, runtime = _create(tmp_path, "antigravity")
    with pytest.raises(ValueError, match="only available to App-only tools"):
        _build_directly(runtime, "connections", None)


@pytest.mark.parametrize("filters", ["x", ["x"], []])
@pytest.mark.parametrize("tab", ["overview", "accounts", "allocation"])
def test_builder_rejects_non_object_filters(tmp_path: Path, tab: str, filters: Any) -> None:
    _, runtime = _create(tmp_path, "antigravity")
    with pytest.raises(ValueError, match="^filters must be a JSON object or null"):
        _build_directly(runtime, tab, filters)


async def test_open_accounts_tab_reads_category_lists_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The base snapshot has the category lists, so the accounts tab must not query them again."""
    mcp, runtime = _create(tmp_path, "antigravity")
    real = runtime.repo.list_ticker_categories
    calls: Counter[str] = Counter()

    def list_ticker_categories(*args: Any, **kwargs: Any) -> Any:
        calls["ticker"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(runtime.repo, "list_ticker_categories", list_ticker_categories)
    await _call(mcp, "open_financial_dashboard", {"tab": "accounts", "currency": "USD"})
    assert calls["ticker"] == 1


def _engine_result(engine: Callable[..., Any], args: dict[str, Any], defaults: dict[str, Any]) -> Any:
    """Run `engine(**args)`, checking that each argument in `defaults` changes the result."""
    result = engine(**args)
    for name, default in defaults.items():
        assert engine(**{**args, name: default}) != result, f"{name}={args[name]!r} has no effect on this ledger"
    return result


async def test_app_dashboard_state_passes_filters_to_the_engines(tmp_path: Path) -> None:
    """Each filtered tab returns what the engine computes for the same (non-default) arguments."""
    mcp, runtime = _create(tmp_path, "antigravity")
    repo, profile = runtime.repo, runtime.profile

    async def state(tab: str, filters: dict[str, Any]) -> dict[str, Any]:
        return await _call(mcp, "app_get_dashboard_state", {"tab": tab, "currency": "USD", "filters": filters})

    # A zero-balance account next to the brokerage's funded ones, so hiding it changes the result.
    broker = next(a for a in repo.list_accounts(active_only=True) if a["account_type"] == "taxable")
    repo.upsert_account(
        {
            "id": "syn_empty",
            "institution_id": broker["institution_id"],
            "name": "Synthetic Empty",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )

    def accounts_overview(**kwargs: Any) -> Any:
        return compute_accounts_overview(repo, currency="USD", **kwargs)

    accounts = await state("accounts", {"group": " Brokers ", "include_holdings": False, "include_zero_balance": False})
    assert accounts["accounts_overview"] == _engine_result(
        accounts_overview,
        {"group": "brokers", "include_holdings": False, "include_zero_balance": False},
        {"group": "all", "include_holdings": True, "include_zero_balance": True},
    )
    accounts = await state("accounts", {"institution_id": f" {broker['institution_id']} "})
    assert accounts["accounts_overview"] == _engine_result(
        accounts_overview, {"institution_id": broker["institution_id"]}, {"institution_id": None}
    )

    allocation = await state(
        "allocation", {"contribution_usd": "2500", "mode": "tax_advantaged_first", "max_drift_pct": "3.5"}
    )
    assert allocation["rebalancing"] == _engine_result(
        lambda **kwargs: compute_rebalancing_plan(repo, **kwargs),
        {"contribution_usd": 2500.0, "mode": "tax_advantaged_first", "max_drift_pct": 3.5},
        {"contribution_usd": 0.0, "mode": "cash_only", "max_drift_pct": None},
    )

    analyst = await state("analyst", {"timeframe": "3m", "benchmarks": ["VT"]})
    assert analyst["analyst"] == _engine_result(
        lambda **kwargs: analyze_portfolio_performance(repo, currency="USD", **kwargs),
        {"timeframe": "3M", "benchmarks": ["VT"]},
        {"timeframe": "1Y", "benchmarks": ["^GSPC", "^NDX"]},
    )
    analyst = await state(
        "analyst",
        {
            "timeframe": "ALL",
            "risk_free_rate": "0.02",
            "primary_benchmark": " VT ",
            "custom_benchmark": {"^GSPC": 0.7, "AGG": 0.3},
        },
    )
    assert analyst["analyst"] == _engine_result(
        lambda **kwargs: analyze_portfolio_performance(repo, currency="USD", timeframe="ALL", **kwargs),
        {"risk_free_rate": 0.02, "primary_benchmark": "VT", "custom_benchmark": {"^GSPC": 0.7, "AGG": 0.3}},
        {"risk_free_rate": 0.04, "primary_benchmark": None, "custom_benchmark": None},
    )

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
    assert tax["tlh"] == _engine_result(
        lambda **kwargs: analyze_tax_loss_harvesting(repo, profile, **kwargs),
        {"min_loss_usd": 10.0, "min_loss_pct": 1.0, "tax_residency_pack": "ES"},
        {"min_loss_usd": 500.0, "min_loss_pct": 5.0, "tax_residency_pack": None},
    )
    assert tax["tax_plan"] == _engine_result(
        lambda **kwargs: simulate_tax_plan(repo, profile, **kwargs),
        {
            "tax_year": 2025,
            "roth_conversion_usd": 9000.0,
            "gain_harvest_target_usd": 5000.0,
            "tax_residency_pack": "ES",
        },
        {"tax_year": None, "roth_conversion_usd": 0.0, "gain_harvest_target_usd": 0.0, "tax_residency_pack": None},
    )

    prop_id = repo.list_properties_with_mortgages()[0]["id"]
    real_estate = await state("real_estate", {"property_id": f" {prop_id} ", "period": " ALL "})
    assert real_estate["real_estate"] == _engine_result(
        lambda **kwargs: get_real_estate_summary(repo, currency="USD", **kwargs),
        {"property_id": prop_id, "period": "ALL"},
        {"property_id": None, "period": "TTM"},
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
    assert planning["accumulation"] == _engine_result(
        lambda **kwargs: simulate_working_years_plan(repo, profile, **kwargs),
        {"monthly_surplus_usd": 100.0, "horizon_years": 5, "extra_mortgage_usd": 200.0},
        {"monthly_surplus_usd": 3500.0, "horizon_years": 10, "extra_mortgage_usd": 0.0},
    )
    pa = profile.planning_assumptions
    assert planning["drawdown"] == _engine_result(
        lambda **kwargs: simulate_retirement_drawdown(repo, profile, **kwargs),
        {
            "retirement_age": 60,
            "life_expectancy": 90,
            "annual_spend": 50000.0,
            "annual_spend_currency": "EUR",
            "strategy": "vpw",
            "runs": 300,
            "seed": 7,
            "fx_stress_pct": -10.0,
        },
        {
            "retirement_age": None,
            "life_expectancy": int(pa.life_expectancy),
            "annual_spend": float(pa.annual_spend),
            "annual_spend_currency": "USD",
            "strategy": pa.withdrawal_strategy,
            "runs": 2000,
            "seed": 42,
            "fx_stress_pct": 0.0,
        },
    )


async def test_app_spending_state_filters_transactions(tmp_path: Path) -> None:
    """Compare transactions, not the filter values the engine echoes back."""
    mcp, runtime = _create(tmp_path, "antigravity")
    repo = runtime.repo
    today = tool_args.date.today()
    checking = next(
        a for a in repo.list_accounts(active_only=True) if a["account_type"] == "checking" and a["currency"] == "USD"
    )
    for idx, (days_ago, tx_type) in enumerate([(2, "pending"), (2, "spend"), (20, "spend"), (45, "spend"), (200, "spend")]):
        repo.upsert_transaction(
            {
                "account_id": checking["id"],
                "external_tx_id": f"syn-groceries-{idx}",
                "booking_date": (today - timedelta(days=days_ago)).isoformat(),
                "amount_local": -20.0 - idx,
                "currency": "USD",
                "amount_usd": -20.0 - idx,
                "merchant": "Synthetic Groceries",
                "description": "Synthetic Groceries",
                "category": "Groceries",
                "category_locked": True,
                "tx_type": tx_type,
            }
        )

    def days(count: int) -> str:
        return (today - timedelta(days=count)).isoformat()

    def transactions(**kwargs: Any) -> Any:
        return analyze_spending(repo, currency="USD", transaction_limit=250, uncategorized_group_limit=50, **kwargs)[
            "transactions"
        ]

    async def state(filters: dict[str, Any]) -> Any:
        res = await _call(mcp, "app_get_dashboard_state", {"tab": "spending", "currency": "USD", "filters": filters})
        return res["spending"]["transactions"]

    explicit = {"start_date": days(50), "end_date": days(1), "include_pending": True, "category": " Groceries "}
    expected = _engine_result(
        transactions,
        {"start_date": days(50), "end_date": days(1), "include_pending": True, "category_filter": "Groceries"},
        {"start_date": days(30), "include_pending": False, "category_filter": None},
    )
    assert expected
    assert await state(explicit) == expected
    # An earlier end date drops the newest rows.
    assert await state({**explicit, "end_date": days(10)}) == _engine_result(
        transactions,
        {"start_date": days(50), "end_date": days(10), "include_pending": True, "category_filter": "Groceries"},
        {"end_date": days(1)},
    )
    assert await state({"window": "30d", "category": "Groceries"}) == _engine_result(
        transactions,
        {"start_date": days(30), "end_date": days(0), "category_filter": "Groceries"},
        {"start_date": days(90)},
    )


def _lifecycle_lock_is_held(runtime: AppRuntime) -> bool:
    """Probe from another thread: the lock is re-entrant for the thread that holds it."""
    acquired: list[bool] = []

    def probe() -> None:
        got = runtime._lifecycle_lock.acquire(blocking=False)
        if got:
            runtime._lifecycle_lock.release()
        acquired.append(got)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(timeout=5.0)
    assert acquired, "lock probe did not finish"
    return not acquired[0]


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
        seen.append((list(held), _lifecycle_lock_is_held(runtime)))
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
