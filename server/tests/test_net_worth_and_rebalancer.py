"""Golden mathematical vector & edge-case tests for Net Worth, FX attribution & Rebalancer."""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path

import pytest

from financial_planner.connectors.asset_classification import TICKER_ASSET_CATEGORIES
from financial_planner.connectors.sheets_bootstrap import (
    import_rebalancing_targets_json,
    import_tmoap_setup_json,
    parse_ticker_category_rows,
    parse_ticker_category_text,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.engines.net_worth import compute_fx_attribution, compute_net_worth_summary
from financial_planner.engines.rebalancer import BROAD_FUND_TICKERS, compute_rebalancing_plan


def test_fx_attribution_golden_vector_and_exact_rounding() -> None:
    attr = compute_fx_attribution(start_usd=100_000.0, start_fx=1.0, end_usd=110_000.0, end_fx=1.10)
    assert attr["delta_total_eur"] == 0.0
    assert attr["delta_organic_eur"] == pytest.approx(9090.91, abs=0.01)
    assert attr["delta_fx_eur"] == pytest.approx(-9090.91, abs=0.01)
    assert attr["delta_total_eur"] == round(attr["delta_organic_eur"] + attr["delta_fx_eur"], 2)


def test_net_worth_dedup_primary_vs_rental_date_filter_and_standalone_loan(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "nw.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))

    # Add a standalone loan account and a GBP checking account without FX to verify warnings + debt bucket
    repo.upsert_account(
        {
            "id": "demo_auto_loan",
            "institution_id": "demo_us_bank",
            "name": "Demo Auto Loan",
            "account_type": "loan",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": -15000.0,
        }
    )
    repo.upsert_account(
        {
            "id": "demo_gbp_cash",
            "institution_id": "demo_eu_bank",
            "name": "Demo GBP Account",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "GBP",
            "balance_local": 1000.0,
        }
    )

    nw = compute_net_worth_summary(repo, currency="USD")
    assert "Demo Fixed Yield Note (Sheet Copy)" in nw["dedup_excluded_accounts"]
    assert any("GBP/USD" in w for w in nw["fx_warnings"])
    # Standalone loan must NOT reduce liquid cash_usd (only credit cards net against cash)
    # Cash = US checking 28500 - US card 2400 + EU checking 24000*1.14 (27360) + primary note 30000 + GBP 1000 = 84,460
    assert nw["totals"]["cash_usd"] == pytest.approx(84_460.0, abs=1.0)
    # Primary residence EUR 420k - 165k = 255k EUR * 1.14 = $290,700
    assert nw["totals"]["primary_residence_net_usd"] == pytest.approx(255_000.0 * 1.14, abs=1.0)
    # Rental RE: US ($285k - $172k = $113k) + EU (€195k - €42k = €153k * 1.14 = $174,420)
    assert nw["totals"]["rental_real_estate_net_usd"] == pytest.approx(113_000.0 + 153_000.0 * 1.14, abs=1.0)

    # Historical end_date filter must NOT append today's computed snapshot
    hist_only = compute_net_worth_summary(repo, currency="USD", end_date="2025-12-31")
    assert all(s["as_of_date"] <= "2025-12-31" for s in hist_only["history"])


def test_rebalancer_cash_only_golden_vector_and_withdrawal_modes(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "rebal.db")
    repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Broker 1", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "acc_tax", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD"})
    repo.upsert_account({"id": "acc_ira", "institution_id": "b1", "name": "IRA", "account_type": "traditional_ira", "tax_bucket": "tax_deferred", "currency": "USD"})
    repo.upsert_holding(
        {
            "account_id": "acc_tax", "as_of_date": "2026-11-27", "ticker": "VOO", "normalized_ticker": "VOO",
            "asset_category": "Cat A", "currency": "USD", "quantity": 400, "cost_basis_local": 35_000,
            "market_price_local": 100.0, "market_value_local": 40_000, "market_value_usd": 40_000, "market_value_eur": 36_363.64, "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_ira", "as_of_date": "2026-11-27", "ticker": "VOO", "normalized_ticker": "VOO",
            "asset_category": "Cat A", "currency": "USD", "quantity": 200, "cost_basis_local": 15_000,
            "market_price_local": 100.0, "market_value_local": 20_000, "market_value_usd": 20_000, "market_value_eur": 18_181.82, "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_tax", "as_of_date": "2026-11-27", "ticker": "VEA", "normalized_ticker": "VEA",
            "asset_category": "Cat B", "currency": "USD", "quantity": 400, "cost_basis_local": 40_000,
            "market_price_local": 100.0, "market_value_local": 40_000, "market_value_usd": 40_000, "market_value_eur": 36_363.64, "source": "test",
        }
    )
    repo.replace_allocation_targets(
        [
            {"category": "Cat A", "target_pct": 50.0, "drift_band_abs_pct": 2.0, "preferred_ticker": "VOO"},
            {"category": "Cat B", "target_pct": 50.0, "drift_band_abs_pct": 2.0, "preferred_ticker": "VEA"},
        ]
    )

    # 1. Golden cash-only contribution
    plan = compute_rebalancing_plan(repo, contribution_usd=10_000.0, mode="cash_only")
    by_cat = {c["category"]: c for c in plan["categories"]}
    assert all(c["action"] != "Sell" for c in plan["categories"])
    assert by_cat["Cat A"]["trade_amount_usd"] == 0.0
    assert by_cat["Cat B"]["trade_amount_usd"] == pytest.approx(10_000.0, abs=0.01)

    # 2. tax_advantaged_first withdrawal must NOT reinvest proceeds supposed to be withdrawn!
    ta_withdraw = compute_rebalancing_plan(repo, contribution_usd=-10_000.0, mode="tax_advantaged_first")
    ta_by_cat = {c["category"]: c for c in ta_withdraw["categories"]}
    # Cat A target on $90k is $45k -> overweight $15k -> sells $15k in IRA; net buy budget = 15k - 10k = $5k to Cat B
    assert ta_by_cat["Cat A"]["trade_amount_usd"] == pytest.approx(-15_000.0, abs=0.01)
    assert ta_by_cat["Cat B"]["trade_amount_usd"] == pytest.approx(5_000.0, abs=0.01)
    assert sum(c["post_trade_pct"] for c in ta_withdraw["categories"]) == pytest.approx(100.0, abs=0.1)

    # 3. Over-withdrawal clamps post_trade_total_usd at 0.0
    over_w = compute_rebalancing_plan(repo, contribution_usd=-250_000.0, mode="cash_only")
    assert over_w["post_trade_total_usd"] == 0.0

    # 4. Invalid mode raises ValueError
    with pytest.raises(ValueError):
        compute_rebalancing_plan(repo, mode="bogus_mode")  # type: ignore[arg-type]


def test_rebalancer_lot_ordering_and_concentration_with_none_mer(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "rebal_ta.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))

    plan = compute_rebalancing_plan(repo, contribution_usd=0.0, mode="full_tax_aware", single_stock_limit_pct=8.0)
    assert "no trades" in plan["read_only_notice"].lower()
    assert any(a["ticker"] == "ACME" for a in plan["concentration_alerts"])
    # Growth is overweight and has taxable lots on ACME -> should reference lot-ordered estimate
    growth_row = next(c for c in plan["categories"] if c["category"] == "Growth")
    assert "lots" in growth_row["tax_note"].lower()


def test_net_worth_dedup_excluded_accounts_prefers_display_name(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "nw_dedup_nick.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))

    # Without display_name, falls back to raw account name
    nw_raw = compute_net_worth_summary(repo, currency="USD")
    assert nw_raw["dedup_excluded_accounts"] == ["Demo Fixed Yield Note (Sheet Copy)"]

    # With custom display_name, reports trimmed display_name instead of raw name
    repo.update_account_metadata("demo_note_shadow", display_name="  Sheet Copy Shadow  ")
    nw_nick = compute_net_worth_summary(repo, currency="USD")
    assert nw_nick["dedup_excluded_accounts"] == ["Sheet Copy Shadow"]

    # Clearing display_name (or whitespace-only display_name in DB) falls back cleanly to raw name
    with repo.connect() as conn:
        conn.execute("UPDATE accounts SET display_name = '   ' WHERE id = 'demo_note_shadow'")
    nw_ws = compute_net_worth_summary(repo, currency="USD")
    assert nw_ws["dedup_excluded_accounts"] == ["Demo Fixed Yield Note (Sheet Copy)"]

    repo.update_account_metadata("demo_note_shadow", display_name="")
    nw_cleared = compute_net_worth_summary(repo, currency="USD")
    assert nw_cleared["dedup_excluded_accounts"] == ["Demo Fixed Yield Note (Sheet Copy)"]


def test_rebalancer_derived_broad_funds_case_insensitive_targets_and_holdings_breakdown(tmp_path: Path) -> None:
    # BROAD_FUND_TICKERS is derived directly from TICKER_ASSET_CATEGORIES (ETFs/funds only, no single stocks)
    assert isinstance(BROAD_FUND_TICKERS, frozenset)
    assert BROAD_FUND_TICKERS == frozenset(TICKER_ASSET_CATEGORIES.keys())
    assert {"VOO", "QQQ", "VBR", "VLUE", "VTWO", "SLYG", "SCYB", "BND", "SWVXX"} <= BROAD_FUND_TICKERS
    assert "ACME" not in BROAD_FUND_TICKERS

    repo = LedgerRepository(tmp_path / "rebal_categories.db")
    repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Demo Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "acc_tax", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD"})
    repo.upsert_account({"id": "acc_ira", "institution_id": "b1", "name": "IRA", "account_type": "traditional_ira", "tax_bucket": "tax_deferred", "currency": "USD"})

    # Target uses mixed casing "US fixed income" and an empty target "REIT"
    repo.replace_allocation_targets(
        [
            {"category": "S&P 500", "target_pct": 50.0, "drift_band_abs_pct": 2.0, "preferred_ticker": "voo"},
            {"category": "US fixed income", "target_pct": 30.0, "drift_band_abs_pct": 2.0, "preferred_ticker": "BND"},
            {"category": "REIT", "target_pct": 20.0, "drift_band_abs_pct": 2.0, "preferred_ticker": "VNQ"},
        ]
    )

    # VOO held across TWO accounts (tests unique ticker aggregation + account_count == 2)
    repo.upsert_holding(
        {
            "account_id": "acc_tax", "as_of_date": "2026-11-27", "ticker": "VOO", "normalized_ticker": "VOO",
            "name": "Vanguard S&P 500 ETF", "asset_category": "s&p 500", "currency": "USD",
            "quantity": 60.0, "cost_basis_local": 25_000.0, "market_price_local": 500.0,
            "market_value_local": 30_000.0, "market_value_usd": 30_000.0, "market_value_eur": 27_272.73, "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_ira", "as_of_date": "2026-11-27", "ticker": "VOO", "normalized_ticker": "VOO",
            "name": "Vanguard S&P 500 ETF", "asset_category": "S&P 500", "currency": "USD",
            "quantity": 40.0, "cost_basis_local": 15_000.0, "market_price_local": 500.0,
            "market_value_local": 20_000.0, "market_value_usd": 20_000.0, "market_value_eur": 18_181.82, "source": "test",
        }
    )
    # Two bond holdings using different casing -> must merge into target's exact casing "US fixed income"
    repo.upsert_holding(
        {
            "account_id": "acc_tax", "as_of_date": "2026-11-27", "ticker": "BND", "normalized_ticker": "BND",
            "name": "Vanguard Total Bond ETF", "asset_category": "US Fixed Income", "currency": "USD",
            "quantity": 200.0, "cost_basis_local": 15_000.0, "market_price_local": 75.0,
            "market_value_local": 15_000.0, "market_value_usd": 15_000.0, "market_value_eur": 13_636.36, "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_ira", "as_of_date": "2026-11-27", "ticker": "SCYB", "normalized_ticker": "SCYB",
            "name": "Schwab High Yield Bond ETF", "asset_category": "us fixed income", "currency": "USD",
            "quantity": 200.0, "cost_basis_local": 5_000.0, "market_price_local": 25.0,
            "market_value_local": 5_000.0, "market_value_usd": 5_000.0, "market_value_eur": 4_545.45, "source": "test",
        }
    )
    # Legacy space-separated ticker locked via canonical override + custom category casing collapse
    repo.upsert_holding(
        {
            "account_id": "acc_tax", "as_of_date": "2026-11-27", "ticker": "BRK B", "normalized_ticker": "BRK B",
            "name": "Synthetic Conglomerate Class B", "asset_category": "Core Compounders", "currency": "USD",
            "quantity": 10.0, "cost_basis_local": 4_000.0, "market_price_local": 500.0,
            "market_value_local": 5_000.0, "market_value_usd": 5_000.0, "market_value_eur": 4_545.45, "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_ira", "as_of_date": "2026-11-27", "ticker": "SYNTH1", "normalized_ticker": "SYNTH1",
            "name": "Synthetic Compounder 2", "asset_category": "core compounders", "currency": "USD",
            "quantity": 50.0, "cost_basis_local": 2_000.0, "market_price_local": 40.0,
            "market_value_local": 2_000.0, "market_value_usd": 2_000.0, "market_value_eur": 1_818.18, "source": "test",
        }
    )
    # Two uncategorized holdings
    repo.upsert_holding(
        {
            "account_id": "acc_tax", "as_of_date": "2026-11-27", "ticker": "MYETF1", "normalized_ticker": "MYETF1",
            "name": "Unmapped ETF 1", "asset_category": "Uncategorized", "currency": "USD",
            "quantity": 20.0, "cost_basis_local": 2_000.0, "market_price_local": 100.0,
            "market_value_local": 2_000.0, "market_value_usd": 2_000.0, "market_value_eur": 1_818.18, "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_ira", "as_of_date": "2026-11-27", "ticker": "MYETF2", "normalized_ticker": "MYETF2",
            "name": "Unmapped ETF 2", "asset_category": "", "currency": "USD",
            "quantity": 10.0, "cost_basis_local": 1_000.0, "market_price_local": 100.0,
            "market_value_local": 1_000.0, "market_value_usd": 1_000.0, "market_value_eur": 909.09, "source": "test",
        }
    )

    repo.set_ticker_category("BRK-B", "Core Compounders", source="user")

    plan = compute_rebalancing_plan(repo, contribution_usd=0.0, mode="cash_only")
    assert plan["total_value_usd"] == pytest.approx(80_000.0, abs=0.01)
    assert plan["uncategorized_count"] == 2
    assert "US fixed income" in plan["available_categories"]
    assert "Core Compounders" in plan["available_categories"]
    assert "Tech" in plan["available_categories"]

    by_cat = {c["category"]: c for c in plan["categories"]}
    # Case-insensitive matching preserved target's exact casing and never split into two rows
    assert "US fixed income" in by_cat
    assert "US Fixed Income" not in by_cat
    assert by_cat["US fixed income"]["current_value_usd"] == pytest.approx(20_000.0, abs=0.01)
    assert by_cat["US fixed income"]["holdings_count"] == 2
    assert [h["normalized_ticker"] for h in by_cat["US fixed income"]["holdings"]] == ["BND", "SCYB"]
    assert by_cat["US fixed income"]["holdings"][0]["weight_pct"] == pytest.approx(18.75, abs=0.01)
    assert by_cat["US fixed income"]["holdings"][0]["category_locked"] is False

    # S&P 500 merges VOO across 2 accounts into 1 unique ticker with account_count == 2
    assert by_cat["S&P 500"]["current_value_usd"] == pytest.approx(50_000.0, abs=0.01)
    assert by_cat["S&P 500"]["holdings_count"] == 1
    voo_h = by_cat["S&P 500"]["holdings"][0]
    assert voo_h["normalized_ticker"] == "VOO"
    assert voo_h["account_count"] == 2
    assert voo_h["value_usd"] == pytest.approx(50_000.0, abs=0.01)
    assert voo_h["weight_pct"] == pytest.approx(62.5, abs=0.01)
    assert voo_h["category_locked"] is False

    # Empty target category reports holdings_count == 0 and holdings == []
    assert by_cat["REIT"]["holdings_count"] == 0
    assert by_cat["REIT"]["holdings"] == []

    # Custom category collapses differing cases and detects legacy "BRK B" lock via normalized "BRK-B"
    assert by_cat["Core Compounders"]["holdings_count"] == 2
    assert [h["normalized_ticker"] for h in by_cat["Core Compounders"]["holdings"]] == ["BRK-B", "SYNTH1"]
    assert by_cat["Core Compounders"]["holdings"][0]["category_locked"] is True
    assert by_cat["Core Compounders"]["holdings"][1]["category_locked"] is False


def test_tmoap_setup_parser_and_rebalancing_targets_import(tmp_path: Path) -> None:
    # 1. Text parser supports 2-col CSV, 3-col TSV (Setup tab), 4-col numbered rows, and conflict warnings
    tsv = "\n".join(
        [
            "Ticker\tCurrency\tCategory",
            "NYSEARCA:VOO\tUSD\ts&p 500",
            "NASDAQ:QQQ\tUSD\tTech",
            "BATS:VALUE\tUSD\tValue",
            "BME:SAN\tEUR\tEuropean Equity",
            "BRK.B\tUSD\tUS equity",
            "QQQ\tUSD\tGrowth",  # Conflict with earlier NASDAQ:QQQ -> Tech
        ]
    )
    parsed = parse_ticker_category_text(tsv, known_categories=["S&P 500", "US Equity"])
    by_norm = {m["normalized_ticker"]: m["category"] for m in parsed["mappings"]}
    assert by_norm["VOO"] == "S&P 500"
    assert by_norm["VALUE"] == "Value"
    assert by_norm["SAN.MC"] == "European Equity"
    assert by_norm["BRK-B"] == "US Equity"
    assert by_norm["QQQ"] == "Growth"
    assert parsed["warnings"]

    rows_4col = parse_ticker_category_rows(
        [
            ["#", "Ticker", "Currency", "Category"],
            ["1", "MUTF:VFIAX", "USD", "S&P 500"],
            ["2", "SWVXX", "USD", "Cash"],
            ["Total", "", "", ""],
        ]
    )
    by_norm_4 = {m["normalized_ticker"]: m["category"] for m in rows_4col["mappings"]}
    assert by_norm_4 == {"VFIAX": "S&P 500", "SWVXX": "Cash"}

    # 2. import_tmoap_setup_json and standalone import_rebalancing_targets_json
    repo = LedgerRepository(tmp_path / "sheets_setup.db")
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()

    rebal_file = imports_dir / "rebalancing.json"
    rebal_file.write_text(
        json.dumps(
            {
                "values": [
                    ["Investment Category", "Target Asset Allocation"],
                    ["S&P 500", "0.40"],
                    ["Tech", "0.20"],
                    ["US Fixed Income", "0.40"],
                    ["Total", "1.00"],
                ]
            }
        ),
        encoding="utf-8",
    )
    targets = import_rebalancing_targets_json(repo, rebal_file, allowed_root=imports_dir)
    assert len(targets) == 3
    assert {t["category"]: t["target_pct"] for t in targets} == {
        "S&P 500": pytest.approx(40.0),
        "Tech": pytest.approx(20.0),
        "US Fixed Income": pytest.approx(40.0),
    }

    setup_file = imports_dir / "setup.json"
    setup_file.write_text(
        json.dumps(
            {
                "values": [
                    ["Ticker", "Currency", "Category"],
                    ["VOO", "USD", "S&P 500"],
                    ["QQQ", "USD", "Tech"],
                    ["BND", "USD", "US fixed income"],
                ]
            }
        ),
        encoding="utf-8",
    )
    setup_res = import_tmoap_setup_json(repo, setup_file, allowed_root=imports_dir)
    assert setup_res["mappings_imported"] == 3
    override_map = repo.get_ticker_category_map()
    assert override_map == {"VOO": "S&P 500", "QQQ": "Tech", "BND": "US Fixed Income"}


def test_rebalancer_emits_configured_drift_bands_has_target_and_collapses_target_whitespace(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "rebal_bands.db")
    repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Demo Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "acc_1", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD"})

    # Include legacy extra internal whitespace on a target label, a custom drift band (1.5 / 15), and an explicit 0% target
    repo.replace_allocation_targets(
        [
            {"category": "REIT", "target_pct": 100.0, "drift_band_abs_pct": 1.5, "drift_band_rel_pct": 15.0, "preferred_ticker": "VNQ"},
            {"category": "US   Fixed   Income", "target_pct": 0.0, "drift_band_abs_pct": 3.25, "drift_band_rel_pct": 25.0, "preferred_ticker": "BND"},
        ]
    )
    repo.upsert_holding(
        {
            "account_id": "acc_1", "as_of_date": "2026-11-27", "ticker": "VNQ", "normalized_ticker": "VNQ",
            "name": "Vanguard Real Estate ETF", "asset_category": "REIT", "currency": "USD",
            "quantity": 60.0, "cost_basis_local": 5_000.0, "market_price_local": 100.0,
            "market_value_local": 6_000.0, "market_value_usd": 6_000.0, "market_value_eur": 5_454.55, "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_1", "as_of_date": "2026-11-27", "ticker": "BND", "normalized_ticker": "BND",
            "name": "Vanguard Total Bond Market ETF", "asset_category": "US Fixed Income", "currency": "USD",
            "quantity": 20.0, "cost_basis_local": 1_900.0, "market_price_local": 100.0,
            "market_value_local": 2_000.0, "market_value_usd": 2_000.0, "market_value_eur": 1_818.18, "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_1", "as_of_date": "2026-11-27", "ticker": "QQQ", "normalized_ticker": "QQQ",
            "name": "Invesco QQQ Trust", "asset_category": "Tech", "currency": "USD",
            "quantity": 20.0, "cost_basis_local": 1_800.0, "market_price_local": 100.0,
            "market_value_local": 2_000.0, "market_value_usd": 2_000.0, "market_value_eur": 1_818.18, "source": "test",
        }
    )

    # Pass a temporary max_drift_pct filter override -> emitted drift_band_abs_pct must still reflect configured values!
    plan = compute_rebalancing_plan(repo, contribution_usd=0.0, mode="cash_only", max_drift_pct=8.0)
    by_cat = {c["category"]: c for c in plan["categories"]}

    assert by_cat["REIT"]["has_target"] is True
    assert by_cat["REIT"]["drift_band_abs_pct"] == pytest.approx(1.5)
    assert by_cat["REIT"]["drift_band_rel_pct"] == pytest.approx(15.0)

    # Collapsed internal whitespace matches BND's "US Fixed Income" into the single configured 0% target row
    assert "US Fixed Income" in by_cat
    assert "US   Fixed   Income" not in by_cat
    assert by_cat["US Fixed Income"]["has_target"] is True
    assert by_cat["US Fixed Income"]["target_pct"] == 0.0
    assert by_cat["US Fixed Income"]["drift_band_abs_pct"] == pytest.approx(3.25)
    assert by_cat["US Fixed Income"]["drift_band_rel_pct"] == pytest.approx(25.0)
    assert by_cat["US Fixed Income"]["current_value_usd"] == pytest.approx(2_000.0)

    # Unconfigured held category reports has_target=False and standard 2.0/20.0 defaults
    assert by_cat["Tech"]["has_target"] is False
    assert by_cat["Tech"]["drift_band_abs_pct"] == pytest.approx(2.0)
    assert by_cat["Tech"]["drift_band_rel_pct"] == pytest.approx(20.0)
