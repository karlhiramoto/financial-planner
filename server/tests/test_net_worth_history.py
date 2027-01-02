"""Offline unit and integration tests for historical Net Worth reconstruction,
reverse mortgage amortization, same-store Portfolio Analyst returns, IBKR Flex
NAV/backfill & offline statement parsers, Robinhood pagination, and MCP tools.

Uses exclusively anonymized synthetic fixtures and mocked transports (zero network).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any

import httpx
import pytest

from financial_planner.connectors.ibkr import IbkrFlexConnector, parse_ibkr_flex_xml
from financial_planner.connectors.market_data import MarketDataConnector
from financial_planner.connectors.robinhood import RobinhoodMcpConnector, _normalize_robinhood_payloads
from financial_planner.connectors.statement_parsers.ibkr_statement import (
    parse_ibkr_activity_csv,
    parse_ibkr_flex_xml_file,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.analyst import analyze_portfolio_performance
from financial_planner.engines.net_worth import compute_net_worth_summary
from financial_planner.engines.net_worth_history import (
    maybe_refresh_reconstructed_history,
    rebuild_net_worth_history,
)
from financial_planner.engines.real_estate import (
    infer_mortgage_start_month,
    reconstruct_mortgage_balance_history,
)
from financial_planner.secrets import MemorySecretStore
from factories import FakeMcpSession, make_account, make_institution, make_mcp_factory


def _seed_basic_fx(repo: LedgerRepository) -> None:
    repo.upsert_fx_rates_bulk(
        [
            ("2020-01-31", "EUR", "USD", 1.10, "test"),
            ("2021-01-31", "EUR", "USD", 1.20, "test"),
            ("2022-01-31", "EUR", "USD", 1.12, "test"),
            ("2024-01-31", "EUR", "USD", 1.08, "test"),
            ("2026-01-31", "EUR", "USD", 1.10, "test"),
        ]
    )


# ── 1. Reverse Mortgage Amortization Golden Vectors ─────────────────────────


def test_reverse_mortgage_amortization_zero_apr_and_fixed_apr() -> None:
    """Exact reverse amortization for 0% APR and fixed 6% APR, plus observed overrides and start cutoff."""
    # 0% APR: $1,000/mo P&I, ending balance $10,000 at 2024-03 -> 2024-02 = $11,000, 2024-01 = $12,000
    mtg_zero = {
        "id": "mtg_zero",
        "principal_balance": 10000.0,
        "interest_rate_pct": 0.0,
        "monthly_pi": 1000.0,
        "balance_as_of": "2024-03-31",
        "origination_date": "2024-01-01",
    }
    hist_zero, start_m, basis = reconstruct_mortgage_balance_history(
        mtg_zero,
        [],
        months=["2023-12", "2024-01", "2024-02", "2024-03"],
    )
    assert start_m == "2024-01"
    assert basis == "explicit_origination_date"
    assert hist_zero["2023-12"] == 0.0
    assert hist_zero["2024-01"] == pytest.approx(12000.0, abs=0.01)
    assert hist_zero["2024-02"] == pytest.approx(11000.0, abs=0.01)
    assert hist_zero["2024-03"] == pytest.approx(10000.0, abs=0.01)

    # Fixed 6.0% APR (r_m = 0.005): forward from B_0 = 200,000 with PI = 1,500
    # Month 1: interest = 1000, principal = 500 -> B_1 = 199,500
    # Month 2: interest = 997.50, principal = 502.50 -> B_2 = 198,997.50
    mtg_fixed = {
        "id": "mtg_fixed",
        "principal_balance": 198997.50,
        "interest_rate_pct": 6.0,
        "monthly_pi": 1500.0,
        "balance_as_of": "2024-03-31",
        "origination_date": "2024-01-01",
        "original_principal": 200000.0,
    }
    hist_fixed, _, _ = reconstruct_mortgage_balance_history(
        mtg_fixed,
        [],
        months=["2024-01", "2024-02", "2024-03"],
    )
    assert hist_fixed["2024-03"] == pytest.approx(198997.50, abs=0.01)
    assert hist_fixed["2024-02"] == pytest.approx(199500.00, abs=0.01)
    assert hist_fixed["2024-01"] == pytest.approx(200000.00, abs=0.01)

    # Observed ledger ending_balance overrides reverse math on that month
    observed = [
        {
            "mortgage_id": "mtg_fixed",
            "entry_type": "mortgage_payment",
            "period_month": "2024-02",
            "entry_date": "2024-02-01",
            "ending_balance": 195000.0,
            "source": "mortgage_csv",
        }
    ]
    hist_obs, _, _ = reconstruct_mortgage_balance_history(
        mtg_fixed,
        observed,
        months=["2024-01", "2024-02", "2024-03"],
    )
    assert hist_obs["2024-02"] == pytest.approx(195000.0, abs=0.01)


def test_infer_mortgage_start_month_maturity_minus_30y_guard() -> None:
    """maturity_date - 30y is used only when within ±24 months of earliest observed property activity."""
    # Maturity 2050-06-01 -> -30y = 2020-06; observed property activity 2021-01 (diff 7m <= 24m) -> inferred!
    start_m, basis = infer_mortgage_start_month(
        {"maturity_date": "2050-06-01"},
        property_start_month="2021-01",
    )
    assert start_m == "2020-06"
    assert basis == "maturity_minus_30y"

    # Maturity 2035-06-01 -> -30y = 2005-06 (15y loan); observed activity 2021-01 (diff > 24m) -> falls back to observed!
    start_m2, basis2 = infer_mortgage_start_month(
        {"maturity_date": "2035-06-01"},
        property_start_month="2021-01",
    )
    assert start_m2 == "2021-01"
    assert basis2 == "observed_activity"


# ── 2. Real Estate Geometric Interpolation & Primary/Rental Separation ──────


def test_real_estate_geometric_interpolation_and_primary_separation(ledger_repo: LedgerRepository) -> None:
    """Geometric interpolation when purchase_price is set; flat value when unset; primary vs rental separated."""
    _seed_basic_fx(ledger_repo)
    # Primary residence with acquired_date + purchase_price_local (4x growth over 4 years -> ~2x at midpoint)
    ledger_repo.upsert_property(
        {
            "id": "home_primary",
            "name": "Primary Home",
            "property_role": "primary_residence",
            "country": "US",
            "currency": "USD",
            "estimated_value": 400000.0,
            "valuation_as_of": "2024-01-31",
            "acquired_date": "2020-01-31",
            "purchase_price_local": 100000.0,
        }
    )
    # Rental property without purchase_price_local (flat estimated_value back to earliest cashflow 2021-01)
    ledger_repo.upsert_property(
        {
            "id": "rental_a",
            "name": "Rental Unit A",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 250000.0,
            "valuation_as_of": "2024-01-31",
        }
    )
    ledger_repo.upsert_property_cashflow(
        {
            "property_id": "rental_a",
            "month": "2021-01",
            "currency": "USD",
            "gross_rent": 2000.0,
            "source": "appfolio",
        }
    )

    rep = rebuild_net_worth_history(ledger_repo, start_date="2020-01-01", today="2024-02-15")
    assert rep["status"] == "ok"
    snaps = {s["as_of_date"]: s for s in ledger_repo.list_net_worth_snapshots()}

    # At 2020-01-31: primary = 100k, rental = 0 (not yet covered!)
    assert snaps["2020-01-31"]["primary_residence_net_usd"] == pytest.approx(100000.0, abs=10.0)
    assert snaps["2020-01-31"]["rental_real_estate_net_usd"] == 0.0

    # At midpoint 2022-01-31 (~2 years of 4): geometric mean sqrt(100k * 400k) = 200k; rental = 250k flat
    assert snaps["2022-01-31"]["primary_residence_net_usd"] == pytest.approx(200000.0, rel=0.01)
    assert snaps["2022-01-31"]["rental_real_estate_net_usd"] == pytest.approx(250000.0, abs=1.0)


# ── 3. Five-Tier Account Waterfall (incl. Split-Aware Tier 3) ───────────────


def test_five_tier_account_waterfall_and_split_aware_trade_replay(ledger_repo: LedgerRepository) -> None:
    """Verifies Tier 1 NAV, Tier 3 split-aware trade replay, Tier 5 bank back-calc, and zero fabrication."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="broker_a", name="Broker A", connector_type="ibkr_flex")
    make_institution(ledger_repo, inst_id="bank_a", name="Bank A", connector_type="simplefin")

    # Account 1 (Tier 1 NAV checkpoints)
    make_account(
        ledger_repo,
        account_id="acct_t1",
        institution_id="broker_a",
        name="Broker NAV",
        account_type="taxable",
        tax_bucket="taxable",
        balance_local=0.0,
    )
    ledger_repo.upsert_account_balance_history(
        {
            "account_id": "acct_t1",
            "as_of_date": "2021-01-31",
            "currency": "USD",
            "total_local": 50000.0,
            "source": "ibkr_flex_nav",
        }
    )
    ledger_repo.upsert_account_balance_history(
        {
            "account_id": "acct_t1",
            "as_of_date": "2022-01-31",
            "currency": "USD",
            "total_local": 75000.0,
            "source": "ibkr_flex_nav",
        }
    )

    # Account 2 (Tier 3 split-aware trade replay):
    # Pre-split buy: 10 raw shares of AAPL on 2020-02-15; 4:1 split on 2020-08-31 -> 40 post-split shares.
    # Earliest holding snapshot on 2022-01-31 shows 40 post-split shares.
    # Split-adjusted Close prices: 2020-02-29 = $75, 2021-01-31 = $130, 2022-01-31 = $170.
    make_account(
        ledger_repo,
        account_id="acct_t3",
        institution_id="broker_a",
        name="Split Replay Broker",
        account_type="taxable",
        tax_bucket="taxable",
        balance_local=0.0,
    )
    ledger_repo.upsert_holding(
        {
            "account_id": "acct_t3",
            "as_of_date": "2022-01-31",
            "ticker": "AAPL",
            "normalized_ticker": "AAPL",
            "name": "Apple Inc.",
            "asset_category": "Single Stock",
            "currency": "USD",
            "quantity": 40.0,
            "market_price_local": 170.0,
            "market_value_local": 6800.0,
            "market_value_usd": 6800.0,
            "source": "ibkr_flex",
        }
    )
    ledger_repo.upsert_transaction(
        {
            "account_id": "acct_t3",
            "external_tx_id": "buy_aapl_2020",
            "booking_date": "2020-02-15",
            "amount_local": -3000.0,
            "currency": "USD",
            "merchant": "AAPL",
            "description": "BUY 10 AAPL",
            "category": "Investment",
            "tx_type": "buy",
            "normalized_ticker": "AAPL",
            "quantity": 10.0,
        }
    )
    ledger_repo.upsert_security_splits_bulk(
        [("AAPL", "2020-08-31", 4.0, "yfinance")]
    )
    ledger_repo.upsert_security_prices_bulk(
        [
            ("AAPL", "2020-01-31", 75.0, 75.0, "USD", "yfinance"),
            ("AAPL", "2020-02-29", 75.0, 75.0, "USD", "yfinance"),
            ("AAPL", "2021-01-31", 130.0, 130.0, "USD", "yfinance"),
            ("AAPL", "2022-01-31", 170.0, 170.0, "USD", "yfinance"),
        ]
    )

    # Account 3 (Tier 5 Bank running-balance back-calculation):
    # Current balance = $10,000; deposit of +$2,000 on 2022-01-15 -> balance on 2021-12-31 = $8,000
    make_account(
        ledger_repo,
        account_id="acct_bank",
        institution_id="bank_a",
        name="Checking",
        account_type="checking",
        tax_bucket="cash",
        balance_local=10000.0,
        balance_as_of="2022-02-15",
    )
    ledger_repo.upsert_transaction(
        {
            "account_id": "acct_bank",
            "external_tx_id": "bank_tx_1",
            "booking_date": "2021-12-01",
            "amount_local": 500.0,
            "currency": "USD",
            "merchant": "Employer",
            "description": "Payroll",
            "category": "Income",
            "tx_type": "income",
        }
    )
    ledger_repo.upsert_transaction(
        {
            "account_id": "acct_bank",
            "external_tx_id": "bank_tx_2",
            "booking_date": "2022-01-15",
            "amount_local": 2000.0,
            "currency": "USD",
            "merchant": "Employer",
            "description": "Bonus",
            "category": "Income",
            "tx_type": "income",
        }
    )

    rep = rebuild_net_worth_history(ledger_repo, start_date="2020-01-01", today="2022-02-15")
    assert rep["status"] == "ok"
    snaps = {s["as_of_date"]: s for s in ledger_repo.list_net_worth_snapshots()}

    # 2020-01-31: before all accounts' earliest dates -> omitted (zero fabrication before coverage!)
    assert "2020-01-31" not in snaps

    # 2020-02-29: acct_t3 bought 10 pre-split (= 40 post-split) shares * $75 = $3,000 (no 4x split jump!)
    assert snaps["2020-02-29"]["brokers_usd"] == pytest.approx(3000.0, abs=1.0)

    # 2021-01-31: acct_t1 = $50,000 + acct_t3 = 40 * $130 ($5,200) = $55,200
    assert snaps["2021-01-31"]["brokers_usd"] == pytest.approx(55200.0, abs=1.0)

    # 2021-12-31: acct_bank back-calculated = $10,000 - $2,000 = $8,000
    assert snaps["2021-12-31"]["cash_usd"] == pytest.approx(8000.0, abs=1.0)


# ── 4. Cliff Cleanup & Protecting sheets_bootstrap / demo ───────────────────


def test_rebuild_replaces_computed_cliffs_but_protects_bootstrap(ledger_repo: LedgerRepository) -> None:
    """Incomplete computed rows are replaced, while sheets_bootstrap is preserved unless overwrite_bootstrap=True."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_cliff", name="Broker Cliff", connector_type="manual")
    make_account(ledger_repo, account_id="acct_cliff", institution_id="b_cliff", name="Taxable", account_type="taxable", tax_bucket="taxable")
    ledger_repo.upsert_account_balance_history(
        {"account_id": "acct_cliff", "as_of_date": "2021-01-31", "currency": "USD", "total_local": 50000.0, "source": "manual"}
    )
    ledger_repo.upsert_account_balance_history(
        {"account_id": "acct_cliff", "as_of_date": "2021-03-31", "currency": "USD", "total_local": 60000.0, "source": "manual"}
    )
    ledger_repo.upsert_net_worth_snapshot(
        {
            "as_of_date": "2021-01-31",
            "fx_usd_per_eur": 1.20,
            "brokers_usd": 99999.0,
            "total_usd": 99999.0,
            "total_eur": 83332.5,
            "source": "sheets_bootstrap",
        }
    )
    ledger_repo.upsert_net_worth_snapshot(
        {
            "as_of_date": "2021-02-28",
            "fx_usd_per_eur": 1.20,
            "brokers_usd": 12345.0,
            "total_usd": 12345.0,
            "total_eur": 10287.5,
            "source": "computed",
        }
    )

    rebuild_net_worth_history(ledger_repo, start_date="2021-01-01", today="2021-04-15", overwrite_bootstrap=False)
    snaps = {s["as_of_date"]: s for s in ledger_repo.list_net_worth_snapshots()}
    # Protected sheets_bootstrap kept intact
    assert snaps["2021-01-31"]["source"] == "sheets_bootstrap"
    assert snaps["2021-01-31"]["total_usd"] == pytest.approx(99999.0)
    # Stale computed cliff overwritten with reconstructed interpolated value (~54,746 between 50k and 60k)
    assert snaps["2021-02-28"]["source"] == "reconstructed"
    assert 52000.0 <= snaps["2021-02-28"]["total_usd"] <= 57000.0

    # Explicit overwrite_bootstrap=True replaces sheets_bootstrap too
    rebuild_net_worth_history(ledger_repo, start_date="2021-01-01", today="2021-04-15", overwrite_bootstrap=True)
    snaps2 = {s["as_of_date"]: s for s in ledger_repo.list_net_worth_snapshots()}
    assert snaps2["2021-01-31"]["source"] == "reconstructed"
    assert snaps2["2021-01-31"]["total_usd"] == pytest.approx(50000.0, abs=1.0)


# ── 5. Same-Store Sub-Period Returns in Portfolio Analyst ───────────────────


def test_analyst_same_store_returns_prevent_coverage_cliff_spike(ledger_repo: LedgerRepository) -> None:
    """When Broker B enters coverage at month 2, same-store TWR reflects only Broker A's true +10% return."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b1", name="Broker 1", connector_type="ibkr_flex")
    make_account(ledger_repo, account_id="acct_a", institution_id="b1", name="A", account_type="taxable", tax_bucket="taxable")
    make_account(ledger_repo, account_id="acct_b", institution_id="b1", name="B", account_type="taxable", tax_bucket="taxable")

    # Month 1: only acct_a ($100k). Month 2: acct_a grew +10% ($110k) AND acct_b entered coverage ($100k -> total $210k).
    # Month 3: both acct_a ($121k, +10%) and acct_b ($110k, +10%) -> total $231k.
    # True same-store TWR = (1.10 * 1.10) - 1 = +21.00% (naive would be > +130%!).
    snaps = [
        ("2024-01-31", 100000.0, {"acct_a": 100000.0}),
        ("2024-02-29", 210000.0, {"acct_a": 110000.0, "acct_b": 100000.0}),
        ("2024-03-31", 231000.0, {"acct_a": 121000.0, "acct_b": 110000.0}),
    ]
    for dt_s, tot, by_acct in snaps:
        ledger_repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_s,
                "fx_usd_per_eur": 1.10,
                "brokers_usd": tot,
                "total_usd": tot,
                "total_eur": round(tot / 1.10, 2),
                "source": "reconstructed",
                "coverage_json": json.dumps({"broker_values_by_account_usd": by_acct}),
            }
        )

    perf = analyze_portfolio_performance(ledger_repo, timeframe="ALL", benchmarks=[])
    assert perf["metrics"]["twr_pct"] == pytest.approx(21.0, abs=0.1)


# ── 6. IBKR Flex NAV, Chunked Backfill & Offline Parsers ────────────────────


def test_ibkr_flex_nav_xml_and_activity_csv_parsers(ledger_repo: LedgerRepository, tmp_path: Path) -> None:
    """Parses EquitySummaryByReportDateInBase NAV, offline Flex XML, and IBKR Activity CSV with negative-match isolation."""
    flex_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <FlexQueryResponse queryName="Hist" type="AF">
      <FlexStatements count="1">
        <FlexStatement accountId="U1234567" fromDate="20210101" toDate="20211231" toDateTime="20211231;235959" currency="USD">
          <EquitySummaryInBase>
            <EquitySummaryByReportDateInBase accountId="U1234567" reportDate="20210131" currency="USD" cash="5000" stock="45000" total="50000" />
            <EquitySummaryByReportDateInBase accountId="U1234567" reportDate="20211231" currency="USD" cash="6000" stock="54000" total="60000" />
          </EquitySummaryInBase>
          <Trades>
            <Trade accountId="U1234567" symbol="VOO" currency="USD" buySell="BUY" quantity="10" tradePrice="350" netCash="-3500" tradeDate="20210315" tradeID="T9001" />
          </Trades>
        </FlexStatement>
      </FlexStatements>
    </FlexQueryResponse>"""

    parsed = parse_ibkr_flex_xml(flex_xml)
    assert len(parsed["balance_history"]) == 2
    assert parsed["balance_history"][0]["as_of_date"] == "2021-01-31"
    assert parsed["balance_history"][0]["total_value_local"] == 50000.0
    assert parsed["transactions"][0]["normalized_ticker"] == "VOO"
    assert parsed["transactions"][0]["quantity"] == 10.0

    # Offline Flex XML file ingestion (historical_only preserves existing newer holdings)
    xml_file = tmp_path / "ibkr_2021.xml"
    xml_file.write_text(flex_xml, encoding="utf-8")
    with ledger_repo.immediate_transaction() as conn:
        res_xml = parse_ibkr_flex_xml_file(xml_file, ledger_repo, document_id=None, conn=conn)
    assert res_xml is not None
    assert res_xml[0] == "ibkr_flex_xml"
    assert res_xml[1]["balance_history_ingested"] == 2
    assert len(ledger_repo.list_account_balance_history()) == 2

    # Offline IBKR Activity Statement CSV
    activity_csv = (
        "Statement,Header,Field Name,Field Value\n"
        "Statement,Data,BrokerName,Interactive Brokers LLC\n"
        'Statement,Data,Period,"January 1, 2020 - December 31, 2020"\n'
        "Account Information,Header,Field Name,Field Value\n"
        "Account Information,Data,Account,U1234567\n"
        "Account Information,Data,Base Currency,USD\n"
        "Net Asset Value,Header,Asset Class,Prior Total,Current Long,Current Short,Current Total,Change\n"
        "Net Asset Value,Data,Cash,2000,3000,0,3000,1000\n"
        "Net Asset Value,Data,Stock,38000,42000,0,42000,4000\n"
        "Net Asset Value,Data,Total,40000,45000,0,45000,5000\n"
    )
    csv_file = tmp_path / "ibkr_2020_activity.csv"
    csv_file.write_text(activity_csv, encoding="utf-8")
    with ledger_repo.immediate_transaction() as conn:
        res_csv = parse_ibkr_activity_csv(csv_file, ledger_repo, document_id=None, conn=conn)
    assert res_csv is not None
    assert res_csv[0] == "ibkr_activity_csv"
    assert res_csv[1]["balance_history_ingested"] == 1

    # Negative-match isolation: generic non-IBKR CSV returns None
    other_csv = tmp_path / "other_broker.csv"
    other_csv.write_text("Date,Action,Symbol,Quantity,Amount\n2020-01-01,Buy,VTI,5,-1000\n", encoding="utf-8")
    with ledger_repo.immediate_transaction() as conn:
        assert parse_ibkr_activity_csv(other_csv, ledger_repo, document_id=None, conn=conn) is None


@pytest.mark.asyncio
async def test_ibkr_flex_chunked_backfill_and_robinhood_pagination(ledger_repo: LedgerRepository) -> None:
    """Verifies IbkrFlexConnector.backfill_history chunking and Robinhood cursor pagination + get_pnl_trade_history."""
    # 1) IBKR Flex chunked backfill with mocked httpx transport
    flex_body = """<?xml version="1.0" encoding="UTF-8"?>
    <FlexQueryResponse queryName="Hist" type="AF">
      <FlexStatements count="1">
        <FlexStatement accountId="U7654321" toDate="20231231" currency="USD">
          <EquitySummaryInBase>
            <EquitySummaryByReportDateInBase accountId="U7654321" reportDate="20231231" currency="USD" total="80000" />
          </EquitySummaryInBase>
        </FlexStatement>
      </FlexStatements>
    </FlexQueryResponse>"""

    seen_fd_td: list[tuple[str | None, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if "SendRequest" in str(request.url):
            seen_fd_td.append((request.url.params.get("fd"), request.url.params.get("td")))
            return httpx.Response(
                200,
                text="<FlexStatementResponse><Status>Success</Status><ReferenceCode>REF1</ReferenceCode>"
                "<Url>https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/GetStatement</Url>"
                "</FlexStatementResponse>",
            )
        return httpx.Response(200, text=flex_body)

    secrets = MemorySecretStore()
    secrets.set_secret("ibkr_main", "token", "synthetic-flex-token")
    inst = make_institution(
        ledger_repo,
        inst_id="ibkr_main",
        name="IBKR Flex",
        connector_type="ibkr_flex",
        config={"query_id": "999999"},
    )
    async def _no_sleep(_sec: float) -> None:
        return None

    conn = IbkrFlexConnector(secrets, http_transport=httpx.MockTransport(_handler), sleep_fn=_no_sleep)
    bf = await conn.backfill_history(inst, ledger_repo, start_date="2022-01-01", end_date="2023-12-31", max_chunks=3)
    assert bf["status"] == "ok"
    assert bf["chunks_succeeded"] == 2
    assert len(seen_fd_td) == 2
    assert all(fd and td for fd, td in seen_fd_td)

    # 2) Robinhood MCP bounded cursor pagination + get_pnl_trade_history
    rh_secrets = MemorySecretStore()
    rh_secrets.set_secret("rh_main", "oauth_token_json", json.dumps({"access_token": "tok_rh"}))
    rh_inst = make_institution(ledger_repo, inst_id="rh_main", name="Robinhood", connector_type="robinhood_mcp")

    order_calls: list[dict[str, Any]] = []

    def _fake_rh_call(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "get_accounts":
            return {"data": [{"account_number": "RH001", "cash": 500.0, "equity": 1500.0}]}
        if tool_name == "get_equity_positions":
            return {"data": [{"symbol": "VOO", "quantity": 2.0, "market_value": 1000.0}]}
        if tool_name == "get_equity_orders":
            order_calls.append(dict(args))
            if not args.get("cursor"):
                return {
                    "data": {
                        "results": [
                            {"id": "ord1", "symbol": "VOO", "side": "buy", "quantity": 1, "price": 400, "state": "filled", "created_at": "2023-05-01"}
                        ],
                        "next_cursor": "page2",
                    }
                }
            return {
                "data": {
                    "results": [
                        {"id": "ord2", "symbol": "VOO", "side": "buy", "quantity": 1, "price": 450, "state": "filled", "created_at": "2024-05-01"}
                    ],
                    "next_cursor": None,
                }
            }
        if tool_name == "get_pnl_trade_history":
            return {
                "data": [
                    {"id": "pnl1", "symbol": "VTI", "side": "sell", "quantity": 3, "price": 250, "state": "filled", "date": "2022-06-01"}
                ]
            }
        return {"data": []}

    fake_session = FakeMcpSession(
        tools=["get_accounts", "get_equity_positions", "get_equity_orders", "get_pnl_trade_history"],
        handler=_fake_rh_call,
    )
    rh_conn = RobinhoodMcpConnector(rh_secrets, session_factory=make_mcp_factory(fake_session))
    rh_res = await rh_conn.sync(rh_inst, ledger_repo)
    assert rh_res.status == "ok"
    assert len(order_calls) == 2
    txs = ledger_repo.list_transactions()
    rh_txs = [t for t in txs if str(t.get("external_tx_id") or "").startswith("robinhood_")]
    assert len(rh_txs) >= 3
    assert any(t.get("normalized_ticker") == "VOO" and t.get("quantity") == pytest.approx(1.0) for t in rh_txs)
    assert any(t.get("normalized_ticker") == "VTI" and t.get("quantity") == pytest.approx(3.0) for t in rh_txs)


# ── 7. MarketData Historical Fetcher & Offline Auto-Refresh ─────────────────


@pytest.mark.asyncio
async def test_market_data_sync_historical_prices_and_auto_refresh(ledger_repo: LedgerRepository) -> None:
    """Verifies MarketDataConnector.sync_historical_prices populates FX, prices, and splits offline."""
    make_institution(ledger_repo, inst_id="b_md", name="Broker MD", connector_type="manual")
    make_account(ledger_repo, account_id="acct_md", institution_id="b_md", name="Taxable", account_type="taxable", tax_bucket="taxable")
    ledger_repo.upsert_holding(
        {
            "account_id": "acct_md",
            "as_of_date": "2024-01-31",
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "name": "Vanguard S&P 500",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 10.0,
            "market_price_local": 450.0,
            "market_value_local": 4500.0,
            "market_value_usd": 4500.0,
            "source": "manual",
        }
    )

    md = MarketDataConnector(
        fx_history_fetcher=lambda _pair, _s: [("2020-01-31", 1.10), ("2024-01-31", 1.08)],
        benchmark_fetcher=lambda sym: [("2020-01-31", 3200.0), ("2024-01-31", 4900.0)] if sym == "^GSPC" else [],
        security_history_fetcher=lambda sym, _s: {
            "currency": "USD",
            "prices": [("2020-01-31", 300.0, 290.0)],
            "splits": [("2021-06-01", 2.0)],
        },
    )
    res = await md.sync_historical_prices(ledger_repo, start_date="2020-01-01")
    # 2 historical points across each of the 4 non-USD display currencies (EUR, GBP, CHF, JPY)
    assert res["fx_points_added"] == 8
    assert res["security_price_points_added"] == 1
    assert res["splits_added"] == 1
    assert len(ledger_repo.list_security_prices("VOO")) == 1
    assert len(ledger_repo.list_security_splits("VOO")) == 1

    # Before any rebuild, maybe_refresh_reconstructed_history is a no-op
    assert maybe_refresh_reconstructed_history(ledger_repo) is False

    # After rebuild, maybe_refresh_reconstructed_history returns True and refreshes offline
    rebuild_net_worth_history(ledger_repo, start_date="2023-01-01", today="2024-02-15")
    assert maybe_refresh_reconstructed_history(ledger_repo) is True

    # Net Worth summary projects compact coverage and history_coverage (never leaking broker_values_by_account_usd)
    nw = compute_net_worth_summary(ledger_repo)
    assert nw["history_coverage"]["has_reconstructed"] is True
    for pt in nw["history"]:
        if pt.get("coverage"):
            assert "broker_values_by_account_usd" not in pt["coverage"]


# ── 8. Loop-1 Hardening Regressions (Splits, Debt, Demo Protection, Empty Shared, V6->V7) ──


def test_loop1_regressions_original_principal_cap_splits_credit_card_and_demo_protection(
    ledger_repo: LedgerRepository,
) -> None:
    """Anti-tautology & regression checks for orig_cap, Tier 2 split adjustment, Tier 4 lots, Tier 5 credit card,
    analyst empty-shared skip, and overwrite_bootstrap=True demo protection."""
    _seed_basic_fx(ledger_repo)

    # 1. Anti-tautology original_principal cap: uncapped 2-month reverse amortization > 199,200, must cap at 199,200
    mtg_cap = {
        "id": "mtg_cap",
        "principal_balance": 198997.50,
        "interest_rate_pct": 6.0,
        "monthly_pi": 1500.0,
        "balance_as_of": "2024-03-31",
        "origination_date": "2024-01-01",
        "original_principal": 199200.0,
    }
    hist_cap, _, _ = reconstruct_mortgage_balance_history(mtg_cap, [], months=["2024-01", "2024-02", "2024-03"])
    assert hist_cap["2024-01"] == pytest.approx(199200.0, abs=0.01)

    # 2. Tier 2 pre-split holdings snapshot + Tier 4 open tax lots + Tier 5 positive-stored credit card debt
    make_institution(ledger_repo, inst_id="b_reg", name="Reg Broker", connector_type="manual")
    make_account(ledger_repo, account_id="acct_t2", institution_id="b_reg", name="T2", account_type="taxable", tax_bucket="taxable")
    ledger_repo.upsert_holding(
        {
            "account_id": "acct_t2",
            "as_of_date": "2020-06-30",
            "ticker": "AAPL",
            "normalized_ticker": "AAPL",
            "name": "Apple",
            "asset_category": "Single Stock",
            "currency": "USD",
            "quantity": 10.0,  # pre-split raw shares before 4:1 split on 2020-08-31
            "market_price_local": 360.0,
            "market_value_local": 3600.0,
            "market_value_usd": 3600.0,
            "source": "manual",
        }
    )
    ledger_repo.upsert_security_splits_bulk([("AAPL", "2020-08-31", 4.0, "yfinance")])
    ledger_repo.upsert_security_prices_bulk(
        [
            ("AAPL", "2020-06-30", 90.0, 90.0, "USD", "yfinance"),
            ("AAPL", "2020-07-31", 100.0, 100.0, "USD", "yfinance"),
            ("VTI", "2020-07-31", 160.0, 160.0, "USD", "yfinance"),
        ]
    )
    make_account(ledger_repo, account_id="acct_t4", institution_id="b_reg", name="T4", account_type="taxable", tax_bucket="taxable")
    ledger_repo.insert_tax_lot(
        {
            "account_id": "acct_t4",
            "ticker": "VTI",
            "normalized_ticker": "VTI",
            "acquired_date": "2020-05-01",
            "quantity": 5.0,
            "cost_basis_local": 750.0,
            "cost_basis_usd": 750.0,
            "currency": "USD",
            "source": "manual",
        }
    )
    make_account(
        ledger_repo,
        account_id="acct_cc",
        institution_id="b_reg",
        name="Card",
        account_type="credit_card",
        tax_bucket="debt",
        balance_local=1500.0,  # stored positive magnitude; $500 spend on 2020-08-15 -> 2020-07-31 debt was $1,000
        balance_as_of="2020-08-31",
    )
    ledger_repo.upsert_transaction(
        {
            "account_id": "acct_cc",
            "external_tx_id": "cc_tx_0",
            "booking_date": "2020-07-01",
            "amount_local": -100.0,
            "currency": "USD",
            "merchant": "Shop",
            "description": "Shop",
            "category": "Shopping",
            "tx_type": "spend",
        }
    )
    ledger_repo.upsert_transaction(
        {
            "account_id": "acct_cc",
            "external_tx_id": "cc_tx_1",
            "booking_date": "2020-08-15",
            "amount_local": -500.0,
            "currency": "USD",
            "merchant": "Shop",
            "description": "Shop",
            "category": "Shopping",
            "tx_type": "spend",
        }
    )

    rebuild_net_worth_history(ledger_repo, start_date="2020-05-01", today="2020-09-15")
    snaps = {s["as_of_date"]: s for s in ledger_repo.list_net_worth_snapshots()}
    # 2020-07-31: acct_t2 = 10*4 * $100 = $4,000 + acct_t4 = 5 * $160 = $800 => $4,800
    assert snaps["2020-07-31"]["brokers_usd"] == pytest.approx(4800.0, abs=1.0)
    # 2020-07-31: acct_cc debt = $1,000 (NOT $2,000!) -> cash_usd = -1000
    assert snaps["2020-07-31"]["cash_usd"] == pytest.approx(-1000.0, abs=1.0)

    # 3. Demo snapshots remain protected even when overwrite_bootstrap=True
    ledger_repo.upsert_net_worth_snapshot(
        {
            "as_of_date": "2020-06-30",
            "fx_usd_per_eur": 1.10,
            "brokers_usd": 77777.0,
            "total_usd": 77777.0,
            "total_eur": 70706.36,
            "source": "demo",
        }
    )
    rebuild_net_worth_history(ledger_repo, start_date="2020-05-01", today="2020-09-15", overwrite_bootstrap=True)
    snaps_after = {s["as_of_date"]: s for s in ledger_repo.list_net_worth_snapshots()}
    assert snaps_after["2020-06-30"]["source"] == "demo"
    assert snaps_after["2020-06-30"]["total_usd"] == pytest.approx(77777.0)


def test_analyst_same_store_skips_empty_shared_coverage_transition(ledger_repo: LedgerRepository) -> None:
    """Transition from {} -> {'acct_a': 100k} with a $100 deposit must skip sub-period instead of +99,900% spike."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_e", name="B", connector_type="manual")
    make_account(ledger_repo, account_id="acct_a", institution_id="b_e", name="A", account_type="taxable", tax_bucket="taxable")
    ledger_repo.upsert_transaction(
        {
            "account_id": "acct_a",
            "external_tx_id": "dep_100",
            "booking_date": "2024-02-15",
            "amount_local": 100.0,
            "currency": "USD",
            "merchant": "Deposit",
            "description": "Deposit",
            "category": "Transfer",
            "tx_type": "deposit",
        }
    )
    for dt_s, tot, by_acct in [
        ("2024-01-31", 0.0, {}),
        ("2024-02-29", 100000.0, {"acct_a": 100000.0}),
        ("2024-03-31", 110000.0, {"acct_a": 110000.0}),
    ]:
        ledger_repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_s,
                "fx_usd_per_eur": 1.10,
                "brokers_usd": tot,
                "total_usd": tot,
                "total_eur": round(tot / 1.10, 2),
                "source": "reconstructed",
                "coverage_json": json.dumps({"broker_values_by_account_usd": by_acct}),
            }
        )
    perf = analyze_portfolio_performance(ledger_repo, timeframe="ALL", benchmarks=[])
    assert perf["metrics"]["twr_pct"] == pytest.approx(10.0, abs=0.1)


def test_analyst_treats_accounts_emptied_or_funded_to_zero_as_leaving_or_entering(ledger_repo: LedgerRepository) -> None:
    """A $0 entry still listed in the per-account map is a transfer out/in, never a -100% loss or infinite gain."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_z", name="B", connector_type="manual")
    for acct in ("acct_stay", "acct_moved", "acct_new"):
        make_account(ledger_repo, account_id=acct, institution_id="b_z", name=acct, account_type="taxable", tax_bucket="taxable")
    for dt_s, by_acct in [
        ("2024-01-31", {"acct_stay": 100000.0, "acct_moved": 200000.0, "acct_new": 0.0}),
        ("2024-02-29", {"acct_stay": 105000.0, "acct_moved": 0.0, "acct_new": 0.0}),
        ("2024-03-31", {"acct_stay": 110250.0, "acct_moved": 0.0, "acct_new": 300000.0}),
        ("2024-04-30", {"acct_stay": 115762.5, "acct_moved": 0.0, "acct_new": 315000.0}),
    ]:
        tot = sum(by_acct.values())
        ledger_repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": tot, "total_usd": tot,
                "total_eur": round(tot / 1.10, 2), "source": "reconstructed",
                "coverage_json": json.dumps({"broker_values_by_account_usd": by_acct}),
            }
        )
    perf = analyze_portfolio_performance(ledger_repo, timeframe="ALL", benchmarks=[])
    assert perf["metrics"]["twr_pct"] == pytest.approx(15.76, abs=0.05)
    # acct_new's own funding deposit must not be counted again on top of its entering balance
    _put_tx(ledger_repo, "acct_new", "dep_new", "2024-03-15", 300000.0, "deposit")
    # sweeps on the emptied account have no value on either side of their period and are ignored, including in
    # April where both endpoint maps hold the same accounts
    _put_tx(ledger_repo, "acct_moved", "wd_moved", "2024-02-20", -50.0, "withdrawal")
    _put_tx(ledger_repo, "acct_moved", "wd_moved_apr", "2024-04-15", -40000.0, "withdrawal")
    perf2 = analyze_portfolio_performance(ledger_repo, timeframe="ALL", benchmarks=[])
    assert perf2["metrics"]["twr_pct"] == pytest.approx(15.76, abs=0.05)
    assert perf2["metrics"]["xirr_pct"] == pytest.approx(perf["metrics"]["xirr_pct"], abs=0.01)


def test_analyst_live_today_row_drops_an_account_just_transferred_out(ledger_repo: LedgerRepository) -> None:
    """An account synced as empty today (no persisted row yet) leaves coverage instead of a -100% final period."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_l", name="B", connector_type="manual")
    make_account(ledger_repo, account_id="acct_keep", institution_id="b_l", name="K", account_type="taxable",
                 tax_bucket="taxable", balance_local=110000.0)
    make_account(ledger_repo, account_id="acct_gone", institution_id="b_l", name="G", account_type="taxable",
                 tax_bucket="taxable", balance_local=0.0)
    today = datetime.now(UTC).date()
    for days_ago, keep in ((60, 100000.0), (30, 105000.0)):
        dt_s = (today - timedelta(days=days_ago)).isoformat()
        by_acct = {"acct_keep": keep, "acct_gone": 200000.0}
        tot = sum(by_acct.values())
        ledger_repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": tot, "total_usd": tot,
                "total_eur": round(tot / 1.10, 2), "source": "reconstructed",
                "coverage_json": json.dumps({"broker_values_by_account_usd": by_acct}),
            }
        )
    perf = analyze_portfolio_performance(ledger_repo, timeframe="ALL", benchmarks=[])
    # (305k / 300k) * (110k / 105k) - 1 = 6.51%; booking acct_gone's 200k -> 0 as a loss would give about -64%
    assert perf["metrics"]["twr_pct"] == pytest.approx(6.51, abs=0.05)


def test_analyst_skips_periods_where_every_account_is_below_dust_threshold(ledger_repo: LedgerRepository) -> None:
    """When all accounts are below $1 at both endpoints, the period is skipped instead of returning +/-100%."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_dust", name="B", connector_type="manual")
    make_account(
        ledger_repo, account_id="acct_d", institution_id="b_dust", name="D", account_type="taxable", tax_bucket="taxable"
    )
    for dt_s, val in (("2024-01-31", 0.40), ("2024-02-29", 0.80), ("2024-03-31", 0.10)):
        ledger_repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": val, "total_usd": val,
                "total_eur": round(val / 1.10, 2), "source": "reconstructed",
                "coverage_json": json.dumps({"broker_values_by_account_usd": {"acct_d": val}}),
            }
        )
    perf = analyze_portfolio_performance(ledger_repo, timeframe="ALL", benchmarks=[])
    assert perf["metrics"]["twr_pct"] is None
    assert [pt["portfolio"] for pt in perf["growth_series"]] == [10000.0, 10000.0, 10000.0]


def test_analyst_equal_key_period_excludes_filtered_dust_from_totals(ledger_repo: LedgerRepository) -> None:
    """When both maps filter to the same non-empty key set, dropped sub-$1 dust must not skew period values."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_eq", name="B", connector_type="manual")
    for aid in ("acct_a", "acct_dust"):
        make_account(
            ledger_repo, account_id=aid, institution_id="b_eq", name=aid, account_type="taxable", tax_bucket="taxable"
        )
    for dt_s, by_acct in (
        ("2024-01-31", {"acct_a": 2.00, "acct_dust": 0.90}),
        ("2024-02-29", {"acct_a": 2.00, "acct_dust": 0.00}),
    ):
        tot = sum(by_acct.values())
        ledger_repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": tot, "total_usd": tot,
                "total_eur": round(tot / 1.10, 2), "source": "reconstructed",
                "coverage_json": json.dumps({"broker_values_by_account_usd": by_acct}),
            }
        )
    perf = analyze_portfolio_performance(ledger_repo, timeframe="ALL", benchmarks=[])
    assert perf["metrics"]["twr_pct"] == pytest.approx(0.0, abs=1e-6)


@pytest.mark.asyncio
async def test_mcp_rebuild_rejects_pre_1970_and_malformed_dates(tmp_path: Path) -> None:
    """MCP rebuild_net_worth_history rejects pre-1970 start_date and trailing-garbage dates."""
    from financial_planner.main import create_server

    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    with pytest.raises(Exception, match="1970-01-01"):
        await mcp.call_tool("rebuild_net_worth_history", {"start_date": "0001-01-15", "fetch_market_history": False})
    with pytest.raises(Exception, match="YYYY-MM-DD"):
        await mcp.call_tool("rebuild_net_worth_history", {"start_date": "2020-01-01garbage", "fetch_market_history": False})


@pytest.mark.asyncio
async def test_frozen_v6_to_v7_migration_and_v7_backup_roundtrip(tmp_path: Path) -> None:
    """Frozen schema v6 DB upgrades cleanly to v7 and survives full .zip backup export/inspect/import."""
    import sqlite3

    from financial_planner.db.migrations import CURRENT_SCHEMA_VERSION, inspect_sqlite_database, run_schema_migrations
    from financial_planner.main import create_server

    # 1. Construct a minimal authentic schema v6 database (pre-v7: no v7 tables or columns).
    v6_db = tmp_path / "legacy_v6.db"
    conn = sqlite3.connect(str(v6_db))
    conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations(version, applied_at) VALUES (6, '2026-10-01T00:00:00Z');
        CREATE TABLE institutions (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            connector_type TEXT NOT NULL,
            country_group TEXT NOT NULL DEFAULT 'GLOBAL',
            require_vpn_match INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1,
            sync_cadence_hours INTEGER NOT NULL DEFAULT 24,
            last_synced_at TEXT,
            last_sync_status TEXT,
            last_sync_error TEXT,
            consent_expires_at TEXT,
            portal_url TEXT,
            config_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            institution_id TEXT NOT NULL REFERENCES institutions(id) ON DELETE CASCADE,
            external_id TEXT,
            name TEXT NOT NULL,
            account_type TEXT NOT NULL,
            tax_bucket TEXT NOT NULL DEFAULT 'taxable',
            currency TEXT NOT NULL DEFAULT 'USD',
            balance_local REAL NOT NULL DEFAULT 0.0,
            balance_as_of TEXT,
            dedup_group TEXT,
            is_dedup_primary INTEGER NOT NULL DEFAULT 1,
            include_in_net_worth INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1,
            notes TEXT,
            reconciled_balance_local REAL,
            reconciled_as_of TEXT
        );
        CREATE TABLE transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            external_tx_id TEXT,
            booking_date TEXT NOT NULL,
            amount_local REAL NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            amount_usd REAL,
            amount_eur REAL,
            merchant TEXT,
            description TEXT,
            category TEXT NOT NULL DEFAULT 'Uncategorized',
            category_locked INTEGER NOT NULL DEFAULT 0,
            tx_type TEXT NOT NULL DEFAULT 'spend',
            is_internal_transfer INTEGER NOT NULL DEFAULT 0,
            transfer_pair_tx_id INTEGER,
            is_recurring INTEGER NOT NULL DEFAULT 0,
            property_id TEXT,
            source TEXT NOT NULL,
            source_document_id INTEGER,
            UNIQUE(account_id, external_tx_id)
        );
        CREATE TABLE properties (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            property_role TEXT NOT NULL,
            country TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            estimated_value REAL NOT NULL DEFAULT 0.0,
            valuation_as_of TEXT,
            property_manager TEXT,
            pm_portal_id TEXT,
            hoa_portal_id TEXT,
            hoa_name TEXT,
            hoa_billing_frequency TEXT NOT NULL DEFAULT 'monthly',
            hoa_paid_by TEXT NOT NULL DEFAULT 'auto',
            tax_insurance_paid_by TEXT NOT NULL DEFAULT 'auto',
            statement_match_aliases_json TEXT NOT NULL DEFAULT '[]',
            monthly_rent_target REAL DEFAULT 0.0,
            annual_property_tax REAL DEFAULT 0.0,
            annual_insurance REAL DEFAULT 0.0,
            monthly_hoa REAL DEFAULT 0.0,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE mortgages (
            id TEXT PRIMARY KEY,
            property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
            servicer TEXT,
            portal_id TEXT,
            loan_suffix TEXT,
            currency TEXT NOT NULL DEFAULT 'USD',
            principal_balance REAL NOT NULL DEFAULT 0.0,
            interest_rate_pct REAL NOT NULL DEFAULT 0.0,
            monthly_pi REAL NOT NULL DEFAULT 0.0,
            monthly_escrow REAL NOT NULL DEFAULT 0.0,
            escrow_balance REAL,
            escrow_includes_tax INTEGER NOT NULL DEFAULT 1,
            escrow_includes_insurance INTEGER NOT NULL DEFAULT 1,
            maturity_date TEXT,
            balance_as_of TEXT,
            source_document_id INTEGER,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE net_worth_snapshots (
            as_of_date TEXT PRIMARY KEY,
            fx_usd_per_eur REAL NOT NULL,
            brokers_usd REAL NOT NULL DEFAULT 0.0,
            cash_usd REAL NOT NULL DEFAULT 0.0,
            primary_residence_net_usd REAL NOT NULL DEFAULT 0.0,
            rental_real_estate_net_usd REAL NOT NULL DEFAULT 0.0,
            total_debt_usd REAL NOT NULL DEFAULT 0.0,
            total_usd REAL NOT NULL DEFAULT 0.0,
            total_eur REAL NOT NULL DEFAULT 0.0,
            source TEXT NOT NULL DEFAULT 'computed'
        );
        INSERT INTO institutions(id, name, connector_type, country_group) VALUES ('ibkr_us', 'IBKR', 'ibkr_flex', 'US');
        INSERT INTO accounts(id, institution_id, name, account_type, currency, balance_local)
            VALUES ('acct_1', 'ibkr_us', 'IBKR Taxable', 'brokerage', 'USD', 50000.0);
        INSERT INTO properties(id, name, property_role, country, currency, estimated_value)
            VALUES ('prop_1', 'Rental A', 'rental', 'US', 'USD', 300000.0);
        """
    )
    conn.commit()
    conn.close()

    pre = inspect_sqlite_database(v6_db)
    assert pre["detected_schema_version"] == 6
    assert any("v6 -> v7" in step for step in pre["pending_migrations"])
    assert pre["needs_app_upgrade"] is False

    # Run migration twice to verify idempotency.
    mconn = sqlite3.connect(str(v6_db))
    mconn.row_factory = sqlite3.Row
    run_schema_migrations(mconn, now_iso="2026-12-12T00:00:00Z")
    run_schema_migrations(mconn, now_iso="2026-12-12T00:00:00Z")
    versions = [int(r[0]) for r in mconn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
    assert 6 in versions and CURRENT_SCHEMA_VERSION in versions
    # Verify v7 tables & columns exist.
    tables = {r[0] for r in mconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert {"account_balance_history", "security_prices", "security_splits", "property_valuations"}.issubset(tables)
    prop_cols = {r[1] for r in mconn.execute("PRAGMA table_info(properties)").fetchall()}
    assert {"acquired_date", "purchase_price_local", "disposed_date"}.issubset(prop_cols)
    mort_cols = {r[1] for r in mconn.execute("PRAGMA table_info(mortgages)").fetchall()}
    assert {"origination_date", "original_principal"}.issubset(mort_cols)
    tx_cols = {r[1] for r in mconn.execute("PRAGMA table_info(transactions)").fetchall()}
    assert {"normalized_ticker", "quantity"}.issubset(tx_cols)
    nw_cols = {r[1] for r in mconn.execute("PRAGMA table_info(net_worth_snapshots)").fetchall()}
    assert "coverage_json" in nw_cols
    mconn.close()

    # 2. Full v7 backup export -> inspect -> import round-trip preserving v7 data.
    src_dir = tmp_path / "src_data"
    dst_dir = tmp_path / "dst_data"
    mcp_src, _ = create_server(data_dir=src_dir, demo=False, secret_store=MemorySecretStore())
    src_repo = LedgerRepository(src_dir / "ledger.db")
    make_institution(src_repo, inst_id="ibkr_us", name="IBKR", connector_type="ibkr_flex", country_group="US")
    src_repo.upsert_account(
        {
            "id": "acct_v7",
            "institution_id": "ibkr_us",
            "name": "IBKR V7",
            "account_type": "taxable",
            "currency": "USD",
            "balance_local": 100000.0,
            "balance_as_of": "2026-12-12",
        }
    )
    src_repo.upsert_account_balance_history(
        {
            "account_id": "acct_v7",
            "as_of_date": "2024-06-30",
            "currency": "USD",
            "total_value_local": 82000.0,
            "source": "ibkr_flex_nav",
        }
    )
    src_repo.upsert_security_prices_bulk([("VTI", "2024-06-28", 267.5, 267.5, "USD", "yfinance")])
    src_repo.upsert_security_splits_bulk([("NVDA", "2024-06-10", 10.0, "yfinance")])
    src_repo.upsert_property(
        {
            "id": "prop_v7",
            "name": "Rental V7",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 400000.0,
            "acquired_date": "2020-03-15",
            "purchase_price_local": 310000.0,
        }
    )
    src_repo.upsert_property_valuation(
        {
            "property_id": "prop_v7",
            "as_of_date": "2023-01-01",
            "value_local": 360000.0,
            "currency": "USD",
            "source": "appraisal",
        }
    )
    src_repo.upsert_mortgage(
        {
            "id": "mort_v7",
            "property_id": "prop_v7",
            "servicer": "Lender",
            "currency": "USD",
            "principal_balance": 210000.0,
            "interest_rate_pct": 3.5,
            "monthly_pi": 1350.0,
            "origination_date": "2020-03-15",
            "original_principal": 248000.0,
        }
    )
    src_repo.upsert_net_worth_snapshot(
        {
            "as_of_date": "2024-06-30",
            "fx_usd_per_eur": 1.07,
            "brokers_usd": 82000.0,
            "total_usd": 82000.0,
            "total_eur": 76635.51,
            "source": "reconstructed",
            "coverage_json": json.dumps({"coverage_pct": 100.0}),
        }
    )

    import shutil

    export_meta = (
        await mcp_src.call_tool("export_database_backup", {"scope": "full", "label": "v7_roundtrip"})
    ).structured_content
    backup_file = Path(export_meta["backup_path"])
    assert backup_file.is_file()

    mcp_dst, dst_rt = create_server(data_dir=dst_dir, demo=False, secret_store=MemorySecretStore())
    dst_backups_dir = dst_dir / "backups"
    dst_backups_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(backup_file, dst_backups_dir / backup_file.name)

    inspect_meta = (
        await mcp_dst.call_tool("inspect_database_backup", {"backup_path": backup_file.name})
    ).structured_content
    assert inspect_meta["detected_schema_version"] == CURRENT_SCHEMA_VERSION
    assert inspect_meta["needs_app_upgrade"] is False

    import_meta = (
        await mcp_dst.call_tool(
            "import_database_backup",
            {"backup_path": backup_file.name, "import_mode": "full", "confirm_replace": True},
        )
    ).structured_content
    assert import_meta["status"] == "imported"

    dst_repo = dst_rt.live_repo
    assert len(dst_repo.list_account_balance_history(account_id="acct_v7")) == 1
    assert len(dst_repo.list_security_prices(symbol="VTI")) == 1
    assert len(dst_repo.list_security_splits(symbol="NVDA")) == 1
    assert len(dst_repo.list_property_valuations(property_id="prop_v7")) == 1
    prop_after = dst_repo.get_property("prop_v7")
    assert prop_after is not None
    assert prop_after["acquired_date"] == "2020-03-15"
    assert prop_after["purchase_price_local"] == pytest.approx(310000.0)
    mort_after = dst_repo.get_mortgage("mort_v7")
    assert mort_after is not None
    assert mort_after["origination_date"] == "2020-03-15"
    assert mort_after["original_principal"] == pytest.approx(248000.0)
    snaps_after = dst_repo.list_net_worth_snapshots()
    assert snaps_after[0]["coverage_json"] is not None


def test_loop2_regressions_multichunk_historical_only_paidoff_mortgage_and_disposed_date(
    ledger_repo: LedgerRepository,
) -> None:
    """Loop 2 regressions:
    1. Multi-chunk historical_only=True backfill for a closed account never promotes old holdings to live Net Worth.
    2. Paid-off mortgage (0.0 balance_as_of) with earlier positive ledger anchor steps forward instead of stepping backward from 0.
    3. Mid-month property disposal (disposed_date=2023-06-15) is included on 2023-05-31 and excluded on 2023-06-30.
    """
    from financial_planner.connectors.broker_snapshot import persist_broker_snapshot

    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="ibkr_us", name="IBKR", connector_type="ibkr_flex", country_group="US")

    # 1. Two consecutive historical_only=True chunks (2023 then 2022) for a closed account not in live sync
    for yr in ("2023", "2022"):
        parsed = {
            "accounts": [
                {
                    "external_id": "UCLOSED99",
                    "name": "Closed IBKR",
                    "account_type": "taxable",
                    "tax_bucket": "taxable",
                    "currency": "USD",
                    "balance_local": 5000.0,
                    "balance_as_of": f"{yr}-12-31",
                }
            ],
            "holdings": [
                {
                    "account_external_id": "UCLOSED99",
                    "as_of_date": f"{yr}-12-31",
                    "ticker": "VTI",
                    "normalized_ticker": "VTI",
                    "name": "VTI",
                    "asset_category": "US Equity",
                    "currency": "USD",
                    "quantity": 100.0,
                    "cost_basis_local": 20000.0,
                    "market_price_local": 250.0,
                    "market_value_local": 25000.0,
                }
            ],
            "transactions": [],
            "balance_history": [
                {
                    "account_external_id": "UCLOSED99",
                    "as_of_date": f"{yr}-12-31",
                    "currency": "USD",
                    "total_value_local": 30000.0,
                    "source": "ibkr_flex_nav",
                }
            ],
        }
        persist_broker_snapshot(
            ledger_repo,
            inst_id="ibkr_us",
            source_tag="ibkr_flex",
            parsed=parsed,
            historical_only=True,
        )

    # Closed historical account must NOT have live holdings or non-zero live balance_local
    live_holdings = [h for h in ledger_repo.list_latest_holdings(primary_only=False) if h["account_id"] == "ibkr_us_uclosed99"]
    assert live_holdings == []
    closed_acc = ledger_repo.get_account("ibkr_us_uclosed99")
    assert closed_acc is not None and closed_acc["balance_local"] == pytest.approx(0.0)
    assert len(ledger_repo.list_account_balance_history(account_id="ibkr_us_uclosed99")) == 2

    # 2. Paid-off mortgage with earlier positive ledger anchor must step forward (not backward from 0.0)
    mtg_paid = {
        "id": "mtg_paid",
        "principal_balance": 0.0,
        "interest_rate_pct": 6.0,
        "monthly_pi": 1500.0,
        "balance_as_of": "2024-06-30",
        "origination_date": "2022-01-01",
    }
    ledger_entries = [
        {"mortgage_id": "mtg_paid", "entry_type": "mortgage_payment", "period_month": "2022-01", "ending_balance": 50000.0}
    ]
    hist_paid, _, _ = reconstruct_mortgage_balance_history(
        mtg_paid,
        ledger_entries,
        months=["2022-01", "2022-02", "2024-05", "2024-06", "2024-07"],
    )
    # 2022-02 steps forward from 50,000: 50000 - (1500 - 250) = 48,750 (NOT stepping backward from 0.0!)
    assert hist_paid["2022-02"] == pytest.approx(48750.0, abs=0.5)
    assert hist_paid["2024-06"] == pytest.approx(0.0)
    assert hist_paid["2024-07"] == pytest.approx(0.0)

    # 3. Mid-month property disposal (disposed_date=2023-06-15): included on 2023-05-31, excluded on 2023-06-30
    ledger_repo.upsert_property(
        {
            "id": "prop_sold",
            "name": "Sold Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 250000.0,
            "acquired_date": "2023-01-15",
            "purchase_price_local": 250000.0,
            "disposed_date": "2023-06-15",
            "active": False,
        }
    )
    rebuild_net_worth_history(ledger_repo, start_date="2023-01-01", today="2023-07-31")
    snaps = {s["as_of_date"]: s for s in ledger_repo.list_net_worth_snapshots()}
    assert snaps["2023-05-31"]["rental_real_estate_net_usd"] == pytest.approx(250000.0, abs=1.0)
    assert snaps.get("2023-06-30", {}).get("rental_real_estate_net_usd", 0.0) == pytest.approx(0.0, abs=0.01)


@pytest.mark.asyncio
async def test_unified_sold_active_and_disposed_date_lifecycle(tmp_path: Path) -> None:
    """Setting disposed_date <= today marks active=False, sold without disposed_date flags gap, and reactivating clears disposed_date."""
    from financial_planner.main import create_server

    mcp, rt = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    rt.live_repo.upsert_fx_rate("2026-12-12", "EUR", "USD", 1.10, "manual")

    # 1. Create active property with acquisition date
    await mcp.call_tool(
        "app_upsert_property",
        {
            "payload": {
                "id": "prop_uni",
                "name": "Unified Rental",
                "property_role": "managed_rental",
                "country": "US",
                "currency": "USD",
                "estimated_value": 300000.0,
                "acquired_date": "2022-01-15",
                "purchase_price_local": 260000.0,
            }
        },
    )

    # 2. Setting a past disposed_date automatically marks active=False and moves it to sold_properties
    sold_res = (
        await mcp.call_tool(
            "app_upsert_property",
            {"payload": {"id": "prop_uni", "disposed_date": "2024-06-15"}},
        )
    ).structured_content
    assert sold_res["property"]["active"] is False
    assert sold_res["property"]["disposed_date"] == "2024-06-15"
    assert sold_res["real_estate"]["rentals"] == []
    assert sold_res["real_estate"]["sold_properties"] == [
        {
            "id": "prop_uni",
            "name": "Unified Rental",
            "property_role": "managed_rental",
            "disposed_date": "2024-06-15",
        }
    ]
    assert sold_res["net_worth"]["totals"]["rental_real_estate_net_usd"] == pytest.approx(0.0)

    # 3. Conflicting active=True + past disposed_date is rejected
    with pytest.raises(Exception, match="disposed_date"):
        await mcp.call_tool(
            "app_upsert_property",
            {"payload": {"id": "prop_uni", "active": True, "disposed_date": "2024-06-15"}},
        )

    # 4. Reactivating clears past disposed_date automatically
    react_res = (
        await mcp.call_tool("app_upsert_property", {"payload": {"id": "prop_uni", "active": True}})
    ).structured_content
    assert react_res["property"]["active"] is True
    assert react_res["property"]["disposed_date"] is None
    assert [r["id"] for r in react_res["real_estate"]["rentals"]] == ["prop_uni"]
    assert react_res["real_estate"]["sold_properties"] == []
    assert react_res["net_worth"]["totals"]["rental_real_estate_net_usd"] == pytest.approx(300000.0)

    # 5. Marking sold without disposed_date emits actionable gap in rebuild_net_worth_history
    await mcp.call_tool("app_upsert_property", {"payload": {"id": "prop_uni", "active": False}})
    rep = rebuild_net_worth_history(rt.live_repo, start_date="2022-01-01", today="2025-01-31")
    assert any("Unified Rental (sold): no Sale Date" in g for g in rep["coverage_summary"]["gaps"])






# ── 9. Reconstruction Review Regressions (PR #129) ──────────────────────────


def _put_holding(repo: LedgerRepository, account_id: str, as_of: str, qty: float, price: float, ticker: str = "VOO") -> None:
    repo.upsert_holding(
        {
            "account_id": account_id,
            "as_of_date": as_of,
            "ticker": ticker,
            "normalized_ticker": ticker,
            "name": ticker,
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": qty,
            "market_price_local": price,
            "market_value_local": qty * price,
            "market_value_usd": qty * price,
            "source": "manual",
        }
    )


def _put_tx(repo: LedgerRepository, account_id: str, ext_id: str, booking_date: str, amount: float, tx_type: str, **extra: Any) -> None:
    repo.upsert_transaction(
        {
            "account_id": account_id,
            "external_tx_id": ext_id,
            "booking_date": booking_date,
            "amount_local": amount,
            "currency": "USD",
            "merchant": "Synthetic",
            "description": "Synthetic",
            "category": "Investment",
            "tx_type": tx_type,
            **extra,
        }
    )


def _snaps(repo: LedgerRepository) -> dict[str, dict[str, Any]]:
    return {s["as_of_date"]: s for s in repo.list_net_worth_snapshots()}


def test_rebuild_keeps_recorded_snapshots_outside_window_or_with_full_coverage(ledger_repo: LedgerRepository) -> None:
    """Recorded rows survive outside the rebuilt range, and inside it when coverage matches the reconstruction."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_keep", name="Bank", connector_type="manual")
    for acct in ("acct_k1", "acct_k2"):
        make_account(
            ledger_repo, account_id=acct, institution_id="b_keep", name=acct, account_type="checking",
            tax_bucket="cash", balance_local=100.0, balance_as_of="2026-01-01",
        )

    def _recorded(dt_s: str, covered: int | None) -> None:
        ledger_repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_s,
                "fx_usd_per_eur": 1.1,
                "cash_usd": 500.0,
                "total_usd": 500.0,
                "total_eur": 454.55,
                "source": "computed",
                "coverage_json": None
                if covered is None
                else json.dumps({"covered_accounts": covered, "total_accounts": covered, "covered_properties": 0}),
            }
        )

    _recorded("2026-03-10", 1)  # before the rebuilt window: never touched
    _recorded("2026-05-12", 2)  # complete daily row between month-ends
    _recorded("2026-05-31", 2)  # complete row on a month-end: wins over the estimate
    _recorded("2026-06-10", 1)  # onboarding cliff (1 of 2 accounts)
    _recorded("2026-06-12", None)  # pre-v7 row without recorded coverage

    rebuild_net_worth_history(ledger_repo, start_date="2026-05-01", today="2026-08-01")
    snaps = _snaps(ledger_repo)
    for kept in ("2026-03-10", "2026-05-12", "2026-05-31"):
        assert snaps[kept]["source"] == "computed"
        assert snaps[kept]["total_usd"] == pytest.approx(500.0)
    assert "2026-06-10" not in snaps
    assert "2026-06-12" not in snaps
    assert snaps["2026-06-30"]["source"] == "reconstructed"


def test_rebuild_without_any_reconstructed_dates_deletes_nothing(ledger_repo: LedgerRepository) -> None:
    """overwrite_bootstrap must not wipe bootstrap rows older than the first date it can actually rebuild."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_ow", name="Bank", connector_type="manual")
    make_account(
        ledger_repo, account_id="acct_ow", institution_id="b_ow", name="Bank", account_type="checking",
        tax_bucket="cash", balance_local=100.0, balance_as_of="2026-06-15",
    )
    ledger_repo.upsert_net_worth_snapshot(
        {"as_of_date": "2021-01-31", "fx_usd_per_eur": 1.2, "total_usd": 9.0, "total_eur": 7.5, "source": "sheets_bootstrap"}
    )
    rebuild_net_worth_history(ledger_repo, start_date="2020-01-01", today="2026-08-01", overwrite_bootstrap=True)
    assert _snaps(ledger_repo)["2021-01-31"]["source"] == "sheets_bootstrap"


def test_brokerage_cash_is_walked_back_across_holdings_snapshots(ledger_repo: LedgerRepository) -> None:
    """A flat broker with idle cash shows no jump on today's row, and later deposits are backed out of earlier dates."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_cash", name="Broker", connector_type="manual")
    today = datetime.now(UTC).date()
    for acct, cash in (("acct_flat", 50000.0), ("acct_dep", 30000.0)):
        make_account(
            ledger_repo, account_id=acct, institution_id="b_cash", name=acct, account_type="taxable",
            tax_bucket="taxable", balance_local=cash, balance_as_of=today.isoformat(),
        )
        for days in (120, 80, 40, 0):
            _put_holding(ledger_repo, acct, (today - timedelta(days=days)).isoformat(), 100.0, 1000.0)
    ledger_repo.upsert_security_prices_bulk([("VOO", "2020-01-01", 1000.0, None, "USD", "test")])
    deposit_day = today - timedelta(days=35)
    _put_tx(ledger_repo, "acct_dep", "dep1", deposit_day.isoformat(), 20000.0, "deposit")

    rebuild_net_worth_history(ledger_repo, start_date=(today - timedelta(days=115)).isoformat())
    rows = [s for s in ledger_repo.list_net_worth_snapshots() if s["source"] == "reconstructed"]
    assert len(rows) >= 3
    for row in rows:
        by_acct = json.loads(row["coverage_json"])["broker_values_by_account_usd"]
        assert by_acct["acct_flat"] == pytest.approx(150000.0)
        expected = 130000.0 if row["as_of_date"] >= deposit_day.isoformat() else 110000.0
        assert by_acct["acct_dep"] == pytest.approx(expected)

    perf = analyze_portfolio_performance(ledger_repo, timeframe="ALL", benchmarks=[])
    assert perf["metrics"]["twr_pct"] == pytest.approx(0.0, abs=0.01)


def test_brokerage_cash_ignores_trades_newer_than_the_valued_holdings_snapshot(ledger_repo: LedgerRepository) -> None:
    """Shares come from the last snapshot, so a purchase made after it must not be charged against cash yet."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_lag", name="Broker", connector_type="manual")
    make_account(
        ledger_repo, account_id="acct_lag", institution_id="b_lag", name="Lag", account_type="taxable",
        tax_bucket="taxable", balance_local=1000.0, balance_as_of="2026-02-10",
    )
    _put_holding(ledger_repo, "acct_lag", "2026-01-05", 10.0, 100.0)
    _put_holding(ledger_repo, "acct_lag", "2026-02-10", 50.0, 100.0)
    ledger_repo.upsert_security_prices_bulk([("VOO", "2026-01-01", 100.0, None, "USD", "test")])
    _put_tx(ledger_repo, "acct_lag", "buy1", "2026-01-20", -4000.0, "buy", normalized_ticker="VOO", quantity=40.0)
    rebuild_net_worth_history(ledger_repo, start_date="2026-01-01", today="2026-02-15")
    assert _snaps(ledger_repo)["2026-01-31"]["brokers_usd"] == pytest.approx(6000.0)


def test_checkpoint_bridges_to_first_synced_holdings_and_cash(ledger_repo: LedgerRepository) -> None:
    """Year-end checkpoints connect to the first synced data instead of dropping to $0 in between."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_br", name="Broker", connector_type="manual")
    make_account(ledger_repo, account_id="acct_br", institution_id="b_br", name="Br", account_type="taxable", tax_bucket="taxable", balance_local=0.0)
    make_account(
        ledger_repo, account_id="acct_bk", institution_id="b_br", name="Bk", account_type="checking",
        tax_bucket="cash", balance_local=3000.0, balance_as_of="2026-06-15",
    )
    for acct, total in (("acct_br", 110000.0), ("acct_bk", 1000.0)):
        ledger_repo.upsert_account_balance_history(
            {"account_id": acct, "as_of_date": "2025-12-31", "currency": "USD", "total_local": total, "source": "manual_checkpoint"}
        )
    _put_holding(ledger_repo, "acct_br", "2026-06-15", 100.0, 1200.0)
    rebuild_net_worth_history(ledger_repo, start_date="2025-12-01", today="2026-08-01")
    snaps = _snaps(ledger_repo)
    months = ["2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30", "2026-05-31"]
    brokers = [snaps[m]["brokers_usd"] for m in months]
    cash = [snaps[m]["cash_usd"] for m in months]
    assert brokers == sorted(brokers) and brokers[0] > 110000.0 and brokers[-1] < 120000.0
    assert cash == sorted(cash) and cash[0] > 1000.0 and cash[-1] < 3000.0


def test_checkpoint_does_not_bridge_gaps_over_400_days_and_reports_them(ledger_repo: LedgerRepository) -> None:
    """Zero fabrication still holds for long gaps, which are listed for the user to fill."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_gap", name="Broker", connector_type="manual")
    make_account(ledger_repo, account_id="acct_gap", institution_id="b_gap", name="Gappy", account_type="taxable", tax_bucket="taxable", balance_local=0.0)
    ledger_repo.upsert_account_balance_history(
        {"account_id": "acct_gap", "as_of_date": "2023-12-31", "currency": "USD", "total_local": 100000.0, "source": "manual_checkpoint"}
    )
    _put_holding(ledger_repo, "acct_gap", "2026-06-15", 100.0, 1200.0)
    rep = rebuild_net_worth_history(ledger_repo, start_date="2023-12-01", today="2026-08-01")
    snaps = _snaps(ledger_repo)
    assert snaps["2024-01-31"]["brokers_usd"] == pytest.approx(100000.0)
    assert "2025-01-31" not in snaps
    assert any("Gappy" in g and "no data between" in g for g in rep["coverage_summary"]["gaps"])


@pytest.mark.parametrize("evidence", ["trade", "lot"])
def test_unpriced_shares_are_uncovered_instead_of_zero(ledger_repo: LedgerRepository, evidence: str) -> None:
    """Held shares with no cached price leave the month uncovered and warn; partly priced months name the gap."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_np", name="Broker", connector_type="manual")
    make_account(ledger_repo, account_id="acct_np", institution_id="b_np", name="NP", account_type="taxable", tax_bucket="taxable", balance_local=0.0)
    _put_holding(ledger_repo, "acct_np", "2026-06-15", 100.0, 1200.0)
    if evidence == "trade":
        _put_tx(ledger_repo, "acct_np", "b1", "2026-01-10", -90000.0, "buy", normalized_ticker="VOO", quantity=100.0)
    else:
        ledger_repo.insert_tax_lot(
            {
                "account_id": "acct_np", "ticker": "VOO", "normalized_ticker": "VOO", "acquired_date": "2026-01-10",
                "quantity": 100.0, "cost_basis_local": 90000.0, "cost_basis_usd": 90000.0, "currency": "USD", "source": "manual",
            }
        )
    rep = rebuild_net_worth_history(ledger_repo, start_date="2026-01-01", today="2026-08-01")
    assert "2026-03-31" not in _snaps(ledger_repo)
    assert any("VOO" in w and "acct_np" in w for w in rep["warnings"])

    ledger_repo.upsert_security_prices_bulk([("VOO", "2026-01-01", 900.0, None, "USD", "test")])
    rep2 = rebuild_net_worth_history(ledger_repo, start_date="2026-01-01", today="2026-08-01")
    assert _snaps(ledger_repo)["2026-03-31"]["brokers_usd"] == pytest.approx(90000.0)
    assert not any("VOO" in w for w in rep2["warnings"])


def test_xirr_treats_accounts_entering_and_leaving_coverage_as_flows(ledger_repo: LedgerRepository) -> None:
    """A $500k account appearing in month 2 is a contribution, not a gain; one disappearing is a withdrawal."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_x", name="Broker", connector_type="manual")
    for acct in ("acct_a", "acct_b"):
        make_account(ledger_repo, account_id=acct, institution_id="b_x", name=acct, account_type="taxable", tax_bucket="taxable")
    for dt_s, by_acct in (
        ("2024-01-31", {"acct_a": 100000.0}),
        ("2024-02-29", {"acct_a": 100000.0, "acct_b": 500000.0}),
        ("2025-01-31", {"acct_a": 105000.0, "acct_b": 525000.0}),
        ("2025-02-28", {"acct_a": 105000.0}),
    ):
        tot = sum(by_acct.values())
        ledger_repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_s, "fx_usd_per_eur": 1.1, "brokers_usd": tot, "total_usd": tot,
                "total_eur": round(tot / 1.1, 2), "source": "reconstructed",
                "coverage_json": json.dumps({"broker_values_by_account_usd": by_acct}),
            }
        )
    # The entering balance already contains this deposit, so it must not be counted a second time.
    _put_tx(ledger_repo, "acct_b", "dep_b", "2024-02-10", 500000.0, "deposit")
    perf = analyze_portfolio_performance(ledger_repo, timeframe="ALL", benchmarks=[])
    assert perf["metrics"]["twr_pct"] == pytest.approx(5.0, abs=0.1)
    assert perf["metrics"]["xirr_pct"] == pytest.approx(5.3, abs=0.6)


def test_observed_mortgage_balances_win_over_later_inferred_start() -> None:
    """Ledger balances older than `maturity - 30y` (or a refinance origination date) are never zeroed."""
    entries = [
        {"id": i, "entry_type": "mortgage_payment", "mortgage_id": "m", "entry_date": f"{ym}-01", "period_month": ym, "ending_balance": bal}
        for i, (ym, bal) in enumerate((("2020-03", 205000.0), ("2020-09", 204000.0)))
    ]
    base = {"id": "m", "principal_balance": 190000.0, "interest_rate_pct": 3.0, "monthly_pi": 900.0, "balance_as_of": "2026-01-31"}
    for extra in ({"maturity_date": "2051-01-01"}, {"origination_date": "2021-01-15"}):
        hist, start, _ = reconstruct_mortgage_balance_history(
            {**base, **extra}, entries, months=["2020-02", "2020-03", "2020-09"], property_start_month="2020-03"
        )
        assert hist == {"2020-02": 0.0, "2020-03": 205000.0, "2020-09": 204000.0}
        assert start == "2020-03"


def _ibkr_csv(year: int, *, trades: str = "", deposits: str = "") -> str:
    return (
        "Statement,Header,Field Name,Field Value\n"
        "Statement,Data,BrokerName,Interactive Brokers LLC\n"
        f'Statement,Data,Period,"January 1, {year} - December 31, {year}"\n'
        "Account Information,Header,Field Name,Field Value\n"
        "Account Information,Data,Account,U7654321\n"
        "Account Information,Data,Base Currency,USD\n"
        "Net Asset Value,Header,Asset Class,Prior Total,Current Long,Current Short,Current Total,Change\n"
        "Net Asset Value,Data,Cash,0,3000,0,3000,0\n"
        "Net Asset Value,Data,Stock,0,42000,0,42000,0\n"
        "Net Asset Value,Data,Total,0,45000,0,45000,0\n"
        "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Cost Basis,Close Price,Value\n"
        "Open Positions,Data,Summary,Stocks,USD,VOO,100,40000,420,42000\n"
        "Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee\n"
        f"{trades}"
        "Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount\n"
        f"{deposits}"
    )


def test_old_ibkr_statements_never_reach_live_net_worth(ledger_repo: LedgerRepository, tmp_path: Path) -> None:
    """Consecutive years-old statements for an unknown account only feed history; a recent one still goes live."""
    _seed_basic_fx(ledger_repo)
    this_year = datetime.now(UTC).year
    for year in (this_year - 5, this_year - 4):
        path = tmp_path / f"ibkr_{year}.csv"
        path.write_text(_ibkr_csv(year), encoding="utf-8")
        with ledger_repo.immediate_transaction() as conn:
            res = parse_ibkr_activity_csv(path, ledger_repo, document_id=None, conn=conn)
        assert res is not None and res[1]["historical_only"] is True
        assert compute_net_worth_summary(ledger_repo)["totals"]["total_usd"] == pytest.approx(0.0)
    assert len(ledger_repo.list_account_balance_history()) == 2

    recent = tmp_path / "ibkr_recent.csv"
    recent.write_text(_ibkr_csv(this_year - 1), encoding="utf-8")
    with ledger_repo.immediate_transaction() as conn:
        res = parse_ibkr_activity_csv(recent, ledger_repo, document_id=None, conn=conn)
    assert res is not None and res[1]["historical_only"] is False
    assert compute_net_worth_summary(ledger_repo)["totals"]["total_usd"] == pytest.approx(45000.0)


def test_ibkr_csv_orders_executions_and_repeated_rows(ledger_repo: LedgerRepository, tmp_path: Path) -> None:
    """Executions itemizing an order are skipped, true repeats are kept, and re-importing adds nothing."""
    order = 'Trades,Data,Order,Stocks,USD,VOO,"2020-03-02, 10:00:00",10,400,-4000,-1\n'
    fills = (
        'Trades,Data,Trade,Stocks,USD,VOO,"2020-03-02, 10:00:00",5,400,-2000,-0.5\n'
        'Trades,Data,Trade,Stocks,USD,VOO,"2020-03-02, 10:00:00",5,400,-2000,-0.5\n'
    )
    deposit = "Deposits & Withdrawals,Data,USD,2020-02-03,Electronic Fund Transfer,1000\n"
    path = tmp_path / "ibkr.csv"
    path.write_text(_ibkr_csv(2020, trades=order + fills, deposits=deposit * 2), encoding="utf-8")
    for _ in range(2):
        with ledger_repo.immediate_transaction() as conn:
            assert parse_ibkr_activity_csv(path, ledger_repo, document_id=None, conn=conn) is not None
        txs = ledger_repo.list_transactions()
        assert [t["quantity"] for t in txs if t["tx_type"] == "buy"] == [10.0]
        assert [t["amount_local"] for t in txs if t["tx_type"] == "deposit"] == [1000.0, 1000.0]


def test_ibkr_csv_with_only_execution_rows_keeps_every_fill(ledger_repo: LedgerRepository, tmp_path: Path) -> None:
    fill = 'Trades,Data,Trade,Stocks,USD,VOO,"2020-03-02, 10:00:00",5,400,-2000,-0.5\n'
    path = tmp_path / "ibkr_exec.csv"
    path.write_text(_ibkr_csv(2020, trades=fill * 2), encoding="utf-8")
    with ledger_repo.immediate_transaction() as conn:
        assert parse_ibkr_activity_csv(path, ledger_repo, document_id=None, conn=conn) is not None
    assert [t["quantity"] for t in ledger_repo.list_transactions() if t["tx_type"] == "buy"] == [5.0, 5.0]


def _rh_transactions(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parsed, _ = _normalize_robinhood_payloads(
        raw_accounts={"data": [{"account_number": "RH001", "cash": 0.0}]},
        raw_portfolios=[],
        raw_balances=None,
        raw_equity_positions=[],
        raw_crypto_positions=[],
        raw_option_positions=[],
        raw_equity_lots=[],
        raw_crypto_lots=[],
        raw_orders=[{"account_number": "RH001", "state": "filled", **o} for o in orders],
        raw_bank_accounts=None,
        raw_bank_transactions=[],
        raw_credit_accounts=None,
        raw_credit_transactions=[],
    )
    return list(parsed["transactions"])


def test_robinhood_option_orders_are_not_stored_as_underlying_shares() -> None:
    """Contracts keep an option ticker so trade replay never adds them to the underlying's shares."""
    txs = _rh_transactions(
        [
            {"id": "o1", "_source_tool": "get_option_orders", "chain_symbol": "AAPL", "option_type": "call",
             "strike_price": 200, "expiration_date": "2026-01-16", "side": "sell", "quantity": 5, "premium": 900, "date": "2025-12-01"},
            {"id": "e1", "_source_tool": "get_equity_orders", "symbol": "AAPL", "side": "buy", "quantity": 5, "price": 180, "date": "2025-12-01"},
        ]
    )
    by_id = {t["external_tx_id"]: t for t in txs}
    assert by_id["robinhood_o1"]["normalized_ticker"] == "OPT:AAPL:2026-01-16:C:200"
    assert by_id["robinhood_e1"]["normalized_ticker"] == "AAPL"


def test_robinhood_pnl_rows_only_fill_gaps_left_by_orders() -> None:
    """A realized-P&L row repeating a filled order is dropped; one with no matching order is kept."""
    txs = _rh_transactions(
        [
            {"id": "pnl1", "_source_tool": "get_pnl_trade_history", "symbol": "VTI", "side": "sell", "quantity": 3, "price": 250, "date": "2025-06-01"},
            {"id": "pnl2", "_source_tool": "get_pnl_trade_history", "symbol": "VTI", "quantity": 3, "price": 250, "date": "2025-06-01"},
            {"id": "pnl3", "_source_tool": "get_pnl_trade_history", "symbol": "VTI", "side": "sell", "quantity": 1, "price": 200, "date": "2022-06-01"},
            {"id": "pnl4", "_source_tool": "get_pnl_trade_history", "symbol": "BTC", "side": "sell", "quantity": 1, "price": 9, "date": "2025-07-01"},
            {"id": "ord8", "_source_tool": "get_crypto_orders", "currency_pair": "BTC-USD", "side": "sell", "quantity": 1, "price": 9, "date": "2025-07-01"},
            {"id": "ord9", "_source_tool": "get_equity_orders", "symbol": "VTI", "side": "sell", "quantity": 3, "price": 250, "date": "2025-06-01"},
        ]
    )
    assert {t["external_tx_id"] for t in txs} == {"robinhood_ord8", "robinhood_ord9", "robinhood_pnl3"}


def test_robinhood_undated_activity_rows_are_skipped_not_stamped_with_sync_date() -> None:
    """P&L rows without a usable date are dropped instead of being re-imported as today's trades on every sync."""
    parsed, warns = _normalize_robinhood_payloads(
        raw_accounts={"data": [{"account_number": "RH001", "cash": 0.0}]},
        raw_portfolios=[],
        raw_balances=None,
        raw_equity_positions=[],
        raw_crypto_positions=[],
        raw_option_positions=[],
        raw_equity_lots=[],
        raw_crypto_lots=[],
        raw_orders=[
            {"account_number": "RH001", "state": "filled", **o}
            for o in (
                {"_source_tool": "get_pnl_trade_history", "symbol": "VOO", "side": "sell", "quantity": 0.6, "price": 500},
                {"_source_tool": "get_pnl_trade_history", "symbol": "GME", "side": "sell", "quantity": 1, "price": 9, "date": "soon"},
                {"_source_tool": "get_pnl_trade_history", "symbol": "BAC", "side": "sell", "quantity": 1, "price": 9, "date": "1970-01-01"},
                {"_source_tool": "get_pnl_trade_history", "symbol": "MSFT", "side": "sell", "quantity": 1, "price": 9, "date": "2099-01-01"},
                {"id": "dated", "_source_tool": "get_pnl_trade_history", "symbol": "AMZN", "side": "sell", "quantity": 1,
                 "price": 5, "date": "20240923"},
            )
        ],
        raw_bank_accounts=None,
        raw_bank_transactions=[{"account_id": "bank_1", "amount": -5.0, "description": "Coffee"}],
        raw_credit_accounts=None,
        raw_credit_transactions=[{"card_id": "cc_1", "amount": 12.0, "description": "Snack"}],
    )
    txs = list(parsed["transactions"])
    assert [(t["external_tx_id"], t["booking_date"]) for t in txs] == [("robinhood_dated", "2024-09-23")]
    assert any(
        "Skipped 6 Robinhood order/activity row(s)" in w
        and "get_pnl_trade_history: 4" in w
        and "get_banking_transactions: 1" in w
        and "get_credit_transactions: 1" in w
        for w in warns
    )


def test_forward_trade_replay_is_skipped_when_unsynced_shares_never_leave(ledger_repo: LedgerRepository) -> None:
    """Position-syncing accounts with no holdings must end near zero shares; trades-only imports keep their replay."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_fw", name="Broker", connector_type="robinhood_mcp")
    make_institution(ledger_repo, inst_id="b_csv", name="CSV Broker", connector_type="manual")
    accts = {
        "acct_moved": "b_fw", "acct_cross": "b_fw", "acct_sold": "b_fw", "acct_dust": "b_fw", "acct_opt": "b_fw",
        "acct_occ": "b_fw", "acct_day": "b_fw", "acct_held": "b_fw", "acct_csv": "b_csv",
    }
    for acct, inst in accts.items():
        make_account(
            ledger_repo, account_id=acct, institution_id=inst, name=acct, account_type="taxable",
            tax_bucket="taxable", balance_local=0.0, balance_as_of="2026-07-15",
        )
    ledger_repo.upsert_security_prices_bulk(
        [
            ("VOO", "2026-01-01", 500.0, None, "USD", "test"),
            ("OPT:AAPL:2026-02-20:C:200", "2026-01-01", 900.0, None, "USD", "test"),
            ("AAPL260220C00200000", "2026-01-01", 900.0, None, "USD", "test"),
        ]
    )
    # acct_moved: shares bought, then moved to another broker without any recorded outflow
    _put_tx(ledger_repo, "acct_moved", "m_buy", "2026-01-10", -50000.0, "buy", normalized_ticker="VOO", quantity=100.0)
    # acct_cross: cross-day sell (missing prior buy) then later buy — step-clamped replay emits 100 VOO, so skip
    _put_tx(ledger_repo, "acct_cross", "x_sell", "2026-01-10", 50000.0, "sell", normalized_ticker="VOO", quantity=100.0)
    _put_tx(ledger_repo, "acct_cross", "x_buy", "2026-05-10", -50000.0, "buy", normalized_ticker="VOO", quantity=100.0)
    # acct_sold: bought and later sold, so the replay ends flat and stays trustworthy
    _put_tx(ledger_repo, "acct_sold", "s_buy", "2026-01-10", -1000.0, "buy", normalized_ticker="VOO", quantity=2.0)
    _put_tx(ledger_repo, "acct_sold", "s_sell", "2026-05-10", 1000.0, "sell", normalized_ticker="VOO", quantity=2.0)
    # acct_dust: a residue worth exactly the $1,000 tolerance is not treated as missing outflows
    _put_tx(ledger_repo, "acct_dust", "d_buy", "2026-01-10", -1000.0, "buy", normalized_ticker="VOO", quantity=2.0)
    # acct_opt: an option contract that expired without a closing trade is ignored by the check
    _put_tx(ledger_repo, "acct_opt", "o_buy", "2026-01-10", -9000.0, "buy", normalized_ticker="OPT:AAPL:2026-02-20:C:200", quantity=10.0)
    _put_tx(ledger_repo, "acct_occ", "occ_buy", "2026-01-10", -9000.0, "buy", normalized_ticker="AAPL260220C00200000", quantity=10.0)
    # acct_day: a day trade stored sell-first (newest-first order lists) nets to zero shares
    _put_tx(ledger_repo, "acct_day", "day_sell", "2026-02-10", 5000.0, "sell", normalized_ticker="VOO", quantity=10.0)
    _put_tx(ledger_repo, "acct_day", "day_buy", "2026-02-10", -5000.0, "buy", normalized_ticker="VOO", quantity=10.0)
    # acct_held: synced holdings exist, so its backward replay is never second-guessed
    _put_holding(ledger_repo, "acct_held", "2026-07-15", 100.0, 500.0)
    _put_tx(ledger_repo, "acct_held", "h_buy", "2026-01-10", -50000.0, "buy", normalized_ticker="VOO", quantity=100.0)
    # acct_csv: a trades-only import may really still hold the shares
    _put_tx(ledger_repo, "acct_csv", "c_buy", "2026-01-10", -50000.0, "buy", normalized_ticker="VOO", quantity=100.0)

    rep = rebuild_net_worth_history(ledger_repo, start_date="2026-01-01", today="2026-08-01")
    by_acct = json.loads(_snaps(ledger_repo)["2026-03-31"]["coverage_json"])["broker_values_by_account_usd"]
    assert "acct_moved" not in by_acct
    assert "acct_cross" not in by_acct
    assert by_acct["acct_sold"] == pytest.approx(1000.0)
    assert by_acct["acct_dust"] == pytest.approx(1000.0)
    assert by_acct["acct_day"] == pytest.approx(0.0)
    assert not any("'acct_day'" in w for w in rep["warnings"])
    assert "acct_opt" in by_acct
    assert "acct_occ" in by_acct
    assert by_acct["acct_held"] == pytest.approx(50000.0)
    assert by_acct["acct_csv"] == pytest.approx(50000.0)
    skipped = {a for a in accts if any(f"'{a}'" in w and "trade replay still holds" in w for w in rep["warnings"])}
    assert skipped == {"acct_moved", "acct_cross"}


def test_forward_replay_uses_latest_target_date_when_balance_as_of_is_stale(ledger_repo: LedgerRepository) -> None:
    """An unclosed position worth <= $1,000 at a stale `bal_as_of` is still skipped once it grows past $1,000."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_stale", name="Broker", connector_type="robinhood_mcp")
    make_account(
        ledger_repo, account_id="acct_stale", institution_id="b_stale", name="Stale", account_type="taxable",
        tax_bucket="taxable", balance_local=0.0, balance_as_of="2026-01-31",
    )
    ledger_repo.upsert_security_prices_bulk(
        [
            ("GROW", "2026-01-01", 450.0, None, "USD", "test"),
            ("GROW", "2026-06-01", 2500.0, None, "USD", "test"),
        ]
    )
    _put_tx(ledger_repo, "acct_stale", "st_buy", "2026-01-10", -900.0, "buy", normalized_ticker="GROW", quantity=2.0)

    rep = rebuild_net_worth_history(ledger_repo, start_date="2026-01-01", today="2026-08-01")
    assert "2026-06-30" not in _snaps(ledger_repo)
    assert any("'acct_stale'" in w and "trade replay still holds" in w for w in rep["warnings"])


def test_backward_replay_same_day_buy_and_sell_undoes_sell_before_buy(ledger_repo: LedgerRepository) -> None:
    """Backward replay from a holdings snapshot unrolls same-day sells before buys without clamping mid-day."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_bk", name="Broker", connector_type="robinhood_mcp")
    make_account(
        ledger_repo, account_id="acct_bk", institution_id="b_bk", name="Back", account_type="taxable",
        tax_bucket="taxable", balance_local=0.0, balance_as_of="2026-07-15",
    )
    ledger_repo.upsert_security_prices_bulk([("VOO", "2026-01-01", 500.0, None, "USD", "test")])
    _put_holding(ledger_repo, "acct_bk", "2026-07-15", 1.0, 500.0)
    # Earlier buy anchors earliest_t3 before 2026-01-31; same-day pair stored sell-first must undo sell (+10) before buy (-10)
    _put_tx(ledger_repo, "acct_bk", "bk_open", "2026-01-10", -500.0, "buy", normalized_ticker="VOO", quantity=1.0)
    _put_tx(ledger_repo, "acct_bk", "bk_sell", "2026-02-10", 5000.0, "sell", normalized_ticker="VOO", quantity=10.0)
    _put_tx(ledger_repo, "acct_bk", "bk_buy", "2026-02-10", -5000.0, "buy", normalized_ticker="VOO", quantity=10.0)

    rep = rebuild_net_worth_history(ledger_repo, start_date="2026-01-01", today="2026-08-01")
    by_acct = json.loads(_snaps(ledger_repo)["2026-01-31"]["coverage_json"])["broker_values_by_account_usd"]
    assert by_acct["acct_bk"] == pytest.approx(500.0)
    assert not any("'acct_bk'" in w for w in rep["warnings"])


def test_robinhood_activity_date_falls_back_past_an_invalid_first_field() -> None:
    """A junk `executed_at` must not hide a valid `date`, and `created_at`/`date` take priority over `updated_at`."""
    txs = _rh_transactions(
        [
            {"id": "e1", "_source_tool": "get_equity_orders", "symbol": "VOO", "side": "buy", "quantity": 1,
             "price": 500, "executed_at": "N/A", "date": "2025-03-04T15:00:00Z"},
            {"id": "e2", "_source_tool": "get_pnl_trade_history", "symbol": "VOO", "side": "sell", "quantity": 1,
             "price": 500, "executed_at": "1970-01-01", "updated_at": "2026-12-31T00:00:00Z",
             "created_at": "2024-06-15T12:00:00Z", "date": "2024-06-16"},
            {"id": "e3", "_source_tool": "get_pnl_trade_history", "symbol": "VOO", "side": "sell", "quantity": 1,
             "price": 500, "executed_at": "1970-01-01", "updated_at": "2026-12-31T00:00:00Z"},
        ]
    )
    assert [(t["external_tx_id"], t["booking_date"]) for t in txs] == [
        ("robinhood_e1", "2025-03-04"),
        ("robinhood_e2", "2024-06-15"),
        ("robinhood_e3", "2026-12-31"),
    ]


@pytest.mark.asyncio
async def test_history_fx_covers_sold_properties_and_checkpoint_currencies(ledger_repo: LedgerRepository) -> None:
    """Every currency the rebuild converts is fetched, and one with no rate at all is reported."""
    _seed_basic_fx(ledger_repo)
    make_institution(ledger_repo, inst_id="b_fx", name="Broker", connector_type="manual")
    make_account(ledger_repo, account_id="acct_fx", institution_id="b_fx", name="FX", account_type="taxable", tax_bucket="taxable", balance_local=0.0)
    ledger_repo.upsert_property(
        {
            "id": "prop_gbp", "name": "Demo Flat", "property_role": "primary_residence", "currency": "GBP", "country": "GB",
            "estimated_value": 100000.0, "acquired_date": "2023-01-01", "disposed_date": "2024-01-15", "active": False,
        }
    )
    ledger_repo.upsert_account_balance_history(
        {"account_id": "acct_fx", "as_of_date": "2023-06-30", "currency": "CHF", "total_local": 10.0, "source": "manual_checkpoint"}
    )
    rep = rebuild_net_worth_history(ledger_repo, start_date="2023-01-01", today="2024-02-15")
    assert any("CHF" in w and "GBP" in w for w in rep["warnings"])

    pairs: list[str] = []

    def _fx(pair: str, _start: str) -> list[tuple[str, float]]:
        pairs.append(pair)
        return [("2022-12-01", 1.25)]

    await MarketDataConnector(fx_history_fetcher=_fx).sync_historical_prices(ledger_repo, start_date="2023-01-01")
    assert {"GBPUSD=X", "CHFUSD=X"} <= set(pairs)
    rep2 = rebuild_net_worth_history(ledger_repo, start_date="2023-01-01", today="2024-02-15")
    assert not any("GBP" in w for w in rep2["warnings"])
    assert _snaps(ledger_repo)["2023-06-30"]["primary_residence_net_usd"] == pytest.approx(125000.0)


def test_scheduled_sale_date_takes_effect_in_every_engine_at_once(ledger_repo: LedgerRepository) -> None:
    """Once a future `disposed_date` passes, the property leaves active listings and joins sold ones together."""
    today = datetime.now(UTC).date()
    for pid, disposed in (("prop_past", today), ("prop_future", today + timedelta(days=30))):
        ledger_repo.upsert_property(
            {
                "id": pid, "name": pid, "property_role": "primary_residence", "currency": "USD", "country": "US",
                "estimated_value": 1000.0, "disposed_date": disposed.isoformat(), "active": True,
            }
        )
    assert [p["id"] for p in ledger_repo.list_properties_with_mortgages()] == ["prop_future"]
    assert [p["id"] for p in ledger_repo.list_sold_properties()] == ["prop_past"]
    assert compute_net_worth_summary(ledger_repo)["totals"]["total_usd"] == pytest.approx(1000.0)


def test_rebuild_history_splits_brokers_and_retirement_for_mixed_institution(ledger_repo: LedgerRepository) -> None:
    """Reconstructed monthly snapshots split brokers_usd vs retirement_usd per account while keeping both in same-store coverage."""
    ledger_repo.upsert_fx_rate("2024-01-31", "EUR", "USD", 1.10, "test")
    ledger_repo.upsert_institution({"id": "ibkr", "name": "IBKR", "connector_type": "ibkr_flex", "country_group": "US"})
    ledger_repo.upsert_account(
        {"id": "ibkr_tax", "institution_id": "ibkr", "name": "IBKR Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 50000.0}
    )
    ledger_repo.upsert_account(
        {"id": "ibkr_ira", "institution_id": "ibkr", "name": "IBKR Roth IRA", "account_type": "roth_ira", "tax_bucket": "tax_free", "currency": "USD", "balance_local": 30000.0}
    )
    ledger_repo.upsert_account_balance_history(
        {"account_id": "ibkr_tax", "as_of_date": "2024-01-31", "currency": "USD", "cash_balance_local": 40000.0, "holdings_value_local": 0.0, "total_value_local": 40000.0, "source": "manual_checkpoint"}
    )
    ledger_repo.upsert_account_balance_history(
        {"account_id": "ibkr_ira", "as_of_date": "2024-01-31", "currency": "USD", "cash_balance_local": 25000.0, "holdings_value_local": 0.0, "total_value_local": 25000.0, "source": "manual_checkpoint"}
    )

    rebuild_net_worth_history(ledger_repo, start_date="2024-01-01", today="2024-02-15")
    snap = _snaps(ledger_repo)["2024-01-31"]
    assert snap["brokers_usd"] == pytest.approx(40000.0)
    assert snap["retirement_usd"] == pytest.approx(25000.0)
    assert snap["total_usd"] == pytest.approx(65000.0)
    cov = json.loads(snap["coverage_json"])
    assert cov["broker_values_by_account_usd"]["ibkr_tax"] == pytest.approx(40000.0)
    assert cov["broker_values_by_account_usd"]["ibkr_ira"] == pytest.approx(25000.0)
    assert cov["broker_coverage_pct"] == pytest.approx(100.0)


def test_recorded_pre_split_snapshots_are_split_from_per_account_map(ledger_repo: LedgerRepository) -> None:
    """Rows recorded before schema v8 (or before a reclassification) split by account instead of showing $0 Retirement."""
    ledger_repo.upsert_fx_rate("2024-01-31", "EUR", "USD", 1.10, "test")
    ledger_repo.upsert_institution({"id": "ibkr", "name": "IBKR", "connector_type": "ibkr_flex", "country_group": "US"})
    for aid, acct_type, bucket, value in (
        ("tax", "taxable", "taxable", 50000.0),
        ("ira", "roth_ira", "tax_free", 30000.0),
    ):
        ledger_repo.upsert_account(
            {"id": aid, "institution_id": "ibkr", "name": aid, "account_type": acct_type, "tax_bucket": bucket, "currency": "USD", "balance_local": value}
        )

    def record(dt: str, brokers: float, retirement: float, values: dict[str, float] | None) -> None:
        cov = None if values is None else json.dumps({"coverage_pct": 100.0, "broker_values_by_account_usd": values})
        ledger_repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt,
                "fx_usd_per_eur": 1.10,
                "brokers_usd": brokers,
                "retirement_usd": retirement,
                "total_usd": brokers + retirement,
                "total_eur": round((brokers + retirement) / 1.10, 2),
                "source": "computed",
                "coverage_json": cov,
            }
        )

    record("2024-01-10", 80000.0, 0.0, {"tax": 50000.0, "ira": 30000.0})  # recorded by a v7 build
    record("2024-01-11", 80000.0, 0.0, None)  # no per-account detail: cannot be split
    record("2024-01-12", 50000.0, 30000.0, {"tax": 50000.0, "gone": 30000.0})  # account since deleted: keep as recorded
    record("2024-01-13", 80000.0, 0.0, {"tax": 50000.0})  # map does not reconcile with the row: keep as recorded

    history = {h["as_of_date"]: h for h in compute_net_worth_summary(ledger_repo)["history"]}
    assert (history["2024-01-10"]["brokers_usd"], history["2024-01-10"]["retirement_usd"]) == (50000.0, 30000.0)
    assert history["2024-01-10"]["total_usd"] == pytest.approx(80000.0)
    assert "investments_split_unverified" not in history["2024-01-10"]["coverage"]
    assert (history["2024-01-11"]["brokers_usd"], history["2024-01-11"]["retirement_usd"]) == (80000.0, 0.0)
    assert (history["2024-01-12"]["brokers_usd"], history["2024-01-12"]["retirement_usd"]) == (50000.0, 30000.0)
    assert "investments_split_unverified" not in history["2024-01-12"]["coverage"]
    assert (history["2024-01-13"]["brokers_usd"], history["2024-01-13"]["retirement_usd"]) == (80000.0, 0.0)
    assert history["2024-01-13"]["coverage"].get("investments_split_unverified") is True

    # Deactivating an account must not move its past value, but reclassifying one moves its whole history.
    ledger_repo.upsert_account(
        {"id": "tax", "institution_id": "ibkr", "name": "tax", "account_type": "traditional_ira", "tax_bucket": "tax_deferred", "currency": "USD", "balance_local": 50000.0}
    )
    with ledger_repo.connect() as conn:
        conn.execute("UPDATE accounts SET active = 0 WHERE id = 'ira'")
    history = {h["as_of_date"]: h for h in compute_net_worth_summary(ledger_repo)["history"]}
    assert (history["2024-01-10"]["brokers_usd"], history["2024-01-10"]["retirement_usd"]) == (0.0, 80000.0)
