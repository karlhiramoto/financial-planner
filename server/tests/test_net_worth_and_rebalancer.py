"""Golden mathematical vector & edge-case tests for Net Worth, FX attribution & Rebalancer."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.engines.net_worth import compute_fx_attribution, compute_net_worth_summary
from financial_planner.engines.rebalancer import compute_rebalancing_plan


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
