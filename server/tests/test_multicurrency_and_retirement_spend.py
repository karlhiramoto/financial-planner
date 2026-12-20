"""Comprehensive tests for 5-currency display support (USD/EUR/GBP/CHF/JPY) and unified retirement spend."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from financial_planner.connectors.market_data import MarketDataConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import (
    DEMO_FX_USD_PER_CHF,
    DEMO_FX_USD_PER_EUR,
    DEMO_FX_USD_PER_GBP,
    DEMO_FX_USD_PER_JPY,
    seed_demo_data,
)
from financial_planner.engines.accounts import compute_accounts_overview
from financial_planner.engines.accumulation import simulate_working_years_plan
from financial_planner.engines.analyst import analyze_portfolio_performance
from financial_planner.engines.drawdown import simulate_retirement_drawdown
from financial_planner.engines.net_worth import compute_net_worth_summary
from financial_planner.engines.real_estate import get_real_estate_summary
from financial_planner.engines.spending import analyze_spending
from financial_planner.main import create_server
from financial_planner.profile import PlanningAssumptions, UserProfile, load_profile, parse_profile_bytes
from financial_planner.secrets import MemorySecretStore
from financial_planner.util.currency import (
    DEFAULT_FX_USD_PER_CCY,
    DISPLAY_CURRENCY_ORDER,
    SUPPORTED_DISPLAY_CURRENCIES,
    format_fx_pair,
)


def test_currency_constants_and_fx_pair_formatting() -> None:
    assert DISPLAY_CURRENCY_ORDER == ("USD", "EUR", "GBP", "CHF", "JPY")
    assert set(SUPPORTED_DISPLAY_CURRENCIES) == {"USD", "EUR", "GBP", "CHF", "JPY"}
    for ccy in DISPLAY_CURRENCY_ORDER:
        assert DEFAULT_FX_USD_PER_CCY[ccy] > 0
    assert format_fx_pair("USD", 1.0) == "USD/USD 1.0000"
    assert format_fx_pair("EUR", 1.1234) == "EUR/USD 1.1234"
    assert format_fx_pair("GBP", 1.28) == "GBP/USD 1.2800"
    assert format_fx_pair("CHF", 1.13) == "CHF/USD 1.1300"
    assert format_fx_pair("JPY", 1.0 / 150.0) == "USD/JPY 150.00"


def test_repository_fx_cross_rates_and_display_fx_helpers(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "fx.db")
    # Uncached display currencies use deterministic fallbacks; non-display currencies report "missing"
    for ccy in ("EUR", "GBP", "CHF", "JPY"):
        rate, as_of = repo.get_latest_fx_rate(ccy, "USD")
        assert rate == pytest.approx(DEFAULT_FX_USD_PER_CCY[ccy])
        assert as_of == "fallback"

    cad_rate, cad_as_of = repo.get_latest_fx_rate("CAD", "USD")
    assert cad_rate == 1.0
    assert cad_as_of == "missing"

    # Seed GBP and CHF -> USD, verify USD cross-rate GBP -> CHF
    repo.upsert_fx_rate("2026-06-15", "GBP", "USD", 1.28, "test")
    repo.upsert_fx_rate("2026-06-15", "CHF", "USD", 1.12, "test")
    cross_rate, cross_as_of = repo.get_latest_fx_rate("GBP", "CHF")
    assert cross_rate == pytest.approx(1.28 / 1.12, rel=1e-6)
    assert cross_as_of == "2026-06-15"

    rates, sources = repo.get_display_fx_rates()
    assert set(rates) == {"USD", "EUR", "GBP", "CHF", "JPY"}
    assert rates["GBP"] == pytest.approx(1.28)
    assert rates["CHF"] == pytest.approx(1.12)
    assert sources["GBP"] == "2026-06-15"
    assert sources["JPY"] == "fallback"

    gbp_series = repo.list_fx_rates_to_usd("GBP")
    assert len(gbp_series) == 1
    assert gbp_series[0]["as_of_date"] == "2026-06-15"
    assert gbp_series[0]["rate"] == pytest.approx(1.28)


async def test_market_data_sync_fetches_all_five_currencies_and_inverts_usdjpy(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "md_fx.db")
    inst = {"id": "market_data_global", "name": "Market Data", "connector_type": "market_data", "country_group": "GLOBAL"}
    seen_pairs: list[str] = []

    def price_fetcher(symbol: str) -> float | None:
        seen_pairs.append(symbol)
        quotes = {
            "EURUSD=X": 1.11,
            "GBPUSD=X": 1.29,
            "CHFUSD=X": 1.14,
            "USDJPY=X": 152.5,
        }
        return quotes.get(symbol)

    md = MarketDataConnector(
        price_fetcher=price_fetcher,
        benchmark_fetcher=lambda _s: [],
    )
    res = await md.sync(inst, repo)
    assert res.status == "ok"
    assert "USDJPY=X" in seen_pairs
    assert repo.get_latest_fx_rate("EUR", "USD")[0] == pytest.approx(1.11)
    assert repo.get_latest_fx_rate("GBP", "USD")[0] == pytest.approx(1.29)
    assert repo.get_latest_fx_rate("CHF", "USD")[0] == pytest.approx(1.14)
    assert repo.get_latest_fx_rate("JPY", "USD")[0] == pytest.approx(1.0 / 152.5, rel=1e-6)

    # Fallback to JPYUSD=X when USDJPY=X is unavailable
    repo2 = LedgerRepository(tmp_path / "md_fx_fallback.db")
    md_fallback = MarketDataConnector(
        price_fetcher=lambda pair: 0.0067 if pair == "JPYUSD=X" else None,
        benchmark_fetcher=lambda _s: [],
    )
    await md_fallback.sync(inst, repo2)
    assert repo2.get_latest_fx_rate("JPY", "USD")[0] == pytest.approx(0.0067, rel=1e-6)


def test_profile_legacy_annual_spend_migration_and_five_currencies(tmp_path: Path) -> None:
    # 1. Both annual_spend_usd and annual_spend_eur -> combined in base_currency using live FX rates
    legacy_both = yaml.safe_dump(
        {
            "base_currency": "GBP",
            "secondary_currency": "JPY",
            "planning_assumptions": {
                "annual_spend_usd": 40000.0,
                "annual_spend_eur": 30000.0,
            },
        }
    ).encode("utf-8")
    p_both = parse_profile_bytes(
        legacy_both,
        fx_rates_usd={"USD": 1.0, "EUR": 1.20, "GBP": 1.25, "CHF": 1.10, "JPY": 1.0 / 150.0},
    )
    assert p_both.base_currency == "GBP"
    assert p_both.secondary_currency == "JPY"
    # Total USD = 40000 + 30000 * 1.20 = 76000 USD -> 76000 / 1.25 = 60800 GBP
    assert p_both.planning_assumptions.annual_spend_currency == "GBP"
    assert p_both.planning_assumptions.annual_spend == pytest.approx(60800.0, abs=0.01)

    # 2. Single-sided EUR only with base_currency=EUR -> exact preservation in EUR (no FX drift)
    legacy_eur_only = yaml.safe_dump(
        {
            "base_currency": "EUR",
            "planning_assumptions": {
                "annual_spend_usd": 0.0,
                "annual_spend_eur": 42000.0,
            },
        }
    ).encode("utf-8")
    p_eur = parse_profile_bytes(legacy_eur_only)
    assert p_eur.planning_assumptions.annual_spend == pytest.approx(42000.0)
    assert p_eur.planning_assumptions.annual_spend_currency == "EUR"

    # 3. Single-sided USD only with base_currency=USD -> exact preservation in USD
    legacy_usd_only = yaml.safe_dump(
        {
            "base_currency": "USD",
            "planning_assumptions": {
                "annual_spend_usd": 65000.0,
                "annual_spend_eur": 0.0,
            },
        }
    ).encode("utf-8")
    p_usd = parse_profile_bytes(legacy_usd_only)
    assert p_usd.planning_assumptions.annual_spend == pytest.approx(65000.0)
    assert p_usd.planning_assumptions.annual_spend_currency == "USD"

    # 4. Explicit annual_spend takes precedence over stray legacy keys
    explicit_path = tmp_path / "profile.yaml"
    explicit_path.write_text(
        yaml.safe_dump(
            {
                "base_currency": "CHF",
                "secondary_currency": "EUR",
                "planning_assumptions": {
                    "annual_spend": 120000.0,
                    "annual_spend_currency": "CHF",
                    "annual_spend_usd": 50000.0,
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_profile(tmp_path)
    assert loaded.planning_assumptions.annual_spend == pytest.approx(120000.0)
    assert loaded.planning_assumptions.annual_spend_currency == "CHF"

    # 5. Direct model construction accepts JPY and rejects unsupported CAD
    pa = PlanningAssumptions(annual_spend=12_000_000.0, annual_spend_currency="JPY")
    assert pa.annual_spend == 12_000_000.0
    assert pa.annual_spend_currency == "JPY"
    with pytest.raises(Exception):
        UserProfile(base_currency="CAD")  # type: ignore[arg-type]


def test_engines_support_gbp_chf_jpy_display_and_retirement_spend(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "demo5.db")
    seed_demo_data(repo)

    for ccy, expected_fx in (
        ("GBP", DEMO_FX_USD_PER_GBP),
        ("CHF", DEMO_FX_USD_PER_CHF),
        ("JPY", DEMO_FX_USD_PER_JPY),
    ):
        nw = compute_net_worth_summary(repo, currency=ccy, persist_snapshot=False)
        assert nw["display_currency"] == ccy
        assert nw["fx_rates_usd"][ccy] == pytest.approx(expected_fx)
        assert nw["totals"]["display_total"] == pytest.approx(
            nw["totals"]["total_usd"] / expected_fx, rel=1e-3
        )
        assert "fx_attribution_display" in nw

        ov = compute_accounts_overview(repo, currency=ccy)
        assert ov["display_currency"] == ccy
        assert ov["fx_rates_usd"][ccy] == pytest.approx(expected_fx)

        perf = analyze_portfolio_performance(repo, timeframe="1Y", currency=ccy)
        assert perf["currency"] == ccy
        assert perf["fx_rates_usd"][ccy] == pytest.approx(expected_fx)

        sp = analyze_spending(repo, currency=ccy, run_pipeline=False)
        assert sp["display_currency"] == ccy
        assert sp["fx_rates_usd"][ccy] == pytest.approx(expected_fx)
        assert "total_spend_display" in sp["summary"]

        re_sum = get_real_estate_summary(repo, currency=ccy)
        assert re_sum["display_currency"] == ccy
        assert re_sum["fx_rates_usd"][ccy] == pytest.approx(expected_fx)

    # Accumulation + Drawdown with JPY spend and FX stress
    profile = UserProfile(
        base_currency="JPY",
        secondary_currency="USD",
        planning_assumptions=PlanningAssumptions(
            annual_spend=12_000_000.0,
            annual_spend_currency="JPY",
        ),
    )
    acc = simulate_working_years_plan(repo, profile, monthly_surplus_usd=3000.0, horizon_years=5)
    assert acc["inputs"]["annual_spend"] == pytest.approx(12_000_000.0)
    assert acc["inputs"]["annual_spend_currency"] == "JPY"
    assert acc["summary"]["annual_spend_usd"] == pytest.approx(12_000_000.0 * DEMO_FX_USD_PER_JPY, rel=1e-3)

    dd_base = simulate_retirement_drawdown(
        repo,
        profile,
        annual_spend=12_000_000.0,
        annual_spend_currency="JPY",
        runs=200,
        seed=42,
        fx_stress_pct=0.0,
    )
    dd_stress = simulate_retirement_drawdown(
        repo,
        profile,
        annual_spend=12_000_000.0,
        annual_spend_currency="JPY",
        runs=200,
        seed=42,
        fx_stress_pct=15.0,
    )
    assert dd_base["inputs"]["annual_spend"] == pytest.approx(12_000_000.0)
    assert dd_base["inputs"]["annual_spend_currency"] == "JPY"
    assert dd_stress["summary"]["spend_fx_currency"] == "JPY"
    assert dd_stress["summary"]["spend_fx_usd_stressed"] == pytest.approx(
        DEMO_FX_USD_PER_JPY * 1.15, rel=1e-4
    )
    assert dd_stress["inputs"]["total_annual_spend_usd"] > dd_base["inputs"]["total_annual_spend_usd"]

    # Mutual exclusion guard between unified annual_spend and legacy split fields
    with pytest.raises(ValueError, match="not both"):
        simulate_retirement_drawdown(
            repo,
            profile,
            annual_spend=90000.0,
            annual_spend_usd=45000.0,
            runs=100,
        )


async def test_mcp_settings_and_dashboard_state_for_jpy_chf_gbp(tmp_path: Path) -> None:
    mcp, _runtime = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    saved_gen = (
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "general", "payload": {"base_currency": "JPY", "secondary_currency": "CHF"}},
        )
    ).structured_content
    assert saved_gen["profile"]["base_currency"] == "JPY"
    assert saved_gen["profile"]["secondary_currency"] == "CHF"

    saved_plan = (
        await mcp.call_tool(
            "app_save_profile_settings",
            {
                "section": "planning_assumptions",
                "payload": {"annual_spend": 10_500_000.0, "annual_spend_currency": "JPY"},
            },
        )
    ).structured_content
    assert saved_plan["profile"]["planning_assumptions"]["annual_spend"] == pytest.approx(10_500_000.0)
    assert saved_plan["profile"]["planning_assumptions"]["annual_spend_currency"] == "JPY"

    state = (
        await mcp.call_tool(
            "app_get_dashboard_state",
            {
                "tab": "planning",
                "currency": "JPY",
                "filters": {
                    "mode": "drawdown",
                    "annual_spend": 10_500_000.0,
                    "annual_spend_currency": "JPY",
                    "runs": 200,
                },
            },
        )
    ).structured_content
    assert state["currency"] == "JPY"
    assert state["drawdown"]["inputs"]["annual_spend"] == pytest.approx(10_500_000.0)
    assert state["drawdown"]["inputs"]["annual_spend_currency"] == "JPY"
    assert state["drawdown"]["summary"]["spend_fx_currency"] == "JPY"
    assert state["drawdown"]["fx_rates_usd"]["EUR"] == pytest.approx(DEMO_FX_USD_PER_EUR)

    # Adversarial filters on app_get_dashboard_state(tab="planning")
    for bad_filters in (
        {"mode": "drawdown", "annual_spend": 90000, "annual_spend_usd": 45000},
        {"mode": "drawdown", "annual_spend_currency": "JPY", "annual_spend_eur": 30000},
        {"mode": "drawdown", "annual_spend": 1e308, "annual_spend_currency": "GBP"},
        {"mode": "drawdown", "annual_spend_currency": 123},
        {"mode": "drawdown", "annual_spend_currency": "CAD"},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool(
                "app_get_dashboard_state",
                {"tab": "planning", "currency": "USD", "filters": bad_filters},
            )

    # Legacy-only filters still work on app_get_dashboard_state(tab="planning")
    legacy_state = (
        await mcp.call_tool(
            "app_get_dashboard_state",
            {
                "tab": "planning",
                "currency": "USD",
                "filters": {
                    "mode": "drawdown",
                    "annual_spend_usd": 40000,
                    "annual_spend_eur": 20000,
                    "runs": 100,
                },
            },
        )
    ).structured_content
    assert legacy_state["drawdown"]["inputs"]["total_annual_spend_usd"] == pytest.approx(
        40000.0 + 20000.0 * DEMO_FX_USD_PER_EUR, rel=1e-3
    )


def test_adversarial_drawdown_profile_fx_as_of_and_analyst_historical_fx(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "adv.db")
    seed_demo_data(repo)
    jpy_profile = UserProfile(
        base_currency="JPY",
        secondary_currency="USD",
        planning_assumptions=PlanningAssumptions(annual_spend=9_000_000.0, annual_spend_currency="JPY"),
    )

    # 1. Drawdown boundary values: 0 and 1e11 succeed without NaN/Inf; >1e11 and invalid currencies fail
    dd_zero = simulate_retirement_drawdown(
        repo, jpy_profile, annual_spend=0.0, annual_spend_currency="JPY", runs=100, seed=1
    )
    assert dd_zero["inputs"]["total_annual_spend_usd"] == 0.0

    dd_max = simulate_retirement_drawdown(
        repo, jpy_profile, annual_spend=1e11, annual_spend_currency="JPY", runs=100, seed=1
    )
    assert dd_max["inputs"]["total_annual_spend_usd"] > 0.0

    # Blank/whitespace annual_spend_currency preserves profile's JPY instead of coercing to USD
    dd_blank_ccy = simulate_retirement_drawdown(
        repo, jpy_profile, annual_spend_currency="   ", runs=100, seed=1
    )
    assert dd_blank_ccy["inputs"]["annual_spend_currency"] == "JPY"

    for bad_kwargs in (
        {"annual_spend": 1e308, "annual_spend_currency": "GBP"},
        {"annual_spend_eur": 1e308},
        {"annual_spend": float("nan")},
        {"annual_spend": float("inf")},
        {"annual_spend": -1.0},
        {"annual_spend": True},
        {"annual_spend_currency": False},
        {"annual_spend_currency": 0},
        {"annual_spend_currency": "CAD"},
    ):
        with pytest.raises(ValueError):
            simulate_retirement_drawdown(repo, jpy_profile, runs=100, seed=1, **bad_kwargs)  # type: ignore[arg-type]

    # 2. Profile adversarial legacy migration + bool rejection + whitespace normalization
    with pytest.raises(Exception):
        PlanningAssumptions(annual_spend=True)  # type: ignore[arg-type]

    pa_norm = PlanningAssumptions(annual_spend=50000.0, annual_spend_currency=" jpy ")  # type: ignore[arg-type]
    assert pa_norm.annual_spend_currency == "JPY"

    # Legacy YAML with annual_spend_currency: null and invalid FX rates degrades cleanly
    null_ccy_yaml = yaml.safe_dump(
        {
            "base_currency": "USD",
            "planning_assumptions": {
                "annual_spend_usd": 30000.0,
                "annual_spend_eur": 10000.0,
                "annual_spend_currency": None,
            },
        }
    ).encode("utf-8")
    p_null = parse_profile_bytes(
        null_ccy_yaml,
        fx_rates_usd={"EUR": -1.0, "USD": float("nan"), "GBP": 0.0},
    )
    assert p_null.planning_assumptions.annual_spend_currency == "USD"
    assert p_null.planning_assumptions.annual_spend == pytest.approx(30000.0 + 10000.0 * DEFAULT_FX_USD_PER_CCY["EUR"])

    # Legacy YAML with explicit annual_spend_currency="EUR" honors EUR consistently for both amount and currency
    explicit_ccy_yaml = yaml.safe_dump(
        {
            "base_currency": "USD",
            "planning_assumptions": {
                "annual_spend_usd": 0.0,
                "annual_spend_eur": 42000.0,
                "annual_spend_currency": "EUR",
            },
        }
    ).encode("utf-8")
    p_explicit = parse_profile_bytes(explicit_ccy_yaml)
    assert p_explicit.planning_assumptions.annual_spend_currency == "EUR"
    assert p_explicit.planning_assumptions.annual_spend == pytest.approx(42000.0)

    # 3. fx_as_of reports displayed currency's timestamp (not EUR's)
    repo_fx = LedgerRepository(tmp_path / "fx_as_of.db")
    repo_fx.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.12, "test")
    nw_jpy = compute_net_worth_summary(repo_fx, currency="JPY", persist_snapshot=False)
    assert nw_jpy["fx_as_of"] == "fallback"
    nw_eur = compute_net_worth_summary(repo_fx, currency="EUR", persist_snapshot=False)
    assert nw_eur["fx_as_of"] == "2026-04-01"
    perf_early_jpy = analyze_portfolio_performance(repo_fx, timeframe="1Y", currency="JPY")
    assert perf_early_jpy["fx_as_of"] == "fallback"

    # 4. Analyst historical FX conversion for a non-USD benchmark uses per-date FX (not constant spot)
    repo_an = LedgerRepository(tmp_path / "analyst_fx.db")
    repo_an.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo_an.upsert_account(
        {
            "id": "a1",
            "institution_id": "b1",
            "name": "Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 100_000.0,
        }
    )
    repo_an.upsert_fx_rate("2025-01-01", "EUR", "USD", 1.00, "test")
    repo_an.upsert_fx_rate("2025-06-01", "EUR", "USD", 1.20, "test")
    repo_an.upsert_net_worth_snapshot(
        {
            "as_of_date": "2025-01-01",
            "total_usd": 100_000.0,
            "total_eur": 100_000.0,
            "fx_usd_per_eur": 1.00,
            "brokers_usd": 100_000.0,
            "cash_usd": 0.0,
            "primary_residence_net_usd": 0.0,
            "rental_real_estate_net_usd": 0.0,
            "source": "computed",
        }
    )
    repo_an.upsert_net_worth_snapshot(
        {
            "as_of_date": "2025-06-01",
            "total_usd": 100_000.0,
            "total_eur": 83_333.33,
            "fx_usd_per_eur": 1.20,
            "brokers_usd": 100_000.0,
            "cash_usd": 0.0,
            "primary_residence_net_usd": 0.0,
            "rental_real_estate_net_usd": 0.0,
            "source": "computed",
        }
    )
    # Flat EUR benchmark (100 EUR -> 100 EUR) while EUR/USD rises 1.00 -> 1.20 = +20% USD return
    repo_an.upsert_benchmark_price("EUR_FLAT", "2025-01-01", 100.0, currency="EUR")
    repo_an.upsert_benchmark_price("EUR_FLAT", "2025-06-01", 100.0, currency="EUR")
    perf_usd = analyze_portfolio_performance(repo_an, timeframe="ALL", currency="USD", benchmarks=["EUR_FLAT"])
    bm = next(b for b in perf_usd["benchmarks"] if b["symbol"] == "EUR_FLAT")
    assert bm["total_return_pct"] == pytest.approx(20.0, abs=0.2)


async def test_pr153_review_regressions_fx_warnings_legacy_eur_currency_only_and_usdjpy_exception(
    tmp_path: Path,
) -> None:
    """Regressions for all PR #153 review comments."""
    # 1. Uncached GBP/CHF/JPY balances emit fallback FX warnings in convert_to_usd & net_worth,
    #    and _fx_rate_between returns None so cross-currency transfers aren't paired on fallback rates.
    repo_warn = LedgerRepository(tmp_path / "fx_warn.db")
    repo_warn.upsert_institution({"id": "uk_bank", "name": "UK Bank", "connector_type": "manual", "country_group": "EU"})
    repo_warn.upsert_account(
        {
            "id": "uk_chk",
            "institution_id": "uk_bank",
            "name": "UK Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "GBP",
            "balance_local": 1000.0,
        }
    )
    usd_val, warn = repo_warn.convert_to_usd(1000.0, "GBP")
    assert usd_val == pytest.approx(1000.0 * DEFAULT_FX_USD_PER_CCY["GBP"])
    assert warn is not None and "GBP/USD" in warn and "fallback" in warn.lower()

    nw_warn = compute_net_worth_summary(repo_warn, currency="USD", persist_snapshot=False)
    assert any("GBP/USD" in w and "fallback" in w.lower() for w in nw_warn["fx_warnings"])
    # Viewing in GBP with an uncached GBP account must deduplicate to a single GBP/USD fallback warning
    nw_warn_gbp = compute_net_worth_summary(repo_warn, currency="GBP", persist_snapshot=False)
    gbp_warns = [w for w in nw_warn_gbp["fx_warnings"] if "GBP/USD" in w]
    assert len(gbp_warns) == 1

    # Uncached EUR rental property in get_real_estate_summary must deduplicate to a single EUR/USD fallback warning
    repo_warn.upsert_property(
        {
            "id": "eu_flat",
            "name": "Uncached EUR Flat",
            "property_role": "managed_rental",
            "country": "ES",
            "currency": "EUR",
            "estimated_value": 200000.0,
            "monthly_rent_target": 1200.0,
        }
    )
    re_warn = get_real_estate_summary(repo_warn, currency="USD")
    assert len([w for w in re_warn["warnings"] if "EUR/USD" in w]) == 1

    from financial_planner.engines.spending import _fx_rate_between

    assert (
        _fx_rate_between(
            "GBP",
            "USD",
            "2026-06-15",
            fx_dates=[],
            fx_vals=[],
            fallback_eur_usd=1.10,
            repo=repo_warn,
        )
        is None
    )
    # Once GBP/USD is cached, _fx_rate_between returns GBP per 1 USD (1 / 1.28)
    repo_warn.upsert_fx_rate("2026-06-15", "GBP", "USD", 1.28, "test")
    cached_rate = _fx_rate_between(
        "GBP",
        "USD",
        "2026-06-15",
        fx_dates=[],
        fx_vals=[],
        fallback_eur_usd=1.10,
        repo=repo_warn,
    )
    assert cached_rate == pytest.approx(1.0 / 1.28, rel=1e-6)

    # 2. Legacy single-sided EUR under base_currency="USD" AND single-sided USD under base_currency="EUR"
    #    both preserve their exact currency & amount
    legacy_eur_under_usd = yaml.safe_dump(
        {
            "base_currency": "USD",
            "planning_assumptions": {
                "annual_spend_usd": 0.0,
                "annual_spend_eur": 42000.0,
            },
        }
    ).encode("utf-8")
    p_es_retire = parse_profile_bytes(legacy_eur_under_usd)
    assert p_es_retire.base_currency == "USD"
    assert p_es_retire.planning_assumptions.annual_spend == pytest.approx(42000.0)
    assert p_es_retire.planning_assumptions.annual_spend_currency == "EUR"

    legacy_usd_under_eur = yaml.safe_dump(
        {
            "base_currency": "EUR",
            "planning_assumptions": {
                "annual_spend_usd": 65000.0,
                "annual_spend_eur": 0.0,
            },
        }
    ).encode("utf-8")
    p_us_under_eur = parse_profile_bytes(legacy_usd_under_eur)
    assert p_us_under_eur.base_currency == "EUR"
    assert p_us_under_eur.planning_assumptions.annual_spend == pytest.approx(65000.0)
    assert p_us_under_eur.planning_assumptions.annual_spend_currency == "USD"

    repo_demo = LedgerRepository(tmp_path / "demo_pr153.db")
    seed_demo_data(repo_demo)
    dd_no_stress = simulate_retirement_drawdown(repo_demo, p_es_retire, runs=100, seed=42, fx_stress_pct=0.0)
    dd_stressed = simulate_retirement_drawdown(repo_demo, p_es_retire, runs=100, seed=42, fx_stress_pct=20.0)
    assert dd_stressed["inputs"]["total_annual_spend_usd"] == pytest.approx(
        dd_no_stress["inputs"]["total_annual_spend_usd"] * 1.20, rel=1e-3
    )

    # 3. Passing annual_spend_currency without annual_spend converts profile spend instead of reusing raw magnitude
    usd_profile = UserProfile(
        base_currency="USD",
        secondary_currency="EUR",
        planning_assumptions=PlanningAssumptions(annual_spend=90000.0, annual_spend_currency="USD"),
    )
    dd_jpy_ccy_only = simulate_retirement_drawdown(
        repo_demo, usd_profile, annual_spend_currency="JPY", runs=100, seed=42, fx_stress_pct=0.0
    )
    assert dd_jpy_ccy_only["inputs"]["annual_spend_currency"] == "JPY"
    assert dd_jpy_ccy_only["inputs"]["annual_spend"] == pytest.approx(
        round(90000.0 / DEMO_FX_USD_PER_JPY), abs=5.0
    )
    assert dd_jpy_ccy_only["inputs"]["total_annual_spend_usd"] == pytest.approx(90000.0, abs=10.0)

    # Currency-only override from uncached GBP profile spend to USD warns about fallback GBP/USD rate
    repo_uncached_gbp = LedgerRepository(tmp_path / "uncached_gbp_dd.db")
    gbp_profile = UserProfile(
        base_currency="GBP",
        secondary_currency="USD",
        planning_assumptions=PlanningAssumptions(annual_spend=60000.0, annual_spend_currency="GBP"),
    )
    dd_gbp_to_usd = simulate_retirement_drawdown(
        repo_uncached_gbp, gbp_profile, annual_spend_currency="USD", runs=100, seed=42
    )
    assert dd_gbp_to_usd["inputs"]["annual_spend_currency"] == "USD"
    assert dd_gbp_to_usd["inputs"]["annual_spend"] == pytest.approx(
        60000.0 * DEFAULT_FX_USD_PER_CCY["GBP"], abs=1.0
    )
    assert any("GBP/USD" in w and "fallback" in w.lower() for w in dd_gbp_to_usd["warnings"])

    # Also verify via app_get_dashboard_state(tab="planning", filters={"annual_spend_currency": "JPY"})
    mcp, _rt = create_server(data_dir=tmp_path / "mcp_ccy_only", demo=True, secret_store=MemorySecretStore())
    st_ccy_only = (
        await mcp.call_tool(
            "app_get_dashboard_state",
            {
                "tab": "planning",
                "currency": "JPY",
                "filters": {"mode": "drawdown", "annual_spend_currency": "JPY", "runs": 100},
            },
        )
    ).structured_content
    assert st_ccy_only["drawdown"]["inputs"]["annual_spend_currency"] == "JPY"
    assert st_ccy_only["drawdown"]["inputs"]["annual_spend"] > 5_000_000.0

    # 4. USDJPY=X exception falls through cleanly to JPYUSD=X for both spot sync and historical sync
    repo_jpy_exc = LedgerRepository(tmp_path / "jpy_exc.db")
    inst = {"id": "market_data_global", "name": "Market Data", "connector_type": "market_data", "country_group": "GLOBAL"}

    def raising_spot(sym: str) -> float | None:
        if sym == "USDJPY=X":
            raise RuntimeError("Yahoo throttled USDJPY=X")
        if sym == "JPYUSD=X":
            return 0.0066
        return None

    def raising_hist(sym: str, _start: str) -> list[tuple[str, float]]:
        if sym == "USDJPY=X":
            raise RuntimeError("Yahoo throttled USDJPY=X history")
        if sym == "JPYUSD=X":
            return [("2025-01-31", 0.0065), ("2026-01-31", 0.0066)]
        return []

    md_exc = MarketDataConnector(
        price_fetcher=raising_spot,
        fx_history_fetcher=raising_hist,
        benchmark_fetcher=lambda _s: [],
    )
    sync_res = await md_exc.sync(inst, repo_jpy_exc)
    assert sync_res.status == "ok"
    assert repo_jpy_exc.get_latest_fx_rate("JPY", "USD")[0] == pytest.approx(0.0066, rel=1e-6)

    hist_res = await md_exc.sync_historical_prices(repo_jpy_exc, start_date="2025-01-01", include_benchmarks=False)
    assert hist_res["fx_points_added"] >= 2
    jpy_hist = repo_jpy_exc.list_fx_rates_to_usd("JPY")
    assert any(r["as_of_date"] == "2025-01-31" and r["rate"] == pytest.approx(0.0065) for r in jpy_hist)


