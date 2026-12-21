"""Deterministic tests for Tax Planning, TLH, Wash-Sale detection, and Tax/Mortgage PDF parsing.

All tests run strictly offline using anonymized synthetic fixtures.
Covers Golden Vector #4 (`design/06-testing-and-verification.md`), Spain exact ±2-calendar-month
anti-application rule, DRIP vs. plain cash dividend discrimination, input validation, demo seed E2E,
`simulate_tax_plan`, consolidated 1099s, PII redaction, and `pdfplumber` PDF parsing.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path

import pytest

from factories import build_minimal_pdf

from financial_planner.connectors.asset_classification import infer_asset_category
from financial_planner.connectors.statement_parsers import mortgage_tax_pdf
from financial_planner.connectors.statement_parsers.mortgage_tax_pdf import (
    parse_mortgage_or_tax_pdf,
    parse_tax_or_mortgage_text,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import DEMO_FX_USD_PER_EUR, seed_demo_data
from financial_planner.engines.tax_planner import (
    analyze_tax_loss_harvesting,
    simulate_tax_plan,
)
from financial_planner.profile import UserProfile, _default_swap_pairs


def _setup_basic_voo_ledger(tmp_path: Path, as_of: date) -> tuple[LedgerRepository, UserProfile]:
    """Create minimal synthetic US ledger with a taxable VOO lot at -$2,500 loss + Roth IRA account."""
    repo = LedgerRepository(tmp_path / "ledger.db")
    profile = UserProfile(tax_residency_pack="US")
    repo.upsert_fx_rate(as_of.isoformat(), "EUR", "USD", 1.12, "test")

    repo.upsert_institution(
        {
            "id": "test_broker",
            "name": "Synthetic Broker",
            "connector_type": "manual",
            "country_group": "US",
        }
    )
    repo.upsert_account(
        {
            "id": "acct_taxable",
            "institution_id": "test_broker",
            "name": "Synthetic Taxable Brokerage",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 1000.0,
            "balance_as_of": as_of.isoformat(),
        }
    )
    repo.upsert_account(
        {
            "id": "acct_roth",
            "institution_id": "test_broker",
            "name": "Synthetic Roth IRA",
            "account_type": "roth_ira",
            "tax_bucket": "tax_free",
            "currency": "USD",
            "balance_local": 500.0,
            "balance_as_of": as_of.isoformat(),
        }
    )
    # 50 shares of VOO at $450/share = $22,500 MV vs $25,000 cost basis -> -$2,500 (-10%) unrealized loss
    repo.upsert_holding(
        {
            "account_id": "acct_taxable",
            "as_of_date": as_of.isoformat(),
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "name": "Vanguard S&P 500 ETF",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 50.0,
            "cost_basis_local": 25000.0,
            "market_price_local": 450.0,
            "market_value_local": 22500.0,
            "market_value_usd": 22500.0,
            "market_value_eur": round(22500.0 / 1.12, 2),
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "acct_taxable",
            "normalized_ticker": "VOO",
            "acquired_date": (as_of - timedelta(days=500)).isoformat(),
            "quantity": 50.0,
            "cost_basis_local": 25000.0,
            "currency": "USD",
            "fx_rate_at_acquisition": 1.0,
            "cost_basis_usd": 25000.0,
            "source": "test",
        }
    )
    return repo, profile


# ── Golden Vector #4: Cross-Account IRS §1091 Wash Sale ────────────────────


def test_golden_vector_4_cross_account_roth_wash_sale(tmp_path: Path) -> None:
    """Design/06 Golden Vector #4: Taxable VOO -$2,500 + Roth IRA buy/DRIP 12d ago -> blocked, safe_after +31d."""
    as_of = date(2026, 6, 15)
    buy_date = as_of - timedelta(days=12)
    repo, profile = _setup_basic_voo_ledger(tmp_path, as_of)

    repo.upsert_transaction(
        {
            "account_id": "acct_roth",
            "external_tx_id": "roth_voo_buy",
            "booking_date": buy_date.isoformat(),
            "amount_local": -450.0,
            "currency": "USD",
            "amount_usd": -450.0,
            "merchant": "Synthetic Broker",
            "description": "DRIP reinvest VOO",
            "tx_type": "buy",
            "source": "test",
        }
    )

    result = analyze_tax_loss_harvesting(
        repo,
        profile,
        tax_residency_pack="US",
        as_of_date=as_of.isoformat(),
    )

    assert result["tax_residency_pack"] == "US"
    assert result["summary"]["harvestable_lots_count"] == 1
    assert result["summary"]["clean_harvestable_count"] == 0
    assert result["summary"]["wash_sale_blocked_count"] == 1
    assert result["summary"]["total_harvestable_loss_usd"] == pytest.approx(2500.0)
    assert result["summary"]["clean_harvestable_loss_usd"] == pytest.approx(0.0)
    assert result["summary"]["estimated_tax_savings_usd"] == pytest.approx(0.0)

    opp = result["opportunities"][0]
    assert opp["ticker"] == "VOO"
    assert opp["holding_period"] == "long_term"
    assert opp["holding_days"] == 500
    assert opp["unrealized_gain_usd"] == pytest.approx(-2500.0)
    assert opp["unrealized_gain_pct"] == pytest.approx(-10.0)
    assert opp["wash_sale_risk"] is True
    assert opp["regla_antiaplicacion_risk"] is False
    assert opp["conflicting_account_bucket"] == "tax_free"
    assert opp["safe_after_date"] == (buy_date + timedelta(days=31)).isoformat()
    assert opp["status"] == "wash_sale_blocked"
    assert opp["swap_candidates"] == ["RSP", "XLG"]
    assert "Rev. Rul. 2008-5" in opp["note"]

    assert len(opp["conflicting_transactions"]) == 1
    conflict = opp["conflicting_transactions"][0]
    assert conflict["account_bucket"] == "tax_free"
    assert conflict["rule"] == "US_IRS_1091_30D"
    assert conflict["safe_after_date"] == (buy_date + timedelta(days=31)).isoformat()


# ── Cash Dividend vs. DRIP, Short Tickers, Suffixed Tickers, Shadow Dedup ──


def test_plain_cash_dividend_does_not_trigger_wash_sale_but_drip_does(tmp_path: Path) -> None:
    as_of = date(2026, 6, 15)
    div_date = as_of - timedelta(days=8)
    repo, profile = _setup_basic_voo_ledger(tmp_path, as_of)

    # Plain cash dividend (positive inflow, no DRIP/reinvest text) + non-matching ticker VOOX buy
    repo.upsert_transaction(
        {
            "account_id": "acct_roth",
            "external_tx_id": "cash_div_voo",
            "booking_date": div_date.isoformat(),
            "amount_local": 115.0,
            "currency": "USD",
            "amount_usd": 115.0,
            "merchant": "VOO Cash Dividend",
            "description": "Quarterly cash distribution VOO",
            "tx_type": "dividend",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "acct_taxable",
            "external_tx_id": "other_ticker_buy",
            "booking_date": div_date.isoformat(),
            "amount_local": -500.0,
            "currency": "USD",
            "amount_usd": -500.0,
            "merchant": "BUY VOOX ETF",
            "description": "Purchased VOOX shares",
            "tx_type": "buy",
            "source": "test",
        }
    )

    clean_res = analyze_tax_loss_harvesting(repo, profile, tax_residency_pack="US", as_of_date=as_of.isoformat())
    opp_clean = clean_res["opportunities"][0]
    assert opp_clean["wash_sale_risk"] is False
    assert opp_clean["status"] == "ready"
    assert opp_clean["safe_after_date"] is None
    assert opp_clean["conflicting_transactions"] == []
    assert clean_res["summary"]["clean_harvestable_count"] == 1
    assert clean_res["summary"]["estimated_tax_savings_usd"] == pytest.approx(2500.0 * 0.15)

    # Now add a DRIP dividend transaction -> MUST trigger wash sale
    drip_date = as_of - timedelta(days=5)
    repo.upsert_transaction(
        {
            "account_id": "acct_roth",
            "external_tx_id": "drip_div_voo",
            "booking_date": drip_date.isoformat(),
            "amount_local": 115.0,
            "currency": "USD",
            "amount_usd": 115.0,
            "merchant": "VOO Dividend Reinvestment",
            "description": "Automatic DRIP VOO",
            "tx_type": "dividend",
            "source": "test",
        }
    )

    drip_res = analyze_tax_loss_harvesting(repo, profile, tax_residency_pack="US", as_of_date=as_of.isoformat())
    opp_drip = drip_res["opportunities"][0]
    assert opp_drip["wash_sale_risk"] is True
    assert opp_drip["status"] == "wash_sale_blocked"
    assert opp_drip["safe_after_date"] == (drip_date + timedelta(days=31)).isoformat()


def test_short_ticker_case_sensitivity_suffixed_base_and_shadow_dedup(tmp_path: Path) -> None:
    as_of = date(2026, 6, 15)
    repo, profile = _setup_basic_voo_ledger(tmp_path, as_of)

    # Shadow dedup account with a VOO buy should NOT duplicate conflicts
    repo.upsert_account(
        {
            "id": "acct_taxable_shadow",
            "institution_id": "test_broker",
            "name": "Shadow Copy",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "dedup_group": "grp_broker",
            "is_dedup_primary": False,
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "acct_taxable_shadow",
            "external_tx_id": "shadow_buy_voo",
            "booking_date": (as_of - timedelta(days=5)).isoformat(),
            "amount_local": -450.0,
            "currency": "USD",
            "description": "BUY VOO",
            "tx_type": "buy",
            "source": "test",
        }
    )

    # Short 2-char ticker 'ON' + exchange-suffixed 'VWCE.DE'
    repo.upsert_holding(
        {
            "account_id": "acct_taxable",
            "as_of_date": as_of.isoformat(),
            "ticker": "ON",
            "normalized_ticker": "ON",
            "name": "Synthetic Semi Corp",
            "asset_category": "Growth",
            "currency": "USD",
            "quantity": 100.0,
            "cost_basis_local": 8000.0,
            "market_price_local": 60.0,
            "market_value_local": 6000.0,
            "market_value_usd": 6000.0,
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "acct_taxable",
            "normalized_ticker": "ON",
            "acquired_date": (as_of - timedelta(days=400)).isoformat(),
            "quantity": 100.0,
            "cost_basis_local": 8000.0,
            "currency": "USD",
            "cost_basis_usd": 8000.0,
            "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acct_taxable",
            "as_of_date": as_of.isoformat(),
            "ticker": "VWCE.DE",
            "normalized_ticker": "VWCE.DE",
            "name": "Vanguard FTSE All-World UCITS ETF",
            "asset_category": "International Equity",
            "currency": "EUR",
            "quantity": 100.0,
            "cost_basis_local": 12000.0,
            "market_price_local": 95.0,
            "market_value_local": 9500.0,
            "market_value_usd": 10640.0,
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "acct_taxable",
            "normalized_ticker": "VWCE.DE",
            "acquired_date": (as_of - timedelta(days=400)).isoformat(),
            "quantity": 100.0,
            "cost_basis_local": 12000.0,
            "currency": "EUR",
            "cost_basis_usd": 13440.0,
            "source": "test",
        }
    )

    # Lowercase prose "Buy on market dip" must NOT match ticker 'ON'; bare "BUY VWCE" MUST match 'VWCE.DE'
    repo.upsert_transaction(
        {
            "account_id": "acct_taxable",
            "external_tx_id": "prose_on",
            "booking_date": (as_of - timedelta(days=4)).isoformat(),
            "amount_local": -500.0,
            "currency": "USD",
            "description": "Buy on market dip VTI",
            "tx_type": "buy",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "acct_taxable",
            "external_tx_id": "bare_vwce_buy",
            "booking_date": (as_of - timedelta(days=6)).isoformat(),
            "amount_local": -950.0,
            "currency": "EUR",
            "description": "BUY VWCE 10 shares",
            "tx_type": "buy",
            "source": "test",
        }
    )

    res = analyze_tax_loss_harvesting(repo, profile, tax_residency_pack="US", as_of_date=as_of.isoformat())
    by_t = {o["ticker"]: o for o in res["opportunities"]}
    assert by_t["VOO"]["status"] == "ready"       # Shadow account excluded
    assert by_t["ON"]["status"] == "ready"        # Lowercase 'on' did not false-positive
    assert by_t["VWCE.DE"]["status"] == "wash_sale_blocked"  # Bare 'VWCE' matched 'VWCE.DE'


# ── Spain Exact ±2 Calendar Month Anti-Application Rule ────────────────────


def test_spain_antiaplicacion_exact_two_calendar_months_vs_us_pack(tmp_path: Path) -> None:
    # 1. Buy 45 days before 2026-06-15 -> buy_date = 2026-05-01; exact +2 calendar months = 2026-07-01 -> clear 2026-07-02
    as_of = date(2026, 6, 15)
    buy_date = date(2026, 5, 1)
    repo, profile = _setup_basic_voo_ledger(tmp_path, as_of)

    repo.upsert_transaction(
        {
            "account_id": "acct_taxable",
            "external_tx_id": "buy_45d_ago",
            "booking_date": buy_date.isoformat(),
            "amount_local": -900.0,
            "currency": "USD",
            "amount_usd": -900.0,
            "merchant": "Synthetic Broker",
            "description": "BUY VOO 2 shares",
            "tx_type": "buy",
            "source": "test",
        }
    )

    # Under US_ES: outside US 30d window, inside Spain 2-month window
    res_us_es = analyze_tax_loss_harvesting(repo, profile, tax_residency_pack="US_ES", as_of_date=as_of.isoformat())
    opp_us_es = res_us_es["opportunities"][0]
    assert opp_us_es["wash_sale_risk"] is False
    assert opp_us_es["regla_antiaplicacion_risk"] is True
    assert opp_us_es["status"] == "es_antiaplicacion_blocked"
    assert opp_us_es["safe_after_date"] == "2026-07-02"
    assert opp_us_es["conflicting_transactions"][0]["rule"] == "ES_ANTI_APLICACION_60D"

    # Under ES: same 2-calendar-month anti-application block
    res_es = analyze_tax_loss_harvesting(repo, profile, tax_residency_pack="ES", as_of_date=as_of.isoformat())
    opp_es = res_es["opportunities"][0]
    assert opp_es["wash_sale_risk"] is False
    assert opp_es["regla_antiaplicacion_risk"] is True
    assert opp_es["status"] == "es_antiaplicacion_blocked"
    assert opp_es["safe_after_date"] == "2026-07-02"

    # Under US only: 45 days ago is strictly outside 30-day window -> READY
    res_us = analyze_tax_loss_harvesting(repo, profile, tax_residency_pack="US", as_of_date=as_of.isoformat())
    opp_us = res_us["opportunities"][0]
    assert opp_us["wash_sale_risk"] is False
    assert opp_us["regla_antiaplicacion_risk"] is False
    assert opp_us["status"] == "ready"
    assert opp_us["safe_after_date"] is None

    # 2. 61-day boundary regression (July 1 -> Aug 31 is 61 days, still inside exact 2 calendar months!)
    repo2, profile2 = _setup_basic_voo_ledger(tmp_path / "july", date(2026, 8, 31))
    repo2.upsert_transaction(
        {
            "account_id": "acct_taxable",
            "external_tx_id": "july_1_buy",
            "booking_date": "2026-07-01",
            "amount_local": -900.0,
            "currency": "USD",
            "description": "BUY VOO",
            "tx_type": "buy",
            "source": "test",
        }
    )
    res_jul = analyze_tax_loss_harvesting(repo2, profile2, tax_residency_pack="ES", as_of_date="2026-08-31")
    opp_jul = res_jul["opportunities"][0]
    assert opp_jul["regla_antiaplicacion_risk"] is True
    assert opp_jul["status"] == "es_antiaplicacion_blocked"
    assert opp_jul["safe_after_date"] == "2026-09-02"


def test_missing_price_short_term_rate_and_strict_input_validation(tmp_path: Path) -> None:
    as_of = date(2026, 6, 15)
    repo, profile = _setup_basic_voo_ledger(tmp_path, as_of)

    # Short-term lot with missing price (skip with warning) + short-term EUR lot
    repo.insert_tax_lot(
        {
            "account_id": "acct_taxable",
            "normalized_ticker": "NOQUOTE",
            "acquired_date": (as_of - timedelta(days=90)).isoformat(),
            "quantity": 10.0,
            "cost_basis_local": 1000.0,
            "currency": "USD",
            "cost_basis_usd": 1000.0,
            "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acct_taxable",
            "as_of_date": as_of.isoformat(),
            "ticker": "STETF",
            "normalized_ticker": "STETF",
            "name": "Short Term Euro ETF",
            "asset_category": "European Equity",
            "currency": "EUR",
            "quantity": 100.0,
            "cost_basis_local": 10000.0,
            "market_price_local": 80.0,  # 80 EUR * 1.12 = 89.60 USD -> 8960 USD vs 10000 USD basis -> -$1,040
            "market_value_local": 8000.0,
            "market_value_usd": 8960.0,
            "market_value_eur": 8000.0,
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "acct_taxable",
            "normalized_ticker": "STETF",
            "acquired_date": (as_of - timedelta(days=120)).isoformat(),
            "quantity": 100.0,
            "cost_basis_local": 8928.57,
            "currency": "EUR",
            "cost_basis_usd": 10000.0,
            "source": "test",
        }
    )

    res = analyze_tax_loss_harvesting(
        repo,
        profile,
        tax_residency_pack="US",
        as_of_date=as_of.isoformat(),
        marginal_tax_rate_pct=32.0,
        ltcg_tax_rate_pct=15.0,
    )
    assert any("NOQUOTE" in w for w in res["warnings"])
    by_ticker = {o["ticker"]: o for o in res["opportunities"]}
    assert by_ticker["STETF"]["holding_period"] == "short_term"
    assert by_ticker["STETF"]["unrealized_gain_usd"] == pytest.approx(-1040.0)
    assert by_ticker["STETF"]["estimated_tax_savings_usd"] == pytest.approx(1040.0 * 0.32)

    # Strict validation checks (Should-Fix #5)
    with pytest.raises(ValueError, match="Unsupported tax_residency_pack"):
        analyze_tax_loss_harvesting(repo, profile, tax_residency_pack="INVALID_PACK")
    with pytest.raises(ValueError, match="min_loss_usd"):
        analyze_tax_loss_harvesting(repo, profile, min_loss_usd=-100.0)
    with pytest.raises(ValueError, match="min_loss_usd"):
        analyze_tax_loss_harvesting(repo, profile, min_loss_usd=math.nan)
    with pytest.raises(ValueError, match="min_loss_pct"):
        analyze_tax_loss_harvesting(repo, profile, min_loss_pct=150.0)
    with pytest.raises(ValueError, match="marginal_tax_rate_pct"):
        analyze_tax_loss_harvesting(repo, profile, marginal_tax_rate_pct=105.0)
    with pytest.raises(ValueError, match="tax_year"):
        simulate_tax_plan(repo, profile, tax_year=-5)
    with pytest.raises(ValueError, match="tax_year"):
        simulate_tax_plan(repo, profile, tax_year=99999)
    with pytest.raises(ValueError, match="roth_conversion_usd"):
        simulate_tax_plan(repo, profile, roth_conversion_usd=-25000.0)
    with pytest.raises(ValueError, match="gain_harvest_target_usd"):
        simulate_tax_plan(repo, profile, gain_harvest_target_usd=math.inf)
    with pytest.raises(ValueError, match="rmd_start_age"):
        simulate_tax_plan(repo, profile, rmd_start_age=40)


# ── Demo Seed End-to-End TLH Verification ──────────────────────────────────


def test_demo_seed_tlh_vnq_ready_and_bnd_ira_drip_blocked(tmp_path: Path) -> None:
    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "demo.db")
    profile = UserProfile()  # default tax_residency_pack="US_ES"
    seed_demo_data(repo, profile, reference_date=ref_date)

    res = analyze_tax_loss_harvesting(repo, profile, as_of_date=ref_date.isoformat())

    assert res["tax_residency_pack"] == "US_ES"
    assert res["fx_usd_per_eur"] == pytest.approx(DEMO_FX_USD_PER_EUR)
    assert res["summary"]["total_taxable_lots"] == 9
    assert res["summary"]["harvestable_lots_count"] == 2
    assert res["summary"]["clean_harvestable_count"] == 1
    assert res["summary"]["wash_sale_blocked_count"] == 1
    assert res["summary"]["clean_harvestable_loss_usd"] == pytest.approx(4960.0)
    assert res["summary"]["total_harvestable_loss_usd"] == pytest.approx(9910.0)
    assert res["summary"]["estimated_tax_savings_usd"] == pytest.approx(744.0)

    by_ticker = {o["ticker"]: o for o in res["opportunities"]}
    vnq = by_ticker["VNQ"]
    assert vnq["status"] == "ready"
    assert vnq["wash_sale_risk"] is False
    assert vnq["regla_antiaplicacion_risk"] is False
    assert vnq["unrealized_gain_usd"] == pytest.approx(-4960.0)
    assert vnq["swap_candidates"] == ["SCHH", "IYR"]
    assert vnq["estimated_tax_savings_usd"] == pytest.approx(744.0)

    bnd = by_ticker["BND"]
    drip_date = ref_date - timedelta(days=10)  # 2026-06-05
    assert bnd["status"] == "wash_sale_blocked"
    assert bnd["wash_sale_risk"] is True
    assert bnd["regla_antiaplicacion_risk"] is True
    assert bnd["conflicting_account_bucket"] == "tax_deferred"
    assert bnd["conflicting_transactions"][0]["account_id"] == "demo_schwab_ira"
    # Under US_ES, exact 2 calendar months from 2026-06-05 ends 2026-08-05 -> clear 2026-08-06!
    assert bnd["safe_after_date"] == "2026-08-06"
    assert bnd["swap_candidates"] == ["AGG", "SCHZ"]
    assert "Rev. Rul. 2008-5" in bnd["note"]

    # When evaluated under US pack only, BND safe_after_date is drip_date + 31d
    res_us = analyze_tax_loss_harvesting(
        repo,
        profile,
        tax_residency_pack="US",
        as_of_date=ref_date.isoformat(),
    )
    bnd_us = {o["ticker"]: o for o in res_us["opportunities"]}["BND"]
    assert bnd_us["safe_after_date"] == (drip_date + timedelta(days=31)).isoformat()


# ── Comprehensive simulate_tax_plan Verification ───────────────────────────


def test_simulate_tax_plan_end_to_end(tmp_path: Path) -> None:
    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "plan.db")
    profile = UserProfile(tax_residency_pack="US_ES")
    seed_demo_data(repo, profile, reference_date=ref_date)

    # Add closed ST, closed LT, and a closed lot with missing proceeds_usd (must skip with warning)
    repo.insert_tax_lot(
        {
            "account_id": "demo_ibkr_taxable",
            "normalized_ticker": "VOO",
            "acquired_date": "2026-01-10",
            "quantity": 10.0,
            "cost_basis_local": 5000.0,
            "currency": "USD",
            "cost_basis_usd": 5000.0,
            "is_open": False,
            "disposed_date": "2026-05-01",
            "proceeds_usd": 5600.0,  # +$600 ST gain
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "demo_ibkr_taxable",
            "normalized_ticker": "VGK",
            "acquired_date": "2023-02-01",
            "quantity": 100.0,
            "cost_basis_local": 6000.0,
            "currency": "USD",
            "cost_basis_usd": 6000.0,
            "is_open": False,
            "disposed_date": "2026-04-15",
            "proceeds_usd": 7400.0,  # +$1,400 LT gain
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "demo_ibkr_taxable",
            "normalized_ticker": "MISSING_PROC",
            "acquired_date": "2023-03-01",
            "quantity": 50.0,
            "cost_basis_local": 9000.0,
            "currency": "USD",
            "cost_basis_usd": 9000.0,
            "is_open": False,
            "disposed_date": "2026-04-20",
            "proceeds_usd": None,  # Must NOT fabricate -$9,000 loss!
            "source": "test",
        }
    )

    # Add YTD dividend, interest, and tax withholding transactions
    repo.upsert_transaction(
        {
            "account_id": "demo_ibkr_taxable",
            "external_tx_id": "ytd_div_1",
            "booking_date": "2026-03-30",
            "amount_local": 850.0,
            "currency": "USD",
            "amount_usd": 850.0,
            "merchant": "VOO Quarterly Dividend",
            "tx_type": "dividend",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "demo_us_checking",
            "external_tx_id": "ytd_int_1",
            "booking_date": "2026-04-30",
            "amount_local": 210.0,
            "currency": "USD",
            "amount_usd": 210.0,
            "merchant": "Demo US Bank Interest",
            "tx_type": "interest",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "demo_ibkr_taxable",
            "external_tx_id": "ytd_tax_1",
            "booking_date": "2026-03-30",
            "amount_local": -125.0,
            "currency": "USD",
            "amount_usd": -125.0,
            "merchant": "Foreign Dividend Tax Withheld",
            "tx_type": "tax",
            "source": "test",
        }
    )

    # Ingest a real generated 1099-DIV PDF via pdfplumber and store it in ingested_documents
    pdf_path = tmp_path / "2026_Synthetic_1099-DIV.pdf"
    pdf_path.write_bytes(
        build_minimal_pdf(
            [
                "Form 1099-DIV Dividends and Distributions",
                "Tax Year: 2026",
                "Payer Name: Demo Clearing Services LLC",
                "Box 1a Total ordinary dividends: $1,840.25",
                "Box 1b Qualified dividends: $1,510.00",
                "Box 2a Total capital gain distr.: $120.50",
                "Box 4 Federal income tax withheld: $180.00",
                "Box 7 Foreign tax paid: $42.75",
            ]
        )
    )
    with repo.connect() as conn:
        parsed = parse_mortgage_or_tax_pdf(
            pdf_path,
            repo,
            document_id=1,
            parser_hint="tax_doc_pdf",
            default_account_id=None,
            fx_usd_per_eur=DEMO_FX_USD_PER_EUR,
            conn=conn,
        )
    assert parsed is not None
    parser_name, summary = parsed
    assert parser_name == "tax_doc_pdf"
    repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "DEMO_TAX_1099DIV_2026",
            "source_url": "https://drive.google.com/file/d/DEMO_TAX_1099DIV_2026/view",
            "filename": pdf_path.name,
            "mime_type": "application/pdf",
            "file_hash_sha256": "a" * 64,
            "modified_time": "2026-05-01T12:00:00Z",
            "parser_used": parser_name,
            "status": "parsed",
            "extracted_summary_json": summary,
        }
    )
    # Also test verified flat payload with boolean field (Nit #3: bools must not appear as numeric totals)
    repo.record_ingested_document(
        {
            "source_type": "local_import",
            "external_id": "DEMO_VERIFIED_BOOL",
            "filename": "verified_1099.pdf",
            "mime_type": "application/pdf",
            "file_hash_sha256": "b" * 64,
            "parser_used": "verified_tax_document_summary",
            "status": "parsed",
            "extracted_summary_json": {
                "record_type": "tax_document_summary",
                "payload": {"form_type": "1099-INT", "tax_year": 2026, "interest_income_usd": 95.0, "corrected": True},
            },
        }
    )

    plan = simulate_tax_plan(
        repo,
        profile,
        tax_year=2026,
        roth_conversion_usd=30000.0,
        gain_harvest_target_usd=35000.0,
        marginal_tax_rate_pct=24.0,
        ltcg_tax_rate_pct=15.0,
        rmd_start_age=73,
        as_of_date=ref_date.isoformat(),
    )

    # 1. YTD summary + missing-proceeds warning + ingested tax forms
    # Includes demo seed YTD baseline (+$2,450 LT gain, $620 div, $95 int, $45 tax withheld) + test fixtures above
    ytd = plan["ytd_summary"]
    assert ytd["realized_st_gain_usd"] == pytest.approx(600.0)
    assert ytd["realized_lt_gain_usd"] == pytest.approx(1400.0 + 2450.0)  # MISSING_PROC skipped cleanly!
    assert any("MISSING_PROC" in w for w in plan["warnings"])
    assert ytd["dividends_usd"] == pytest.approx(850.0 + 620.0)
    assert ytd["interest_usd"] == pytest.approx(210.0 + 95.0)
    assert ytd["taxes_withheld_usd"] == pytest.approx(125.0 + 45.0)
    assert len(ytd["ingested_tax_forms"]) == 4  # 2 demo seed forms (1099-DIV, 1098) + 2 test fixtures above
    by_filename = {f["filename"]: f for f in ytd["ingested_tax_forms"]}
    form = by_filename[pdf_path.name]
    assert form["form_type"] == "1099-DIV"
    assert form["tax_year"] == 2026
    assert form["totals"]["ordinary_dividends_usd"] == pytest.approx(1840.25)
    assert form["totals"]["qualified_dividends_usd"] == pytest.approx(1510.00)
    assert form["totals"]["foreign_tax_paid_usd"] == pytest.approx(42.75)
    assert "corrected" not in by_filename["verified_1099.pdf"]["totals"]

    # 2. Gain harvest candidates (appreciated LT lots as of ref_date ranked by lowest gain ratio first)
    ghc = plan["gain_harvest_candidates"]
    assert len(ghc) == 6  # VOO (800d, 1500d), VEA, VGK, QQQ, ACME (1200d); excludes VNQ/BND losses & 100d ST ACME
    gain_ratios = [c["unrealized_gain_usd"] / c["market_value_usd"] for c in ghc]
    assert gain_ratios == sorted(gain_ratios)
    total_allocated_gain = sum(c["estimated_gain_realized_usd"] for c in ghc)
    assert total_allocated_gain == pytest.approx(35000.0, abs=0.05)
    assert sum(c["estimated_tax_usd"] for c in ghc) == pytest.approx(35000.0 * 0.15, abs=0.05)

    # 3. Roth conversion plan (demo_schwab_ira: $2,100 cash + $90k BND + $64.8k VEA + $36.96k VNQ = $193,860)
    roth = plan["roth_conversion_plan"]
    assert roth["tax_deferred_balance_usd"] == pytest.approx(193860.0)
    assert roth["current_age"] == 42
    assert roth["rmd_start_age"] == 73
    assert roth["years_until_rmd"] == 31
    assert roth["estimated_conversion_tax_usd"] == pytest.approx(30000.0 * 0.24)
    sched = roth["projected_annual_schedule"]
    assert len(sched) == 7
    assert sched[0]["year"] == 2026
    assert sched[0]["age"] == 42
    assert sched[0]["conversion_usd"] == pytest.approx(30000.0)
    assert sched[-1]["conversion_usd"] == pytest.approx(13860.0)
    assert sched[-1]["remaining_tax_deferred_usd"] == pytest.approx(0.0)

    # 4. Asset location audit (flags REIT VNQ and Fixed Income BND in taxable as suboptimal)
    audit = plan["asset_location_audit"]
    suboptimal = {(a["ticker"], a["current_bucket"]) for a in audit if a["status"] == "suboptimal"}
    assert ("VNQ", "taxable") in suboptimal
    assert ("BND", "taxable") in suboptimal
    optimal = {(a["ticker"], a["current_bucket"]) for a in audit if a["status"] == "optimal"}
    assert ("VOO", "taxable") in optimal
    assert ("SCHG", "tax_free") in optimal
    assert ("BND", "tax_deferred") in optimal

    # 5. Cross-border watchpoints (US_ES -> FBAR + PFIC + MODELO_720; PFIC threshold_usd is None)
    wp_by_code = {w["code"]: w for w in plan["cross_border_watchpoints"]}
    assert set(wp_by_code.keys()) == {"FBAR", "PFIC", "MODELO_720"}
    assert wp_by_code["FBAR"]["triggered"] is True
    assert wp_by_code["FBAR"]["observed_usd"] >= 10000.0
    assert wp_by_code["PFIC"]["triggered"] is True
    assert wp_by_code["PFIC"]["threshold_usd"] is None
    assert "IEUR" in wp_by_code["PFIC"]["detail"]
    assert wp_by_code["MODELO_720"]["triggered"] is True
    assert wp_by_code["MODELO_720"]["observed_usd"] > 50000.0 * DEMO_FX_USD_PER_EUR
    assert "CPA" in plan["advisory_disclaimer"]

    # Residency pack scoping: US excludes MODELO_720; ES excludes FBAR & PFIC
    us_codes = {
        w["code"]
        for w in simulate_tax_plan(repo, profile, tax_year=2026, tax_residency_pack="US", as_of_date=ref_date.isoformat())[
            "cross_border_watchpoints"
        ]
    }
    es_codes = {
        w["code"]
        for w in simulate_tax_plan(repo, profile, tax_year=2026, tax_residency_pack="ES", as_of_date=ref_date.isoformat())[
            "cross_border_watchpoints"
        ]
    }
    assert us_codes == {"FBAR", "PFIC"}
    assert es_codes == {"MODELO_720"}


def test_pfic_ucits_and_extended_exchange_suffixes(tmp_path: Path) -> None:
    as_of = date(2026, 6, 15)
    repo, profile = _setup_basic_voo_ledger(tmp_path, as_of)
    # Add a USD-traded UCITS ETF (zero MER listed, must still flag via 'UCITS' in name) + .SW Swiss fund
    repo.upsert_holding(
        {
            "account_id": "acct_taxable",
            "as_of_date": as_of.isoformat(),
            "ticker": "CSPX",
            "normalized_ticker": "CSPX",
            "name": "iShares Core S&P 500 UCITS ETF",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 10.0,
            "market_price_local": 500.0,
            "market_value_local": 5000.0,
            "market_value_usd": 5000.0,
            "expense_ratio_bps": 0.0,
            "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acct_taxable",
            "as_of_date": as_of.isoformat(),
            "ticker": "SWETF.SW",
            "normalized_ticker": "SWETF.SW",
            "name": "Swiss Index ETF",
            "asset_category": "European Equity",
            "currency": "CHF",
            "quantity": 20.0,
            "market_price_local": 100.0,
            "market_value_local": 2000.0,
            "market_value_usd": 2000.0,
            "source": "test",
        }
    )
    plan = simulate_tax_plan(repo, profile, tax_year=2026, tax_residency_pack="US", as_of_date=as_of.isoformat())
    pfic = {w["code"]: w for w in plan["cross_border_watchpoints"]}["PFIC"]
    assert pfic["triggered"] is True
    assert pfic["threshold_usd"] is None
    assert "CSPX" in pfic["detail"]
    assert "SWETF.SW" in pfic["detail"]


# ── Tax (1099/1098) & Mortgage PDF Parser Tests + Security Regressions ─────


def test_parse_tax_forms_and_mortgage_from_text_and_real_pdfs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = LedgerRepository(tmp_path / "parser.db")

    # 1. Pure text: 1099-INT with uncomma'd 4+ digit numbers & PII sanitization
    int_text = """
    Form 1099-INT Interest Income
    For calendar year 2025
    Payer's name: Demo Online Savings Bank SSN: 123-45-6789
    Box 1 Interest income: $1250.50
    Box 3 Interest on U.S. Savings Bonds and Treasury obligations: $320.00
    Box 4 Federal income tax withheld: $0.00
    Box 8 Tax-exempt interest: $45.10
    """
    res_int = parse_tax_or_mortgage_text(int_text, filename="2025_1099-INT.pdf")
    assert res_int is not None
    assert res_int[0] == "tax_doc_pdf"
    assert res_int[1]["record_type"] == "tax_document_summary"
    assert res_int[1]["form_type"] == "1099-INT"
    assert res_int[1]["tax_year"] == 2025
    assert res_int[1]["payer"] == "Demo Online Savings Bank"
    assert "123-45-6789" not in str(res_int[1])
    assert res_int[1]["totals"]["interest_income_usd"] == pytest.approx(1250.50)
    assert res_int[1]["totals"]["us_treasury_interest_usd"] == pytest.approx(320.00)
    assert res_int[1]["totals"]["tax_exempt_interest_usd"] == pytest.approx(45.10)

    # 2. Real PDF via pdfplumber: Official IRS 1099-B header with OMB No. + accounting negatives + uncomma'd amounts
    pdf_1099b = tmp_path / "2025_Broker_1099B.pdf"
    pdf_1099b.write_bytes(
        build_minimal_pdf(
            [
                "Form 1099-B Proceeds From Broker and Barter Exchange Transactions (OMB No. 1545-0715)",
                "Tax Year: 2025",
                "Payer: Demo Global Brokerage Inc Acct # 9876543210",
                "Total Proceeds (Box 1d): 48500.00",
                "Total Cost or other basis (Box 1e): $42,100.00",
                "Box 1g Wash sale loss disallowed: $350.00",
                "Short-term realized gain/loss: ($450.00)",
                "Long-term realized gain/loss: $(1,200.00)",
            ]
        )
    )
    with repo.connect() as conn:
        res_b = parse_mortgage_or_tax_pdf(pdf_1099b, repo, document_id=10, conn=conn)
    assert res_b is not None
    assert res_b[0] == "tax_doc_pdf"
    assert res_b[1]["form_type"] == "1099-B"
    assert res_b[1]["tax_year"] == 2025
    assert res_b[1]["payer"] == "Demo Global Brokerage Inc"
    assert "9876543210" not in str(res_b[1])
    assert res_b[1]["totals"]["proceeds_usd"] == pytest.approx(48500.0)
    assert res_b[1]["totals"]["cost_basis_usd"] == pytest.approx(42100.0)
    assert res_b[1]["totals"]["wash_sale_loss_disallowed_usd"] == pytest.approx(350.0)
    assert res_b[1]["totals"]["short_term_gain_loss_usd"] == pytest.approx(-450.0)
    assert res_b[1]["totals"]["long_term_gain_loss_usd"] == pytest.approx(-1200.0)
    assert res_b[1]["totals"]["net_gain_loss_usd"] == pytest.approx(6750.0)

    # 3. Consolidated 1099 (Should-Fix #9: section scoping + additive Box 4 & Box 6/7)
    consolidated_text = """
    2025 Consolidated Tax Statement
    Payer: Demo Custodian Corp FEIN 12-3456789 987654321

    Form 1099-DIV Dividends and Distributions
    Box 1a Total ordinary dividends: $1,800.00
    Box 4 Federal income tax withheld: $180.00
    Box 7 Foreign tax paid: $40.00

    Form 1099-INT Interest Income
    Box 1 Interest income: $500.00
    Box 4 Federal income tax withheld: $50.00
    Box 6 Foreign tax paid: $10.00

    Form 1099-B Proceeds From Broker and Barter Exchange Transactions (OMB No. 1545-0715)
    Total Proceeds (Box 1d): $20,000.00
    Total Cost or other basis (Box 1e): $18,000.00
    Box 4 Federal income tax withheld: $25.00
    """
    res_cons = parse_tax_or_mortgage_text(consolidated_text, filename="2025_Consolidated_1099.pdf")
    assert res_cons is not None
    assert res_cons[1]["form_type"] == "1099-CONSOLIDATED"
    assert res_cons[1]["payer"] == "Demo Custodian Corp"
    assert res_cons[1]["totals"]["ordinary_dividends_usd"] == pytest.approx(1800.0)
    assert res_cons[1]["totals"]["interest_income_usd"] == pytest.approx(500.0)
    assert res_cons[1]["totals"]["proceeds_usd"] == pytest.approx(20000.0)
    assert res_cons[1]["totals"]["federal_tax_withheld_usd"] == pytest.approx(255.0)
    assert res_cons[1]["totals"]["foreign_tax_paid_usd"] == pytest.approx(50.0)

    # 4. Real PDF via pdfplumber: Form 1098
    pdf_1098 = tmp_path / "2025_Form_1098.pdf"
    pdf_1098.write_bytes(
        build_minimal_pdf(
            [
                "Form 1098 Mortgage Interest Statement",
                "Tax Year: 2025",
                "Lender Name: Demo Home Lending Corp 123-45-6789",
                "Box 1 Mortgage interest received from payer(s)/borrower(s): $7,320.40",
                "Box 2 Outstanding mortgage principal: $172,000.00",
                "Box 10 Real estate taxes: $3,200.00",
            ]
        )
    )
    with repo.connect() as conn:
        res_1098 = parse_mortgage_or_tax_pdf(pdf_1098, repo, document_id=11, conn=conn)
    assert res_1098 is not None
    assert res_1098[0] == "tax_doc_pdf"
    assert res_1098[1]["form_type"] == "1098"
    assert res_1098[1]["payer"] == "Demo Home Lending Corp"
    assert "123-45-6789" not in str(res_1098[1])
    assert res_1098[1]["totals"]["mortgage_interest_received_usd"] == pytest.approx(7320.40)
    assert res_1098[1]["totals"]["outstanding_mortgage_principal_usd"] == pytest.approx(172000.0)
    assert res_1098[1]["totals"]["property_taxes_paid_usd"] == pytest.approx(3200.0)

    # 5. Real PDF via pdfplumber: Mortgage Servicer Statement (US + EU formatting)
    pdf_mtg = tmp_path / "2026-05_Mortgage_Statement.pdf"
    pdf_mtg.write_bytes(
        build_minimal_pdf(
            [
                "Monthly Mortgage Billing Statement",
                "Servicer: Demo Loan Servicing LLC",
                "Statement Date: 2026-05-01",
                "Unpaid Principal Balance: $171,420.55",
                "Interest Rate: 4.25%",
                "Principal & Interest Payment: $1,080.00",
                "Monthly Escrow Payment: $390.00",
                "Escrow Balance: $2,850.00",
                "Maturity Date: 2049-09-01",
            ]
        )
    )
    with repo.connect() as conn:
        res_mtg = parse_mortgage_or_tax_pdf(pdf_mtg, repo, document_id=12, parser_hint="mortgage_pdf", conn=conn)
    assert res_mtg is not None
    assert res_mtg[0] == "mortgage_pdf"
    assert res_mtg[1]["record_type"] == "mortgage_statement"
    assert res_mtg[1]["servicer"] == "Demo Loan Servicing LLC"
    assert res_mtg[1]["principal_balance"] == pytest.approx(171420.55)
    assert res_mtg[1]["interest_rate_pct"] == pytest.approx(4.25)
    assert res_mtg[1]["monthly_pi"] == pytest.approx(1080.0)
    assert res_mtg[1]["monthly_escrow"] == pytest.approx(390.0)
    assert res_mtg[1]["escrow_balance"] == pytest.approx(2850.0)
    assert res_mtg[1]["maturity_date"] == "2049-09-01"

    # EU-formatted mortgage statement (Nit #7: 165.000,00 €)
    eu_mtg_text = """
    Mortgage Statement
    Servicer: Demo Euro Bank SA
    Unpaid Principal Balance: 165.000,00 €
    Interest Rate: 2,45%
    Principal & Interest Payment: 920,00 €
    Maturity Date: 2041-06-01
    """
    res_eu_mtg = parse_tax_or_mortgage_text(eu_mtg_text, parser_hint="mortgage_pdf")
    assert res_eu_mtg is not None
    assert res_eu_mtg[0] == "mortgage_pdf"
    assert res_eu_mtg[1]["currency"] == "EUR"
    assert res_eu_mtg[1]["principal_balance"] == pytest.approx(165000.0)
    assert res_eu_mtg[1]["interest_rate_pct"] == pytest.approx(2.45)
    assert res_eu_mtg[1]["monthly_pi"] == pytest.approx(920.0)

    # 6. NewRez-style Form 1098 grid layout (kerning-split label, next-line $ amount, bare box numbers rejected,
    #    line-start NEWREZLLCDBA payer fallback, (Rev. ...)\nYYYY year without filename year, and Box 10 next-line $)
    #    All amounts are synthetic round values.
    newrez_1098_text = """
    NEWREZLLCDBA
    RECIPIENT’S/LENDER’S name, street address, city or town, state or province, country, ZIP or
    foreign postal code, and telephone no.
    Form 1098 (Rev. April 2025)
    2025
    1 M ortgage interest received from payer(s)/borrower(s)* Copy B
    $ 4,000.00 For Payer/
    2 Outstanding mortgage principal 3 Mortgage origination date Borrower
    $ 105,000.00 01/01/2020
    6 Points paid on purchase 7 If address of property securing mortgage is the
    $ entered in box 8.
    10 Real estate taxes paid
    $ 1,000.00
    """
    res_nr_1098 = parse_tax_or_mortgage_text(newrez_1098_text, filename="newrez_yearly_statement.pdf")
    assert res_nr_1098 is not None
    assert res_nr_1098[0] == "tax_doc_pdf"
    assert res_nr_1098[1]["form_type"] == "1098"
    assert res_nr_1098[1]["tax_year"] == 2025
    assert res_nr_1098[1]["payer"] == "NewRez"
    assert res_nr_1098[1]["totals"]["mortgage_interest_received_usd"] == pytest.approx(4000.0)
    assert res_nr_1098[1]["totals"]["outstanding_mortgage_principal_usd"] == pytest.approx(105000.0)
    assert res_nr_1098[1]["totals"]["property_taxes_paid_usd"] == pytest.approx(1000.0)
    assert "points_paid_usd" not in res_nr_1098[1]["totals"]

    # A prior servicer's 1098 that only mentions NewRez inline is never attributed to NewRez
    transfer_1098 = parse_tax_or_mortgage_text(
        "Form 1098 Mortgage Interest Statement\nTax Year: 2025\n"
        "Box 1 Mortgage interest received from payer(s)/borrower(s): $1,000.00\n"
        "Servicing of your loan transferred to NewRez LLC on 08/01/2025.\n",
        filename="prior_servicer_1098.pdf",
    )
    assert transfer_1098 is not None
    assert transfer_1098[1]["payer"] is None

    # Tax year never comes from a street number on the line after `Form 1098`, nor from masked digits in a filename
    street_1098 = parse_tax_or_mortgage_text(
        "Form 1098 Mortgage Interest Statement\n2001 Example Ave\n"
        "Box 1 Mortgage interest received from payer(s)/borrower(s): $1,000.00\n",
        filename="loan_XXXX2049_form_1098.pdf",
    )
    assert street_1098 is not None
    assert street_1098[1]["tax_year"] is None
    named_year_1098 = parse_tax_or_mortgage_text(
        "Form 1098 Mortgage Interest Statement\nBox 1 Mortgage interest received from payer(s)/borrower(s): $1,000.00\n",
        filename="newrez_2025_form_1098.pdf",
    )
    assert named_year_1098 is not None
    assert named_year_1098[1]["tax_year"] == 2025

    # 7. NewRez-style Monthly Mortgage Statement (spaceless labels, TotalPrincipalBalance $0.00 ignored, 2-col Past
    #    Payments). P&I derives from RegularMonthlyPayment minus a $0.00 escrow and is flagged as derived.
    newrez_mtg_text = """
    MORTGAGE STATEMENT
    StatementDate: 12/05/2026
    AccountNumber ****9999
    Website: www.newrez.com
    Escrow(TaxesandInsurance) $0.00
    RegularMonthlyPayment $500.00
    Account Information
    OutstandingPrincipal $100,000.00 Past Payments Breakdown
    InterestRate 4.0000%
    PropertyAddress: 100DEMOSTREET
    Principal $166.67 $2,000.00
    Interest $333.33 $4,000.00
    CurrentEscrowBalance $0.00 Escrow $0.00 $0.00
    Total $500.00 $6,000.00
    MaturityDate 01/01/2050
    Transaction Activity (11/03/2026 - 12/04/2026)
    Date Description Charges Payments
    12/01/2026 RegularPayment-(Due12/1/2026) $0.00 $500.00
    TotalPrincipalBalance $0.00 TotalDeferredPrincipalBalance $0.00
    """
    res_nr_mtg = parse_tax_or_mortgage_text(newrez_mtg_text, parser_hint="mortgage_pdf")
    assert res_nr_mtg is not None
    assert res_nr_mtg[0] == "mortgage_pdf"
    assert res_nr_mtg[1]["servicer"] == "NewRez"
    assert res_nr_mtg[1]["servicer_inferred"] is True
    assert res_nr_mtg[1]["loan_suffix"] == "...9999"
    assert res_nr_mtg[1]["principal_balance"] == pytest.approx(100000.0)
    assert res_nr_mtg[1]["interest_rate_pct"] == pytest.approx(4.0)
    assert res_nr_mtg[1]["monthly_pi"] == pytest.approx(500.0)
    assert res_nr_mtg[1]["monthly_pi_derived"] is True
    assert res_nr_mtg[1]["monthly_escrow"] == pytest.approx(0.0)
    assert res_nr_mtg[1]["escrow_balance"] == pytest.approx(0.0)
    assert res_nr_mtg[1]["maturity_date"] == "2050-01-01"
    assert res_nr_mtg[1]["statement_date"] == "2026-12-05"
    assert res_nr_mtg[1]["last_payment_date"] == "2026-12-01"
    assert res_nr_mtg[1]["last_principal_paid"] == pytest.approx(166.67)
    assert res_nr_mtg[1]["last_interest_paid"] == pytest.approx(333.33)
    assert res_nr_mtg[1]["last_escrow_paid"] == pytest.approx(0.0)
    assert res_nr_mtg[1]["last_total_payment"] == pytest.approx(500.0)

    # 7b. Negative-match & fallback isolation: Total/Deferred Principal Balance $0.00 must be skipped before the real
    #     Principal Balance, and Past Payments Breakdown Total populates last_total_payment with no payment label
    total_bal_guard_text = """
    Mortgage Statement
    Servicer: Demo Servicer LLC
    Total Principal Balance: $0.00
    Deferred Principal Balance: $0.00
    Principal Balance: $150,000.00
    Interest Rate: 4.00%
    Past Payments Breakdown
    Principal $250.00 $2,500.00
    Interest $500.00 $5,000.00
    Escrow $0.00 $0.00
    Total $750.00 $7,500.00
    """
    res_guard = parse_tax_or_mortgage_text(total_bal_guard_text, parser_hint="mortgage_pdf")
    assert res_guard is not None
    assert res_guard[1]["principal_balance"] == pytest.approx(150000.0)
    assert res_guard[1]["last_principal_paid"] == pytest.approx(250.0)
    assert res_guard[1]["last_interest_paid"] == pytest.approx(500.0)
    assert res_guard[1]["last_total_payment"] == pytest.approx(750.0)
    # No Regular Monthly Payment / P&I line: monthly_pi is never derived from Past Payments totals
    assert res_guard[1]["monthly_pi"] is None

    # 7c. Interleaved `Explanation of Amount Due` column: only the trailing two Past Payments columns are read
    interleaved = parse_tax_or_mortgage_text(
        "Mortgage Statement\nServicer: Demo Servicer LLC\nPrincipal Balance: $90,000.00\nInterest Rate: 4.00%\n"
        "Explanation of Amount Due Past Payments Breakdown\n"
        "Principal $201.00 Principal $200.00 $2,400.00\n"
        "Interest $299.00 Interest $300.00 $3,600.00\n"
        "Total $500.00 Total $500.00 $6,000.00\n",
        parser_hint="mortgage_pdf",
    )
    assert interleaved is not None
    assert interleaved[1]["last_principal_paid"] == pytest.approx(200.0)
    assert interleaved[1]["last_interest_paid"] == pytest.approx(300.0)

    # 7d. Transaction Activity supplies the payment date and amount when no payment label exists
    tx_only = parse_tax_or_mortgage_text(
        "Mortgage Statement\nServicer: Demo Servicer LLC\nPrincipal Balance: $90,000.00\nInterest Rate: 4.00%\n"
        "Transaction Activity (11/03/2026 - 12/04/2026)\nDate Description Charges Payments\n"
        "12/01/2026 RegularPayment-(Due12/1/2026) $0.00 $612.34\n"
        "12/02/2026 Late Charge $25.00 $0.00\n",
        parser_hint="mortgage_pdf",
    )
    assert tx_only is not None
    assert tx_only[1]["last_payment_date"] == "2026-12-01"
    assert tx_only[1]["last_total_payment"] == pytest.approx(612.34)
    assert tx_only[1]["monthly_pi"] is None

    # 7e. Servicer inference: NewRez letterhead/domain only, never inline mentions; two brands cancel out
    for text, expected, inferred in (
        ("NEWREZ LLC\nPO Box 0000\n", "NewRez", True),
        ("Rocket Mortgage, LLC\nYour loan servicing transfers to NewRez LLC on 01/01/2027.\n", "Rocket Mortgage", True),
        ("Rocket Mortgage, LLC\nNew servicer website: www.newrez.com\n", None, False),
        ("Demo Loan Servicer\nYour loan servicing transfers to NewRez LLC on 01/01/2027.\n", None, False),
        # A transfer sentence wrapped so the next line starts with NewRez is still not letterhead
        ("Demo Loan Servicer\nYour loan servicing transfers to\nNewRez LLC on 01/01/2027.\n", None, False),
    ):
        parsed_srv = parse_tax_or_mortgage_text(
            text + "Loan Number: 123459999\nPrincipal Balance: $90,000.00\nInterest Rate: 4.00%\n",
            parser_hint="mortgage_pdf",
        )
        assert parsed_srv is not None
        assert parsed_srv[1]["servicer"] == expected
        assert parsed_srv[1]["servicer_inferred"] is inferred

    # 7f. Maturity Date layouts: colon, colon + newline, same-line space (NewRez), and wrapped label
    for label in ("Maturity Date: 01/01/2050", "Maturity Date:\n01/01/2050", "MaturityDate 01/01/2050", "Maturity\nDate: 01/01/2050"):
        parsed_mat = parse_tax_or_mortgage_text(
            f"Servicer: Demo Servicer LLC\nPrincipal Balance: $90,000.00\n{label}\n", parser_hint="mortgage_pdf"
        )
        assert parsed_mat is not None
        assert parsed_mat[1]["maturity_date"] == "2050-01-01"

    # 8. Malformed PDF, unrecognized PDF, and oversized PDF (> MAX_PDF_BYTES) safely return None
    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"%PDF-1.4\nnot valid pdf data\x00\xff")
    unrecognized_pdf = tmp_path / "random_memo.pdf"
    unrecognized_pdf.write_bytes(build_minimal_pdf(["Hello World", "This is an unrelated memo."]))
    with repo.connect() as conn:
        assert parse_mortgage_or_tax_pdf(corrupt_pdf, repo, document_id=13, conn=conn) is None
        assert parse_mortgage_or_tax_pdf(unrecognized_pdf, repo, document_id=14, conn=conn) is None
        monkeypatch.setattr(mortgage_tax_pdf, "MAX_PDF_BYTES", 100)
        assert parse_mortgage_or_tax_pdf(pdf_1099b, repo, document_id=15, conn=conn) is None


def test_default_swap_pairs_stay_strictly_within_same_asset_category() -> None:
    """Every default TLH swap pair key and candidate must map to the exact same asset category."""
    swap_pairs = _default_swap_pairs()
    assert swap_pairs
    assert swap_pairs["VOO"] == ["RSP", "XLG"]
    assert swap_pairs["SPY"] == ["RSP", "XLG"]
    assert swap_pairs["VTI"] == ["ITOT", "SCHB"]
    assert swap_pairs["QQQ"] == ["VGT", "XLK", "FTEC"]
    assert swap_pairs["VUG"] == ["SCHG", "IWF", "VOOG"]
    assert swap_pairs["VBR"] == ["AVUV", "IWN", "SLYV"]
    assert swap_pairs["VTWO"] == ["VB", "IJR", "SCHA"]
    assert "IWM" not in swap_pairs["VTWO"]
    assert swap_pairs["XLE"] == ["VDE", "FENY"]

    for key, candidates in swap_pairs.items():
        assert candidates, f"Swap candidates for {key} must not be empty"
        key_cat = infer_asset_category(key)
        assert key_cat != "Uncategorized", f"Swap key {key} must classify cleanly"
        assert len(set(candidates)) == len(candidates), f"Duplicate swap candidates for {key}"
        for cand in candidates:
            assert cand != key, f"Swap pair for {key} must not contain self"
            cand_cat = infer_asset_category(cand)
            assert cand_cat == key_cat, (
                f"TLH swap candidate {cand} ({cand_cat}) does not match key {key} ({key_cat})"
            )
