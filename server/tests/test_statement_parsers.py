"""Offline tests for OFX/QFX and Brokerage/Bank CSV statement parsers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest import mock

from hypothesis import given, settings, strategies as st
import pytest

from factories import build_minimal_pdf

from financial_planner.connectors.gdrive_statements import ingest_document_manifest
from financial_planner.connectors.statement_parsers.broker_csv_ofx import (
    mask_account_identifier,
    normalize_date_str,
    parse_number,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.spending import analyze_spending


SAMPLE_OFX_INVESTMENT_SGML = """OFXHEADER:100
DATA:OFXSGML
VERSION:102
SECURITY:NONE
ENCODING:USASCII

<OFX>
  <INVSTMTMSGSRSV1>
    <INVSTMTTRNRS>
      <INVSTMTRS>
        <DTASOF>20261120120000
        <CURDEF>USD
        <INVACCTFROM>
          <BROKERID>broker.example
          <ACCTID>555001234
        </INVACCTFROM>
        <INVTRANLIST>
          <BUYSTOCK>
            <INVBUY>
              <INVTRAN>
                <FITID>FIT_BUY_001
                <DTTRADE>20261110120000
                <MEMO>Buy VTI shares
              </INVTRAN>
              <SECID><UNIQUEID>922908769<UNIQUEIDTYPE>CUSIP</SECID>
              <UNITS>10
              <UNITPRICE>280.00
              <TOTAL>-2800.00
            </INVBUY>
          </BUYSTOCK>
          <INCOME>
            <INVTRAN>
              <FITID>FIT_DIV_001
              <DTTRADE>20261115120000
              <MEMO>Quarterly Dividend
            </INVTRAN>
            <SECID><UNIQUEID>922908769<UNIQUEIDTYPE>CUSIP</SECID>
            <TOTAL>64.50
          </INCOME>
        </INVTRANLIST>
        <INVPOSLIST>
          <POSSTOCK>
            <INVPOS>
              <SECID><UNIQUEID>922908769<UNIQUEIDTYPE>CUSIP</SECID>
              <UNITS>50
              <UNITPRICE>290.00
              <MKTVAL>14500.00
              <DTPRICEASOF>20261120120000
            </INVPOS>
          </POSSTOCK>
        </INVPOSLIST>
        <INVBAL>
          <AVAILCASH>1250.75
        </INVBAL>
      </INVSTMTRS>
    </INVSTMTTRNRS>
  </INVSTMTMSGSRSV1>
  <SECLISTMSGSRSV1>
    <SECLIST>
      <STOCKINFO>
        <SECINFO>
          <SECID><UNIQUEID>922908769<UNIQUEIDTYPE>CUSIP</SECID>
          <SECNAME>Vanguard Total Stock Market ETF
          <TICKER>VTI
        </SECINFO>
      </STOCKINFO>
    </SECLIST>
  </SECLISTMSGSRSV1>
</OFX>
"""


SAMPLE_OFX_CARD_XML = """<?xml version="1.0" encoding="UTF-8"?>
<OFX>
  <CREDITCARDMSGSRSV1>
    <CCSTMTTRNRS>
      <CCSTMTRS>
        <CURDEF>EUR</CURDEF>
        <CCACCTFROM><ACCTID>44449876</ACCTID></CCACCTFROM>
        <BANKTRANLIST>
          <STMTTRN>
            <TRNTYPE>DEBIT</TRNTYPE>
            <DTPOSTED>20261118</DTPOSTED>
            <TRNAMT>-84.20</TRNAMT>
            <FITID>CC_TX_01</FITID>
            <NAME>Demo Grocer</NAME>
            <MEMO>Weekly groceries</MEMO>
          </STMTTRN>
        </BANKTRANLIST>
        <LEDGERBAL><BALAMT>-420.50</BALAMT><DTASOF>20261120</DTASOF></LEDGERBAL>
      </CCSTMTRS>
    </CCSTMTTRNRS>
  </CREDITCARDMSGSRSV1>
</OFX>
"""


def test_ofx_investment_and_credit_card_statements_parse_atomically(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ofx.db")
    repo.upsert_fx_rate("2026-11-20", "EUR", "USD", 1.10, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    inv_file = imports / "broker_export.qfx"
    inv_file.write_text(SAMPLE_OFX_INVESTMENT_SGML, encoding="utf-8")
    cc_file = imports / "eu_card.ofx"
    cc_file.write_text(SAMPLE_OFX_CARD_XML, encoding="utf-8")

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(inv_file), "filename": inv_file.name, "parser_hint": "broker_csv_ofx"},
            {"local_path": str(cc_file), "filename": cc_file.name, "parser_hint": "bank_csv_ofx"},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 2
    assert res["errors"] == []

    holdings = repo.list_latest_holdings()
    assert len(holdings) == 1
    assert holdings[0]["normalized_ticker"] == "VTI"
    assert holdings[0]["asset_category"] == "US Equity"
    assert holdings[0]["quantity"] == 50.0
    assert holdings[0]["market_value_usd"] == 14500.0

    accounts = {a["id"]: a for a in repo.list_accounts()}
    assert accounts["ofx_inv_1234"]["balance_local"] == 1250.75
    assert accounts["ofx_credit_card_9876"]["account_type"] == "credit_card"
    assert accounts["ofx_credit_card_9876"]["balance_local"] == -420.50

    txs = repo.list_transactions()
    assert len(txs) == 3
    tx_types = {t["tx_type"] for t in txs}
    assert {"buy", "dividend", "spend"} <= tx_types


def test_broker_csv_profiles_trowe_vanguard_and_clicktrade_eu(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "csv.db")
    repo.upsert_fx_rate("2026-11-20", "EUR", "USD", 1.15, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. T. Rowe Price CSV with 2-line preamble banner
    trowe = imports / "t_rowe_price_401k.csv"
    trowe.write_text(
        "Exported from Retirement Portal\nAs of 11/20/2026\n\n"
        "Fund Name,Ticker,Shares,Share Price,Balance\n"
        "Blue Chip Growth,TRBCX,120.50,$185.00,\"$22,292.50\"\n",
        encoding="utf-8",
    )

    # 2. Vanguard CSV (long account number masked to last 4 digits)
    vanguard = imports / "vanguard_positions.csv"
    vanguard.write_text(
        "Account Number,Investment Name,Symbol,Shares,Share Price,Total Value\n"
        "88776655,Vanguard 500 Index,VFIAX,40.0,510.00,20400.00\n",
        encoding="utf-8",
    )

    # 3. ClickTrade EU semicolon CSV with Spanish headers & European number format (1.234,56)
    clicktrade = imports / "clicktrade_cartera.csv"
    clicktrade.write_text(
        "Símbolo;Nombre;Cantidad;Precio;Valor de mercado;Divisa\n"
        "BME:ANA;Acciona SA;25;120,50;3.012,50;EUR\n",
        encoding="utf-8",
    )

    # 4. Binary .xlsx with broker_csv_ofx hint MUST go to needs_review (not crash CSV reader)
    xlsx = imports / "workbook.xlsx"
    xlsx.write_bytes(b"PK\x03\x04\x14\x00binary-zip-content")

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(trowe), "filename": trowe.name, "account_id": "trowe_401k"},
            {"local_path": str(vanguard), "filename": vanguard.name},
            {"local_path": str(clicktrade), "filename": clicktrade.name, "account_id": "clicktrade_eu"},
            {"local_path": str(xlsx), "filename": xlsx.name, "parser_hint": "broker_csv_ofx"},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 3
    assert res["needs_review_count"] == 1
    assert res["errors"] == []

    by_ticker = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert set(by_ticker.keys()) == {"TRBCX", "VFIAX", "ANA.MC"}
    assert by_ticker["TRBCX"]["asset_category"] == "Growth"
    assert by_ticker["VFIAX"]["asset_category"] == "S&P 500"
    assert by_ticker["ANA.MC"]["asset_category"] == "European Equity"
    assert by_ticker["TRBCX"]["market_value_usd"] == 22292.50
    assert by_ticker["VFIAX"]["account_id"] == "vanguard_6655"  # Masked!
    assert by_ticker["ANA.MC"]["currency"] == "EUR"
    assert by_ticker["ANA.MC"]["market_value_local"] == 3012.50
    assert abs(by_ticker["ANA.MC"]["market_value_usd"] - round(3012.50 * 1.15, 2)) < 0.02


def test_parse_number_us_thousands_eu_decimals_and_masking_regressions(tmp_path: Path) -> None:
    # B2 regression: US whole-dollar amounts MUST NOT be divided by 1,000!
    assert parse_number("$10,000") == 10000.0
    assert parse_number("$250,000") == 250000.0
    assert parse_number("1,234") == 1234.0
    assert parse_number("1,500") == 1500.0
    assert parse_number("1,234.56") == 1234.56
    assert parse_number("1.234,56") == 1234.56
    assert parse_number("120,50") == 120.5
    assert parse_number("1,234", eu_locale=True) == 1.234
    # Accounting parentheses with leading/trailing currency symbols + EU mortgage decimals
    assert parse_number("($450.00)") == -450.0
    assert parse_number("$(1,200.00)") == -1200.0
    assert parse_number("(165.000,00 €)") == -165000.0
    assert parse_number("165.000,00 €") == 165000.0
    assert parse_number("$1250.50") == 1250.50

    # S10 regressions: masking hyphenated/alphanumeric/IBAN accounts + EU DD/MM/YYYY dates
    assert mask_account_identifier("1234-5678", prefix="broker") == "broker_5678"
    assert mask_account_identifier("U12345678", prefix="ibkr") == "ibkr_5678"
    assert mask_account_identifier("ES91 2100 0418 4502 0005 1332", prefix="es") == "es_1332"
    assert normalize_date_str("05/11/2026", day_first=True) == "2026-11-05"
    assert normalize_date_str("05/11/2026", day_first=False) == "2026-05-11"

    # Duplicate tickers in one TSV file aggregate instead of overwriting, and PNG goes to needs_review
    repo = LedgerRepository(tmp_path / "tsv.db")
    imports = tmp_path / "imports"
    imports.mkdir()

    tsv = imports / "lots.tsv"
    tsv.write_text(
        "Symbol\tShares\tPrice\tMarket Value\tCost Basis\n"
        "VOO\t10\t500\t$5,000\t$4,000\n"
        "VOO\t20\t500\t$10,000\t$8,500\n",
        encoding="utf-8",
    )
    png = imports / "screenshot.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake")

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(tsv), "filename": tsv.name, "account_id": "lot_acct"},
            {"local_path": str(png), "filename": png.name, "parser_hint": "broker_csv_ofx"},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 1
    assert res["needs_review_count"] == 1
    holdings = repo.list_latest_holdings()
    assert len(holdings) == 1
    assert holdings[0]["quantity"] == 30.0
    assert holdings[0]["market_value_usd"] == 15000.0
    assert holdings[0]["cost_basis_local"] == 12500.0


def test_schwab_positions_and_transactions_csv_parse_with_cash_and_zero_spend_pollution(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "schwab.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # Strictly synthetic Schwab Positions CSV matching Schwab web export headers + banner
    pos_csv = imports / "Demo_Trust-Positions-2026-12-05.csv"
    pos_csv.write_text(
        '"Positions for account Demo Trust ...912 as of 03:13 PM ET, 2026/12/05"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Price Chng $ (Price Change $)","Price Chng % (Price Change %)","Mkt Val (Market Value)","Gain % (Gain/Loss %)","Gain $ (Gain/Loss $)","Day Chng $ (Day Change $)","Day Chng % (Day Change %)","Cost Basis","Ratings","Reinvest?","Reinvest Capital Gains?","% of Acct (% of Account)","Cost/Share","Asset Type",\n'
        '"VOO","VANGUARD S&P 500 ETF","100","500.00","-2.00","-0.40%","$50,000.00","25.00%","$10,000.00","-$200.00","-0.40%","$40,000.00","--","No","N/A","70.00%","$400.00","ETFs & Closed End Funds",\n'
        '"BND","VANGUARD TOTAL BOND MARKET ETF","200","75.00","0.00","0.00%","$15,000.00","-3.23%","-$500.00","$0.00","0.00%","$15,500.00","--","No","N/A","21.00%","$77.50","Fixed Income",\n'
        '"Cash & Cash Investments","--","--","--","--","--","$1,850.40","--","--","$0.00","0%","--","--","--","--","9.00%","--","Cash and Money Market",\n'
        '"Positions Total","","--","--","--","--","$66,850.40","17.21%","$9,500.00","-$200.00","-0.30%","$55,500.00","--","--","--","--","--","--",\n',
        encoding="utf-8",
    )

    # Strictly synthetic Schwab Transaction History CSV (including "as of" date, Buy, Dividend, Journal, Interest)
    tx_csv = imports / "Demo_Trust_XXX912_Transactions_20261205.csv"
    tx_csv.write_text(
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/04/2026","Cash Dividend","BND","VANGUARD TOTAL BOND MARKET ETF","","","","$52.40"\n'
        '"12/03/2026 as of 12/02/2026","Buy","VOO","VANGUARD S&P 500 ETF","5","$500.00","","-$2,500.00"\n'
        '"12/02/2026","MoneyLink Transfer","","Tfr DEMO BANK, JANE DOE","","","","$2,000.00"\n'
        '"12/01/2026","Journal","","JOURNAL FRM ...111","","","","$500.00"\n'
        '"11/28/2026","Credit Interest","","SCHWAB1 INT 10/29-11/27","","","","$0.12"\n',
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(pos_csv), "filename": pos_csv.name},
            {"local_path": str(tx_csv), "filename": tx_csv.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 2
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts()}
    assert "schwab_demo_trust_912" in accounts
    assert accounts["schwab_demo_trust_912"]["account_type"] == "taxable"
    assert accounts["schwab_demo_trust_912"]["balance_local"] == 1850.40
    assert accounts["schwab_demo_trust_912"]["balance_as_of"] == "2026-12-05"

    by_ticker = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert set(by_ticker.keys()) == {"VOO", "BND"}
    assert by_ticker["VOO"]["account_id"] == "schwab_demo_trust_912"
    assert by_ticker["VOO"]["as_of_date"] == "2026-12-05"
    assert by_ticker["VOO"]["asset_category"] == "S&P 500"
    assert by_ticker["VOO"]["cost_basis_local"] == 40000.0
    assert by_ticker["BND"]["asset_category"] == "US Fixed Income"

    txs = [t for t in repo.list_transactions() if t["account_id"] == "schwab_demo_trust_912"]
    assert len(txs) == 5
    tx_by_date = {t["booking_date"]: t for t in txs}
    assert tx_by_date["2026-12-04"]["tx_type"] == "dividend"
    assert tx_by_date["2026-12-03"]["tx_type"] == "buy"
    assert tx_by_date["2026-12-02"]["tx_type"] == "deposit"
    assert tx_by_date["2026-12-01"]["tx_type"] == "deposit"
    assert tx_by_date["2026-11-28"]["tx_type"] == "interest"

    # Brokerage buys, dividends, and internal journals MUST NOT pollute living spending or income
    spending = analyze_spending(repo, start_date="2026-11-01", end_date="2026-12-31")
    assert spending["summary"]["total_spend_usd"] == 0.0
    assert spending["summary"]["total_income_usd"] == 0.0


def test_schwab_tx_before_earlier_positions_preserves_cash_and_banner_variants(tmp_path: Path) -> None:
    """Transaction CSV ingested before an earlier-dated Positions CSV must NOT block cash balance ingestion."""
    repo = LedgerRepository(tmp_path / "schwab_order.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Alphabetically first Transaction CSV with YYYY/MM/DD from-to banner + Wire Fee + Non-Qualified Div
    tx_first = imports / "A_RothIRA_XXXX777_Transactions.csv"
    tx_first.write_text(
        '"Transactions for account Roth IRA ...777 from 2026/11/01 to 2026/12/05,,,"\n\n'
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/04/2026","Wire Fee","","OUTGOING WIRE FEE","","","","-$25.00"\n'
        '"12/03/2026","Non-Qualified Div","VTI","VANGUARD TOTAL STOCK","","","","$40.00"\n',
        encoding="utf-8",
    )
    # 2. Earlier-dated Positions CSV (e.g. Friday close ingested on Saturday) with real cash balance
    pos_second = imports / "Z_RothIRA_XXXX777_Positions.csv"
    pos_second.write_text(
        '"Positions for account Roth IRA ...777 as of 04:00 PM ET, 2026/12/04,,,"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","50","300.00","$15,000.00","$12,000.00","ETFs & Closed End Funds"\n'
        '"Cash & Cash Investments","--","--","--","$3,456.78","--","Cash and Money Market"\n',
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(tx_first), "filename": tx_first.name},
            {"local_path": str(pos_second), "filename": pos_second.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 2
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts()}
    acct = accounts["schwab_roth_ira_777"]
    assert acct["account_type"] == "roth_ira"
    assert acct["tax_bucket"] == "tax_free"
    assert acct["balance_local"] == 3456.78
    assert acct["balance_as_of"] == "2026-12-04"

    txs = [t for t in repo.list_transactions() if t["account_id"] == "schwab_roth_ira_777"]
    by_dt = {t["booking_date"]: t["tx_type"] for t in txs}
    assert by_dt == {"2026-12-04": "fee", "2026-12-03": "dividend"}


def test_empty_brokerage_tx_and_non_schwab_masked_filenames_do_not_misclassify(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "isolation.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Empty 0-row brokerage transaction CSV must go to needs_review without creating phantom imported_bank account
    empty_tx = imports / "Schwab_Empty_XXX999_Transactions.csv"
    empty_tx.write_text(
        '"Transactions for account Demo Trust ...999 from 12/01/2026 to 12/05/2026"\n\n'
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"Transactions Total","","","","","","","$0.00"\n',
        encoding="utf-8",
    )
    # 2. Non-Schwab Vanguard file with XXX1234 in filename must stay vanguard_csv (not hijacked as schwab_csv)
    van_csv = imports / "Vanguard_XXX1234_Positions.csv"
    van_csv.write_text(
        "Account Number,Investment Name,Symbol,Shares,Share Price,Total Value\n"
        "11221234,Vanguard Total Stock,VTI,20,300.00,6000.00\n",
        encoding="utf-8",
    )
    # 3. Non-Schwab bank CSV with XXX1234 in filename and Transaction Type column must stay bank_csv_ofx
    bank_csv = imports / "DemoBank_XXX1234_Checking.csv"
    bank_csv.write_text(
        "Date,Transaction Type,Description,Amount\n"
        "2026-12-04,DEBIT,Corner Grocer,-42.50\n",
        encoding="utf-8",
    )
    # 4. Placeholder non-bannered Schwab Tx CSV (matching generic Account prefix) upgraded by bannered Roth IRA Positions CSV
    tx_plain = imports / "Account_XXX888_Transactions.csv"
    tx_plain.write_text(
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/02/2026","Buy","VOO","VANGUARD S&P 500 ETF","1","$500.00","","-$500.00"\n',
        encoding="utf-8",
    )
    pos_roth = imports / "Z_Roth_888_Positions.csv"
    pos_roth.write_text(
        '"Positions for account Roth IRA ...888 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VOO","VANGUARD S&P 500 ETF","10","500.00","$5,000.00","$4,500.00","ETFs & Closed End Funds"\n'
        '"Cash & Cash Investments","--","--","--","$250.00","--","Cash and Money Market"\n',
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(empty_tx), "filename": empty_tx.name},
            {"local_path": str(van_csv), "filename": van_csv.name},
            {"local_path": str(bank_csv), "filename": bank_csv.name},
            {"local_path": str(tx_plain), "filename": tx_plain.name, "account_id": "schwab_888"},
            {"local_path": str(pos_roth), "filename": pos_roth.name, "account_id": "schwab_888"},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 4
    assert res["needs_review_count"] == 1
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts()}
    assert "imported_bank" in accounts  # from DemoBank_XXX1234_Checking.csv
    assert "schwab_demo_trust_999" not in accounts  # empty brokerage CSV did NOT create phantom account
    assert "vanguard_1234" in accounts
    assert "schwab_1234" not in accounts
    assert accounts["schwab_888"]["account_type"] == "roth_ira"
    assert accounts["schwab_888"]["tax_bucket"] == "tax_free"
    assert "Roth IRA" in accounts["schwab_888"]["name"]
    assert accounts["schwab_888"]["balance_local"] == 250.0

    bank_txs = [t for t in repo.list_transactions() if t["account_id"] == "imported_bank"]
    assert len(bank_txs) == 1
    assert bank_txs[0]["tx_type"] == "spend"


def test_schwab_checking_csv_and_tail_camelcase_duplicate_filename_cases(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "schwab_checking.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Schwab Checking CSV (even with "Transactions for account..." banner + Transaction Type, no Symbol/Fees) -> bank_csv_ofx
    chk_csv = imports / "Schwab_Checking_XXX1234.csv"
    chk_csv.write_text(
        '"Transactions for account Investor Checking ...1234 from 12/01/2026 to 12/05/2026"\n\n'
        "Date,Transaction Type,Description,Amount\n"
        "12/04/2026,DEBIT,Corner Market,-65.00\n",
        encoding="utf-8",
    )
    # 2. Label with _2026 before ...777 must extract 777 (not 2026), and Family Trust-2015 must NOT use year 2015 as tail
    pos_pref = imports / "Schwab_2026_Positions.csv"
    pos_pref.write_text(
        '"Positions for account Schwab_2026 ...777 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","10","300.00","$3,000.00","$2,500.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )
    pos_year = imports / "Family_Trust_2015_Positions.csv"
    pos_year.write_text(
        '"Positions for account Family Trust-2015 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","5","300.00","$1,500.00","$1,200.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )
    # 3. CamelCase RothIRA + browser duplicate suffix (1)
    dup_tx = imports / "RothIRA_XXXX555 (1).csv"
    dup_tx.write_text(
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/03/2026","Buy","VTI","VANGUARD TOTAL STOCK","2","$300.00","","-$600.00"\n',
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(chk_csv), "filename": chk_csv.name, "account_id": "schwab_chk_1234"},
            {"local_path": str(pos_pref), "filename": pos_pref.name},
            {"local_path": str(pos_year), "filename": pos_year.name},
            {"local_path": str(dup_tx), "filename": dup_tx.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 4
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts()}
    assert accounts["schwab_chk_1234"]["account_type"] == "checking"
    assert "schwab_2026_777" in accounts and "schwab_2026" not in accounts
    assert "schwab_2015" not in accounts
    assert "family_trust-2015" in accounts
    assert accounts["schwab_roth_ira_555"]["account_type"] == "roth_ira"
    assert accounts["schwab_roth_ira_555"]["tax_bucket"] == "tax_free"

    spending = analyze_spending(repo, start_date="2026-12-01", end_date="2026-12-31")
    assert spending["summary"]["total_spend_usd"] == 65.0


def test_schwab_zero_cash_and_needs_review_csv_upgrade_on_reingest(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "schwab_upgrade.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # Seed a CSV previously left in needs_review (simulating prior parser gap)
    csv_path = imports / "schwab_roth_ira.csv"
    csv_path.write_text(
        '"Positions for account Roth IRA ...444 as of 03:15 PM ET, 2026/12/05"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"Cash & Cash Investments","--","--","--","$0.00","--","Cash and Money Market"\n',
        encoding="utf-8",
    )
    import hashlib
    doc_id = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "filename": csv_path.name,
            "mime_type": ".csv",
            "file_hash_sha256": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
            "status": "needs_review",
            "raw_preview_text": "stale preview",
        }
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(csv_path), "filename": csv_path.name}],
        allowed_root=imports,
    )
    assert res["parsed"] == 1
    assert res["needs_review_count"] == 0
    doc = repo.get_ingested_document(doc_id)
    assert doc is not None and doc["status"] == "parsed"

    accounts = {a["id"]: a for a in repo.list_accounts()}
    assert accounts["schwab_roth_ira_444"]["account_type"] == "roth_ira"
    assert accounts["schwab_roth_ira_444"]["tax_bucket"] == "tax_free"
    assert accounts["schwab_roth_ira_444"]["balance_local"] == 0.0


def test_schwab_edge_cases_dates_masking_tax_buckets_overlap_and_stale_cash_guard(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "schwab_edges.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Taxable account containing "Sep" / "Simple" + hyphenated >4-digit ID + MM/DD/YYYY banner date
    pos_new = imports / "Schwab_Sep_Simple_XXXX1234_Positions.csv"
    pos_new.write_text(
        '"Positions for account Simple Trust 5555-1234 as of 03:13 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VOO","VANGUARD S&P 500 ETF","10","500.00","$5,000.00","$4,000.00","ETFs & Closed End Funds"\n'
        '"Cash & Cash Investments","--","--","--","$2,500.00","--","Cash and Money Market"\n',
        encoding="utf-8",
    )
    # 2. Older Positions CSV for the same account must NOT revert newer 2026-12-05 cash balance
    pos_old = imports / "Simple_Trust_XXX1234_Positions_Old.csv"
    pos_old.write_text(
        '"Positions for account Simple Trust 5555-1234 as of 03:13 PM ET, 11/15/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"Cash & Cash Investments","--","--","--","$999.00","--","Cash and Money Market"\n',
        encoding="utf-8",
    )
    # 3. Overlapping Transaction History CSVs with Schwab double-entry DRIP (Qual Div Reinvest + Reinvest Shares),
    #    Cash in Lieu (sell), Schwab One spending (Visa Purchase), and footer Total
    tx_a = imports / "Simple_Trust_XXXX1234_Tx_A.csv"
    tx_a.write_text(
        '"Transactions for account Simple Trust 5555-1234 from 11/01/2026 to 12/01/2026"\n\n'
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/01/2026","Qual Div Reinvest","VOO","QUAL DIV REINVEST","","","","$50.00"\n'
        '"12/01/2026","Reinvest Shares","VOO","REINVEST SHARES","0.1","$500.00","","-$50.00"\n'
        '"11/20/2026","Long Term Cap Gain","VOO","CAP GAIN","","","","$120.00"\n'
        '"11/15/2026","Cash in Lieu","VOO","FRACTIONAL SHARE","","","","$12.34"\n'
        '"11/10/2026","Sell","VOO","SELL VOO","2","$500.00","$0.05","$999.95"\n'
        '"Transactions Total","","","","","","","$1,132.29"\n',
        encoding="utf-8",
    )
    tx_b = imports / "Simple_Trust_XXXX1234_Tx_B.csv"
    tx_b.write_text(
        '"Transactions for account Simple Trust 5555-1234 from 11/15/2026 to 12/05/2026"\n\n'
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/04/2026","ADR Mgmt Fee","VOO","FEE","","","","-$5.00"\n'
        '"12/02/2026","Visa Purchase","","COFFEE ROASTERS","","","","-$18.50"\n'
        '"12/01/2026","Qual Div Reinvest","VOO","QUAL DIV REINVEST","","","","$50.00"\n'
        '"12/01/2026","Reinvest Shares","VOO","REINVEST SHARES","0.1","$500.00","","-$50.00"\n'
        '"11/20/2026","Long Term Cap Gain","VOO","CAP GAIN","","","","$120.00"\n',
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(pos_new), "filename": pos_new.name},
            {"local_path": str(pos_old), "filename": pos_old.name},
            {"local_path": str(tx_a), "filename": tx_a.name},
            {"local_path": str(tx_b), "filename": tx_b.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 4
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts()}
    acct = accounts["schwab_simple_trust_1234"]
    assert acct["account_type"] == "taxable"
    assert acct["tax_bucket"] == "taxable"
    assert "5555" not in acct["name"]
    assert "...1234" in acct["name"]
    assert acct["balance_local"] == 2500.0
    assert acct["balance_as_of"] == "2026-12-05"

    txs = [t for t in repo.list_transactions() if t["account_id"] == "schwab_simple_trust_1234"]
    # 5 from tx_a + 2 new from tx_b (3 overlapping rows deduplicated, footer skipped)
    assert len(txs) == 7
    by_key = {(t["booking_date"], t["description"]): t["tx_type"] for t in txs}
    assert by_key == {
        ("2026-12-04", "FEE"): "fee",
        ("2026-12-02", "COFFEE ROASTERS"): "spend",
        ("2026-12-01", "QUAL DIV REINVEST"): "dividend",
        ("2026-12-01", "REINVEST SHARES"): "buy",
        ("2026-11-20", "CAP GAIN"): "dividend",
        ("2026-11-15", "FRACTIONAL SHARE"): "sell",
        ("2026-11-10", "SELL VOO"): "sell",
    }

    spending = analyze_spending(repo, start_date="2026-11-01", end_date="2026-12-31")
    assert spending["summary"]["total_spend_usd"] == 0.0
    assert spending["summary"]["total_income_usd"] == 0.0


def test_pr19_review_regressions_cash_nonzero_qty_legacy_zero_bal_and_same_tail_accounts(tmp_path: Path) -> None:
    """Regressions for PR #19 comments: non-zero Cash row, legacy 0-bal guard, and same-tail account collision."""
    repo = LedgerRepository(tmp_path / "pr19_reg.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Generic CSV with non-zero quantity Cash row must move to account cash, NEVER create ticker="CASH" holding
    cash_qty_csv = imports / "vanguard_cash_qty.csv"
    cash_qty_csv.write_text(
        "Symbol,Description,Quantity,Price,Market Value\n"
        "VTI,Vanguard Total Stock,10,300.00,3000.00\n"
        "Cash,Settlement Fund,1850.40,1.00,1850.40\n",
        encoding="utf-8",
    )

    # 2. Pre-existing legacy account with balance_local=0.0 and future/today balance_as_of='2026-12-06'
    #    must accept real cash balance from earlier-dated 2026-12-05 Positions CSV
    repo.upsert_institution(
        {"id": "statement_imports", "name": "Statement Imports", "connector_type": "gdrive_folder", "country_group": "GLOBAL"}
    )
    repo.upsert_account(
        {
            "id": "schwab_legacy_912",
            "institution_id": "statement_imports",
            "name": "Schwab Legacy ...912",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
            "balance_as_of": "2026-12-06",
        }
    )
    legacy_pos = imports / "Legacy_Positions_2026-12-05.csv"
    legacy_pos.write_text(
        '"Positions for account Legacy ...912 as of 03:13 PM ET, 2026/12/05"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"Cash & Cash Investments","--","--","--","$2,176.80","Cash and Money Market"\n',
        encoding="utf-8",
    )

    # 3. Two Schwab accounts sharing the exact same 3-digit mask (...912) MUST NOT merge
    indiv_pos = imports / "Individual_Positions.csv"
    indiv_pos.write_text(
        '"Positions for account Individual ...912 as of 03:13 PM ET, 2026/12/05"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"VXUS","VANGUARD TOTAL INTL","100","60.00","$6,000.00","ETFs & Closed End Funds"\n'
        '"Cash & Cash Investments","--","--","--","$500.00","Cash and Money Market"\n',
        encoding="utf-8",
    )
    roth_pos = imports / "Roth_Positions.csv"
    roth_pos.write_text(
        '"Positions for account Roth IRA ...912 as of 03:13 PM ET, 2026/12/05"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"SWVXX","SCHWAB VALUE ADVANTAGE","1000","1.00","$1,000.00","Cash and Money Market"\n'
        '"Cash & Cash Investments","--","--","--","$125.00","Cash and Money Market"\n',
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(cash_qty_csv), "filename": cash_qty_csv.name, "account_id": "vanguard_cash_acct"},
            {"local_path": str(legacy_pos), "filename": legacy_pos.name, "account_id": "schwab_legacy_912"},
            {"local_path": str(indiv_pos), "filename": indiv_pos.name},
            {"local_path": str(roth_pos), "filename": roth_pos.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 4
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts()}
    # 1. Non-zero qty Cash moved to balance_local; zero CASH ticker holding created
    assert accounts["vanguard_cash_acct"]["balance_local"] == 1850.40
    all_tickers = {h["normalized_ticker"] for h in repo.list_latest_holdings()}
    assert "CASH" not in all_tickers
    assert {"VTI", "VXUS", "SWVXX"} <= all_tickers

    # 2. Legacy 0-balance account accepted real 2026-12-05 cash balance
    assert accounts["schwab_legacy_912"]["balance_local"] == 2176.80
    assert accounts["schwab_legacy_912"]["balance_as_of"] == "2026-12-05"

    # 3. Same-tail accounts kept strictly separate with distinct tax buckets & cash balances
    assert accounts["schwab_individual_912"]["account_type"] == "taxable"
    assert accounts["schwab_individual_912"]["balance_local"] == 500.0
    assert accounts["schwab_roth_ira_912"]["account_type"] == "roth_ira"
    assert accounts["schwab_roth_ira_912"]["tax_bucket"] == "tax_free"
    assert accounts["schwab_roth_ira_912"]["balance_local"] == 125.0

    # 4. VXUS infers International Equity via asset_classification; SWVXX stays Cash
    by_ticker = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert by_ticker["VXUS"]["asset_category"] == "International Equity"
    assert by_ticker["SWVXX"]["asset_category"] == "Cash"

    # 5. Forcing a Roth IRA export onto an existing non-placeholder taxable account_id emits a conflict warning
    roth_conflict = imports / "Roth_Conflict_Positions.csv"
    roth_conflict.write_text(
        '"Positions for account Roth IRA ...912 as of 03:20 PM ET, 2026/12/05"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"SWVXX","SCHWAB VALUE ADVANTAGE","1000","1.00","$1,000.00","Cash and Money Market"\n',
        encoding="utf-8",
    )
    conflict_res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(roth_conflict), "filename": roth_conflict.name, "account_id": "schwab_individual_912"}],
        allowed_root=imports,
    )
    assert conflict_res["parsed"] == 1
    docs = repo.list_ingested_documents()
    conflict_doc = next(d for d in docs if d["filename"] == roth_conflict.name)
    assert any("tax_bucket" in w for w in (conflict_doc.get("extracted_summary") or {}).get("warnings", []))


def test_pr19_loop1_regressions_filename_dates_underscore_masking_placeholder_protection_and_actions(tmp_path: Path) -> None:
    """Regressions for filename date hijacking, underscore-adjacent PII masking, non-taxable protection, and actions."""
    repo = LedgerRepository(tmp_path / "pr19_loop1.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Date-prefixed and datestamp-only filenames must NEVER turn dates into masked Schwab account tails
    date_prefixed_tx = imports / "2026-12-05-151300_RothIRA_XXX912_Transactions.csv"
    date_prefixed_tx.write_text(
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/04/2026","Special Div","VTI","SPECIAL DIVIDEND","","","","$25.00"\n'
        '"12/03/2026","Mutual Fund Purchase","VFIAX","VANGUARD 500","2","$500.00","","-$1,000.00"\n'
        '"12/02/2026","Bill Pay","","ELECTRIC UTILITY","","","","-$88.00"\n'
        '"12/01/2026","Check Paid","","CHECK #1042","","","","-$150.00"\n'
        '"11/30/2026","Misc Adjustment","","UNKNOWN NEGATIVE","","","","-$19.00"\n'
        '"11/29/2026","Misc Credit","","UNKNOWN POSITIVE","","","","$10.00"\n',
        encoding="utf-8",
    )
    date_only_tx = imports / "Demo_Trust-Transactions-20261205.csv"
    date_only_tx.write_text(
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/04/2026","Div Reinvest","VTI","DIV REINVEST","","","","$30.00"\n',
        encoding="utf-8",
    )
    # 2. Underscore-adjacent and space-separated >4-digit IDs mask cleanly, while "2026 401k ...777" stays 401k!
    under_pos = imports / "Trust_Underscore_Positions.csv"
    under_pos.write_text(
        '"Positions for account Trust_5555-1234 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"Cash","Cash Sweep","425.50","1.00","N/A","Cash and Money Market"\n',
        encoding="utf-8",
    )
    k401_pos = imports / "Plan_401k_Positions.csv"
    k401_pos.write_text(
        '"Positions for account 2026 401k ...777 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","5","300.00","$1,500.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )
    spaced_pos = imports / "Spaced_ID_Positions.csv"
    spaced_pos.write_text(
        '"Positions for account Joint 5555 6789 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","2","300.00","$600.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )
    # 3. Non-trailing _800/-800 in label MUST NOT become schwab_800
    nontrail_pos = imports / "Trust_800_Joint.csv"
    nontrail_pos.write_text(
        '"Positions for account Trust-800 Joint as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","1","300.00","$300.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(date_prefixed_tx), "filename": date_prefixed_tx.name},
            {"local_path": str(date_only_tx), "filename": date_only_tx.name},
            {"local_path": str(under_pos), "filename": under_pos.name},
            {"local_path": str(k401_pos), "filename": k401_pos.name},
            {"local_path": str(spaced_pos), "filename": spaced_pos.name},
            {"local_path": str(nontrail_pos), "filename": nontrail_pos.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 6
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts()}
    # Date-prefixed file resolved to schwab_roth_ira_912 (NOT schwab_2612 or schwab_1205)
    assert "schwab_roth_ira_912" in accounts
    assert "schwab_2612" not in accounts
    assert "schwab_demo_trust_1205" not in accounts
    assert "schwab_1205" not in accounts
    assert "imported_broker_tx" in accounts  # date_only_tx had no mask -> safe fallback

    # Underscore-adjacent 5555-1234 and spaced 5555 6789 masked everywhere + Cash N/A fallback used qty * price
    assert "schwab_trust_1234" in accounts
    assert "5555" not in accounts["schwab_trust_1234"]["id"]
    assert "5555" not in accounts["schwab_trust_1234"]["name"]
    assert accounts["schwab_trust_1234"]["balance_local"] == 425.50
    assert "schwab_joint_6789" in accounts
    assert "5555" not in accounts["schwab_joint_6789"]["name"]

    # "2026 401k ...777" preserved as 401k / tax_deferred with tail 777 (not mangled to 6401)
    assert "schwab_2026_401k_777" in accounts
    assert "schwab_6401" not in accounts
    assert accounts["schwab_2026_401k_777"]["account_type"] == "401k"
    assert accounts["schwab_2026_401k_777"]["tax_bucket"] == "tax_deferred"

    # Non-trailing -800 rejected as tail
    assert "schwab_800" not in accounts

    # Action tx_type AND category checks (including true unknown-action fallback for negative & positive)
    roth_txs = [t for t in repo.list_transactions() if t["account_id"] == "schwab_roth_ira_912"]
    by_dt = {t["booking_date"]: (t["tx_type"], t["category"]) for t in roth_txs}
    assert by_dt == {
        "2026-12-04": ("dividend", "Dividends"),
        "2026-12-03": ("buy", "Investment"),
        "2026-12-02": ("spend", "Uncategorized"),
        "2026-12-01": ("spend", "Uncategorized"),
        "2026-11-30": ("spend", "Uncategorized"),
        "2026-11-29": ("deposit", "Uncategorized"),
    }
    fallback_txs = [t for t in repo.list_transactions() if t["account_id"] == "imported_broker_tx"]
    assert len(fallback_txs) == 1
    assert (fallback_txs[0]["tx_type"], fallback_txs[0]["category"]) == ("dividend", "Dividends")

    # 4. Pre-existing non-taxable account with placeholder name ("Schwab Account (...912)", roth_ira/tax_free)
    #    and API-synced taxable account MUST NOT be overwritten and MUST emit tax_bucket conflict warnings
    repo.upsert_institution(
        {"id": "schwab_api", "name": "Schwab API", "connector_type": "schwab_api", "country_group": "US"}
    )
    repo.upsert_account(
        {
            "id": "individual_brokerage",
            "institution_id": "schwab_api",
            "name": "Individual Brokerage",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 100.0,
            "balance_as_of": "2026-12-05",
        }
    )
    trad_conflict = imports / "Trad_IRA_Conflict.csv"
    trad_conflict.write_text(
        '"Positions for account Traditional IRA ...912 as of 03:20 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","5","300.00","$1,500.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )
    api_conflict = imports / "Roth_On_Api_Conflict.csv"
    api_conflict.write_text(
        '"Positions for account Roth IRA ...111 as of 03:20 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","3","300.00","$900.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )
    ofx_conflict = imports / "conflict_check.qfx"
    ofx_conflict.write_text(SAMPLE_OFX_INVESTMENT_SGML, encoding="utf-8")

    c_res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(trad_conflict), "filename": trad_conflict.name, "account_id": "schwab_roth_ira_912"},
            {"local_path": str(api_conflict), "filename": api_conflict.name, "account_id": "individual_brokerage"},
            {"local_path": str(ofx_conflict), "filename": ofx_conflict.name, "account_id": "schwab_roth_ira_912"},
        ],
        allowed_root=imports,
    )
    assert c_res["parsed"] == 3
    accounts_after = {a["id"]: a for a in repo.list_accounts()}
    assert accounts_after["schwab_roth_ira_912"]["account_type"] == "roth_ira"
    assert accounts_after["schwab_roth_ira_912"]["tax_bucket"] == "tax_free"
    assert accounts_after["individual_brokerage"]["account_type"] == "taxable"
    assert accounts_after["individual_brokerage"]["tax_bucket"] == "taxable"
    docs_by_name = {d["filename"]: d for d in repo.list_ingested_documents()}
    for fname in (trad_conflict.name, api_conflict.name, ofx_conflict.name):
        assert any("tax_bucket" in w for w in (docs_by_name[fname].get("extracted_summary") or {}).get("warnings", []))


def test_pr19_loop3_regressions_upgrade_type_and_redos_safety(tmp_path: Path) -> None:
    """Ensure unclassified placeholders upgrade type even with balance_local=None and regexes stay linear."""
    import time
    from financial_planner.connectors.statement_parsers.broker_csv_ofx import (
        _extract_schwab_meta,
        _extract_schwab_tail_match,
    )

    repo = LedgerRepository(tmp_path / "pr19_loop3.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # Pre-seed an unclassified statement_imports placeholder account
    repo.upsert_institution(
        {"id": "statement_imports", "name": "Statement Imports (Drive / Local)", "connector_type": "gdrive_folder", "country_group": "GLOBAL"}
    )
    repo.upsert_account(
        {
            "id": "schwab_roth_ira_912",
            "institution_id": "statement_imports",
            "name": "Schwab Account (...912)",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 500.0,
            "balance_as_of": "2026-12-01",
        }
    )
    # Filename-only Roth Tx CSV (no banner -> placeholder display name & balance_local=None, but Roth IRA inferred)
    roth_tx_only = imports / "Roth_IRA_XXX912_Transactions_2026-12-05.csv"
    roth_tx_only.write_text(
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/05/2026","Buy","VTI","VANGUARD TOTAL STOCK","1","300.00","$0.00","-$300.00"\n',
        encoding="utf-8",
    )
    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(roth_tx_only), "filename": roth_tx_only.name}],
        allowed_root=imports,
    )
    assert res["parsed"] == 1
    assert res["errors"] == []
    acct = {a["id"]: a for a in repo.list_accounts()}["schwab_roth_ira_912"]
    assert acct["account_type"] == "roth_ira"
    assert acct["tax_bucket"] == "tax_free"
    assert acct["balance_local"] == 500.0  # preserved existing cash balance
    assert acct["balance_as_of"] == "2026-12-01"

    # Linear-time ReDoS checks on adversarial repeated 'X' and whitespace inputs
    t0 = time.perf_counter()
    assert _extract_schwab_tail_match("X" * 10000 + "12345") is None
    _extract_schwab_meta("Positions for account " + (" " * 10000) + "as", "X" * 10000 + "12345.csv")
    _extract_schwab_meta("Transactions for account " + (" " * 10000) + "from 01/01/2026", "test.csv")
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.25, f"Regex extraction exceeded linear-time budget: {elapsed:.3f}s"


def test_ofx_accttype_fi_org_institution_matching_and_legacy_non_duplication(tmp_path: Path) -> None:
    """OFX <ACCTTYPE> + <FI><ORG> classify savings/checking/loan, attach configured bank, and avoid legacy duplicates."""
    repo = LedgerRepository(tmp_path / "ofx_accttype.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    repo.upsert_institution(
        {
            "id": "demobank",
            "name": "DemoBank Online",
            "connector_type": "browser_fallback",
            "country_group": "US",
        }
    )
    # Disabled institution & gdrive_folder/sheets_bootstrap containers MUST NOT steal or cause ambiguity!
    repo.upsert_institution(
        {
            "id": "demobank_disabled",
            "name": "DemoBank Legacy Teller",
            "connector_type": "teller",
            "country_group": "US",
            "enabled": False,
        }
    )
    repo.upsert_institution(
        {
            "id": "demobank_drive",
            "name": "DemoBank Drive Folder",
            "connector_type": "gdrive_folder",
            "country_group": "GLOBAL",
        }
    )
    repo.upsert_institution(
        {
            "id": "market_data_global",
            "name": "Market Data",
            "connector_type": "market_data",
            "country_group": "GLOBAL",
        }
    )
    repo.upsert_institution(
        {
            "id": "otherbank",
            "name": "OtherBank Financial",
            "connector_type": "browser_fallback",
            "country_group": "US",
        }
    )
    # Pre-seed an active legacy checking-typed account for suffix 1111 under statement_imports
    repo.upsert_institution(
        {
            "id": "statement_imports",
            "name": "Statement Imports (Drive / Local)",
            "connector_type": "gdrive_folder",
            "country_group": "GLOBAL",
        }
    )
    repo.upsert_account(
        {
            "id": "ofx_checking_1111",
            "institution_id": "statement_imports",
            "name": "OFX Checking (...1111)",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 1000.0,
            "balance_as_of": "2026-11-01",
        }
    )
    # Pre-seed a modern Bank A checking account (suffix 6666) AND an inactive legacy row (suffix 7777)
    repo.upsert_account(
        {
            "id": "ofx_checking_6666",
            "institution_id": "demobank",
            "name": "DemoBank Checking (...6666)",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 2500.0,
            "balance_as_of": "2026-12-01",
        }
    )
    repo.upsert_account(
        {
            "id": "ofx_checking_7777",
            "institution_id": "statement_imports",
            "name": "OFX Checking (...7777)",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 50.0,
            "balance_as_of": "2025-01-01",
            "active": False,
        }
    )

    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Brand-new SAVINGS account (suffix 3333) + SGML <FI><ORG>DemoBank -> ofx_savings_3333 under demobank
    savings_qfx = imports / "demobank_savings_new.qfx"
    savings_qfx.write_text(
        "OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\n\n"
        "<OFX>\n"
        "  <SIGNONMSGSRSV1><SONRS><FI><ORG>DemoBank\n<FID>1001\n</FI></SONRS></SIGNONMSGSRSV1>\n"
        "  <BANKMSGSRSV1><STMTTRNRS><STMTRS>\n"
        "    <CURDEF>USD\n"
        "    <BANKACCTFROM><BANKID>111000\n<ACCTID>88883333\n<ACCTTYPE>SAVINGS\n</BANKACCTFROM>\n"
        "    <BANKTRANLIST><STMTTRN><TRNTYPE>INT\n<DTPOSTED>20261201\n<TRNAMT>42.15\n<FITID>SAV_01\n<NAME>Interest Paid\n</STMTTRN></BANKTRANLIST>\n"
        "    <LEDGERBAL><BALAMT>15200.50\n<DTASOF>20261205\n</LEDGERBAL>\n"
        "  </STMTRS></STMTTRNRS></BANKMSGSRSV1>\n"
        "</OFX>\n",
        encoding="utf-8",
    )

    # 2. Brand-new CHECKING (2222), MONEYMRKT (4444), and CREDITLINE (5555) XML blocks under DemoBank
    multi_ofx = imports / "demobank_multi.ofx"
    multi_ofx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<OFX>\n"
        "  <SIGNONMSGSRSV1><SONRS><FI><ORG>DemoBank</ORG></FI></SONRS></SIGNONMSGSRSV1>\n"
        "  <BANKMSGSRSV1>\n"
        "    <STMTTRNRS><STMTRS>\n"
        "      <CURDEF>USD</CURDEF>\n"
        "      <BANKACCTFROM><ACCTID>77772222</ACCTID><ACCTTYPE>CHECKING</ACCTTYPE></BANKACCTFROM>\n"
        "      <BANKTRANLIST><STMTTRN><DTPOSTED>20261202</DTPOSTED><TRNAMT>-55.00</TRNAMT><FITID>CHK_01</FITID><NAME>Utility Co</NAME></STMTTRN></BANKTRANLIST>\n"
        "      <LEDGERBAL><BALAMT>4120.00</BALAMT><DTASOF>20261205</DTASOF></LEDGERBAL>\n"
        "    </STMTRS></STMTTRNRS>\n"
        "    <STMTTRNRS><STMTRS>\n"
        "      <CURDEF>USD</CURDEF>\n"
        "      <BANKACCTFROM><ACCTID>77774444</ACCTID><ACCTTYPE>MONEYMRKT</ACCTTYPE></BANKACCTFROM>\n"
        "      <BANKTRANLIST><STMTTRN><DTPOSTED>20261202</DTPOSTED><TRNAMT>18.00</TRNAMT><FITID>MM_01</FITID><NAME>MM Interest</NAME></STMTTRN></BANKTRANLIST>\n"
        "      <LEDGERBAL><BALAMT>9500.00</BALAMT><DTASOF>20261205</DTASOF></LEDGERBAL>\n"
        "    </STMTRS></STMTTRNRS>\n"
        "    <STMTTRNRS><STMTRS>\n"
        "      <CURDEF>USD</CURDEF>\n"
        "      <BANKACCTFROM><ACCTID>77775555</ACCTID><ACCTTYPE>CREDITLINE</ACCTTYPE></BANKACCTFROM>\n"
        "      <BANKTRANLIST><STMTTRN><DTPOSTED>20261203</DTPOSTED><TRNAMT>-120.00</TRNAMT><FITID>LOC_01</FITID><NAME>Line Draw</NAME></STMTTRN></BANKTRANLIST>\n"
        "      <LEDGERBAL><BALAMT>-2500.00</BALAMT><DTASOF>20261205</DTASOF></LEDGERBAL>\n"
        "    </STMTRS></STMTTRNRS>\n"
        "  </BANKMSGSRSV1>\n"
        "</OFX>\n",
        encoding="utf-8",
    )

    # 3. Re-import SAVINGS statement for active legacy suffix 1111 -> updates ofx_checking_1111 without duplicating!
    legacy_reimport = imports / "demobank_legacy_1111.qfx"
    legacy_reimport.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<OFX>\n"
        "  <SIGNONMSGSRSV1><SONRS><FI><ORG>DemoBank</ORG></FI></SONRS></SIGNONMSGSRSV1>\n"
        "  <BANKMSGSRSV1><STMTTRNRS><STMTRS>\n"
        "    <CURDEF>USD</CURDEF>\n"
        "    <BANKACCTFROM><ACCTID>99991111</ACCTID><ACCTTYPE>SAVINGS</ACCTTYPE></BANKACCTFROM>\n"
        "    <BANKTRANLIST><STMTTRN><DTPOSTED>20261204</DTPOSTED><TRNAMT>35.00</TRNAMT><FITID>LEG_01</FITID><NAME>Monthly Interest</NAME></STMTTRN></BANKTRANLIST>\n"
        "    <LEDGERBAL><BALAMT>8750.25</BALAMT><DTASOF>20261205</DTASOF></LEDGERBAL>\n"
        "  </STMTRS></STMTTRNRS></BANKMSGSRSV1>\n"
        "</OFX>\n",
        encoding="utf-8",
    )

    # 4. Cross-bank SAVINGS statement ending in 6666 (OtherBank) MUST NOT hijack DemoBank Checking (...6666),
    #    and inactive legacy 7777 MUST NOT be hijacked either!
    cross_bank_qfx = imports / "otherbank_savings_6666_7777.ofx"
    cross_bank_qfx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<OFX>\n"
        "  <SIGNONMSGSRSV1><SONRS><FI><ORG>OtherBank</ORG></FI></SONRS></SIGNONMSGSRSV1>\n"
        "  <BANKMSGSRSV1>\n"
        "    <STMTTRNRS><STMTRS>\n"
        "      <CURDEF>USD</CURDEF>\n"
        "      <BANKACCTFROM><ACCTID>55556666</ACCTID><ACCTTYPE>SAVINGS</ACCTTYPE></BANKACCTFROM>\n"
        "      <BANKTRANLIST><STMTTRN><DTPOSTED>20261204</DTPOSTED><TRNAMT>12.00</TRNAMT><FITID>OB_6666</FITID><NAME>OtherBank Interest</NAME></STMTTRN></BANKTRANLIST>\n"
        "      <LEDGERBAL><BALAMT>6000.00</BALAMT><DTASOF>20261205</DTASOF></LEDGERBAL>\n"
        "    </STMTRS></STMTTRNRS>\n"
        "    <STMTTRNRS><STMTRS>\n"
        "      <CURDEF>USD</CURDEF>\n"
        "      <BANKACCTFROM><ACCTID>55557777</ACCTID><ACCTTYPE>SAVINGS</ACCTTYPE></BANKACCTFROM>\n"
        "      <BANKTRANLIST><STMTTRN><DTPOSTED>20261204</DTPOSTED><TRNAMT>9.00</TRNAMT><FITID>OB_7777</FITID><NAME>OtherBank Interest 2</NAME></STMTTRN></BANKTRANLIST>\n"
        "      <LEDGERBAL><BALAMT>3000.00</BALAMT><DTASOF>20261205</DTASOF></LEDGERBAL>\n"
        "    </STMTRS></STMTTRNRS>\n"
        "  </BANKMSGSRSV1>\n"
        "</OFX>\n",
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(savings_qfx), "filename": savings_qfx.name},
            {"local_path": str(multi_ofx), "filename": multi_ofx.name},
            {"local_path": str(legacy_reimport), "filename": legacy_reimport.name},
            {"local_path": str(cross_bank_qfx), "filename": cross_bank_qfx.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 4
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts(active_only=False)}
    # Brand-new SAVINGS, CHECKING, MONEYMRKT, CREDITLINE attach to demobank (ignoring disabled teller & gdrive_folder)
    assert accounts["ofx_savings_3333"]["institution_id"] == "demobank"
    assert accounts["ofx_savings_3333"]["account_type"] == "savings"
    assert accounts["ofx_savings_3333"]["tax_bucket"] == "cash"
    assert accounts["ofx_savings_3333"]["name"] == "DemoBank Savings (...3333)"
    assert accounts["ofx_savings_3333"]["balance_local"] == 15200.50

    assert accounts["ofx_checking_2222"]["institution_id"] == "demobank"
    assert accounts["ofx_checking_2222"]["account_type"] == "checking"
    assert accounts["ofx_checking_2222"]["name"] == "DemoBank Checking (...2222)"

    assert accounts["ofx_savings_4444"]["institution_id"] == "demobank"
    assert accounts["ofx_savings_4444"]["account_type"] == "savings"
    assert accounts["ofx_savings_4444"]["tax_bucket"] == "cash"
    assert accounts["ofx_savings_4444"]["name"] == "DemoBank Savings (...4444)"

    assert accounts["ofx_loan_5555"]["institution_id"] == "demobank"
    assert accounts["ofx_loan_5555"]["account_type"] == "loan"
    assert accounts["ofx_loan_5555"]["tax_bucket"] == "debt"
    assert accounts["ofx_loan_5555"]["name"] == "DemoBank Loan (...5555)"

    # Active legacy suffix 1111 upgraded cleanly in place without creating duplicate ofx_savings_1111
    assert "ofx_savings_1111" not in accounts
    assert accounts["ofx_checking_1111"]["institution_id"] == "statement_imports"
    assert accounts["ofx_checking_1111"]["account_type"] == "savings"
    assert accounts["ofx_checking_1111"]["tax_bucket"] == "cash"
    assert accounts["ofx_checking_1111"]["name"] == "DemoBank Savings (...1111)"
    assert accounts["ofx_checking_1111"]["balance_local"] == 8750.25
    assert accounts["ofx_checking_1111"]["balance_as_of"] == "2026-12-05"
    legacy_doc = next(d for d in repo.list_ingested_documents() if d["filename"] == legacy_reimport.name)
    assert not (legacy_doc.get("extracted_summary") or {}).get("warnings")

    # Follow-up Month-2 SAVINGS statement for upgraded suffix 1111 STILL reuses ofx_checking_1111 (no duplicate!)
    legacy_reimport_m2 = imports / "demobank_legacy_1111_m2.qfx"
    legacy_reimport_m2.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<OFX>\n"
        "  <SIGNONMSGSRSV1><SONRS><FI><ORG>DemoBank</ORG></FI></SONRS></SIGNONMSGSRSV1>\n"
        "  <BANKMSGSRSV1><STMTTRNRS><STMTRS>\n"
        "    <CURDEF>USD</CURDEF>\n"
        "    <BANKACCTFROM><ACCTID>99991111</ACCTID><ACCTTYPE>SAVINGS</ACCTTYPE></BANKACCTFROM>\n"
        "    <BANKTRANLIST><STMTTRN><DTPOSTED>20261215</DTPOSTED><TRNAMT>40.00</TRNAMT><FITID>LEG_02</FITID><NAME>Monthly Interest 2</NAME></STMTTRN></BANKTRANLIST>\n"
        "    <LEDGERBAL><BALAMT>8790.25</BALAMT><DTASOF>20261215</DTASOF></LEDGERBAL>\n"
        "  </STMTRS></STMTTRNRS></BANKMSGSRSV1>\n"
        "</OFX>\n",
        encoding="utf-8",
    )

    # 5. Unlocked legacy CREDITLINE (suffix 8888) upgrades to loan/debt with zero conflict warning;
    #    locked legacy (suffix 9999, account_type_locked=True) preserves checking/cash + emits conflict warning!
    repo.upsert_account(
        {
            "id": "ofx_checking_8888",
            "institution_id": "statement_imports",
            "name": "OFX Checking (...8888)",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": -500.0,
            "balance_as_of": "2026-11-01",
        }
    )
    repo.upsert_account(
        {
            "id": "ofx_checking_9999",
            "institution_id": "statement_imports",
            "name": "OFX Checking (...9999)",
            "account_type": "savings",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 400.0,
            "balance_as_of": "2026-11-01",
        }
    )
    repo.update_account_metadata("ofx_checking_9999", account_type="checking")

    legacy_loc_qfx = imports / "demobank_legacy_loc_8888_9999.ofx"
    legacy_loc_qfx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<OFX>\n"
        "  <SIGNONMSGSRSV1><SONRS><FI><ORG>DemoBank</ORG></FI></SONRS></SIGNONMSGSRSV1>\n"
        "  <BANKMSGSRSV1>\n"
        "    <STMTTRNRS><STMTRS>\n"
        "      <CURDEF>USD</CURDEF>\n"
        "      <BANKACCTFROM><ACCTID>88888888</ACCTID><ACCTTYPE>CREDITLINE</ACCTTYPE></BANKACCTFROM>\n"
        "      <BANKTRANLIST><STMTTRN><DTPOSTED>20261210</DTPOSTED><TRNAMT>-200.00</TRNAMT><FITID>LOC_8888</FITID><NAME>Credit Draw</NAME></STMTTRN></BANKTRANLIST>\n"
        "      <LEDGERBAL><BALAMT>-700.00</BALAMT><DTASOF>20261215</DTASOF></LEDGERBAL>\n"
        "    </STMTRS></STMTTRNRS>\n"
        "    <STMTTRNRS><STMTRS>\n"
        "      <CURDEF>USD</CURDEF>\n"
        "      <BANKACCTFROM><ACCTID>99999999</ACCTID><ACCTTYPE>CREDITLINE</ACCTTYPE></BANKACCTFROM>\n"
        "      <BANKTRANLIST><STMTTRN><DTPOSTED>20261210</DTPOSTED><TRNAMT>-50.00</TRNAMT><FITID>LOC_9999</FITID><NAME>Locked Draw</NAME></STMTTRN></BANKTRANLIST>\n"
        "      <LEDGERBAL><BALAMT>350.00</BALAMT><DTASOF>20261215</DTASOF></LEDGERBAL>\n"
        "    </STMTRS></STMTTRNRS>\n"
        "  </BANKMSGSRSV1>\n"
        "</OFX>\n",
        encoding="utf-8",
    )

    res2 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(legacy_reimport_m2), "filename": legacy_reimport_m2.name},
            {"local_path": str(legacy_loc_qfx), "filename": legacy_loc_qfx.name},
        ],
        allowed_root=imports,
    )
    assert res2["parsed"] == 2
    assert res2["errors"] == []

    accounts2 = {a["id"]: a for a in repo.list_accounts(active_only=False)}
    assert "ofx_savings_1111" not in accounts2
    assert accounts2["ofx_checking_1111"]["balance_local"] == 8790.25
    assert accounts2["ofx_checking_1111"]["account_type"] == "savings"

    assert "ofx_loan_8888" not in accounts2
    assert accounts2["ofx_checking_8888"]["account_type"] == "loan"
    assert accounts2["ofx_checking_8888"]["tax_bucket"] == "debt"
    assert accounts2["ofx_checking_8888"]["name"] == "DemoBank Loan (...8888)"
    assert accounts2["ofx_checking_8888"]["balance_local"] == -700.0

    assert "ofx_loan_9999" not in accounts2
    assert accounts2["ofx_checking_9999"]["account_type"] == "checking"
    assert accounts2["ofx_checking_9999"]["tax_bucket"] == "cash"
    assert accounts2["ofx_checking_9999"]["account_type_locked"] is True
    assert accounts2["ofx_checking_9999"]["name"] == "OFX Checking (...9999)"
    assert accounts2["ofx_checking_9999"]["balance_local"] == 350.0
    loc_doc = next(d for d in repo.list_ingested_documents() if d["filename"] == legacy_loc_qfx.name)
    loc_warnings = (loc_doc.get("extracted_summary") or {}).get("warnings", [])
    assert len(loc_warnings) == 1
    assert "ofx_checking_9999" in loc_warnings[0] and "tax_bucket" in loc_warnings[0]

    # Cross-bank 6666 and inactive legacy 7777 were NOT hijacked
    assert accounts2["ofx_checking_6666"]["institution_id"] == "demobank"
    assert accounts2["ofx_checking_6666"]["balance_local"] == 2500.0
    assert accounts2["ofx_savings_6666"]["institution_id"] == "otherbank"
    assert accounts2["ofx_savings_6666"]["balance_local"] == 6000.0
    assert accounts2["ofx_checking_7777"]["active"] is False
    assert accounts2["ofx_savings_7777"]["institution_id"] == "otherbank"
    assert accounts2["ofx_savings_7777"]["balance_local"] == 3000.0


def test_schwab_csv_institution_auto_attachment_locks_and_ambiguity_fallback(tmp_path: Path) -> None:
    """Schwab CSV attaches to configured schwab institution, upgrades browser_fallback placeholders, and honors locks."""
    repo = LedgerRepository(tmp_path / "schwab_inst.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    repo.upsert_institution(
        {
            "id": "schwab",
            "name": "Charles Schwab",
            "connector_type": "browser_fallback",
            "country_group": "US",
        }
    )
    repo.upsert_institution(
        {
            "id": "other_broker",
            "name": "Other Custody Broker",
            "connector_type": "browser_fallback",
            "country_group": "US",
        }
    )
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Placeholder Schwab Tx CSV creates account directly under configured 'schwab' institution
    tx_plain = imports / "Account_XXX888_Transactions.csv"
    tx_plain.write_text(
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/02/2026","Buy","VOO","VANGUARD S&P 500 ETF","1","$500.00","","-$500.00"\n',
        encoding="utf-8",
    )
    # 2. Bannered Roth IRA Positions CSV upgrades unlocked browser_fallback placeholder while keeping conservative categories
    pos_roth = imports / "Z_Roth_888_Positions.csv"
    pos_roth.write_text(
        '"Positions for account Roth IRA ...888 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VOO","VANGUARD S&P 500 ETF","10","500.00","$5,000.00","$4,500.00","ETFs & Closed End Funds"\n'
        '"BND","VANGUARD TOTAL BOND","20","75.00","$1,500.00","$1,450.00","Fixed Income"\n'
        '"Cash & Cash Investments","--","--","--","$350.00","--","Cash and Money Market"\n',
        encoding="utf-8",
    )

    res1 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(tx_plain), "filename": tx_plain.name, "account_id": "schwab_888"},
            {"local_path": str(pos_roth), "filename": pos_roth.name, "account_id": "schwab_888"},
        ],
        allowed_root=imports,
    )
    assert res1["parsed"] == 2
    assert res1["errors"] == []

    acct = {a["id"]: a for a in repo.list_accounts()}["schwab_888"]
    assert acct["institution_id"] == "schwab"
    assert acct["institution_locked"] is True
    assert acct["origin_institution_id"] == "statement_imports"
    assert acct["account_type"] == "roth_ira"
    assert acct["tax_bucket"] == "tax_free"
    assert acct["account_type_locked"] is False
    assert "Roth IRA" in acct["name"]
    assert acct["balance_local"] == 350.0

    # Schwab CSV positions classify accurately via asset_classification
    by_ticker = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert by_ticker["VOO"]["asset_category"] == "S&P 500"
    assert by_ticker["BND"]["asset_category"] == "US Fixed Income"

    # 3. User locks account_type + institution on a placeholder-named account -> re-import MUST NOT overwrite locks!
    repo.upsert_account(
        {
            "id": "schwab_locked_333",
            "institution_id": "schwab",
            "name": "Schwab Account (...333)",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 100.0,
            "balance_as_of": "2026-12-01",
        }
    )
    repo.update_account_metadata(
        "schwab_locked_333",
        display_name="My Locked Taxable",
        account_type="taxable",
        institution_id="other_broker",
    )
    locked_pos = imports / "Roth_Locked_333_Positions.csv"
    locked_pos.write_text(
        '"Positions for account Roth IRA ...333 as of 03:20 PM ET, 12/06/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"Cash & Cash Investments","--","--","--","$420.00","Cash and Money Market"\n',
        encoding="utf-8",
    )
    res_locked = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(locked_pos), "filename": locked_pos.name, "account_id": "schwab_locked_333"}],
        allowed_root=imports,
    )
    assert res_locked["parsed"] == 1
    locked_acct = repo.get_account("schwab_locked_333")
    assert locked_acct is not None
    assert locked_acct["institution_id"] == "other_broker"
    assert locked_acct["institution_locked"] is True
    assert locked_acct["account_type"] == "taxable"
    assert locked_acct["tax_bucket"] == "taxable"
    assert locked_acct["account_type_locked"] is True
    assert locked_acct["name"] == "Schwab Account (...333)"
    assert locked_acct["display_name"] == "My Locked Taxable"
    assert locked_acct["balance_local"] == 420.0
    locked_doc = next(d for d in repo.list_ingested_documents() if d["filename"] == locked_pos.name)
    assert any("tax_bucket" in w for w in (locked_doc.get("extracted_summary") or {}).get("warnings", []))

    # 4. Re-importing onto an inactive deduped primary account prepares reactivation safely without IntegrityError
    repo.upsert_account(
        {
            "id": "schwab_dedup_active",
            "institution_id": "schwab",
            "name": "Schwab Active (...901)",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "dedup_group": "grp_901",
            "is_dedup_primary": True,
            "active": True,
        }
    )
    repo.upsert_account(
        {
            "id": "schwab_dedup_inactive",
            "institution_id": "schwab",
            "name": "Schwab Old (...901)",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "dedup_group": "grp_901",
            "is_dedup_primary": True,
            "active": False,
        }
    )
    react_pos = imports / "Reactivate_901_Positions.csv"
    react_pos.write_text(
        '"Positions for account Demo Trust ...901 as of 03:20 PM ET, 12/06/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"Cash & Cash Investments","--","--","--","$150.00","Cash and Money Market"\n',
        encoding="utf-8",
    )
    res_react = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(react_pos), "filename": react_pos.name, "account_id": "schwab_dedup_inactive"}],
        allowed_root=imports,
    )
    assert res_react["parsed"] == 1
    assert res_react["errors"] == []
    react_acct = repo.get_account("schwab_dedup_inactive")
    assert react_acct is not None and react_acct["active"] is True and react_acct["is_dedup_primary"] is False

    # 5. Ambiguous configured institutions fall back safely to statement_imports
    repo_ambig = LedgerRepository(tmp_path / "schwab_ambig.db")
    repo_ambig.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    repo_ambig.upsert_institution(
        {"id": "schwab_personal", "name": "Schwab Personal", "connector_type": "browser_fallback", "country_group": "US"}
    )
    repo_ambig.upsert_institution(
        {"id": "schwab_trust", "name": "Schwab Trust", "connector_type": "browser_fallback", "country_group": "US"}
    )
    ambig_pos = imports / "Ambig_Positions.csv"
    ambig_pos.write_text(
        '"Positions for account Demo Trust ...444 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","5","300.00","$1,500.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )
    res_ambig = ingest_document_manifest(
        repo_ambig,
        source="browser_download",
        manifest=[{"local_path": str(ambig_pos), "filename": ambig_pos.name}],
        allowed_root=imports,
    )
    assert res_ambig["parsed"] == 1
    ambig_acct = {a["id"]: a for a in repo_ambig.list_accounts()}["schwab_demo_trust_444"]
    assert ambig_acct["institution_id"] == "statement_imports"
    assert ambig_acct["institution_locked"] is False
    assert ambig_acct["origin_institution_id"] == "statement_imports"


def test_auto_attached_ofx_and_csv_accounts_survive_sync_deactivation_and_reset_to_statement_imports(
    tmp_path: Path,
) -> None:
    """PR #20 #1: Auto-attached OFX/CSV accounts set institution_locked + origin_institution_id='statement_imports'."""
    repo = LedgerRepository(tmp_path / "auto_attach_lock.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")

    # Configure Plaid (US) and Enable Banking (EU) institutions; deliberately do NOT pre-create statement_imports
    repo.upsert_institution(
        {
            "id": "demobank_plaid",
            "name": "DemoBank US",
            "connector_type": "plaid",
            "country_group": "US",
        }
    )
    repo.upsert_institution(
        {
            "id": "eurobank_eb",
            "name": "EuroBank ES",
            "connector_type": "enable_banking",
            "country_group": "ES",
        }
    )
    repo.upsert_institution(
        {
            "id": "schwab_api",
            "name": "Charles Schwab",
            "connector_type": "schwab_api",
            "country_group": "US",
        }
    )
    repo.upsert_account(
        {
            "id": "plaid_other",
            "institution_id": "demobank_plaid",
            "name": "DemoBank Plaid Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 500.0,
        }
    )
    repo.upsert_account(
        {
            "id": "eb_other",
            "institution_id": "eurobank_eb",
            "name": "EuroBank PSD2 Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 750.0,
        }
    )

    imports = tmp_path / "imports"
    imports.mkdir()

    plaid_ofx = imports / "demobank_checking_4321.ofx"
    plaid_ofx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<OFX>\n"
        "  <SIGNONMSGSRSV1><SONRS><FI><ORG>DemoBank</ORG></FI></SONRS></SIGNONMSGSRSV1>\n"
        "  <BANKMSGSRSV1><STMTTRNRS><STMTRS>\n"
        "    <CURDEF>USD</CURDEF>\n"
        "    <BANKACCTFROM><ACCTID>99994321</ACCTID><ACCTTYPE>CHECKING</ACCTTYPE></BANKACCTFROM>\n"
        "    <BANKTRANLIST><STMTTRN><DTPOSTED>20261204</DTPOSTED><TRNAMT>-45.00</TRNAMT><FITID>PL_01</FITID><NAME>Demo Market</NAME></STMTTRN></BANKTRANLIST>\n"
        "    <LEDGERBAL><BALAMT>3200.00</BALAMT><DTASOF>20261205</DTASOF></LEDGERBAL>\n"
        "  </STMTRS></STMTTRNRS></BANKMSGSRSV1>\n"
        "</OFX>\n",
        encoding="utf-8",
    )

    eb_ofx = imports / "eurobank_savings_7654.ofx"
    eb_ofx.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<OFX>\n"
        "  <SIGNONMSGSRSV1><SONRS><FI><ORG>EuroBank</ORG></FI></SONRS></SIGNONMSGSRSV1>\n"
        "  <BANKMSGSRSV1><STMTTRNRS><STMTRS>\n"
        "    <CURDEF>EUR</CURDEF>\n"
        "    <BANKACCTFROM><ACCTID>88887654</ACCTID><ACCTTYPE>SAVINGS</ACCTTYPE></BANKACCTFROM>\n"
        "    <BANKTRANLIST><STMTTRN><DTPOSTED>20261204</DTPOSTED><TRNAMT>12.50</TRNAMT><FITID>EB_01</FITID><NAME>Euro Interest</NAME></STMTTRN></BANKTRANLIST>\n"
        "    <LEDGERBAL><BALAMT>6400.00</BALAMT><DTASOF>20261205</DTASOF></LEDGERBAL>\n"
        "  </STMTRS></STMTTRNRS></BANKMSGSRSV1>\n"
        "</OFX>\n",
        encoding="utf-8",
    )

    # Also verify Schwab CSV placeholder name/type upgrade works when auto-attached with institution_locked=True
    tx_plain = imports / "Account_XXX612_Transactions.csv"
    tx_plain.write_text(
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/02/2026","Buy","VOO","VANGUARD S&P 500 ETF","1","$500.00","","-$500.00"\n',
        encoding="utf-8",
    )
    pos_roth = imports / "Z_Roth_612_Positions.csv"
    pos_roth.write_text(
        '"Positions for account Roth IRA ...612 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VOO","VANGUARD S&P 500 ETF","10","500.00","$5,000.00","$4,500.00","ETFs & Closed End Funds"\n'
        '"Cash & Cash Investments","--","--","--","$350.00","--","Cash and Money Market"\n',
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(plaid_ofx), "filename": plaid_ofx.name},
            {"local_path": str(eb_ofx), "filename": eb_ofx.name},
            {"local_path": str(tx_plain), "filename": tx_plain.name, "account_id": "schwab_612"},
            {"local_path": str(pos_roth), "filename": pos_roth.name, "account_id": "schwab_612"},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 4
    assert res["errors"] == []

    # statement_imports has not been created yet because all imports auto-attached directly
    assert repo.get_institution("statement_imports") is None

    plaid_acct = repo.get_account("ofx_checking_4321")
    assert plaid_acct is not None
    assert plaid_acct["institution_id"] == "demobank_plaid"
    assert plaid_acct["institution_locked"] is True
    assert plaid_acct["origin_institution_id"] == "statement_imports"
    assert plaid_acct["active"] is True

    eb_acct = repo.get_account("ofx_savings_7654")
    assert eb_acct is not None
    assert eb_acct["institution_id"] == "eurobank_eb"
    assert eb_acct["institution_locked"] is True
    assert eb_acct["origin_institution_id"] == "statement_imports"
    assert eb_acct["active"] is True

    # Schwab CSV placeholder upgraded to Roth IRA even though institution_locked=True
    schwab_acct = repo.get_account("schwab_612")
    assert schwab_acct is not None
    assert schwab_acct["institution_id"] == "schwab_api"
    assert schwab_acct["institution_locked"] is True
    assert schwab_acct["origin_institution_id"] == "statement_imports"
    assert schwab_acct["account_type"] == "roth_ira"
    assert schwab_acct["tax_bucket"] == "tax_free"
    assert schwab_acct["account_type_locked"] is False
    assert "Roth IRA" in schwab_acct["name"]

    # Subsequent Plaid / Enable Banking sync pruning missing accounts MUST NOT deactivate auto-attached imports
    with repo.connect() as conn:
        deact_plaid = repo.deactivate_missing_institution_accounts(conn, "demobank_plaid", ["plaid_other"])
        deact_eb = repo.deactivate_missing_institution_accounts(conn, "eurobank_eb", ["eb_other"])
    assert deact_plaid == 0
    assert deact_eb == 0

    plaid_after_sync = repo.get_account("ofx_checking_4321")
    eb_after_sync = repo.get_account("ofx_savings_7654")
    assert plaid_after_sync is not None and plaid_after_sync["active"] is True
    assert eb_after_sync is not None and eb_after_sync["active"] is True

    # Resetting overrides restores auto-attached imports back to statement_imports (recreating it if needed)
    reset_plaid = repo.update_account_metadata("ofx_checking_4321", reset_overrides=True)
    assert reset_plaid["institution_id"] == "statement_imports"
    assert reset_plaid["institution_locked"] is False
    assert reset_plaid["origin_institution_id"] == "statement_imports"
    assert repo.get_institution("statement_imports") is not None

    reset_eb = repo.update_account_metadata("ofx_savings_7654", reset_overrides=True)
    assert reset_eb["institution_id"] == "statement_imports"
    assert reset_eb["institution_locked"] is False
    assert reset_eb["origin_institution_id"] == "statement_imports"


def test_schwab_csv_generic_csv_and_ofx_classification_with_override_protection(tmp_path: Path) -> None:
    """Schwab CSV, generic broker CSV, and OFX POS* containers classify via infer_asset_category and honor overrides."""
    repo = LedgerRepository(tmp_path / "stmt_cats.db")
    repo.upsert_fx_rate("2026-12-05", "EUR", "USD", 1.08, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Schwab Positions CSV across diverse Asset Types & tickers
    schwab_csv = imports / "Schwab_Multi_Positions_2026-12-05.csv"
    schwab_csv.write_text(
        '"Positions for account Demo Trust ...555 as of 04:00 PM ET, 2026/12/05"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VOO","VANGUARD S&P 500 ETF","10","500.00","$5,000.00","$4,000.00","ETFs & Closed End Funds"\n'
        '"SCYB","SCHWAB HIGH YIELD BOND ETF","40","25.00","$1,000.00","$980.00","Fixed Income"\n'
        '"SCHG","SCHWAB U.S. LARGE-CAP GROWTH ETF","30","30.00","$900.00","$800.00","ETFs & Closed End Funds"\n'
        '"SLYG","SPDR S&P 600 SMALL CAP GROWTH ETF","10","90.00","$900.00","$850.00","ETFs & Closed End Funds"\n'
        '"VXUS","VANGUARD TOTAL INTL STOCK ETF","20","60.00","$1,200.00","$1,100.00","ETFs & Closed End Funds"\n'
        '"SWVXX","SCHWAB VALUE ADVANTAGE MONEY FUND","1000","1.00","$1,000.00","$1,000.00","Cash and Money Market"\n'
        '"VBR","VANGUARD SMALL-CAP VALUE ETF","5","200.00","$1,000.00","$900.00","ETFs & Closed End Funds"\n'
        '"VTWO","VANGUARD RUSSELL 2000 ETF","10","85.00","$850.00","$800.00","ETFs & Closed End Funds"\n'
        '"QQQ","INVESCO QQQ TRUST","2","500.00","$1,000.00","$900.00","ETFs & Closed End Funds"\n'
        '"XLE","ENERGY SELECT SECTOR SPDR","10","90.00","$900.00","$850.00","ETFs & Closed End Funds"\n'
        '"PG","PROCTER & GAMBLE CO","5","170.00","$850.00","$750.00","Equity"\n'
        '"ARKK","ARK INNOVATION ETF","10","60.00","$600.00","$550.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )

    # 2. Generic Broker CSV: explicit user category is preserved; blank/generic categories infer cleanly
    generic_csv = imports / "generic_positions.csv"
    generic_csv.write_text(
        "Ticker,Description,Quantity,Price,Market Value,Category\n"
        "MSFT,MICROSOFT CORP,5,400.00,2000.00,Core Custom\n"
        "VNQ,VANGUARD REAL ESTATE ETF,10,90.00,900.00,\n"
        "VGK,VANGUARD FTSE EUROPE ETF,10,70.00,700.00,ETF\n"
        "FDLXX,FIDELITY TREASURY ONLY,200,1.00,200.00,Cash  and  Money  Market\n"
        "912828ZZ0,DEMO BOND NOTE,5,100.00,500.00,Fixed  Income\n"
        "SPY270115C600,SPY CALL,1,300.00,300.00,OPTIONS\n",
        encoding="utf-8",
    )

    # 3. OFX XML with POSSTOCK, POSMF, POSDEBT, POSOPT containers
    ofx_multi = imports / "multi_pos.ofx"
    ofx_multi.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<OFX>\n"
        "  <INVSTMTMSGSRSV1><INVSTMTTRNRS><INVSTMTRS>\n"
        "    <DTASOF>20261205</DTASOF><CURDEF>USD</CURDEF>\n"
        "    <INVACCTFROM><ACCTID>99994444</ACCTID></INVACCTFROM>\n"
        "    <INVPOSLIST>\n"
        "      <POSSTOCK><INVPOS><SECID><UNIQUEID>STK_AAPL</UNIQUEID></SECID><UNITS>5</UNITS><UNITPRICE>230</UNITPRICE><MKTVAL>1150</MKTVAL></INVPOS></POSSTOCK>\n"
        "      <POSMF><INVPOS><SECID><UNIQUEID>MF_UNMAPPED</UNIQUEID></SECID><UNITS>20</UNITS><UNITPRICE>50</UNITPRICE><MKTVAL>1000</MKTVAL></INVPOS></POSMF>\n"
        "      <POSDEBT><INVPOS><SECID><UNIQUEID>DEBT_UST</UNIQUEID></SECID><UNITS>10</UNITS><UNITPRICE>100</UNITPRICE><MKTVAL>1000</MKTVAL></INVPOS></POSDEBT>\n"
        "      <POSOPT><INVPOS><SECID><UNIQUEID>OPT_CALL</UNIQUEID></SECID><UNITS>1</UNITS><UNITPRICE>500</UNITPRICE><MKTVAL>500</MKTVAL></INVPOS></POSOPT>\n"
        "    </INVPOSLIST>\n"
        "  </INVSTMTRS></INVSTMTTRNRS></INVSTMTMSGSRSV1>\n"
        "  <SECLISTMSGSRSV1><SECLIST>\n"
        "    <STOCKINFO><SECINFO><SECID><UNIQUEID>STK_AAPL</UNIQUEID></SECID><SECNAME>APPLE INC</SECNAME><TICKER>AAPL</TICKER></SECINFO></STOCKINFO>\n"
        "    <MFINFO><SECINFO><SECID><UNIQUEID>MF_UNMAPPED</UNIQUEID></SECID><SECNAME>DEMO SPECIALTY FUND</SECNAME><TICKER>XUNMF</TICKER></SECINFO></MFINFO>\n"
        "    <DEBTINFO><SECINFO><SECID><UNIQUEID>DEBT_UST</UNIQUEID></SECID><SECNAME>DEMO NOTE 2029</SECNAME><TICKER>912828XY9</TICKER></SECINFO></DEBTINFO>\n"
        "    <OPTINFO><SECINFO><SECID><UNIQUEID>OPT_CALL</UNIQUEID></SECID><SECNAME>AAPL CALL</SECNAME><TICKER>AAPL270115C250</TICKER></SECINFO></OPTINFO>\n"
        "  </SECLIST></SECLISTMSGSRSV1>\n"
        "</OFX>\n",
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(schwab_csv), "filename": schwab_csv.name},
            {"local_path": str(generic_csv), "filename": generic_csv.name, "account_id": "gen_broker"},
            {"local_path": str(ofx_multi), "filename": ofx_multi.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 3
    assert res["errors"] == []

    by_t = {h["normalized_ticker"]: h["asset_category"] for h in repo.list_latest_holdings()}
    assert by_t["VOO"] == "S&P 500"
    assert by_t["SCYB"] == "US Fixed Income"
    assert by_t["SCHG"] == "Growth"
    assert by_t["SLYG"] == "Growth"
    assert by_t["VXUS"] == "International Equity"
    assert by_t["SWVXX"] == "Cash"
    assert by_t["VBR"] == "Value"
    assert by_t["VTWO"] == "Small Cap"
    assert by_t["QQQ"] == "Tech"
    assert by_t["XLE"] == "Energy"
    assert by_t["PG"] == "US Equity"
    assert by_t["ARKK"] == "Uncategorized"
    assert by_t["MSFT"] == "Core Custom"
    assert by_t["VNQ"] == "REIT"
    assert by_t["VGK"] == "European Equity"
    assert by_t["AAPL"] == "US Equity"
    assert by_t["XUNMF"] == "Uncategorized"
    assert by_t["912828XY9"] == "US Fixed Income"
    assert by_t["AAPL270115C250"] == "Options"

    # Override PG -> "Dividend Core" and re-import newer Schwab CSV -> override MUST survive re-import!
    repo.set_ticker_category("PG", "Dividend Core")
    schwab_csv_next = imports / "Schwab_Multi_Positions_2026-12-06.csv"
    schwab_csv_next.write_text(
        '"Positions for account Demo Trust ...555 as of 04:00 PM ET, 2026/12/06"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"PG","PROCTER & GAMBLE CO","5","172.00","$860.00","$750.00","Equity"\n',
        encoding="utf-8",
    )
    res2 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(schwab_csv_next), "filename": schwab_csv_next.name}],
        allowed_root=imports,
    )
    assert res2["parsed"] == 1
    pg_after = next(h for h in repo.list_latest_holdings() if h["normalized_ticker"] == "PG")
    assert pg_after["asset_category"] == "Dividend Core"
    assert pg_after["as_of_date"] == "2026-12-06"
    assert pg_after["raw_asset_class"] == "EQUITY"

    # PR #24 Comments #3 & #4: Schwab CSV, generic CSV, and OFX persist raw_asset_class/source_category
    # so Auto-Categorize & Reset-to-Auto preserve custom CSV categories, bond CUSIPs, options, and unlisted MMFs!
    schwab_mmf_csv = imports / "Schwab_MMF_Positions_2026-12-07.csv"
    schwab_mmf_csv.write_text(
        '"Positions for account Demo Trust ...555 as of 04:00 PM ET, 2026/12/07"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"SNVXX","SCHWAB VALUE ADVANTAGE","500","1.00","$500.00","$500.00","Cash and Money Market"\n',
        encoding="utf-8",
    )
    res3 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(schwab_mmf_csv), "filename": schwab_mmf_csv.name}],
        allowed_root=imports,
    )
    assert res3["parsed"] == 1

    latest_rows = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert latest_rows["SNVXX"]["raw_asset_class"] == "CASH"
    assert latest_rows["MSFT"]["source_category"] == "Core Custom"
    assert latest_rows["VGK"]["raw_asset_class"] == "ETF"
    assert latest_rows["FDLXX"]["asset_category"] == "Cash"
    assert latest_rows["FDLXX"]["raw_asset_class"] == "CASH AND MONEY MARKET"
    assert latest_rows["FDLXX"]["source_category"] is None
    assert latest_rows["912828ZZ0"]["asset_category"] == "US Fixed Income"
    assert latest_rows["912828ZZ0"]["raw_asset_class"] == "FIXED INCOME"
    assert latest_rows["912828ZZ0"]["source_category"] is None
    assert latest_rows["SPY270115C600"]["asset_category"] == "Options"
    assert latest_rows["SPY270115C600"]["raw_asset_class"] == "OPTIONS"
    assert latest_rows["SPY270115C600"]["source_category"] is None
    assert latest_rows["912828XY9"]["raw_asset_class"] == "BOND"
    assert latest_rows["AAPL270115C250"]["raw_asset_class"] == "OPT"
    assert latest_rows["XUNMF"]["raw_asset_class"] == "MUTUAL_FUND"

    # Auto-Categorize preserves generic CSV custom category, unlisted MMF, OFX bond CUSIP, OFX option, and unmapped MF
    reclass = repo.reclassify_unlocked_holdings()
    assert reclass["updated_count"] == 0

    # Override -> Reset-to-Auto restores exact source category / raw asset class for each!
    repo.set_ticker_category("MSFT", "Tech")
    repo.set_ticker_category("SNVXX", "US Fixed Income")
    repo.set_ticker_category("912828XY9", "Cash")
    repo.set_ticker_category("AAPL270115C250", "Tech")
    assert repo.delete_ticker_category("MSFT", reclassify=True)["new_category"] == "Core Custom"
    assert repo.delete_ticker_category("SNVXX", reclassify=True)["new_category"] == "Cash"
    assert repo.delete_ticker_category("912828XY9", reclassify=True)["new_category"] == "US Fixed Income"
    assert repo.delete_ticker_category("AAPL270115C250", reclassify=True)["new_category"] == "Options"


def _build_synthetic_xlsx(
    path: Path,
    sheets: list[tuple[str, list[list[tuple[str, str, str] | str]]]],
    *,
    use_shared_strings: bool = True,
    date1904: bool = False,
) -> None:
    """Build a minimal valid OOXML `.xlsx` archive using only stdlib zipfile + XML.

    Each row cell may be a plain string or a `(col_letters, cell_type, value)` tuple
    to exercise sparse column indexing and numeric/inlineStr cells.
    """
    import xml.sax.saxutils as saxutils
    import zipfile

    shared_strings: list[str] = []
    ss_index: dict[str, int] = {}

    def _intern(text: str) -> int:
        if text not in ss_index:
            ss_index[text] = len(shared_strings)
            shared_strings.append(text)
        return ss_index[text]

    def _col_name(idx: int) -> str:
        out = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            out = chr(ord("A") + rem) + out
        return out

    sheet_xmls: list[tuple[str, str]] = []
    for _sheet_idx, (sheet_name, rows) in enumerate(sheets, start=1):
        row_xml_parts: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            cell_parts: list[str] = []
            for c_idx, cell in enumerate(row):
                if isinstance(cell, tuple):
                    col_letters, ctype, raw_val = cell
                    ref = f"{col_letters}{r_idx}"
                else:
                    ref = f"{_col_name(c_idx)}{r_idx}"
                    ctype = "s" if use_shared_strings else "inlineStr"
                    raw_val = cell
                if ctype == "n":
                    cell_parts.append(f'<c r="{ref}"><v>{saxutils.escape(raw_val)}</v></c>')
                elif ctype == "inlineStr":
                    cell_parts.append(
                        f'<c r="{ref}" t="inlineStr"><is><t>{saxutils.escape(raw_val)}</t></is></c>'
                    )
                else:
                    idx = _intern(raw_val)
                    cell_parts.append(f'<c r="{ref}" t="s"><v>{idx}</v></c>')
            row_xml_parts.append(f'<row r="{r_idx}">{"".join(cell_parts)}</row>')
        ws_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
            "</worksheet>"
        )
        sheet_xmls.append((sheet_name, ws_xml))

    wb_sheets = "".join(
        f'<sheet name="{saxutils.escape(name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, (name, _) in enumerate(sheet_xmls, start=1)
    )
    wb_pr = '<workbookPr date1904="1"/>' if date1904 else ""
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"{wb_pr}<sheets>{wb_sheets}</sheets></workbook>"
    )
    rels_items = "".join(
        f'<Relationship Id="rId{idx}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, len(sheet_xmls) + 1)
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{rels_items}</Relationships>"
    )
    ss_items = "".join(f"<si><t>{saxutils.escape(s)}</t></si>" for s in shared_strings)
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{len(shared_strings)}" uniqueCount="{len(shared_strings)}">{ss_items}</sst>'
    )

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        if shared_strings:
            zf.writestr("xl/sharedStrings.xml", ss_xml)
        for idx, (_, ws_xml) in enumerate(sheet_xmls, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_xml)


def test_clicktrade_positions_csv_audit_xlsx_and_transactions_xlsx_end_to_end(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "clicktrade.db")
    repo.upsert_fx_rate("2026-12-06", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "clicktrade",
            "name": "ClickTrade",
            "connector_type": "browser_fallback",
            "country_group": "ES",
            "require_vpn_match": False,
            "portal_url": "https://www.clicktrade.es/",
        }
    )
    imports = tmp_path / "imports" / "manual" / "clicktrade"
    imports.mkdir(parents=True)

    # 1. Real ClickTrader (Saxo) Spanish Positions CSV:
    #    - Includes BOTH exact "Valor de mercado (EUR)" (dot decimals) and rounded "Valor de Mercado" ("25.000 EUR")
    #    - Includes group summary row ("Acciones (3)") with empty Symbol/Quantity
    #    - Includes multiple :xmce + :xetr tickers (must NOT collide!) and a USD stock in EUR account
    #    - Includes NBSP in header ("% 1D") and placeholder "–" in "Clase de activo"
    pos_csv = imports / "Posiciones_06-dic.-2026_11_48_02.csv"
    pos_csv.write_text(
        '"Instrumento","Estado","L/C","Divisa","Cantidad","Precio de apertura","Precio actual","% Precio","%\xa01D",'
        '"G/P (EUR)","Valor de mercado (EUR)","Valor original (EUR)","Precio de coste","Símbolo","Cuenta",'
        '"Clase de activo","Valor de Mercado","ISIN","Tipo de activo"\n'
        '"Acciones (3)","","","","","","","","","","50000.0","","20000.0","","","","","",""\n'
        '"Demo Spain Energy SA","Apertura","Largo","EUR","200","10.00","15.25","52,50%","-1,10%",'
        '"1040.0","3050.0","2000.0","10.05","ANA:xmce","12345/A999888","–","3.050 EUR","ES0000000001","Acciones"\n'
        '"Demo Spain Bank SA","Apertura","Largo","EUR","2000","5.00","12.50","150,00%","0,50%",'
        '"14980.0","25000","10000","5.01","BBVA:xmce","12345/A999888","–","25.000 EUR","ES0000000002","Acciones"\n'
        '"Demo Germany Bank AG","Apertura","Largo","EUR","500","8.00","20.00","150,00%","0,25%",'
        '"5980.0","10000","4000","8.04","DBK:xetr","12345/A999888","–","10.000 EUR","DE0000000003","Acciones"\n'
        '"Demo US Tech Corp","Apertura","Largo","USD","10","150.00","220.00","46,67%","0,10%",'
        '"600.0","2000.0","1363.64","151.00","AAPL:xnas","12345/A999888","–","2.000 EUR","US0000000004","Acciones"\n',
        encoding="utf-8",
    )

    # 2. ClickTrade Audit Balance XLSX (exact cash balance with US comma-thousands formatting)
    audit_xlsx = imports / "AuditRequest_9990001_2026-12-04_2026-12-04.xlsx"
    _build_synthetic_xlsx(
        audit_xlsx,
        [
            (
                "Solicitud de auditoría-9990001",
                [
                    ["ID de cuenta", "Divisa de la cuenta", "Dinero en efectivo", "Acumulaciones Totales", "Acciones", "Equidad total"],
                    ["12345/A999888", "EUR", "1,650.25", "0.00", "40,050.00", "41,700.25"],
                ],
            )
        ],
    )

    # 3. ClickTrade Transactions XLSX (primary sheet + detail tabs that must NOT double-count)
    #    Excel serial 46328 = 2026-11-02, 46202 = 2026-06-29, 46196 = 2026-06-23
    tx_xlsx = imports / "Transactions_9990001_2026-01-01_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        tx_xlsx,
        [
            (
                "Transacciones",
                [
                    [
                        "Cliente ID",
                        "Fecha de transacción",
                        "ID de cuenta",
                        "ID de transacción",
                        "ID de acción corporativa",
                        "Bk\xa0Record\xa0Id",
                        "Booking\xa0Id",
                        "Tipo de transacción",
                        "Evento",
                        "Importe liquidado",
                        "Divisa",
                        "IBAN",
                        "IBAN owner name",
                        "Instrumento",
                        "Símbolo del instrumento",
                    ],
                    # Dividend with Bk Record Id
                    [
                        ("A", "s", "9990001"),
                        ("B", "n", "46328"),
                        ("C", "s", "12345/A999888"),
                        ("E", "s", "9600001"),
                        ("F", "s", "32000001"),
                        ("H", "s", "Acción corporativa"),
                        ("I", "s", "Dividendo en efectivo"),
                        ("J", "n", "245.50"),
                        ("K", "s", "EUR"),
                        ("N", "s", "Demo Spain Bank SA"),
                        ("O", "s", "BBVA:xmce"),
                    ],
                    # Trade sell with execution ID
                    [
                        ("A", "s", "9990001"),
                        ("B", "n", "46202"),
                        ("C", "s", "12345/A999888"),
                        ("D", "s", "67000001"),
                        ("F", "s", "29000001"),
                        ("H", "s", "Operar"),
                        ("I", "s", "Venta -100 @ 25.00 EUR"),
                        ("J", "n", "2485.00"),
                        ("K", "s", "EUR"),
                        ("N", "s", "Demo Dutch Health NV"),
                        ("O", "s", "PHIA:xams"),
                    ],
                    # Cash withdrawal with sensitive IBAN/owner columns (MUST be stripped from description!)
                    [
                        ("A", "s", "9990001"),
                        ("B", "n", "46202"),
                        ("C", "s", "12345/A999888"),
                        ("F", "s", "29000002"),
                        ("G", "s", "56000001"),
                        ("H", "s", "Transferencia de efectivo"),
                        ("I", "s", "Retirada"),
                        ("J", "n", "-5000"),
                        ("K", "s", "EUR"),
                        ("L", "s", "ES0099998888777766665555"),
                        ("M", "s", "Synthetic Private Holder"),
                    ],
                    # Same-day dividend reversal + rebooking with empty Bk Record Id (both must survive!)
                    [
                        ("A", "s", "9990001"),
                        ("B", "n", "46196"),
                        ("C", "s", "12345/A999888"),
                        ("E", "s", "9550001"),
                        ("H", "s", "Acción corporativa"),
                        ("I", "s", "Dividendo en efectivo - Reversal"),
                        ("J", "n", "-120.00"),
                        ("K", "s", "EUR"),
                        ("N", "s", "Demo Spain Energy SA"),
                        ("O", "s", "ANA:xmce"),
                    ],
                    [
                        ("A", "s", "9990001"),
                        ("B", "n", "46196"),
                        ("C", "s", "12345/A999888"),
                        ("E", "s", "9550001"),
                        ("H", "s", "Acción corporativa"),
                        ("I", "s", "Dividendo en efectivo"),
                        ("J", "n", "120.00"),
                        ("K", "s", "EUR"),
                        ("N", "s", "Demo Spain Energy SA"),
                        ("O", "s", "ANA:xmce"),
                    ],
                ],
            ),
            # Detail sheets that MUST be ignored (no duplicate rows)
            (
                "_Transacciones",
                [
                    ["ID de cuenta", "ID de transacción", "Evento", "Valor de transacción"],
                    ["12345/A999888", "67000001", "Venta -100 @ 25.00 EUR", "2500"],
                ],
            ),
            (
                "Bookings",
                [
                    ["ID de cuenta", "Booking Id", "Evento", "Importe liquidado"],
                    ["12345/A999888", "61000001", "Dividendo en efectivo", "300"],
                ],
            ),
        ],
    )

    # Ingest in alphabetical order (AuditRequest -> Posiciones -> Transactions)
    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(audit_xlsx), "filename": audit_xlsx.name},
            {"local_path": str(pos_csv), "filename": pos_csv.name},
            {"local_path": str(tx_xlsx), "filename": tx_xlsx.name},
        ],
        allowed_root=tmp_path / "imports",
    )
    assert res["parsed"] == 3
    assert res["needs_review_count"] == 0
    assert res["errors"] == []

    # Account created cleanly under clicktrade institution with masked ID, masked name, exact cash balance
    acct = repo.get_account("clicktrade_9888")
    assert acct is not None
    assert acct["institution_id"] == "clicktrade"
    assert acct["institution_locked"] is True
    assert acct["origin_institution_id"] == "statement_imports"
    assert acct["name"] == "ClickTrade (...9888)"
    assert "A999888" not in acct["name"]
    assert acct["currency"] == "EUR"
    assert acct["balance_local"] == 1650.25
    assert acct["balance_as_of"] == "2026-12-04"

    # browser_fallback institution sync status automatically marked fresh
    inst = repo.get_institution("clicktrade")
    assert inst is not None
    assert inst["last_sync_status"] == "ok"
    assert inst["last_synced_at"] is not None

    # All 4 holdings parsed without ticker collision or 1000x EU rounding corruption
    holdings = {h["normalized_ticker"]: h for h in repo.list_latest_holdings(primary_only=False)}
    assert set(holdings.keys()) == {"ANA.MC", "BBVA.MC", "DBK.DE", "AAPL"}
    assert holdings["ANA.MC"]["as_of_date"] == "2026-12-06"
    assert holdings["ANA.MC"]["name"] == "Demo Spain Energy SA"
    assert holdings["ANA.MC"]["market_value_local"] == 3050.00
    assert holdings["ANA.MC"]["cost_basis_local"] == 2010.00  # 200 * 10.05 (commission-inclusive)
    assert holdings["ANA.MC"]["asset_category"] == "European Equity"
    assert holdings["BBVA.MC"]["market_value_local"] == 25000.00  # NOT 25.00!
    assert holdings["BBVA.MC"]["cost_basis_local"] == 10020.00
    assert holdings["DBK.DE"]["market_value_local"] == 10000.00
    # Cross-currency USD stock held in EUR account stays internally consistent in USD
    assert holdings["AAPL"]["currency"] == "USD"
    assert holdings["AAPL"]["market_price_local"] == 220.00
    assert holdings["AAPL"]["market_value_local"] == 2200.00
    assert holdings["AAPL"]["cost_basis_local"] == 1510.00
    assert holdings["AAPL"]["asset_category"] == "US Equity"
    assert holdings["AAPL"]["raw_asset_class"] == "STK"
    assert holdings["ANA.MC"]["raw_asset_class"] == "STK"

    # Transactions parsed accurately with PII stripped and reversal preserved
    txs = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9888"]
    assert len(txs) == 5
    by_type = {t["tx_type"] for t in txs}
    assert by_type == {"dividend", "sell", "withdrawal"}
    sell_tx = next(t for t in txs if t["tx_type"] == "sell")
    assert sell_tx["booking_date"] == "2026-06-29"
    assert sell_tx["merchant"] == "PHIA.AS"
    assert sell_tx["amount_local"] == 2485.00
    wd_tx = next(t for t in txs if t["tx_type"] == "withdrawal")
    assert wd_tx["amount_local"] == -5000.00
    assert "ES0099998888777766665555" not in (wd_tx["description"] or "")
    assert "Synthetic Private Holder" not in (wd_tx["description"] or "")
    div_sum = round(sum(t["amount_local"] for t in txs if t["tx_type"] == "dividend"), 2)
    assert div_sum == 245.50  # -120 + +120 reversal/rebooking net cleanly to 0

    # Older AuditRequest MUST NOT overwrite newer 2026-12-04 cash balance
    older_audit = imports / "AuditRequest_9990001_2026-09-30_2026-09-30.xlsx"
    _build_synthetic_xlsx(
        older_audit,
        [
            (
                "Solicitud de auditoría-9990001",
                [
                    ["ID de cuenta", "Divisa de la cuenta", "Dinero en efectivo", "Equidad total"],
                    ["12345/A999888", "EUR", "420.00", "39,000.00"],
                ],
            )
        ],
    )
    res_old = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(older_audit), "filename": older_audit.name}],
        allowed_root=tmp_path / "imports",
    )
    assert res_old["parsed"] == 1
    acct_after = repo.get_account("clicktrade_9888")
    assert acct_after is not None
    assert acct_after["balance_local"] == 1650.25
    assert acct_after["balance_as_of"] == "2026-12-04"

    # Re-ingesting overlapping transactions workbook with different filename/hash MUST NOT duplicate transactions
    tx_overlap = imports / "Transactions_9990001_2026-01-01_2026-12-07.xlsx"
    _build_synthetic_xlsx(
        tx_overlap,
        [
            (
                "Transacciones",
                [
                    [
                        "Cliente ID",
                        "Fecha de transacción",
                        "ID de cuenta",
                        "ID de transacción",
                        "ID de acción corporativa",
                        "Bk\xa0Record\xa0Id",
                        "Booking\xa0Id",
                        "Tipo de transacción",
                        "Evento",
                        "Importe liquidado",
                        "Divisa",
                        "Instrumento",
                        "Símbolo del instrumento",
                    ],
                    [
                        ("A", "s", "9990001"),
                        ("B", "n", "46328"),
                        ("C", "s", "12345/A999888"),
                        ("E", "s", "9600001"),
                        ("F", "s", "32000001"),
                        ("H", "s", "Acción corporativa"),
                        ("I", "s", "Dividendo en efectivo"),
                        ("J", "n", "245.50"),
                        ("K", "s", "EUR"),
                        ("L", "s", "Demo Spain Bank SA"),
                        ("M", "s", "BBVA:xmce"),
                    ],
                ],
            )
        ],
        use_shared_strings=False,
    )
    res_overlap = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(tx_overlap), "filename": tx_overlap.name}],
        allowed_root=tmp_path / "imports",
    )
    assert res_overlap["parsed"] == 1
    assert len([t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9888"]) == 5


def test_clicktrade_xlsx_security_guards_and_unrecognized_fallback(tmp_path: Path) -> None:
    import zipfile

    repo = LedgerRepository(tmp_path / "xlsx_sec.db")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Unrecognized valid XLSX (e.g. non-ClickTrade workbook) -> needs_review cleanly
    other_xlsx = imports / "random_budget.xlsx"
    _build_synthetic_xlsx(
        other_xlsx,
        [("Budget", [["Category", "Budget"], ["Groceries", "500"]])],
    )

    # 2. XLSX containing XML DOCTYPE / ENTITY payload -> rejected cleanly into needs_review
    xxe_xlsx = imports / "xxe_attempt.xlsx"
    with zipfile.ZipFile(xxe_xlsx, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><workbook/>',
        )
        zf.writestr("xl/_rels/workbook.xml.rels", "<Relationships/>")

    # 3. Corrupted binary .xlsx -> needs_review cleanly
    corrupt_xlsx = imports / "corrupt.xlsx"
    corrupt_xlsx.write_bytes(b"PK\x03\x04not-a-valid-zip")

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(other_xlsx), "filename": other_xlsx.name},
            {"local_path": str(xxe_xlsx), "filename": xxe_xlsx.name},
            {"local_path": str(corrupt_xlsx), "filename": corrupt_xlsx.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 0
    assert res["needs_review_count"] == 3
    assert res["errors"] == []

    # 4. Previously queued needs_review .xlsx is automatically re-evaluated once replaced or upgraded
    valid_audit = imports / "AuditRequest_9990002_2026-12-04_2026-12-04.xlsx"
    _build_synthetic_xlsx(
        valid_audit,
        [
            (
                "Audit Request-9990002",
                [
                    ["Account ID", "Account Currency", "Cash", "Total Equity"],
                    ["55500/B123456", "EUR", "850.00", "10,850.00"],
                ],
            )
        ],
    )
    # Seed a prior needs_review record with matching SHA-256 to verify automatic re-evaluation
    from financial_planner.connectors.gdrive_statements import sha256_file

    repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "filename": valid_audit.name,
            "mime_type": ".xlsx",
            "file_hash_sha256": sha256_file(valid_audit),
            "status": "needs_review",
            "raw_preview_text": "[Binary file (.xlsx); manual or dedicated parser required]",
        }
    )
    re_res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(valid_audit), "filename": valid_audit.name}],
        allowed_root=imports,
    )
    assert re_res["parsed"] == 1
    assert re_res["needs_review_count"] == 0
    acct = repo.get_account("clicktrade_3456")
    assert acct is not None
    assert acct["balance_local"] == 850.00
    assert acct["balance_as_of"] == "2026-12-04"


def test_clicktrade_loop1_regressions_english_csv_generic_usd_and_multiacct_xlsx(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ct_loop1.db")
    repo.upsert_fx_rate("2026-12-06", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "clicktrade",
            "name": "ClickTrade",
            "connector_type": "browser_fallback",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )
    repo.upsert_institution(
        {
            "id": "schwab_live",
            "name": "Schwab API",
            "connector_type": "schwab_api",
            "country_group": "US",
            "require_vpn_match": True,
        }
    )
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Generic US broker CSV with "Market Value (USD)" MUST NOT be hijacked as clicktrade_csv or EUR!
    generic_usd = imports / "generic_us_broker.csv"
    generic_usd.write_text(
        "Symbol,Name,Quantity,Price,Market Value (USD),Account\n"
        "VOO,Vanguard S&P 500 ETF,10,500.00,5000.00,ACCT-77771111\n",
        encoding="utf-8",
    )

    # 2. English ClickTrade Positions CSV with preamble, semicolon delimiter, "Amount" qty,
    #    "Asset class" placeholder ("–"), and "Asset type" holding Bonds/ETFs/Options/Stocks
    eng_ct = imports / "Positions_06-Dec-2026.csv"
    eng_ct.write_text(
        "Exported from ClickTrader\n\n"
        "Instrument;L/S;Currency;Amount;Open price;Current price;Market value (EUR);Original value (EUR);"
        "Cost price;Symbol;Account;Asset class;Asset type\n"
        "Demo Euro Bond;Long;EUR;10;98.00;100.00;1000.00;980.00;98.50;BOND1:xetr;12345/A999888;–;Bonds\n"
        "Demo Equity ETF;Long;EUR;20;45.00;50.00;1000.00;900.00;45.25;EETF:xams;12345/A999888;–;Equity ETF\n"
        "Demo Stock Call;Long;EUR;5;2.00;3.00;15.00;10.00;2.10;OPT1:xmce;12345/A999888;–;Stock Options\n"
        "Demo Spain Call;Long;EUR;4;1.00;1.50;6.00;4.00;1.05;OPT2:xmce;12345/A999888;–;Opciones sobre acciones\n"
        # Cross-currency USD stock with missing Current price (0) -> falls back to EUR account currency + Original value (EUR)
        "Demo ZeroPx US;Long;USD;10;100.00;0;900.00;850.00;101.00;ZPX:xnas;12345/A999888;–;Stocks\n",
        encoding="utf-8",
    )

    # 3. Customized ClickTrade comma CSV omitting "Valor de mercado (EUR)" while keeping rounded "Valor de Mercado"
    rounded_ct = imports / "Posiciones_06-dic.-2026_custom.csv"
    rounded_ct.write_text(
        '"Instrumento","Divisa","Cantidad","Precio actual","Precio de coste","Símbolo","Cuenta","Valor de Mercado","Tipo de activo"\n'
        '"Demo Rounded Bank","EUR","2000","12.50","5.00","SAN:xmce","12345/A999888","25.000 EUR","Acciones"\n',
        encoding="utf-8",
    )

    # 4. Multi-account AuditRequest XLSX with summary footer row + placeholder cells + institution_id fallback
    multi_audit = imports / "AuditRequest_9990001_2026-12-04_2026-12-04.xlsx"
    _build_synthetic_xlsx(
        multi_audit,
        [
            (
                "Solicitud de auditoría-9990001",
                [
                    ["Report generated 2026-12-04"],
                    ["ID de cuenta", "Divisa de la cuenta", "Dinero en efectivo", "Equidad total"],
                    ["12345/A999888", "EUR", "1,500.50", "28,000.00"],
                    ["12345/A999889", "USD", "2,250.75", "12,250.75"],
                    ["12345/A999890", "EUR", "#N/A", "0.00"],
                    ["Total", "EUR", "3,751.25", "40,250.75"],
                ],
            )
        ],
    )

    # 5. Transactions XLSX with date1904=True, EU dot date, YYYYMMDD date, dividend withholding tax,
    #    and huge ignored Bookings tab (must be skipped lazily without tripping limits!)
    tx_1904 = imports / "Transactions_9990001_2026-01-01_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        tx_1904,
        [
            (
                "Transacciones",
                [
                    ["Fecha de transacción", "ID de cuenta", "Tipo de transacción", "Evento", "Importe liquidado", "Divisa", "Símbolo del instrumento"],
                    # date1904 serial 44866 = 1904-01-01 + 44866 days = 2026-11-02
                    [("A", "n", "44866"), ("B", "s", "12345/A999888"), ("C", "s", "Acción corporativa"), ("D", "s", "Dividendo en efectivo - Retención de impuestos"), ("E", "n", "-45.00"), ("F", "s", "EUR"), ("G", "s", "SAN:xmce")],
                    [("A", "s", "02.11.2026"), ("B", "s", "12345/A999888"), ("C", "s", "Operación"), ("D", "s", "Compra 10 @ 10.00 EUR"), ("E", "n", "-100.00"), ("F", "s", "EUR"), ("G", "s", "ANA:xmce")],
                    [("A", "s", "20261103"), ("B", "s", "12345/A999889"), ("C", "s", "Cash Transfer"), ("D", "s", "Deposit"), ("E", "n", "500.00"), ("F", "s", "USD"), ("G", "s", "")],
                    [("A", "s", "20261104"), ("B", "s", "12345/A999888"), ("C", "s", "Cash Transfer"), ("D", "s", "Deposit"), ("E", "s", "#N/A"), ("F", "s", "EUR"), ("G", "s", "")],
                ],
            ),
            # Ignored detail tab with crafted OOM cell ref that MUST NOT even be read because Bookings is skipped lazily!
            (
                "Bookings",
                [
                    [("AAAAAAA", "s", "ignored")],
                ],
            ),
        ],
        date1904=True,
    )

    res = ingest_document_manifest(
        repo,
        source="local_import",
        manifest=[
            {"local_path": str(generic_usd), "filename": generic_usd.name},
            {"local_path": str(eng_ct), "filename": eng_ct.name, "institution_id": "clicktrade"},
            {"local_path": str(rounded_ct), "filename": rounded_ct.name, "institution_id": "clicktrade"},
            {"local_path": str(multi_audit), "filename": multi_audit.name, "institution_id": "clicktrade"},
            {"local_path": str(tx_1904), "filename": tx_1904.name, "institution_id": "clicktrade"},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 5
    assert res["needs_review_count"] == 0
    assert res["errors"] == []

    # source="local_import" MUST NOT mutate clicktrade browser_fallback last_synced_at
    ct_inst = repo.get_institution("clicktrade")
    assert ct_inst is not None
    assert ct_inst["last_synced_at"] is None

    # Generic USD CSV stayed USD under statement_imports (NOT clicktrade / EUR!)
    generic_acct = repo.get_account("broker_1111")
    assert generic_acct is not None
    assert generic_acct["institution_id"] == "statement_imports"
    assert generic_acct["currency"] == "USD"
    all_holdings = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings(primary_only=False)}
    assert all_holdings[("broker_1111", "VOO")]["currency"] == "USD"
    assert all_holdings[("broker_1111", "VOO")]["market_value_local"] == 5000.00

    # Multi-account AuditRequest unified cleanly with Posiciones CSV; no phantom "total" or placeholder account created!
    acct_eur = repo.get_account("clicktrade_9888")
    acct_usd = repo.get_account("clicktrade_9889")
    assert acct_eur is not None and acct_eur["balance_local"] == 1500.50 and acct_eur["currency"] == "EUR"
    assert acct_usd is not None and acct_usd["balance_local"] == 2250.75 and acct_usd["currency"] == "USD"
    assert repo.get_account("total") is None
    assert repo.get_account("clicktrade_9890") is None
    assert repo.get_account("clicktrade") is None

    # English ClickTrade asset categories and rounded-CSV / zero-price fallbacks
    assert all_holdings[("clicktrade_9888", "BOND1.DE")]["asset_category"] == "US Fixed Income"
    assert all_holdings[("clicktrade_9888", "EETF.AS")]["asset_category"] == "Uncategorized"
    assert all_holdings[("clicktrade_9888", "OPT1.MC")]["asset_category"] == "Options"
    assert all_holdings[("clicktrade_9888", "OPT2.MC")]["asset_category"] == "Options"
    # Zero-price cross-currency holding used account EUR value AND EUR cost basis (850.00, NOT USD 1010.00!)
    assert all_holdings[("clicktrade_9888", "ZPX")]["currency"] == "EUR"
    assert all_holdings[("clicktrade_9888", "ZPX")]["market_value_local"] == 900.00
    assert all_holdings[("clicktrade_9888", "ZPX")]["cost_basis_local"] == 850.00
    assert all_holdings[("clicktrade_9888", "ZPX")]["asset_category"] == "US Equity"
    # Explicit US MIC (`ZPX:xnas`) valued in EUR fallback must stay "US Equity" across Auto-Categorize & Reset-to-Auto
    assert repo.reclassify_unlocked_holdings()["updated_count"] == 0
    repo.set_ticker_category("ZPX", "Tech")
    assert repo.delete_ticker_category("ZPX", reclassify=True)["new_category"] == "US Equity"
    # Rounded "25.000 EUR" comma CSV used qty * price = 25000.00 (NOT 25.00!)
    assert all_holdings[("clicktrade_9888", "SAN.MC")]["market_value_local"] == 25000.00

    # Transactions parsed accurately across date1904, EU dot date, YYYYMMDD, and withholding tax
    txs_eur = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9888"]
    txs_usd = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9889"]
    assert len(txs_eur) == 2
    assert len(txs_usd) == 1
    tax_tx = next(t for t in txs_eur if t["tx_type"] == "tax")
    assert tax_tx["booking_date"] == "2026-11-02"
    assert tax_tx["category"] == "Taxes"
    assert tax_tx["amount_local"] == -45.00
    buy_tx = next(t for t in txs_eur if t["tx_type"] == "buy")
    assert buy_tx["booking_date"] == "2026-11-02"
    assert txs_usd[0]["booking_date"] == "2026-11-03"
    assert txs_usd[0]["tx_type"] == "deposit"

    # Non-browser_fallback institution (schwab_api) MUST NOT have last_synced_at mutated by browser_download
    schwab_csv = imports / "Schwab_XXX612_Positions.csv"
    schwab_csv.write_text(
        '"Positions for account Brokerage ...612 as of 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VOO","VANGUARD S&P 500 ETF","5","500.00","$2,500.00","$2,000.00","ETFs & Closed End Funds"\n',
        encoding="utf-8",
    )
    res_schwab = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(schwab_csv), "filename": schwab_csv.name}],
        allowed_root=imports,
    )
    assert res_schwab["parsed"] == 1
    schwab_inst = repo.get_institution("schwab_live")
    assert schwab_inst is not None
    assert schwab_inst["last_synced_at"] is None


def test_clicktrade_xlsx_oom_utf16_corrupt_deflate_and_rich_text_guards(tmp_path: Path) -> None:
    import zipfile

    repo = LedgerRepository(tmp_path / "xlsx_hardening.db")
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Crafted sparse-column OOM attempt (<c r="AAAAAAA1"> and <c r="XFD1">) -> needs_review cleanly
    oom_xlsx = imports / "oom_cols.xlsx"
    _build_synthetic_xlsx(
        oom_xlsx,
        [("Solicitud de auditoría-1", [[("AAAAAAA", "s", "boom")]])],
    )
    xfd_xlsx = imports / "xfd_cols.xlsx"
    _build_synthetic_xlsx(
        xfd_xlsx,
        [("Solicitud de auditoría-1", [[("XFD", "s", "wide")]])],
    )

    # 2. UTF-16LE DOCTYPE smuggling attempt -> rejected cleanly into needs_review
    utf16_xxe = imports / "utf16_xxe.xlsx"
    with zipfile.ZipFile(utf16_xxe, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE foo [<!ENTITY e "x">]><workbook/>'.encode("utf-16"),
        )
        zf.writestr("xl/_rels/workbook.xml.rels", "<Relationships/>")

    # 3. Corrupt deflate stream inside valid ZIP header (raises zlib.error) -> needs_review cleanly (NO errors)
    corrupt_deflate = imports / "corrupt_deflate.xlsx"
    _build_synthetic_xlsx(
        corrupt_deflate,
        [("Solicitud de auditoría-1", [["ID de cuenta", "Divisa de la cuenta", "Dinero en efectivo", "Equidad total"], ["12345/A999888", "EUR", "100.00", "100.00"]])],
    )
    raw_bytes = bytearray(corrupt_deflate.read_bytes())
    # Corrupt compressed payload bytes inside xl/workbook.xml entry (after 30-byte header + filename)
    wb_pos = raw_bytes.find(b"xl/workbook.xml")
    assert wb_pos > 0
    payload_start = wb_pos + len(b"xl/workbook.xml") + 2
    for i in range(payload_start, min(payload_start + 12, len(raw_bytes))):
        raw_bytes[i] ^= 0xFF
    corrupt_deflate.write_bytes(bytes(raw_bytes))

    # 4. Generic personal spreadsheet with bare "Stocks" column -> MUST NOT falsely match ClickTrade Audit Balance
    generic_stocks = imports / "personal_portfolio.xlsx"
    _build_synthetic_xlsx(
        generic_stocks,
        [("Portfolio", [["Account", "Currency", "Cash", "Stocks"], ["MyBroker", "USD", "500.00", "10000.00"]])],
    )

    # 5. Rich-text sharedStrings (<r><t>) with phonetic ruby (<rPh><t>) that MUST be excluded
    rich_audit = imports / "AuditRequest_9990003_2026-12-05_2026-12-05.xlsx"
    with zipfile.ZipFile(rich_audit, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Audit Request-9990003" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><r><t>Account </t></r><r><t>ID</t></r><rPh><t>PHONETIC_NOISE</t></rPh></si>"
            "<si><t>Account Currency</t></si>"
            "<si><t>Cash</t></si>"
            "<si><t>Total Equity</t></si>"
            "<si><t>88800/C777666</t></si>"
            "<si><t>EUR</t></si>"
            "</sst>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>2</v></c><c r="D1" t="s"><v>3</v></c></row>'
            '<row r="2"><c r="A2" t="s"><v>4</v></c><c r="B2" t="s"><v>5</v></c><c r="C2"><v>775.40</v></c><c r="D2"><v>5775.40</v></c></row>'
            "</sheetData></worksheet>",
        )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(oom_xlsx), "filename": oom_xlsx.name},
            {"local_path": str(xfd_xlsx), "filename": xfd_xlsx.name},
            {"local_path": str(utf16_xxe), "filename": utf16_xxe.name},
            {"local_path": str(corrupt_deflate), "filename": corrupt_deflate.name},
            {"local_path": str(generic_stocks), "filename": generic_stocks.name},
            {"local_path": str(rich_audit), "filename": rich_audit.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 1
    assert res["needs_review_count"] == 5
    assert res["errors"] == []
    acct = repo.get_account("clicktrade_7666")
    assert acct is not None
    assert acct["balance_local"] == 775.40
    assert acct["balance_as_of"] == "2026-12-05"


def test_clicktrade_loop2_regressions_dup_headers_placeholders_subaccounts_and_truncation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import zipfile

    from financial_planner.connectors.gdrive_statements import sha256_file

    repo = LedgerRepository(tmp_path / "ct_loop2.db")
    repo.upsert_fx_rate("2026-12-06", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "clicktrade",
            "name": "ClickTrade",
            "connector_type": "browser_fallback",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Duplicate "Divisa" column in Transactions XLSX (first column EUR must win over second blank/USD column!),
    #    non-numeric "Pending" amount skipped, footer "Total as of 2026-12-06" rejected, multi-currency sub-accounts separated
    tx_dup = imports / "Transactions_9990004_2026-01-01_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        tx_dup,
        [
            (
                "Transacciones",
                [
                    [
                        "Fecha de transacción",
                        "ID de cuenta",
                        "Tipo de transacción",
                        "Evento",
                        "Importe liquidado",
                        "Divisa",
                        "Instrumento",
                        "Símbolo del instrumento",
                        "Divisa",
                    ],
                    # First Divisa=EUR, second Divisa=USD -> MUST keep EUR!
                    ["46328", "12345/999888EUR", "Operar", "Venta -10 @ 20.00 USD", "180.00", "EUR", "Demo US Tech", "AAPL:xnas", "USD"],
                    # First Divisa=USD, second Divisa="" -> MUST keep USD!
                    ["46328", "12345/999888USD", "Transferencia de efectivo", "Depósito", "500.00", "USD", "", "", ""],
                    # Non-numeric text amount -> MUST be skipped (not 0.00 tx!)
                    ["46328", "12345/999888EUR", "Operar", "Compra 5 @ 10.00 EUR", "Pending", "EUR", "Demo Spain", "ANA:xmce", "EUR"],
                    # Footer row with date embedded in prose + blank account -> MUST be rejected by anchored date parser!
                    ["Total as of 2026-12-06", "", "Operar", "Total", "680.00", "EUR", "", "", ""],
                ],
            )
        ],
    )

    # 2. Multi-currency AuditRequest sub-accounts sharing last 4 digits (999888EUR vs 999888USD) + non-numeric cash skipped
    audit_sub = imports / "AuditRequest_9990004_2026-12-05_2026-12-05.xlsx"
    _build_synthetic_xlsx(
        audit_sub,
        [
            (
                "Solicitud de auditoría-9990004",
                [
                    ["ID de cuenta", "Divisa de la cuenta", "Dinero en efectivo", "Equidad total"],
                    ["12345/999888EUR", "EUR", "1,200.00", "11,200.00"],
                    ["12345/999888USD", "USD", "3,400.50", "8,400.50"],
                    ["12345/999888GBP", "GBP", "Unavailable", "0.00"],
                ],
            )
        ],
    )

    # 3. ClickTrade CSV:
    #    - Placeholder "–" in Símbolo falls back to ISIN (and summary row with "–" + blank ISIN skipped)
    #    - Semicolon-delimited rounded "Valor de Mercado" ("25.000 EUR") uses qty*price
    #    - Cross-currency USD Option in EUR account preserves contract-scaled Valor de mercado (EUR)
    ct_csv = imports / "Posiciones_06-dic.-2026_edge.csv"
    ct_csv.write_text(
        '"Instrumento";"Divisa";"Cantidad";"Precio actual";"Valor de mercado (EUR)";"Valor original (EUR)";"Precio de coste";"Símbolo";"Cuenta";"ISIN";"Tipo de activo"\n'
        '"Summary Row";"EUR";"100";"0";"0";"0";"0";"–";"12345/999888EUR";"–";"Acciones"\n'
        '"Demo Euro Fund";"EUR";"10";"50.00";"500.00";"450.00";"45.00";"–";"12345/999888EUR";"ES0123456789";"Fondos"\n'
        '"Demo US Call Option";"USD";"2";"5.00";"900.00";"700.00";"3.50";"OPTU:xcbo";"12345/999888EUR";"US9999999999";"Opciones sobre acciones"\n',
        encoding="utf-8",
    )
    ct_semi_rounded = imports / "Posiciones_06-dic.-2026_semi_rounded.csv"
    ct_semi_rounded.write_text(
        '"Instrumento";"Divisa";"Cantidad";"Precio actual";"Precio de coste";"Símbolo";"Cuenta";"Valor de Mercado";"Tipo de activo"\n'
        '"Demo Semi Bank";"EUR";"2000";"12,50";"5,00";"BBVA:xmce";"12345/999888EUR";"25.000 EUR";"Acciones"\n',
        encoding="utf-8",
    )

    # 4. Non-ClickTrade CSV with both "Investment Category" and "Asset Type" MUST preserve "Investment Category"
    generic_cat = imports / "generic_cat_priority.csv"
    generic_cat.write_text(
        "Symbol,Name,Quantity,Price,Market Value,Investment Category,Asset Type\n"
        "VOO,Vanguard S&P 500,5,500.00,2500.00,S&P 500,ETF\n",
        encoding="utf-8",
    )

    # 5. Security/fallback cases that MUST route to needs_review with ZERO errors:
    #    (a) Generic spreadsheet with bare ["Account", "Currency", "Cash", "Total Equity"]
    generic_equity_xlsx = imports / "personal_net_worth.xlsx"
    _build_synthetic_xlsx(
        generic_equity_xlsx,
        [("Summary", [["Account", "Currency", "Cash", "Total Equity"], ["Checking", "USD", "500.00", "2500.00"]])],
    )
    #    (b) Path traversal in workbook.xml.rels (Target="../../etc/passwd")
    traversal_xlsx = imports / "rels_traversal.xlsx"
    with zipfile.ZipFile(traversal_xlsx, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Audit Request-1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="../../etc/passwd"/>'
            "</Relationships>",
        )
    #    (c) Truncated deflate stream inside valid ZIP central directory (raises EOFError in ZipExtFile)
    truncated_xlsx = imports / "truncated_stream.xlsx"
    _build_synthetic_xlsx(
        truncated_xlsx,
        [("Audit Request-1", [["Account ID", "Account Currency", "Cash", "Total Equity"], ["12345/A999888", "EUR", "100.00", "100.00"]])],
    )
    # Re-pack with truncated compressed data size mismatch to trigger EOFError / BadZipFile cleanly
    with zipfile.ZipFile(truncated_xlsx, "r") as zin:
        wb_raw = zin.read("xl/workbook.xml")
    with zipfile.ZipFile(truncated_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        zout.writestr("xl/workbook.xml", wb_raw)
    trunc_bytes = bytearray(truncated_xlsx.read_bytes())
    # Chop compressed stream bytes while updating nothing -> triggers BadZipFile/EOFError cleanly
    truncated_xlsx.write_bytes(bytes(trunc_bytes[: len(trunc_bytes) // 2]))

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(tx_dup), "filename": tx_dup.name, "institution_id": "clicktrade"},
            {"local_path": str(audit_sub), "filename": audit_sub.name, "institution_id": "clicktrade"},
            {"local_path": str(ct_csv), "filename": ct_csv.name, "institution_id": "clicktrade"},
            {"local_path": str(ct_semi_rounded), "filename": ct_semi_rounded.name, "institution_id": "clicktrade"},
            {"local_path": str(generic_cat), "filename": generic_cat.name, "account_id": "gen_cat_acct"},
            {"local_path": str(generic_equity_xlsx), "filename": generic_equity_xlsx.name},
            {"local_path": str(traversal_xlsx), "filename": traversal_xlsx.name},
            {"local_path": str(truncated_xlsx), "filename": truncated_xlsx.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 5
    assert res["needs_review_count"] == 3
    assert res["errors"] == []

    # Multi-currency sub-accounts stayed distinct and did not overwrite each other
    eur_acct = repo.get_account("clicktrade_9888_eur")
    usd_acct = repo.get_account("clicktrade_9888_usd")
    assert eur_acct is not None and eur_acct["currency"] == "EUR" and eur_acct["balance_local"] == 1200.00
    assert eur_acct["name"] == "ClickTrade EUR (...9888)"
    assert usd_acct is not None and usd_acct["currency"] == "USD" and usd_acct["balance_local"] == 3400.50
    assert usd_acct["name"] == "ClickTrade USD (...9888)"
    assert repo.get_account("clicktrade_9888_gbp") is None

    # Duplicate "Divisa" column kept first column (EUR on sell, USD on deposit), and footer/Pending skipped
    eur_txs = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9888_eur"]
    usd_txs = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9888_usd"]
    assert len(eur_txs) == 1 and eur_txs[0]["currency"] == "EUR" and eur_txs[0]["amount_local"] == 180.00
    assert len(usd_txs) == 1 and usd_txs[0]["currency"] == "USD" and usd_txs[0]["amount_local"] == 500.00

    # Placeholder "–" fell back to ISIN, summary skipped, semicolon rounded "25.000 EUR" = 25000, cross-ccy option = 900 EUR
    by_key = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings(primary_only=False)}
    assert ("clicktrade_9888_eur", "–") not in by_key
    assert ("clicktrade_9888_eur", "ES0123456789") in by_key
    assert by_key[("clicktrade_9888_eur", "BBVA.MC")]["market_value_local"] == 25000.00
    assert by_key[("clicktrade_9888_eur", "OPTU")]["asset_category"] == "Options"
    assert by_key[("clicktrade_9888_eur", "OPTU")]["currency"] == "EUR"
    assert by_key[("clicktrade_9888_eur", "OPTU")]["market_value_local"] == 900.00
    assert by_key[("clicktrade_9888_eur", "OPTU")]["cost_basis_local"] == 700.00
    # Generic CSV preserved Investment Category ("S&P 500") ahead of Asset Type ("ETF")
    assert by_key[("gen_cat_acct", "VOO")]["asset_category"] == "S&P 500"

    # 6. MIME-only XLSX re-evaluation from needs_review (no .xlsx file extension)
    mime_only = imports / "clicktrade_audit_blob"
    _build_synthetic_xlsx(
        mime_only,
        [("Audit Request-9990005", [["Account ID", "Account Currency", "Cash", "Total Equity"], ["77700/D112233", "EUR", "610.00", "5610.00"]])],
    )
    ooxml_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "filename": mime_only.name,
            "mime_type": ooxml_mime,
            "file_hash_sha256": sha256_file(mime_only),
            "status": "needs_review",
            "raw_preview_text": "[Binary file; manual review]",
        }
    )
    # Re-ingest omitting mime_type from the manifest — stored existing_mime MUST still dispatch to clicktrade_xlsx!
    re_mime = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(mime_only), "filename": mime_only.name}],
        allowed_root=imports,
    )
    assert re_mime["parsed"] == 1
    assert re_mime["needs_review_count"] == 0
    mime_acct = repo.get_account("clicktrade_2233")
    assert mime_acct is not None and mime_acct["balance_local"] == 610.00

    # 7. Genuine EOFError from ZipExtFile.read() (truncated deflate stream) routes cleanly to needs_review with errors == []
    eof_xlsx = imports / "eof_deflate.xlsx"
    _build_synthetic_xlsx(
        eof_xlsx,
        [("Audit Request-9990006", [["Account ID", "Account Currency", "Cash", "Total Equity"], ["77700/D998877", "EUR", "100.00", "100.00"]])],
    )

    def _raise_eof(self: Any, n: int = -1) -> bytes:
        raise EOFError("truncated deflate stream")

    monkeypatch.setattr(zipfile.ZipExtFile, "read", _raise_eof)
    eof_res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(eof_xlsx), "filename": eof_xlsx.name}],
        allowed_root=imports,
    )
    assert eof_res["parsed"] == 0
    assert eof_res["needs_review_count"] == 1
    assert eof_res["errors"] == []


def test_clicktrade_loop3_regressions_options_bonds_cash_placeholder_and_xlsx_numbers(tmp_path: Path) -> None:
    import asyncio

    from financial_planner.connectors.market_data import MarketDataConnector

    repo = LedgerRepository(tmp_path / "ct_loop3.db")
    repo.upsert_fx_rate("2026-12-06", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "clicktrade",
            "name": "ClickTrade",
            "connector_type": "browser_fallback",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. Same-currency EUR Option + EUR Bond + USD Bond in EUR ClickTrade CSV:
    #    - Cost basis must come from Valor original (EUR) (NOT 100x off via Precio de coste * qty!)
    #    - market_price_local must be mv_local / qty so MarketDataConnector carry-forward preserves exact value
    #    - Standalone USD sub-account (12345/999888 USD) keeps account currency = USD
    ct_deriv = imports / "Posiciones_06-dic.-2026_derivs.csv"
    ct_deriv.write_text(
        '"Instrumento","Divisa","Cantidad","Precio actual","Valor de mercado (EUR)","Valor original (EUR)","Precio de coste","Símbolo","Cuenta","Tipo de activo"\n'
        '"Demo Euro Call","EUR","2","5.00","1000.00","700.00","3.50","EOPT:xmce","12345/A999888","Opciones sobre acciones"\n'
        '"Demo Euro Bond","EUR","10000","98.50","9850.00","9700.00","97.00","EBOND:xetr","12345/A999888","Bonos"\n'
        '"Demo US Bond","USD","10000","98.50","8954.55","8800.00","97.00","UBOND:xnys","12345/A999888","Bonos"\n'
        '"Demo Spain Equity","EUR","10","20.00","200.00","150.00","15.00","ANA:xmce","12345/A999888","Acciones"\n'
        '"Demo US Stock Sub","USD","5","100.00","454.55","400.00","80.00","AAPL:xnas","12345/999888 USD","Acciones"\n',
        encoding="utf-8",
    )

    # 2. Brokerage CSV cash sweep row with placeholder Symbol="--" MUST NOT be dropped!
    cash_placeholder_csv = imports / "broker_cash_placeholder.csv"
    cash_placeholder_csv.write_text(
        '"Symbol","Description","Quantity","Price","Market Value","Asset Type"\n'
        '"VOO","Vanguard S&P 500","5","500.00","$2,500.00","Equity"\n'
        '"--","Cash Sweep","--","--","$1,200.00","Cash and Money Market"\n',
        encoding="utf-8",
    )

    # 3. ClickTrade XLSX numeric edge cases: scientific notation (-1.42E-14, 1.5E+06), CHF currency, malformed "1.2.3", invalid "#N/A" currency
    sci_audit = imports / "AuditRequest_9990007_2026-12-06_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        sci_audit,
        [
            (
                "Solicitud de auditoría-9990007",
                [
                    ["ID de cuenta", "Divisa de la cuenta", "Dinero en efectivo", "Equidad total"],
                    ["12345/A999881", "EUR", "-1.4210854715202004E-14", "1000.00"],
                    ["12345/A999882", "CHF", "100.00 CHF", "100.00"],
                    ["12345/A999883", "EUR", "1.5E+03", "1500.00"],
                    ["12345/A999884", "EUR", "1.2.3", "100.00"],
                    ["12345/999885USD", "#N/A", "250.00", "250.00"],
                ],
            )
        ],
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(ct_deriv), "filename": ct_deriv.name, "institution_id": "clicktrade"},
            {"local_path": str(cash_placeholder_csv), "filename": cash_placeholder_csv.name, "account_id": "sweep_acct"},
            {"local_path": str(sci_audit), "filename": sci_audit.name, "institution_id": "clicktrade"},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 3
    assert res["needs_review_count"] == 0
    assert res["errors"] == []

    by_key = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings(primary_only=False)}
    # EUR Option & Bonds: exact cost_basis_local AND per-unit market_price_local
    eopt = by_key[("clicktrade_9888", "EOPT.MC")]
    assert eopt["market_value_local"] == 1000.00
    assert eopt["cost_basis_local"] == 700.00
    assert abs(eopt["market_price_local"] - 500.0) < 1e-6
    assert eopt["raw_asset_class"] == "OPT"
    assert eopt["source_category"] is None

    ebond = by_key[("clicktrade_9888", "EBOND.DE")]
    assert ebond["market_value_local"] == 9850.00
    assert ebond["cost_basis_local"] == 9700.00
    assert abs(ebond["market_price_local"] - 0.985) < 1e-6
    assert ebond["raw_asset_class"] == "BOND"

    ubond = by_key[("clicktrade_9888", "UBOND")]
    assert ubond["currency"] == "EUR"
    assert ubond["market_value_local"] == 8954.55
    assert ubond["cost_basis_local"] == 8800.00
    assert abs(ubond["market_price_local"] - 0.895455) < 1e-6
    assert ubond["raw_asset_class"] == "BOND"

    # Carrying forward unquoted bonds during MarketDataConnector.sync() MUST preserve ~9,850 and ~8,954.55 (NOT 985,000!)
    # AND preserve raw_asset_class so Reset-to-Auto restores Options / US Fixed Income cleanly.
    md = MarketDataConnector(
        benchmarks=[],
        price_fetcher=lambda sym: 1.10 if sym == "EURUSD=X" else (21.0 if sym == "ANA.MC" else None),
    )
    asyncio.run(md.sync({"id": "market_data_global", "connector_type": "market_data"}, repo, force=True))
    after_md = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings(primary_only=False)}
    assert abs(after_md[("clicktrade_9888", "EBOND.DE")]["market_value_local"] - 9850.00) < 0.05
    assert abs(after_md[("clicktrade_9888", "UBOND")]["market_value_local"] - 8954.55) < 0.05
    assert after_md[("clicktrade_9888", "EOPT.MC")]["raw_asset_class"] == "OPT"
    assert after_md[("clicktrade_9888", "EBOND.DE")]["raw_asset_class"] == "BOND"
    repo.set_ticker_category("EOPT.MC", "Tech")
    repo.set_ticker_category("EBOND.DE", "Cash")
    assert repo.delete_ticker_category("EOPT.MC", reclassify=True)["new_category"] == "Options"
    assert repo.delete_ticker_category("EBOND.DE", reclassify=True)["new_category"] == "US Fixed Income"

    # Standalone space-separated USD sub-account got USD account currency
    sub_usd = repo.get_account("clicktrade_9888_usd")
    assert sub_usd is not None and sub_usd["currency"] == "USD"

    # Placeholder "--" cash sweep row was NOT dropped
    sweep_acct = repo.get_account("sweep_acct")
    assert sweep_acct is not None and sweep_acct["balance_local"] == 1200.00

    # XLSX scientific notation (clamped positive zero), CHF, malformed "1.2.3" rejection, and #N/A currency fallback
    import math

    a1 = repo.get_account("clicktrade_9881")
    a2 = repo.get_account("clicktrade_9882")
    a3 = repo.get_account("clicktrade_9883")
    a5 = repo.get_account("clicktrade_9885_usd")
    assert a1 is not None and a1["balance_local"] == 0.0 and math.copysign(1.0, a1["balance_local"]) > 0
    assert a2 is not None and a2["currency"] == "CHF" and a2["balance_local"] == 100.00
    assert a3 is not None and a3["balance_local"] == 1500.00
    assert repo.get_account("clicktrade_9884") is None  # malformed "1.2.3" skipped!
    assert a5 is not None and a5["currency"] == "USD" and a5["balance_local"] == 250.00


def test_clicktrade_loop4_regressions_bond_etf_leading_zero_and_xlsx_edge_guards(tmp_path: Path) -> None:
    import asyncio

    from financial_planner.connectors.market_data import MarketDataConnector
    from financial_planner.connectors.statement_parsers.broker_csv_ofx import mask_clicktrade_account_id

    repo = LedgerRepository(tmp_path / "ct_loop4.db")
    repo.upsert_fx_rate("2026-12-06", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "clicktrade",
            "name": "ClickTrade",
            "connector_type": "browser_fallback",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )
    imports = tmp_path / "imports"
    imports.mkdir()

    # 1. USD Bond ETF in EUR ClickTrade account + EUR Bond ETF without Valor original + REIT-named individual bond
    #    + leading-zero "0.500 EUR" value + placeholder Divisa="–"
    ct_etf = imports / "Posiciones_06-dic.-2026_bond_etf.csv"
    ct_etf.write_text(
        '"Instrumento","Divisa","Cantidad","Precio actual","Valor de mercado (EUR)","Valor original (EUR)","Precio de coste","Símbolo","Cuenta","Tipo de activo"\n'
        '"Vanguard Total Bond Market ETF","USD","100","75.00","6818.18","6500.00","71.50","BND:xnas","12345/A999888","Productos cotizados (ETF, ETC, ETN)"\n'
        '"iShares Core Euro Govt Bond UCITS ETF","EUR","50","100.00","5000.00","","95.00","EGBE:xetr","12345/A999888","ETF"\n'
        '"Demo REIT Corp 5% 2029","EUR","10000","98.00","9800.00","9600.00","96.00","RBND:xetr","12345/A999888","Bonos"\n'
        '"Demo Micro Cap","–","1","0","0.500 EUR","","","MCAP:xmce","12345/A999888","Acciones"\n',
        encoding="utf-8",
    )

    # 2. US non-ClickTrade CSV with 3-decimal "1.500 USD" MUST stay 1.50 (NOT 1500.0!)
    us_three_dec = imports / "us_three_dec.csv"
    us_three_dec.write_text(
        "Symbol,Name,Quantity,Price,Market Value\n"
        "PENNY,Demo Micro US,1,1.500,1.500 USD\n",
        encoding="utf-8",
    )

    # 3. ClickTrade XLSX with placeholder account "–" and embedded currency "12EUR34" MUST be skipped cleanly
    edge_audit = imports / "AuditRequest_9990008_2026-12-06_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        edge_audit,
        [
            (
                "Solicitud de auditoría-9990008",
                [
                    ["ID de cuenta", "Divisa de la cuenta", "Dinero en efectivo", "Equidad total"],
                    ["12345/A999888", "EUR", "500.00", "25000.00"],
                    ["–", "EUR", "9999.00", "9999.00"],
                    ["12345/A999889", "EUR", "12EUR34", "1234.00"],
                ],
            )
        ],
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(ct_etf), "filename": ct_etf.name, "institution_id": "clicktrade"},
            {"local_path": str(us_three_dec), "filename": us_three_dec.name, "account_id": "us_micro"},
            {"local_path": str(edge_audit), "filename": edge_audit.name, "institution_id": "clicktrade"},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 3
    assert res["needs_review_count"] == 0
    assert res["errors"] == []

    by_key = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings(primary_only=False)}

    # USD Bond ETF stayed in USD with USD cost basis and ZERO FX double-multiplication after MarketDataConnector.sync()!
    bnd = by_key[("clicktrade_9888", "BND")]
    assert bnd["asset_category"] == "US Fixed Income"
    assert bnd["currency"] == "USD"
    assert bnd["market_value_local"] == 7500.00
    assert bnd["cost_basis_local"] == 7150.00

    # EUR Bond ETF without Valor original kept commission-adjusted cost_basis_local from Precio de coste
    egbe = by_key[("clicktrade_9888", "EGBE.DE")]
    assert egbe["asset_category"] == "US Fixed Income"
    assert egbe["cost_basis_local"] == 4750.00

    # Individual bond whose name contains "REIT" still stayed contract-scaled (NOT 100x inflated!)
    rbnd = by_key[("clicktrade_9888", "RBND.DE")]
    assert rbnd["market_value_local"] == 9800.00
    assert rbnd["cost_basis_local"] == 9600.00
    assert abs(rbnd["market_price_local"] - 0.98) < 1e-6

    # Leading-zero "0.500 EUR" stayed 0.50 (NOT 500.0) and placeholder Divisa="–" fell back to EUR
    mcap = by_key[("clicktrade_9888", "MCAP.MC")]
    assert mcap["currency"] == "EUR"
    assert mcap["market_value_local"] == 0.50

    # US 3-decimal "1.500 USD" stayed 1.50 (NOT 1500.0)
    penny = by_key[("us_micro", "PENNY")]
    assert penny["market_value_local"] == 1.50

    # MarketDataConnector.sync() refreshes BND in USD accurately (~$7,600 USD, NOT EUR-multiplied!)
    md = MarketDataConnector(
        benchmarks=[],
        price_fetcher=lambda sym: 1.10 if sym == "EURUSD=X" else (76.0 if sym == "BND" else None),
    )
    asyncio.run(md.sync({"id": "market_data_global", "connector_type": "market_data"}, repo, force=True))
    after_md = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings(primary_only=False)}
    assert after_md[("clicktrade_9888", "BND")]["currency"] == "USD"
    assert after_md[("clicktrade_9888", "BND")]["market_value_usd"] == 7600.00
    assert abs(after_md[("clicktrade_9888", "RBND.DE")]["market_value_local"] - 9800.00) < 0.05

    # Placeholder "–" account row and embedded "12EUR34" row were skipped cleanly
    assert repo.get_account("clicktrade_9888")["balance_local"] == 500.00  # type: ignore[index]
    assert repo.get_account("clicktrade") is None
    assert repo.get_account("clicktrade_account") is None
    assert repo.get_account("clicktrade_9889") is None

    # 4-digit account with trailing currency tag does not double-append "_usd"
    assert mask_clicktrade_account_id("9888USD") == "9888usd"

    # Placeholder Account="--" in CSV falls back to default_account_id (not acc_id="--"),
    # and Transactions XLSX summary footer with valid date + Evento="Total" is skipped cleanly
    placeholder_acct_csv = imports / "placeholder_acct.csv"
    placeholder_acct_csv.write_text(
        "Account,Symbol,Quantity,Price,Market Value\n"
        "--,VTI,2,300.00,600.00\n",
        encoding="utf-8",
    )
    footer_tx_xlsx = imports / "Transactions_9990009_2026-01-01_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        footer_tx_xlsx,
        [
            (
                "Transacciones",
                [
                    ["Fecha de transacción", "ID de cuenta", "Tipo de transacción", "Evento", "Importe liquidado", "Divisa"],
                    ["2026-12-06", "12345/A999888", "Transferencia de efectivo", "Depósito", "100.00", "EUR"],
                    ["2026-12-06", "", "Total", "Total", "100.00", "EUR"],
                ],
            )
        ],
    )
    nit_res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(placeholder_acct_csv), "filename": placeholder_acct_csv.name, "account_id": "fallback_acct"},
            {"local_path": str(footer_tx_xlsx), "filename": footer_tx_xlsx.name, "institution_id": "clicktrade"},
        ],
        allowed_root=imports,
    )
    assert nit_res["parsed"] == 2
    assert repo.get_account("--") is None
    assert repo.get_account("fallback_acct") is not None
    assert repo.get_account("clicktrade") is None
    assert len([t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9888"]) == 1


def test_clicktrade_pr22_review_comment_regressions(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ct_pr22.db")
    repo.upsert_fx_rate("2026-12-06", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "clicktrade",
            "name": "ClickTrade",
            "connector_type": "browser_fallback",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )
    repo.upsert_institution(
        {
            "id": "saxo",
            "name": "Saxo Bank",
            "connector_type": "browser_fallback",
            "country_group": "EU",
            "require_vpn_match": False,
        }
    )
    imports = tmp_path / "imports"
    saxo_dir = imports / "manual" / "saxo"
    saxo_dir.mkdir(parents=True)

    # 1. Generic English broker CSVs (Current Price + Market Value (USD), Instrument + Cost Price)
    #    MUST NOT be detected as clicktrade_csv or attached to clicktrade!
    gen_curr = imports / "generic_curr_price.csv"
    gen_curr.write_text(
        "Symbol,Quantity,Current Price,Market Value (USD),Account\n"
        "VOO,10,500.00,5000.00,ACCT-99881122\n",
        encoding="utf-8",
    )
    gen_inst = imports / "generic_instrument_cost.csv"
    gen_inst.write_text(
        "Instrument,Symbol,Quantity,Cost Price,Market Value (USD),Account\n"
        "Demo ETF,VTI,5,250.00,1500.00,ACCT-99883344\n",
        encoding="utf-8",
    )

    # 2. Saxo-format files saved under imports/manual/saxo/ MUST attach to `saxo` (NOT `clicktrade`!)
    #    and update `saxo` freshness while leaving `clicktrade` untouched!
    saxo_audit = saxo_dir / "AuditRequest_9990010_2026-12-06_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        saxo_audit,
        [
            (
                "Solicitud de auditoría-9990010",
                [
                    ["ID de cuenta", "Divisa de la cuenta", "Dinero en efectivo", "Equidad total"],
                    # Repeated rows for same masked account -> MUST sum (1000 + 500 = 1500), plus rounded EU text cells!
                    ["12345/A999111", "EUR", "1.000 EUR", "10000.00"],
                    ["12345/A999111", "EUR", "500.00", "5000.00"],
                    # Mismatched currency duplicate row -> skipped with warning, does NOT add USD to EUR!
                    ["12345/A999111", "USD", "999.00", "999.00"],
                    # Rounded EU thousands text cell ("25.000 EUR" -> 25000.0, NOT 25.0!)
                    ["12345/A999222", "EUR", "25.000 EUR", "25000.00"],
                    # Multi-dot EU thousands ("1.250.000" -> 1250000.0) & leading-zero ("0.500 EUR" -> 0.5)
                    ["12345/A999333", "EUR", "1.250.000", "1250000.00"],
                    ["12345/A999444", "EUR", "0.500 EUR", "0.50"],
                    # Negative EU-thousands variants & malformed double-sign / sign-with-parens rejection
                    ["12345/A999555", "EUR", "-EUR 1.000", "-1000.00"],
                    ["12345/A999666", "EUR", "(2.000 EUR)", "-2000.00"],
                    ["12345/A999777", "EUR", "(-2.000 EUR)", "-2000.00"],
                    ["12345/A999888", "EUR", "--100.00", "-100.00"],
                    ["12345/A999778", "EUR", "+(2.000 EUR)", "-2000.00"],
                    ["12345/A999779", "EUR", "-(2.000 EUR)", "-2000.00"],
                ],
            )
        ],
    )

    # Customized English Saxo Positions CSV omitting BOTH L/S and Original value inside lowercase `saxobank` folder
    # with a brand-new account (12345/A999193) AND existing account (12345/A999111) -> MUST resolve to `saxo`!
    saxo_lower_dir = imports / "manual" / "saxobank"
    saxo_lower_dir.mkdir(parents=True)
    saxo_pos = saxo_lower_dir / "Positions_06-Dec-2026_minimal.csv"
    saxo_pos.write_text(
        "Exported from SaxoTrader\n\n"
        '"Instrument","Currency","Amount","Current price","Market value (EUR)","Cost price","Symbol","Account","Asset type"\n'
        '"Demo Euro Stock","EUR","10","100.00","1000.00","80.00","ANA:xmce","12345/A999111","Stocks"\n'
        '"Demo Brand New SaxoBank","EUR","5","50.00","250.00","40.00","SAN:xmce","12345/A999193","Stocks"\n',
        encoding="utf-8",
    )
    # CamelCase `SaxoBank` folder (in separate subdir so case-insensitive Windows/macOS filesystems keep both)
    saxo_camel_dir = imports / "camel" / "SaxoBank"
    saxo_camel_dir.mkdir(parents=True)
    saxo_camel_pos = saxo_camel_dir / "Positions_06-Dec-2026_camel.csv"
    saxo_camel_pos.write_text(
        '"Instrument","Currency","Amount","Current price","Market value (EUR)","Symbol","Account"\n'
        '"Demo Camel Stock","EUR","4","25.00","100.00","ELE:xmce","12345/A999192"\n',
        encoding="utf-8",
    )
    # Unrelated word `saxophone` MUST NOT trigger Saxo/ClickTrade profile or institution
    non_saxo_csv = imports / "saxophone_positions.csv"
    non_saxo_csv.write_text(
        "Symbol,Quantity,Current Price,Market Value (USD),Account\n"
        "SPY,2,500.00,1000.00,ACCT-99885566\n",
        encoding="utf-8",
    )
    # Non-positions dividend/cash CSV inside imports/manual/saxo/ with "Amount" and NO price/value col
    # MUST NOT fabricate phantom holdings (must route cleanly to needs_review!)
    saxo_non_pos_csv = saxo_dir / "CashDividends_2026.csv"
    saxo_non_pos_csv.write_text(
        "Value Date,Account,Instrument,Symbol,Event,Currency,Amount\n"
        "2026-12-01,12345/A999111,Demo US Corp,AAPL:xnas,Cash Dividend,USD,125.00\n",
        encoding="utf-8",
    )
    # Saxo-compound filename directly inside imports/ MUST resolve via filename stem to `saxo` (not `clicktrade`)
    saxo_named_audit = imports / "SaxoTraderGO_AuditRequest_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        saxo_named_audit,
        [
            (
                "Audit Request-9990012",
                [
                    ["Account ID", "Account Currency", "Cash", "Total Equity"],
                    ["12345/A999195", "EUR", "325.00", "325.00"],
                ],
            )
        ],
    )

    # 3. Transactions XLSX with BOTH "Divisa" (USD instrument currency) AND "Divisa de la cuenta" (EUR settlement)
    #    plus unrecognized corporate-action events ("Cash Merger" +1200, "Reorganización" -25),
    #    cash-in-lieu ("sell"), Transactions-first account creation, and blank Divisa de la cuenta + sub-account tag
    saxo_tx = saxo_dir / "Transactions_9990010_2026-01-01_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        saxo_tx,
        [
            (
                "Transacciones",
                [
                    [
                        "Fecha de transacción",
                        "ID de cuenta",
                        "Tipo de transacción",
                        "Evento",
                        "Importe liquidado",
                        "Divisa",
                        "Divisa de la cuenta",
                        "Instrumento",
                        "Símbolo del instrumento",
                    ],
                    # Sold AAPL (USD instrument) settled in EUR account -> MUST book as 180.00 EUR and keep account EUR!
                    ["46328", "12345/A999111", "Operar", "Venta -1 @ 200.00 USD", "180.00", "USD", "EUR", "Demo US Corp", "AAPL:xnas"],
                    # Unrecognized corporate action cash -> neutral `corporate_action` (neither dividend nor TWR deposit/withdrawal!)
                    ["46328", "12345/A999111", "Corporate Action", "Cash Merger", "1200.00", "EUR", "EUR", "Demo Target SA", "ANA:xmce"],
                    ["46328", "12345/A999111", "Acción corporativa", "Reorganización", "-25.00", "EUR", "EUR", "Demo Target SA", "ANA:xmce"],
                    ["46328", "12345/A999111", "Corporate Action", "Cash in Lieu", "15.50", "EUR", "EUR", "Demo SpinCo", "ANA:xmce"],
                    ["46328", "12345/A999111", "Acción corporativa", "Pago de fracción", "12.25", "EUR", "EUR", "Demo SpinCo", "ANA:xmce"],
                    # Spanish stock split ("Fraccionamiento") MUST stay corporate_action (NOT match "fraccion" -> sell!)
                    ["46328", "12345/A999111", "Acción corporativa", "Fraccionamiento 2:1", "0.00", "EUR", "EUR", "Demo Split SA", "ANA:xmce"],
                    # Unknown top-level transaction type -> neutral `other` / `Uncategorized`
                    ["46328", "12345/A999111", "Ajuste administrativo", "Manual Credit", "10.00", "EUR", "EUR", "", ""],
                    # Blank Divisa de la cuenta on existing EUR non-tagged account -> uses known EUR currency (NOT USD!)
                    ["46328", "12345/A999111", "Operar", "Venta -1 @ 20.00 USD", "18.00", "USD", "", "Demo US Corp", "AAPL:xnas"],
                    # Brand-new Transactions-first account where Row 1 has blank Divisa de la cuenta and Row 2 has EUR -> both book EUR!
                    ["46328", "12345/A999199", "Operar", "Venta -1 @ 100.00 USD", "90.00", "USD", "", "Demo US Corp", "AAPL:xnas"],
                    ["46329", "12345/A999199", "Operar", "Venta -1 @ 100.00 USD", "91.00", "USD", "EUR", "Demo US Corp", "AAPL:xnas"],
                    # Blank Divisa de la cuenta on row with sub-account currency tag -> prefers EUR tag over generic USD!
                    ["46328", "12345/999198EUR", "Operar", "Venta -1 @ 50.00 USD", "45.00", "USD", "", "Demo US Corp", "AAPL:xnas"],
                ],
            )
        ],
    )

    # Generic-only Divisa="USD" transaction against existing EUR account MUST preserve EUR account currency,
    # blank generic Divisa on existing USD account MUST preserve USD, AND brand-new USD account with Row 1 USD
    # + Row 2 blank generic Divisa MUST keep USD on Row 2 (not drop to EUR)!
    repo.upsert_account(
        {
            "id": "clicktrade_9194",
            "institution_id": "saxo",
            "name": "Saxo USD (...9194)",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 400.0,
        }
    )
    saxo_tx_generic = saxo_dir / "Transactions_9990011_2026-01-01_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        saxo_tx_generic,
        [
            (
                "Transacciones",
                [
                    ["Fecha de transacción", "ID de cuenta", "Tipo de transacción", "Evento", "Importe liquidado", "Divisa"],
                    ["46329", "12345/A999111", "Operar", "Venta -1 @ 50.00 USD", "50.00", "USD"],
                    ["46329", "12345/A999194", "Operar", "Venta -1 @ 40.00 USD", "40.00", ""],
                    ["46328", "12345/A999191", "Operar", "Venta -1 @ 30.00 USD", "30.00", "USD"],
                    ["46329", "12345/A999191", "Operar", "Venta -1 @ 20.00 USD", "20.00", ""],
                ],
            )
        ],
    )

    # Ambiguous mixed saxo+clicktrade filename MUST fall back to statement_imports (never tie-break to saxo or clicktrade!)
    ambig_mixed_audit = imports / "clicktrade_saxo_AuditRequest_2026-12-06.xlsx"
    _build_synthetic_xlsx(
        ambig_mixed_audit,
        [
            (
                "Audit Request-9990013",
                [
                    ["Account ID", "Account Currency", "Cash", "Total Equity"],
                    ["12345/A999190", "EUR", "111.00", "111.00"],
                ],
            )
        ],
    )

    # Seed an unrelated EUR checking account with a same-day -1200.00 EUR rent expense to verify
    # Cash Merger (+1200.00 EUR) is NEVER falsely paired as an internal transfer by analyze_spending!
    repo.upsert_account(
        {
            "id": "es_checking_demo",
            "institution_id": "clicktrade",
            "name": "Demo Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 5000.0,
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "es_checking_demo",
            "external_tx_id": "rent_2026_11_02",
            "booking_date": "2026-11-02",
            "amount_local": -1200.00,
            "currency": "EUR",
            "amount_usd": -1320.00,
            "amount_eur": -1200.00,
            "merchant": "Landlord SA",
            "description": "Monthly Rent",
            "category": "Housing",
            "tx_type": "spend",
            "source": "test",
        }
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(gen_curr), "filename": gen_curr.name},
            {"local_path": str(gen_inst), "filename": gen_inst.name},
            {"local_path": str(non_saxo_csv), "filename": non_saxo_csv.name},
            {"local_path": str(saxo_non_pos_csv), "filename": saxo_non_pos_csv.name},
            {"local_path": str(saxo_audit), "filename": saxo_audit.name},
            {"local_path": str(saxo_named_audit), "filename": saxo_named_audit.name},
            {"local_path": str(ambig_mixed_audit), "filename": ambig_mixed_audit.name},
            {"local_path": str(saxo_pos), "filename": saxo_pos.name},
            {"local_path": str(saxo_camel_pos), "filename": saxo_camel_pos.name},
            {"local_path": str(saxo_tx), "filename": saxo_tx.name},
            {"local_path": str(saxo_tx_generic), "filename": saxo_tx_generic.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 10
    assert res["needs_review_count"] == 1
    assert res["needs_review"][0]["filename"] == saxo_non_pos_csv.name
    assert res["errors"] == []

    # Generic English CSVs (including unrelated `saxophone_positions.csv`) stayed broker_csv_ofx + USD under statement_imports
    a_gen1 = repo.get_account("broker_1122")
    a_gen2 = repo.get_account("broker_3344")
    a_gen3 = repo.get_account("broker_5566")
    assert a_gen1 is not None and a_gen1["institution_id"] == "statement_imports" and a_gen1["currency"] == "USD"
    assert a_gen2 is not None and a_gen2["institution_id"] == "statement_imports" and a_gen2["currency"] == "USD"
    assert a_gen3 is not None and a_gen3["institution_id"] == "statement_imports" and a_gen3["currency"] == "USD"

    # Lowercase `saxobank/`, CamelCase `SaxoBank/`, and `saxotrader_*` brand-new accounts all attached to `saxo`!
    a193 = repo.get_account("clicktrade_9193")
    a192 = repo.get_account("clicktrade_9192")
    assert a193 is not None and a193["institution_id"] == "saxo"
    assert a192 is not None and a192["institution_id"] == "saxo"
    # Non-positions dividend CSV inside imports/manual/saxo/ did NOT create a phantom AAPL holding!
    assert all(h["normalized_ticker"] != "AAPL" for h in repo.list_latest_holdings(primary_only=False))

    # Parent-folder hint routed Saxo files (including no-L/S English CSV!) to `saxo` and updated only `saxo` freshness
    ct_inst = repo.get_institution("clicktrade")
    saxo_inst = repo.get_institution("saxo")
    assert ct_inst is not None and ct_inst["last_synced_at"] is None
    assert saxo_inst is not None and saxo_inst["last_sync_status"] == "ok" and saxo_inst["last_synced_at"] is not None

    # Repeated account rows summed (1000 + 500 = 1500 EUR), mismatched USD row skipped with warning,
    # rounded EU & negative EU text cells parsed accurately, and double-sign rows rejected
    a111 = repo.get_account("clicktrade_9111")
    a222 = repo.get_account("clicktrade_9222")
    a333 = repo.get_account("clicktrade_9333")
    a444 = repo.get_account("clicktrade_9444")
    a555 = repo.get_account("clicktrade_9555")
    a666 = repo.get_account("clicktrade_9666")
    assert a111 is not None and a111["institution_id"] == "saxo" and a111["currency"] == "EUR" and a111["balance_local"] == 1500.00
    assert a222 is not None and a222["balance_local"] == 25000.00  # NOT 25.00!
    assert a333 is not None and a333["balance_local"] == 1250000.00
    assert a444 is not None and a444["balance_local"] == 0.50
    assert a555 is not None and a555["balance_local"] == -1000.00
    assert a666 is not None and a666["balance_local"] == -2000.00
    assert repo.get_account("clicktrade_9777") is None  # "(-2.000 EUR)" rejected!
    assert repo.get_account("clicktrade_9888") is None  # "--100.00" rejected!
    assert repo.get_account("clicktrade_9778") is None  # "+(2.000 EUR)" rejected!
    assert repo.get_account("clicktrade_9779") is None  # "-(2.000 EUR)" rejected!
    a195 = repo.get_account("clicktrade_9195")
    assert a195 is not None and a195["institution_id"] == "saxo" and a195["balance_local"] == 325.00
    audit_docs = [d for d in repo.list_ingested_documents() if d["filename"] == saxo_audit.name]
    assert len(audit_docs) == 1
    assert any("mismatched currency 'USD'" in w for w in (audit_docs[0]["extracted_summary"] or {}).get("warnings", []))

    # Holdings from English no-L/S Saxo CSV unified cleanly onto clicktrade_9111 (not split to broker_9111!)
    assert repo.get_account("broker_9111") is None
    saxo_holdings = [h for h in repo.list_latest_holdings(primary_only=False) if h["account_id"] == "clicktrade_9111"]
    assert len(saxo_holdings) == 1 and saxo_holdings[0]["normalized_ticker"] == "ANA.MC"

    # Transactions-first account creation (Row 1 blank Divisa de la cuenta + Row 2 EUR -> both EUR!) + sub-account tag
    a199 = repo.get_account("clicktrade_9199")
    a198 = repo.get_account("clicktrade_9198_eur")
    assert a199 is not None and a199["currency"] == "EUR"
    txs_199 = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9199"]
    assert len(txs_199) == 2 and all(t["currency"] == "EUR" for t in txs_199)
    assert a198 is not None and a198["currency"] == "EUR"
    txs_198 = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9198_eur"]
    assert len(txs_198) == 1 and txs_198[0]["currency"] == "EUR"
    # Blank generic Divisa on existing USD account AND Row-2 blank on brand-new USD account preserved USD!
    txs_194 = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9194"]
    assert len(txs_194) == 1 and txs_194[0]["currency"] == "USD"
    txs_191 = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9191"]
    assert len(txs_191) == 2 and all(t["currency"] == "USD" for t in txs_191)
    # Mixed clicktrade_saxo filename stayed on statement_imports (never silently tie-broken)
    a190 = repo.get_account("clicktrade_9190")
    assert a190 is not None and a190["institution_id"] == "statement_imports"

    # Explicit Saxo path when NO Saxo institution is enabled (only clicktrade) MUST fall back to statement_imports
    repo2 = LedgerRepository(tmp_path / "ct_only.db")
    repo2.upsert_institution(
        {
            "id": "clicktrade",
            "name": "ClickTrade",
            "connector_type": "browser_fallback",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )
    res_ct_only = ingest_document_manifest(
        repo2,
        source="browser_download",
        manifest=[{"local_path": str(saxo_named_audit), "filename": saxo_named_audit.name}],
        allowed_root=imports,
    )
    assert res_ct_only["parsed"] == 1
    assert repo2.get_account("clicktrade_9195")["institution_id"] == "statement_imports"  # type: ignore[index]
    assert repo2.get_institution("clicktrade")["last_synced_at"] is None  # type: ignore[index]

    # Transactions booked in EUR account currency; unrecognized corporate actions mapped neutrally as `corporate_action`
    txs_111 = [t for t in repo.list_transactions() if t["account_id"] == "clicktrade_9111"]
    assert len(txs_111) == 9
    sell_txs = [t for t in txs_111 if t["tx_type"] == "sell"]
    assert len(sell_txs) == 5  # AAPL sell + Cash in Lieu + Pago de fracción + blank-acct-ccy EUR sell + generic USD sell
    assert any(t["amount_local"] == 12.25 for t in sell_txs)
    aapl_sell = next(t for t in sell_txs if t["amount_local"] == 180.00)
    assert aapl_sell["currency"] == "EUR" and abs(aapl_sell["amount_usd"] - 198.00) < 0.02
    blank_acct_ccy_sell = next(t for t in sell_txs if t["amount_local"] == 18.00)
    assert blank_acct_ccy_sell["currency"] == "EUR"  # Used known EUR account currency instead of instrument USD!
    ca_txs = [t for t in txs_111 if t["tx_type"] == "corporate_action"]
    assert len(ca_txs) == 3  # Cash Merger + Reorganización + Fraccionamiento 2:1
    assert {t["amount_local"] for t in ca_txs} == {1200.00, -25.00, 0.00}
    assert all(t["category"] == "Investment" for t in ca_txs)
    other_txs = [t for t in txs_111 if t["tx_type"] == "other"]
    assert len(other_txs) == 1 and other_txs[0]["category"] == "Uncategorized" and other_txs[0]["amount_local"] == 10.00

    # Verify Cash Merger (+1200 EUR corporate_action) does NOT falsely pair with same-day -1200 EUR checking rent
    # AND is NOT treated as an external deposit/withdrawal cashflow by Portfolio Analyst TWR/XIRR!
    spend = analyze_spending(repo, start_date="2026-11-01", end_date="2026-11-30", currency="EUR")
    assert spend["summary"]["total_spend_eur"] == 1200.00
    assert spend["summary"]["internal_transfers_excluded_count"] == 0
    assert repo.list_transactions(tx_types=["deposit", "withdrawal"]) == []


def test_mortgage_pdf_monotonic_csv_hoa_csv_pdf_and_pm_csv_with_broker_isolation(tmp_path: Path) -> None:
    """Verifies monotonic mortgage PDFs, mortgage_csv, hoa_csv dedup, hoa_pdf, pm_owner_csv, and broker CSV isolation."""
    from financial_planner.connectors.gdrive_statements import (
        commit_reviewed_statement,
        ingest_document_manifest,
    )

    repo = LedgerRepository(tmp_path / "re_parsers.db")
    imports = tmp_path / "imports"
    mtg_dir = imports / "manual" / "mtg_portal_1"
    hoa_dir = imports / "manual" / "hoa_portal_1"
    pm_dir = imports / "manual" / "pm_portal_csv"
    for d in (mtg_dir, hoa_dir, pm_dir):
        d.mkdir(parents=True)

    repo.upsert_property_portal(
        {
            "id": "mtg_portal_1",
            "name": "Demo Mortgage Servicer",
            "portal_kind": "mortgage_servicer",
            "platform": "mortgage_servicer",
            "portal_url": "https://servicer.example.com/login",
            "country_group": "US",
            "parser_hint": "mortgage_pdf",
        }
    )
    repo.upsert_property_portal(
        {
            "id": "hoa_portal_1",
            "name": "Demo Oakridge HOA",
            "portal_kind": "hoa",
            "platform": "hoa_web",
            "portal_url": "https://hoa.example.com/login",
            "country_group": "US",
            "parser_hint": "hoa_statement",
        }
    )
    repo.upsert_property_portal(
        {
            "id": "pm_portal_csv",
            "name": "Demo PM CSV Portal",
            "portal_kind": "property_manager",
            "platform": "appfolio",
            "portal_url": "https://demo.appfolio.com/oportal/users/log_in",
            "country_group": "US",
            "parser_hint": "appfolio_pdf",
        }
    )
    repo.upsert_property(
        {
            "id": "prop_oak",
            "name": "123 Oak St",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 300000.0,
            "pm_portal_id": "pm_portal_csv",
            "hoa_portal_id": "hoa_portal_1",
            "statement_match_aliases": ["123 Oak St"],
        }
    )
    repo.upsert_mortgage(
        {
            "id": "mtg_oak",
            "property_id": "prop_oak",
            "servicer": "Demo Mortgage Servicer",
            "portal_id": "mtg_portal_1",
            "loan_suffix": "...4821",
            "currency": "USD",
            "principal_balance": 195000.0,
            "interest_rate_pct": 4.5,
            "monthly_pi": 1000.0,
            "monthly_escrow": 350.0,
            "balance_as_of": "2026-01-01",
        }
    )

    # 1. Newer 2026 mortgage PDF updates balance to $190,000 AND records payment entry
    pdf_2026 = mtg_dir / "2026-05_mortgage_statement.pdf"
    pdf_2026.write_bytes(
        build_minimal_pdf(
            [
                "Monthly Mortgage Statement",
                "Loan Number: XXXXX4821",
                "Statement Date: 2026-05-01",
                "Unpaid Principal Balance: $190,000.00",
                "Interest Rate: 4.50%",
                "Principal & Interest: $1,000.00",
                "Escrow: $375.00",
                "Escrow Balance: $2,900.00",
                "Maturity Date: 2050-05-01",
            ]
        )
    )
    res_m1 = ingest_document_manifest(repo, source="browser_download", manifest=[{"local_path": str(pdf_2026), "filename": pdf_2026.name}], allowed_root=imports)
    assert res_m1["parsed"] == 1
    m_after_2026 = repo.get_mortgage("mtg_oak")
    assert m_after_2026 is not None
    assert m_after_2026["principal_balance"] == pytest.approx(190000.0)
    assert m_after_2026["balance_as_of"] == "2026-05-01"

    # 2. Older 2023 mortgage PDF ingested AFTER 2026 MUST NOT overwrite 2026 balance, while STILL recording 2023 payment!
    pdf_2023 = mtg_dir / "2023-05_mortgage_statement.pdf"
    pdf_2023.write_bytes(
        build_minimal_pdf(
            [
                "Monthly Mortgage Statement",
                "Loan Number: XXXXX4821",
                "Statement Date: 2023-05-01",
                "Unpaid Principal Balance: $210,000.00",
                "Interest Rate: 4.50%",
                "Principal & Interest: $1,000.00",
                "Escrow: $320.00",
            ]
        )
    )
    res_m2 = ingest_document_manifest(repo, source="browser_download", manifest=[{"local_path": str(pdf_2023), "filename": pdf_2023.name}], allowed_root=imports)
    assert res_m2["parsed"] == 1
    m_after_2023 = repo.get_mortgage("mtg_oak")
    assert m_after_2023 is not None
    assert m_after_2023["principal_balance"] == pytest.approx(190000.0)
    assert m_after_2023["balance_as_of"] == "2026-05-01"

    # 3. Multi-year mortgage payment history CSV skips escrow-disbursement-only rows and monotonically updates balance
    mtg_csv = mtg_dir / "payment_history.csv"
    mtg_csv.write_text(
        "Payment Date,Description,Total Amount,Principal,Interest,Escrow,Principal Balance\n"
        "2026-06-01,Monthly Payment,$1375.00,$290.00,$710.00,$375.00,$189710.00\n"
        "2026-04-15,County Tax Disbursement,-$1800.00,$0.00,$0.00,-$1800.00,$190000.00\n"
        "2024-06-01,Monthly Payment,$1320.00,$260.00,$740.00,$320.00,$203500.00\n",
        encoding="utf-8",
    )
    res_mcsv = ingest_document_manifest(repo, source="browser_download", manifest=[{"local_path": str(mtg_csv), "filename": mtg_csv.name}], allowed_root=imports)
    assert res_mcsv["parsed"] == 1
    m_after_csv = repo.get_mortgage("mtg_oak")
    assert m_after_csv is not None
    assert m_after_csv["principal_balance"] == pytest.approx(189710.0)
    assert m_after_csv["balance_as_of"] == "2026-06-01"
    mtg_entries = [e for e in repo.list_property_ledger_entries(property_id="prop_oak") if e["entry_type"] == "mortgage_payment"]
    # 2026-05 PDF + 2023-05 PDF + 2026-06 CSV + 2024-06 CSV = 4 (tax disbursement row skipped!)
    assert len(mtg_entries) == 4

    # 4. HOA ledger CSV deduplicates paired Charge + Payment rows and classifies Special Assessment as hoa_assessment
    hoa_csv = hoa_dir / "hoa_ledger.csv"
    hoa_csv.write_text(
        "Date,Description,Charges,Payments,Balance\n"
        "2026-01-01,Monthly HOA Assessment,$150.00,$0.00,$150.00\n"
        "2026-01-05,Online Payment - Thank You,$0.00,$150.00,$0.00\n"
        "2026-02-01,Monthly HOA Assessment,$150.00,$0.00,$150.00\n"
        "2026-02-05,Online Payment - Thank You,$0.00,$150.00,$0.00\n"
        "2026-03-10,Special Assessment Roof Reserve,$500.00,$0.00,$500.00\n"
        "2026-03-15,Payment - Special Assessment,$0.00,$500.00,$0.00\n",
        encoding="utf-8",
    )
    # Also test HOA PDF
    hoa_pdf = hoa_dir / "2026-04_hoa_statement.pdf"
    hoa_pdf.write_bytes(
        build_minimal_pdf(
            [
                "Homeowners Association Account Statement",
                "Association: Oakridge HOA",
                "Statement Date: 2026-04-01",
                "Property: 123 Oak St",
                "Monthly Assessment Due: $150.00",
            ]
        )
    )
    res_hoa = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(hoa_csv), "filename": hoa_csv.name},
            {"local_path": str(hoa_pdf), "filename": hoa_pdf.name},
        ],
        allowed_root=imports,
    )
    assert res_hoa["parsed"] == 2
    hoa_entries = [
        e
        for e in repo.list_property_ledger_entries(property_id="prop_oak")
        if e["entry_type"] in {"hoa_dues", "hoa_assessment"}
    ]
    # 2 monthly dues from CSV (paired charges ignored!) + 1 special assessment from CSV + 1 from PDF = 4
    dues = [e for e in hoa_entries if e["entry_type"] == "hoa_dues"]
    assessments = [e for e in hoa_entries if e["entry_type"] == "hoa_assessment"]
    assert len(dues) == 3
    assert sum(e["amount_total"] for e in dues) == pytest.approx(450.0)
    assert len(assessments) == 1
    assert assessments[0]["amount_total"] == pytest.approx(500.0)

    # 5. PM Owner CSV ingests into property_cashflows
    pm_csv = pm_dir / "owner_income_2025.csv"
    pm_csv.write_text(
        "Month,Property,Gross Rent,Management Fee,Repairs,Owner Draw\n"
        "2025-08,123 Oak St,$2400.00,$240.00,$110.00,$2050.00\n"
        "2025-09,123 Oak St,$2400.00,$240.00,$0.00,$2160.00\n",
        encoding="utf-8",
    )
    res_pm = ingest_document_manifest(repo, source="browser_download", manifest=[{"local_path": str(pm_csv), "filename": pm_csv.name}], allowed_root=imports)
    assert res_pm["parsed"] == 1
    with repo.connect() as conn:
        cf_rows = conn.execute("SELECT month, gross_rent, management_fee FROM property_cashflows WHERE property_id='prop_oak' ORDER BY month").fetchall()
    assert len(cf_rows) == 2
    assert cf_rows[0]["month"] == "2025-08" and cf_rows[0]["gross_rent"] == pytest.approx(2400.0)

    # 6. Unmatched mortgage PDF queues cleanly into needs_review and commits via record_parsed_statement(property_ledger_entry)
    unmatched_mtg = mtg_dir / "2026-06_unknown_loan.pdf"
    unmatched_mtg.write_bytes(
        build_minimal_pdf(
            [
                "Monthly Mortgage Statement",
                "Loan Number: XXXXX9999",
                "Statement Date: 2026-06-01",
                "Unpaid Principal Balance: $99,000.00",
                "Interest Rate: 5.25%",
                "Principal & Interest: $650.00",
            ]
        )
    )
    # Add a second mortgage so resolution cannot single-fallback!
    repo.upsert_mortgage({"id": "mtg_other", "property_id": "prop_oak", "servicer": "Other Lender", "loan_suffix": "...7777", "currency": "USD", "principal_balance": 50000.0, "interest_rate_pct": 5.0, "monthly_pi": 400.0})
    res_unm = ingest_document_manifest(repo, source="browser_download", manifest=[{"local_path": str(unmatched_mtg), "filename": unmatched_mtg.name}], allowed_root=imports)
    assert res_unm["needs_review_count"] == 1
    doc_id = int(res_unm["needs_review"][0]["document_id"])
    committed = commit_reviewed_statement(
        repo,
        document_id=doc_id,
        record_type="property_ledger_entry",
        payload={
            "property_id": "prop_oak",
            "entry_date": "2026-06-01",
            "entry_type": "property_tax",
            "currency": "USD",
            "amount_total": 1200.0,
            "payee": "County Treasurer",
        },
    )
    assert committed["status"] == "parsed"

    # 7. Negative isolation: ordinary brokerage CSV MUST NEVER be hijacked by real-estate CSV parsers!
    broker_csv = imports / "generic_broker_check.csv"
    broker_csv.write_text(
        "Account,Symbol,Description,Quantity,Price,Market Value,Cost Basis\n"
        "Taxable 5544,VTI,Vanguard Total Stock,10,280.00,2800.00,2200.00\n",
        encoding="utf-8",
    )
    res_brk = ingest_document_manifest(
        repo,
        source="local_import",
        manifest=[{"local_path": str(broker_csv), "filename": broker_csv.name}],
        allowed_root=imports,
    )
    assert res_brk["parsed"] == 1
    assert any(h["normalized_ticker"] == "VTI" for h in repo.list_latest_holdings(primary_only=False))


async def test_property_statement_edge_cases_isolation_dedup_and_reviewed_commit(tmp_path: Path) -> None:
    """Covers Loop 1 hardening: bank/savings CSV isolation, cross-format CSV+PDF dedup, placeholders,
    curtailment tie-break, cross-month special assessment matching, reprocess_needs_review, and commit validation."""
    from financial_planner.connectors.gdrive_statements import (
        commit_reviewed_statement,
        ingest_document_manifest,
    )
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    repo = runtime.repo
    imports = runtime.imports_dir

    # 1. Unmatched mortgage PDF with ZERO active mortgages MUST queue into needs_review & redact PII
    mtg_unmatched = imports / "2026-05_zero_mortgages.pdf"
    mtg_unmatched.write_bytes(
        build_minimal_pdf(
            [
                "Monthly Mortgage Billing Statement",
                "Borrower SSN: 123-45-6789",
                "Servicer: Demo Loan Servicer",
                "Loan Number: 12-3456-7890",
                "Statement Date: 2026-05-01",
                "Unpaid Principal Balance: $150,000.00",
                "Interest Rate: 4.50%",
                "Principal & Interest Payment: $900.00",
                "Monthly Escrow Payment: $250.00",
            ]
        )
    )
    res_zero = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(mtg_unmatched), "filename": mtg_unmatched.name}],
        allowed_root=imports,
    )
    assert res_zero["needs_review_count"] == 1
    nr_item = res_zero["needs_review"][0]
    assert "123-45-6789" not in (nr_item.get("raw_preview_text") or "")
    assert "12-3456-7890" not in (nr_item.get("raw_preview_text") or "")
    assert nr_item["extracted_summary"]["loan_suffix"] == "...7890"

    # Now create the property & mortgage and re-run via MCP ingest_documents with reprocess_needs_review=True!
    repo.upsert_property(
        {
            "id": "prop_pine",
            "name": "404 Pine Street Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 240000.0,
            "hoa_name": "Pinecrest Association",
            "statement_match_aliases": ["404 Pine St"],
        }
    )
    repo.upsert_mortgage(
        {
            "id": "mtg_pine",
            "property_id": "prop_pine",
            "servicer": "Demo Loan Servicer",
            "loan_suffix": "...7890",
            "currency": "USD",
            "principal_balance": 152000.0,
            "interest_rate_pct": 4.5,
            "monthly_pi": 900.0,
            "monthly_escrow": 250.0,
            "balance_as_of": "2026-04-01",
        }
    )
    reproc = (
        await mcp.call_tool(
            "ingest_documents",
            {
                "source": "browser_download",
                "manifest": [{"local_path": str(mtg_unmatched), "filename": mtg_unmatched.name}],
                "property_id": "prop_pine",
                "parser_hint": "mortgage_pdf",
                "reprocess_needs_review": True,
            },
        )
    ).structured_content
    assert reproc["parsed"] == 1
    assert repo.get_mortgage("mtg_pine")["principal_balance"] == pytest.approx(150000.0)

    # 2. Cross-format Mortgage CSV + PDF dedup + placeholder "--" preservation + same-day curtailment tie-break
    mtg_csv = imports / "pine_history.csv"
    mtg_csv.write_text(
        "Loan Number: 12-3456-7890\n"
        "Payment Date,Description,Total Payment,Principal,Interest,Escrow,Unpaid Principal Balance\n"
        "2026-05-01,Regular Payment 1234567890,$1150.00,$337.50,$562.50,$250.00,$150000.00\n"
        "2026-06-01,Regular Payment,$1150.00,$340.00,$560.00,$250.00,$149660.00\n"
        "2026-06-01,Principal Curtailment,$1000.00,$1000.00,$0.00,$0.00,$148660.00\n"
        "2026-06-15,Late Fee Adjustment,$25.00,$0.00,$0.00,$0.00,--\n",
        encoding="utf-8",
    )
    res_mcsv = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(mtg_csv), "filename": mtg_csv.name}],
        allowed_root=imports,
    )
    assert res_mcsv["parsed"] == 1
    # Balance updated to post-curtailment $148,660 (NOT $149,660 and NOT wiped to $0 by '--'!)
    assert repo.get_mortgage("mtg_pine")["principal_balance"] == pytest.approx(148660.0)
    from financial_planner.engines.real_estate import _dedup_mortgage_ledger_entries

    mtg_entries = repo.list_property_ledger_entries(property_id="prop_pine", entry_type="mortgage_payment")
    # Distinct mtg_pdf: / mtg_csv: external_refs preserve CSV P/I split (5 raw rows), while engine dedup yields 4 rows (CSV wins May)!
    assert len(mtg_entries) == 5
    deduped_mtg = _dedup_mortgage_ledger_entries(mtg_entries)
    assert len(deduped_mtg) == 4
    may_entry = next(e for e in deduped_mtg if e["entry_date"] == "2026-05-01")
    assert may_entry["source"] == "mortgage_csv"
    assert may_entry["principal_amount"] == pytest.approx(337.50)
    assert "1234567890" not in (may_entry["description"] or "")
    fee_entry = next(e for e in mtg_entries if e["entry_date"] == "2026-06-15")
    assert fee_entry["ending_balance"] is None

    # Older-only mortgage CSV MUST NOT overwrite newer $148,660 balance (balance_updated == False)
    older_csv = imports / "pine_2024.csv"
    older_csv.write_text(
        "Loan Number: ****7890\n"
        "Payment Date,Principal,Interest,Escrow,Ending Balance\n"
        "2024-06-01,$300.00,$600.00,$240.00,$165000.00\n",
        encoding="utf-8",
    )
    res_old = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(older_csv), "filename": older_csv.name}],
        allowed_root=imports,
    )
    assert res_old["parsed"] == 1
    assert repo.get_mortgage("mtg_pine")["principal_balance"] == pytest.approx(148660.0)

    # 3. Checking CSV with "OAKRIDGE HOA DUES" in a data row MUST NOT be hijacked by hoa_csv!
    checking_csv = imports / "ally_checking_export.csv"
    checking_csv.write_text(
        "Date,Description,Amount,Balance\n"
        "2026-06-05,OAKRIDGE HOA DUES AUTOPAY,-150.00,4850.00\n"
        "2026-06-06,COFFEE SHOP,-5.50,4844.50\n",
        encoding="utf-8",
    )
    res_chk = ingest_document_manifest(
        repo,
        source="local_import",
        manifest=[{"local_path": str(checking_csv), "filename": checking_csv.name}],
        allowed_root=imports,
    )
    assert res_chk["parsed"] == 1
    assert len(repo.list_property_ledger_entries(property_id="prop_pine", entry_type="hoa_dues")) == 0
    assert any("OAKRIDGE HOA DUES" in (t.get("merchant") or t.get("description") or "") for t in repo.list_transactions())

    # 4. Savings CSV with Date, Interest, Ending Balance MUST NOT be hijacked by mortgage_csv!
    savings_csv = imports / "high_yield_savings.csv"
    savings_csv.write_text(
        "Date,Description,Interest,Ending Balance\n"
        "2026-06-30,Monthly Interest Credit,42.15,12500.00\n",
        encoding="utf-8",
    )
    res_sav = ingest_document_manifest(
        repo,
        source="local_import",
        manifest=[{"local_path": str(savings_csv), "filename": savings_csv.name}],
        allowed_root=imports,
    )
    assert res_sav["errors"] == []
    # Not parsed as mortgage_csv!
    docs_by_name = {d["filename"]: d for d in repo.list_ingested_documents(limit=50)}
    assert docs_by_name["high_yield_savings.csv"]["parser_used"] != "mortgage_csv"

    # 5. Single-Amount HOA CSV + cross-month special assessment matching + cross-format HOA PDF dedup
    hoa_csv = imports / "pinecrest_hoa_ledger.csv"
    hoa_csv.write_text(
        "Association Name: Pinecrest Association\n"
        "Date,Description,Amount,Running Balance\n"
        "2026-03-25,Special Assessment Roof Repair,750.00,750.00\n"
        "2026-04-01,Monthly Dues Assessment,150.00,900.00\n"
        "2026-04-05,Online Payment Thank You,-150.00,750.00\n"
        "2026-04-10,ACH Payment Received,-750.00,0.00\n",
        encoding="utf-8",
    )
    res_hcsv = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(hoa_csv), "filename": hoa_csv.name}],
        allowed_root=imports,
    )
    assert res_hcsv["parsed"] == 1
    hoa_dues = repo.list_property_ledger_entries(property_id="prop_pine", entry_type="hoa_dues")
    hoa_assess = repo.list_property_ledger_entries(property_id="prop_pine", entry_type="hoa_assessment")
    assert len(hoa_dues) == 1 and hoa_dues[0]["amount_total"] == pytest.approx(150.0)
    assert len(hoa_assess) == 1 and hoa_assess[0]["amount_total"] == pytest.approx(750.0)

    # Matching HOA PDF for same date/amount MUST deduplicate cleanly with hoa_csv!
    hoa_pdf = imports / "2026-04_pinecrest_hoa.pdf"
    hoa_pdf.write_bytes(
        build_minimal_pdf(
            [
                "Homeowners Association Statement",
                "Association Name: Pinecrest Association",
                "Payment Date: 2026-04-05",
                "Payment Received: $150.00",
            ]
        )
    )
    res_hpdf = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(hoa_pdf), "filename": hoa_pdf.name}],
        allowed_root=imports,
    )
    assert res_hpdf["parsed"] == 1
    assert len(repo.list_property_ledger_entries(property_id="prop_pine", entry_type="hoa_dues")) == 1

    # 6. PM Owner CSV: Owner Contribution checksum + unrecognized property row NEVER falls back to single portal prop
    repo.upsert_property_portal(
        {
            "id": "pm_pine_only",
            "name": "Pine Only PM",
            "portal_kind": "property_manager",
            "platform": "appfolio",
            "portal_url": "https://demo.appfolio.com/oportal/users/log_in",
        }
    )
    repo.upsert_property(
        {
            "id": "prop_pine",
            "name": "404 Pine Street Rental",
            "property_role": "managed_rental",
            "country": "US",
            "pm_portal_id": "pm_pine_only",
        }
    )
    pm_csv2 = imports / "pm_owner_contrib.csv"
    pm_csv2.write_text(
        "Month,Property,Beginning Reserve,Owner Contribution,Gross Rent,Management Fee,Owner Draw,Ending Reserve\n"
        "2026-04,404 Pine St,500.00,200.00,2000.00,200.00,2000.00,500.00\n"
        "2026-04,999 Unknown Blvd,500.00,0.00,1500.00,150.00,1350.00,500.00\n",
        encoding="utf-8",
    )
    res_pm2 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(pm_csv2), "filename": pm_csv2.name, "portal_id": "pm_pine_only"}],
        allowed_root=imports,
    )
    assert res_pm2["needs_review_count"] == 1
    with repo.connect() as conn:
        pine_cf = conn.execute(
            "SELECT checksum_verified, gross_rent FROM property_cashflows WHERE property_id='prop_pine' AND month='2026-04'"
        ).fetchall()
    assert len(pine_cf) == 1
    assert pine_cf[0]["checksum_verified"] == 1 and pine_cf[0]["gross_rent"] == pytest.approx(2000.0)

    # 7. commit_reviewed_statement validation & sanitized/masked extracted_summary_json
    nr_doc_id = int(res_pm2["needs_review"][0]["document_id"])
    with pytest.raises(ValueError, match="Active property"):
        commit_reviewed_statement(
            repo,
            document_id=nr_doc_id,
            record_type="property_ledger_entry",
            payload={"property_id": "missing_prop", "entry_date": "2026-05-01", "entry_type": "hoa_dues", "amount_total": 100.0},
        )
    with pytest.raises(ValueError, match="finite"):
        commit_reviewed_statement(
            repo,
            document_id=nr_doc_id,
            record_type="property_ledger_entry",
            payload={"property_id": "prop_pine", "entry_date": "2026-05-01", "entry_type": "hoa_dues", "amount_total": float("nan")},
        )
    with pytest.raises(ValueError, match="boolean"):
        commit_reviewed_statement(
            repo,
            document_id=nr_doc_id,
            record_type="mortgage_update",
            payload={"id": "mtg_pine", "property_id": "prop_pine", "principal_balance": 148000.0, "monotonic_balance_date": "yes"},
        )
    committed_mtg = commit_reviewed_statement(
        repo,
        document_id=nr_doc_id,
        record_type="mortgage_update",
        payload={
            "id": "mtg_pine",
            "property_id": "prop_pine",
            "principal_balance": 148000.0,
            "loan_suffix": "99887766557890",
            "balance_as_of": "2026-07-01",
            "raw_secret_extra": "123-45-6789",
            "payment_entry": {
                "entry_date": "2026-07-01",
                "amount_total": 1150.0,
                "principal_amount": 350.0,
                "interest_amount": 550.0,
                "escrow_amount": 250.0,
            },
        },
    )
    assert committed_mtg["status"] == "parsed"
    saved_doc = repo.get_ingested_document(nr_doc_id)
    assert saved_doc is not None
    raw_summary_str = str(saved_doc.get("extracted_summary_json") or "")
    assert "99887766557890" not in raw_summary_str
    assert "123-45-6789" not in raw_summary_str
    assert "...7890" in raw_summary_str


async def test_loop2_statement_parser_and_commit_hardening(tmp_path: Path) -> None:
    """Loop 2 regressions: holding_snapshot cost_basis, linear-time regexes, signed escrow/HOA credits, IBAN/prose redaction, primary rejection, bond CSV isolation, suffix years, non-USD currency, batch MCP commit."""
    import time

    from financial_planner.connectors.gdrive_statements import _redact_sensitive_preview, commit_reviewed_statement
    from financial_planner.connectors.statement_parsers.appfolio_pdf import (
        PRIMARY_PROP_HEADER_RE,
        _extract_statement_month,
        resolve_matching_property_id,
    )
    from financial_planner.connectors.statement_parsers.mortgage_tax_pdf import (
        _extract_payer_or_servicer,
        extract_loan_suffix_from_text,
        parse_tax_or_mortgage_text,
    )
    from financial_planner.connectors.statement_parsers.property_statements import parse_hoa_statement_text
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    # 1. ReDoS linear-time guard (< 0.25s on 10,000 spaces)
    pad = " " * 10_000
    t0 = time.perf_counter()
    _redact_sensitive_preview(f"Loan{pad}123456\nAccount{pad}999999")
    PRIMARY_PROP_HEADER_RE.search(f"Property{pad}Name{pad}NoColon")
    _extract_statement_month(f"Statement Period{pad}NotADate", "stmt.pdf")
    _extract_payer_or_servicer(f"Mortgage Servicer{pad}NoColon")
    extract_loan_suffix_from_text(f"Loan Number{pad}NoDigits")
    parse_hoa_statement_text(f"Homeowners Association{pad}Name{pad}NoColon", filename="hoa.pdf")
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.25, f"Regex backtracking regression took {elapsed:.3f}s"

    # 2. Spaced IBAN redaction + prose heading preservation
    preview_in = (
        "Mortgage Statement\n"
        "Account Summary\n"
        "Account: Checking\n"
        "IBAN: ES91 2100 0418 4502 0005 1332\n"
        "Loan Number: 1234 5678 9012\n"
        "Account Number 9876 5432 1098\n"
    )
    redacted = _redact_sensitive_preview(preview_in)
    assert "Mortgage Statement" in redacted
    assert "Account Summary" in redacted
    assert "Account: Checking" in redacted
    assert "2100" not in redacted and "1332" not in redacted
    assert "[REDACTED-IBAN]" in redacted
    assert "5678" not in redacted and "****9012" in redacted
    assert "5432" not in redacted and "****1098" in redacted

    # 3. Loan suffix extraction: skip 30-Year / 2025 year, extract explicit Loan Number
    assert extract_loan_suffix_from_text("mortgage_2025_history.csv") is None
    assert extract_loan_suffix_from_text("mortgage_2025-04_statement.pdf") is None
    assert extract_loan_suffix_from_text("30-Year Fixed Mortgage\nLoan Number: ****4821") == "...4821"
    parsed_mtg_text = parse_tax_or_mortgage_text(
        "Monthly Mortgage Statement\n"
        "30-Year Fixed Mortgage\n"
        "Loan Number: ****4821\n"
        "Statement Date: 2026-05-01\n"
        "Unpaid Principal Balance: $180,000.00\n"
        "Interest Rate: 5.25%\n",
        filename="mortgage_2025_stmt.pdf",
    )
    assert parsed_mtg_text is not None
    assert parsed_mtg_text[1]["loan_suffix"] == "...4821"

    # Setup isolated MCP server & repo for ingestion + commit tests
    data_dir = tmp_path / "data"
    mcp, runtime = create_server(data_dir=data_dir, secret_store=MemorySecretStore())
    repo = runtime.repo
    imports = runtime.imports_dir
    repo.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.10, "test")
    repo.upsert_fx_rate("2026-06-01", "GBP", "USD", 1.25, "test")

    repo.upsert_institution(
        {"id": "broker_demo", "name": "Demo Broker", "connector_type": "manual", "country_group": "US"}
    )
    repo.upsert_account(
        {
            "id": "acct_broker_1",
            "institution_id": "broker_demo",
            "name": "Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 1000.0,
        }
    )
    repo.upsert_property(
        {"id": "prop_primary", "name": "100 Home Lane", "property_role": "primary_residence", "country": "US", "currency": "USD"}
    )
    repo.upsert_property(
        {"id": "prop_uk", "name": "22 Baker Flat", "property_role": "managed_rental", "country": "GB", "currency": "GBP", "hoa_name": "Baker Mansions"}
    )
    repo.upsert_mortgage(
        {
            "id": "mtg_uk",
            "property_id": "prop_uk",
            "servicer": "Thames Lending",
            "loan_suffix": "...7744",
            "currency": "GBP",
            "principal_balance": 200000.0,
            "interest_rate_pct": 4.5,
            "monthly_pi": 1100.0,
        }
    )

    # 4. resolve_matching_property_id rejects primary_residence when exclude_primary=True & rejects unknown default_property_id
    with repo.connect() as conn:
        assert (
            resolve_matching_property_id(
                conn,
                default_property_id="prop_primary",
                property_name="100 Home Lane",
                exclude_primary=True,
            )
            is None
        )
        assert (
            resolve_matching_property_id(
                conn,
                default_property_id="nonexistent_prop",
                property_name="22 Baker Flat",
                exclude_primary=True,
            )
            is None
        )
        assert (
            resolve_matching_property_id(
                conn,
                default_property_id="prop_uk",
                property_name="22 Baker Flat",
                exclude_primary=True,
            )
            == "prop_uk"
        )

    # 5. Bond / brokerage CSV MUST NOT be hijacked by mortgage_csv
    bond_csv = imports / "bond_trades_2025.csv"
    bond_csv.write_text(
        "Trade Date,Security Symbol,Principal Amount,Accrued Interest,Ending Balance\n"
        "2025-04-01,UST10Y,10000.00,125.50,10125.50\n",
        encoding="utf-8",
    )
    res_bond = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(bond_csv), "filename": bond_csv.name}],
        allowed_root=imports,
    )
    assert res_bond["parsed"] == 0
    assert res_bond["needs_review_count"] == 1
    assert res_bond["needs_review"][0].get("parser_used") is None
    assert repo.list_property_ledger_entries(property_id="prop_uk") == []

    # 6. Non-USD (GBP) mortgage PDF & HOA PDF preserve configured mortgage/property currency
    uk_mtg_pdf = imports / "thames_2026_05.pdf"
    uk_mtg_pdf.write_bytes(
        build_minimal_pdf(
            [
                "Monthly Mortgage Statement",
                "Mortgage Servicer: Thames Lending",
                "Loan Number: ****7744",
                "Statement Date: 2026-05-01",
                "Unpaid Principal Balance: 199,200.00",
                "Interest Rate: 4.50%",
                "Applied to Principal: 350.00",
                "Applied to Interest: 750.00",
                "Applied to Escrow: 0.00",
                "Total Payment: 1,100.00",
            ]
        )
    )
    uk_hoa_pdf = imports / "baker_hoa_2026_05.pdf"
    uk_hoa_pdf.write_bytes(
        build_minimal_pdf(
            [
                "Homeowners Association Statement",
                "Association Name: Baker Mansions",
                "Payment Date: 2026-05-03",
                "Payment Received: 220.00",
            ]
        )
    )
    res_uk = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(uk_mtg_pdf), "filename": uk_mtg_pdf.name},
            {"local_path": str(uk_hoa_pdf), "filename": uk_hoa_pdf.name},
        ],
        allowed_root=imports,
    )
    assert res_uk["parsed"] == 2
    saved_uk_mtg = repo.get_mortgage("mtg_uk")
    assert saved_uk_mtg is not None and saved_uk_mtg["currency"] == "GBP"
    uk_entries = repo.list_property_ledger_entries(property_id="prop_uk")
    assert len(uk_entries) == 2
    assert all(e["currency"] == "GBP" for e in uk_entries)

    # 7. commit_reviewed_statement: holding_snapshot without cost_basis_local, negative escrow/HOA credits, primary_residence rejection
    nr_doc_id = int(res_bond["needs_review"][0]["document_id"])
    with pytest.raises(ValueError, match="primary_residence"):
        commit_reviewed_statement(
            repo,
            document_id=nr_doc_id,
            record_type="property_cashflow",
            payload={"property_id": "prop_primary", "month": "2026-05", "gross_rent": 2000.0},
        )
    committed_hold = commit_reviewed_statement(
        repo,
        document_id=nr_doc_id,
        record_type="holding_snapshot",
        payload={
            "account_id": "acct_broker_1",
            "as_of_date": "2026-05-15",
            "ticker": "VOO",
            "quantity": 10.0,
            "market_value_local": 5000.0,
        },
    )
    assert committed_hold["status"] == "parsed"

    # Negative escrow shortage & negative HOA credit balance commit cleanly
    doc_neg_id = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "filename": "neg_bal.pdf",
            "file_hash_sha256": "a" * 64,
            "status": "needs_review",
        }
    )
    commit_reviewed_statement(
        repo,
        document_id=doc_neg_id,
        record_type="mortgage_update",
        payload={
            "id": "mtg_uk",
            "property_id": "prop_uk",
            "principal_balance": 198500.0,
            "escrow_balance": -412.50,
            "balance_as_of": "2026-06-01",
            "payment_entry": {
                "entry_date": "2026-06-01",
                "amount_total": 1100.0,
                "ending_balance": -25.00,
            },
        },
    )
    mtg_after_neg = repo.get_mortgage("mtg_uk")
    assert mtg_after_neg is not None and mtg_after_neg["escrow_balance"] == pytest.approx(-412.50)

    # 8. MCP record_parsed_statement batch cashflows + batch entries + StrictInt rejection (True / 0)
    with pytest.raises(Exception):
        await mcp.call_tool(
            "record_parsed_statement",
            {"document_id": True, "record_type": "property_ledger_entry", "payload": {}},
        )
    with pytest.raises(Exception):
        await mcp.call_tool(
            "record_parsed_statement",
            {"document_id": 0, "record_type": "property_ledger_entry", "payload": {}},
        )
    doc_batch_id = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "filename": "batch_stmt.pdf",
            "file_hash_sha256": "b" * 64,
            "status": "needs_review",
        }
    )
    batch_cf_res = await mcp.call_tool(
        "record_parsed_statement",
        {
            "document_id": doc_batch_id,
            "record_type": "property_cashflow",
            "payload": {
                "cashflows": [
                    {"property_id": "prop_uk", "month": "2026-04", "gross_rent": 1800.0, "management_fee": 180.0},
                    {"property_id": "prop_uk", "month": "2026-05", "gross_rent": 1800.0, "management_fee": 180.0},
                ]
            },
        },
    )
    assert batch_cf_res.structured_content["committed_count"] == 2

    batch_le_res = await mcp.call_tool(
        "record_parsed_statement",
        {
            "document_id": doc_batch_id,
            "record_type": "property_ledger_entry",
            "payload": {
                "entries": [
                    {
                        "property_id": "prop_uk",
                        "entry_date": "2026-06-05",
                        "entry_type": "hoa_dues",
                        "amount_total": 220.0,
                        "ending_balance": -220.0,
                    },
                    {
                        "property_id": "prop_uk",
                        "entry_date": "2026-06-10",
                        "entry_type": "property_tax",
                        "amount_total": 900.0,
                    },
                ]
            },
        },
    )
    assert batch_le_res.structured_content["committed_count"] == 2
    hoa_credit_rows = [
        e for e in repo.list_property_ledger_entries(property_id="prop_uk") if e["entry_date"] == "2026-06-05"
    ]
    assert len(hoa_credit_rows) == 1 and hoa_credit_rows[0]["ending_balance"] == pytest.approx(-220.0)


def test_loop3_parser_conflict_and_currency_hardening(tmp_path: Path) -> None:
    """Loop 3 regressions: primary_residence ledger commits, conflicting loan_suffix safety, CSV+PDF external_ref non-clobber, Escrow Balance/Interest Rate exclusion, Property-Insurance non-split, symbol-less EUR PM CSV/PDF, 3-group/masked loan suffix, HOA portal scoping."""
    from financial_planner.connectors.gdrive_statements import commit_reviewed_statement
    from financial_planner.connectors.statement_parsers.appfolio_pdf import parse_appfolio_owner_text
    from financial_planner.connectors.statement_parsers.mortgage_tax_pdf import (
        extract_loan_suffix_from_text,
        resolve_matching_mortgage,
    )

    # 1. 3-group and masked space-grouped loan suffixes
    assert extract_loan_suffix_from_text("Loan Number: 0123 4567 8901") == "...8901"
    assert extract_loan_suffix_from_text("Loan #: XXXX XXXX 4821") == "...4821"
    assert extract_loan_suffix_from_text("Account #: **** **** 3399") == "...3399"

    # 2. AppFolio single-property PDF with `Property - Insurance: $150.00` MUST NOT false-split
    af_single = (
        "AppFolio Owner Statement\n"
        "Property: 700 Cedar Ave\n"
        "Statement Period: 2026-05\n"
        "Beginning Reserve Balance: $500.00\n"
        "Gross Rent: $2,000.00\n"
        "Management Fee: $200.00\n"
        "Property - Insurance: $150.00\n"
        "Owner Draw: $1,650.00\n"
        "Ending Reserve Balance: $500.00\n"
    )
    parsed_af = parse_appfolio_owner_text(af_single, filename="cedar_2026_05.pdf")
    assert parsed_af is not None
    assert parsed_af[1].get("multi_property") is not True
    assert parsed_af[1]["property_name"] == "700 Cedar Ave"
    assert parsed_af[1]["gross_rent"] == pytest.approx(2000.0)

    repo = LedgerRepository(tmp_path / "loop3_parsers.db")
    repo.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.10, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    repo.upsert_property(
        {"id": "prop_home", "name": "10 Primary Way", "property_role": "primary_residence", "country": "US", "currency": "USD"}
    )
    repo.upsert_property(
        {"id": "prop_eu", "name": "Calle Sol 12", "property_role": "managed_rental", "country": "ES", "currency": "EUR"}
    )
    repo.upsert_mortgage(
        {
            "id": "mtg_eu_1",
            "property_id": "prop_eu",
            "servicer": "Sol Servicing",
            "loan_suffix": "...1111",
            "currency": "EUR",
            "principal_balance": 150000.0,
            "interest_rate_pct": 3.5,
            "monthly_pi": 800.0,
        }
    )

    # 3. commit_reviewed_statement allows HOA/mortgage ledger entries on primary_residence, rejects rent_credit
    doc_home_id = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "filename": "home_hoa.pdf",
            "file_hash_sha256": "c" * 64,
            "status": "needs_review",
        }
    )
    res_home_hoa = commit_reviewed_statement(
        repo,
        document_id=doc_home_id,
        record_type="property_ledger_entry",
        payload={
            "property_id": "prop_home",
            "entry_date": "2026-05-05",
            "entry_type": "hoa_dues",
            "amount_total": 185.0,
            "source": "   ",  # whitespace-only source falls back cleanly
        },
    )
    assert res_home_hoa["status"] == "parsed"
    home_entries = repo.list_property_ledger_entries(property_id="prop_home")
    assert len(home_entries) == 1 and home_entries[0]["source"] == "browser_download_verified"
    with pytest.raises(ValueError, match="rent_credit"):
        commit_reviewed_statement(
            repo,
            document_id=doc_home_id,
            record_type="property_ledger_entry",
            payload={
                "property_id": "prop_home",
                "entry_date": "2026-05-06",
                "entry_type": "rent_credit",
                "amount_total": 1000.0,
            },
        )

    # 4. resolve_matching_mortgage NEVER matches/overwrites a mortgage with conflicting loan_suffix
    with repo.connect() as conn:
        assert (
            resolve_matching_mortgage(
                conn,
                default_property_id="prop_eu",
                loan_suffix="...9999",
                servicer="Sol Servicing",
                property_address="Calle Sol 12",
            )
            is None
        )
        assert (
            resolve_matching_mortgage(
                conn,
                default_property_id="prop_eu",
                loan_suffix="...1111",
            )["id"]
            == "mtg_eu_1"
        )

    # 5. Mortgage CSV with `Escrow Balance` & `Interest Rate` columns + subsequent unsplit mortgage PDF MUST NOT clobber CSV P/I split!
    mtg_csv = imports / "sol_mortgage_history.csv"
    mtg_csv.write_text(
        "Loan Number: ****1111\n"
        "Payment Date,Interest Rate,Principal Amount,Interest Amount,Escrow Balance,Escrow Payment,Total Payment,Unpaid Principal Balance\n"
        "2026-05-01,3.50,320.00,480.00,4800.00,150.00,950.00,149680.00\n",
        encoding="utf-8",
    )
    mtg_pdf = imports / "sol_mortgage_2026_05.pdf"
    mtg_pdf.write_bytes(
        build_minimal_pdf(
            [
                "Monthly Mortgage Statement",
                "Mortgage Servicer: Sol Servicing",
                "Loan Number: ****1111",
                "Statement Date: 2026-05-01",
                "Unpaid Principal Balance: 149,680.00",
                "Interest Rate: 3.50%",
                "Monthly Principal & Interest: 800.00",
                "Monthly Escrow: 150.00",
                "Total Monthly Payment: 950.00",
            ]
        )
    )
    res_mtg_both = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(mtg_csv), "filename": mtg_csv.name},
            {"local_path": str(mtg_pdf), "filename": mtg_pdf.name},
        ],
        allowed_root=imports,
    )
    assert res_mtg_both["parsed"] == 2
    mtg_rows = repo.list_property_ledger_entries(property_id="prop_eu", entry_type="mortgage_payment")
    csv_row = next(r for r in mtg_rows if r["source"] == "mortgage_csv")
    assert csv_row["principal_amount"] == pytest.approx(320.0)
    assert csv_row["interest_amount"] == pytest.approx(480.0)
    assert csv_row["escrow_amount"] == pytest.approx(150.0)  # NOT 4800.0 Escrow Balance!

    # 6. Symbol-less EUR PM CSV & PDF inherit properties.currency ('EUR')
    pm_eu_csv = imports / "sol_owner_2026.csv"
    pm_eu_csv.write_text(
        "Month,Property,Gross Rent,Management Fee,Owner Draw,Beginning Reserve,Ending Reserve\n"
        "2026-04,Calle Sol 12,1400.00,140.00,1260.00,500.00,500.00\n",
        encoding="utf-8",
    )
    pm_eu_pdf = imports / "sol_owner_2026_05.pdf"
    pm_eu_pdf.write_bytes(
        build_minimal_pdf(
            [
                "AppFolio Owner Statement",
                "Property: Calle Sol 12",
                "Statement Period: 2026-05",
                "Beginning Reserve: 500.00",
                "Gross Rent: 1,400.00",
                "Management Fee: 140.00",
                "Owner Draw: 1,260.00",
                "Ending Reserve: 500.00",
            ]
        )
    )
    res_eu_pm = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(pm_eu_csv), "filename": pm_eu_csv.name},
            {"local_path": str(pm_eu_pdf), "filename": pm_eu_pdf.name},
        ],
        allowed_root=imports,
    )
    assert res_eu_pm["parsed"] == 2
    with repo.connect() as conn:
        eu_cfs = conn.execute("SELECT month, currency FROM property_cashflows WHERE property_id='prop_eu' ORDER BY month").fetchall()
    assert len(eu_cfs) == 2
    assert all(r["currency"] == "EUR" for r in eu_cfs)

    # 7. _resolve_hoa_property_id scoped by portal_id does NOT leak across HOA portals
    repo.upsert_property_portal(
        {"id": "hoa_pt_a", "name": "HOA Portal A", "portal_kind": "hoa", "portal_url": "https://a.hoa.example"}
    )
    repo.upsert_property_portal(
        {"id": "hoa_pt_b", "name": "HOA Portal B", "portal_kind": "hoa", "portal_url": "https://b.hoa.example"}
    )
    repo.upsert_property(
        {"id": "prop_a1", "name": "Unit A1", "property_role": "managed_rental", "country": "US", "hoa_portal_id": "hoa_pt_a", "hoa_name": "Alpha Oaks HOA"}
    )
    repo.upsert_property(
        {"id": "prop_a2", "name": "Unit A2", "property_role": "managed_rental", "country": "US", "hoa_portal_id": "hoa_pt_a", "hoa_name": "Alpha Pines HOA"}
    )
    repo.upsert_property(
        {"id": "prop_b1", "name": "Unit B1", "property_role": "managed_rental", "country": "US", "hoa_portal_id": "hoa_pt_b", "hoa_name": "Beta Ridge HOA"}
    )
    hoa_cross_pdf = imports / "beta_under_portal_a.pdf"
    hoa_cross_pdf.write_bytes(
        build_minimal_pdf(
            [
                "Homeowners Association Statement",
                "Association Name: Beta Ridge HOA",
                "Payment Date: 2026-05-01",
                "Semi-Annual Assessment Due: $600.00",
            ]
        )
    )
    res_cross = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(hoa_cross_pdf), "filename": hoa_cross_pdf.name, "portal_id": "hoa_pt_a"}],
        allowed_root=imports,
    )
    assert res_cross["parsed"] == 0
    assert res_cross["needs_review_count"] == 1
    assert repo.list_property_ledger_entries(property_id="prop_b1") == []

    # 8. Loop 4 regressions: invalid YYYY-MM in PM CSV skipped & rejected by repository; $0 Special Assessment does not misclassify HOA dues!
    from financial_planner.connectors.statement_parsers.property_statements import parse_hoa_statement_text

    hoa_zero_special = parse_hoa_statement_text(
        "Homeowners Association Statement\n"
        "Association Name: Alpha Oaks HOA\n"
        "Statement Date: 2026-05-01\n"
        "Special Assessment: $0.00\n"
        "Monthly HOA Dues: $175.00\n",
        filename="hoa_2026_05.pdf",
    )
    assert hoa_zero_special is not None
    assert hoa_zero_special[1]["entry_type"] == "hoa_dues"
    assert hoa_zero_special[1]["amount_total"] == pytest.approx(175.0)

    bad_mo_csv = imports / "bad_month_pm.csv"
    bad_mo_csv.write_text(
        "Month,Property,Gross Rent,Management Fee,Owner Draw,Beginning Reserve,Ending Reserve\n"
        "2026-13,Calle Sol 12,1400.00,140.00,1260.00,500.00,500.00\n"
        "2026-06,Calle Sol 12,1400.00,140.00,1260.00,500.00,500.00\n",
        encoding="utf-8",
    )
    res_bad_mo = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(bad_mo_csv), "filename": bad_mo_csv.name}],
        allowed_root=imports,
    )
    assert res_bad_mo["parsed"] == 1
    with repo.connect() as conn:
        eu_mos = [r["month"] for r in conn.execute("SELECT month FROM property_cashflows WHERE property_id='prop_eu'").fetchall()]
    assert "2026-13" not in eu_mos and "2026-06" in eu_mos
    with pytest.raises(ValueError, match="YYYY-MM"):
        repo.upsert_property_cashflow({"property_id": "prop_eu", "month": "2026-13", "gross_rent": 100.0})


def test_spanish_csv_explicit_category_column_preserved_under_clicktrade_profile(tmp_path: Path) -> None:
    """Spanish CSVs with Cantidad/Valor de Mercado + explicit Category column preserve custom/standard categories."""
    repo = LedgerRepository(tmp_path / "spanish_cat.db")
    repo.upsert_fx_rate("2026-12-06", "EUR", "USD", 1.10, "test")
    imports = tmp_path / "imports"
    imports.mkdir()

    spanish_csv = imports / "cartera_es_2026-12-06.csv"
    spanish_csv.write_text(
        "Ticker;Nombre;Cantidad;Precio actual;Precio de coste;Valor de mercado (EUR);Divisa;Category\n"
        "ANA:xmce;DEMO SPAIN ENERGY SA;10;100,00;80,00;1000,00;EUR;Core Spain\n"
        "DBK:xetr;DEMO GERMANY BANK;20;50,00;40,00;1000,00;EUR;European Equity\n"
        "BND;VANGUARD TOTAL BOND ETF;15;70,00;68,00;954,55;USD;US Fixed Income\n"
        "AGG;ISHARES CORE US AGGREGATE BOND ETF;10;100,00;95,00;909,09;USD;Global Bonds\n"
        "VWCE:xetr;DEMO WORLD EQUITY CORP;5;120,00;100,00;600,00;EUR;Global Equity\n"
        "CHEM:xetr;DEMO PETCHEM AG;8;50,00;45,00;400,00;EUR;Petchem\n"
        "DIVCO:xnys;DEMO DIVIDEND CORP;12;30,00;25,00;327,27;USD;Dividend Stocks\n"
        "SAN:xmce;DEMO IBERIA BANK;30;10,00;8,00;300,00;EUR;Acción\n"
        "VAL1:xmce;DEMO VALORES SA;10;20,00;18,00;200,00;EUR;Valores\n"
        "TIT1:xmce;DEMO TITULOS SA;10;25,00;22,00;250,00;EUR;Títulos\n"
        "RF1:xmce;DEMO RENTA FIJA BONO;1000;98,00;95,00;980,00;EUR;Renta  Fija\n"
        "FI1:xetr;DEMO FIXED INCOME NOTE;1000;99,00;96,00;990,00;EUR;Fixed  Income\n"
        "TRF1:xmce;DEMO TITULOS RENTA FIJA;1000;97,00;94,00;970,00;EUR;Títulos de renta fija\n"
        "XEUETF.DE;DEMO SPECIALTY UCITS ETF;5;40,00;35,00;200,00;EUR;ETF\n"
        "UNCEU:xmce;DEMO UNCAT EU CORP;10;15,00;12,00;150,00;EUR;Uncategorized\n"
        "AUTOUS:xnas;DEMO AUTO US CORP;4;50,00;45,00;181,82;USD;__auto__\n",
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(spanish_csv), "filename": spanish_csv.name, "account_id": "es_custom_acct"}],
        allowed_root=imports,
    )
    assert res["parsed"] == 1
    assert res["errors"] == []

    by_t = {h["normalized_ticker"]: h for h in repo.list_latest_holdings(primary_only=False)}
    for sym, expected_cat in (
        ("ANA.MC", "Core Spain"),
        ("DBK.DE", "European Equity"),
        ("BND", "US Fixed Income"),
        ("AGG", "Global Bonds"),
        ("VWCE.DE", "Global Equity"),
        ("CHEM.DE", "Petchem"),
        ("DIVCO", "Dividend Stocks"),
    ):
        assert by_t[sym]["asset_category"] == expected_cat
        assert by_t[sym]["source_category"] == expected_cat
        assert by_t[sym]["raw_asset_class"] is None

    # USD Bond ETF with custom Category="Global Bonds" MUST NOT trigger contract/par-scaled EUR fallback or wipe cost basis!
    assert by_t["AGG"]["currency"] == "USD"
    assert by_t["AGG"]["market_value_local"] == 1000.00
    assert by_t["AGG"]["cost_basis_local"] == 950.00

    # Generic Spanish equity & multi-space fixed-income labels map cleanly into raw_asset_class
    for eq_sym in ("SAN.MC", "VAL1.MC", "TIT1.MC"):
        assert by_t[eq_sym]["asset_category"] == "European Equity"
        assert by_t[eq_sym]["raw_asset_class"] == "STK"
        assert by_t[eq_sym]["source_category"] is None
    for bond_sym in ("RF1.MC", "FI1.DE"):
        assert by_t[bond_sym]["asset_category"] == "US Fixed Income"
        assert by_t[bond_sym]["raw_asset_class"] == "BOND"
        assert by_t[bond_sym]["source_category"] is None
    # Explicit Category="Uncategorized" or rejected sentinel "__auto__" must leave raw_asset_class=None
    # so equities infer European Equity / US Equity cleanly instead of sticking on Uncategorized!
    assert by_t["UNCEU.MC"]["asset_category"] == "European Equity"
    assert by_t["UNCEU.MC"]["raw_asset_class"] is None
    assert by_t["UNCEU.MC"]["source_category"] is None
    assert by_t["AUTOUS"]["asset_category"] == "US Equity"
    assert by_t["AUTOUS"]["raw_asset_class"] is None
    assert by_t["AUTOUS"]["source_category"] is None
    # Note: in an explicit Category column, custom phrase "Títulos de renta fija" is preserved verbatim as source_category;
    # in a ClickTrade "Tipo de activo" column it classifies as BOND (never STK via "título").
    assert by_t["TRF1.MC"]["asset_category"] == "Títulos de renta fija"
    assert by_t["TRF1.MC"]["source_category"] == "Títulos de renta fija"
    assert by_t["TRF1.MC"]["raw_asset_class"] is None

    # Also verify "Tipo de activo" column maps "Títulos de renta fija" and "Renta  Fija" -> BOND (not STK/Uncategorized)
    tipo_csv = imports / "Posiciones_tipo_2026-12-06.csv"
    tipo_csv.write_text(
        "Símbolo;Instrumento;Cantidad;Precio actual;Valor de mercado (EUR);Divisa;Tipo de activo\n"
        "TRF2:xmce;DEMO BONO ESTADO;1000;97,00;970,00;EUR;Títulos de renta fija\n"
        "RF2:xmce;DEMO BONO CORP;1000;98,00;980,00;EUR;Renta  Fija\n"
        "VAL2:xmce;DEMO VALORES ESP;10;20,00;200,00;EUR;Valores\n"
        "UNC2:xmce;DEMO UNCAT TIPO;10;15,00;150,00;EUR;Uncategorized\n",
        encoding="utf-8",
    )
    res_tipo = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(tipo_csv), "filename": tipo_csv.name, "account_id": "es_tipo_acct"}],
        allowed_root=imports,
    )
    assert res_tipo["parsed"] == 1
    by_t2 = {h["normalized_ticker"]: h for h in repo.list_latest_holdings(primary_only=False)}
    assert by_t2["TRF2.MC"]["asset_category"] == "US Fixed Income"
    assert by_t2["TRF2.MC"]["raw_asset_class"] == "BOND"
    assert by_t2["RF2.MC"]["asset_category"] == "US Fixed Income"
    assert by_t2["RF2.MC"]["raw_asset_class"] == "BOND"
    assert by_t2["VAL2.MC"]["asset_category"] == "European Equity"
    assert by_t2["VAL2.MC"]["raw_asset_class"] == "STK"
    assert by_t2["UNC2.MC"]["asset_category"] == "European Equity"
    assert by_t2["UNC2.MC"]["raw_asset_class"] is None

    assert by_t["XEUETF.DE"]["asset_category"] == "Uncategorized"
    assert by_t["XEUETF.DE"]["raw_asset_class"] == "ETF"
    assert by_t["XEUETF.DE"]["source_category"] is None

    # Auto-Categorize & override -> Reset-to-Auto preserve explicit custom Category cleanly
    assert repo.reclassify_unlocked_holdings()["updated_count"] == 0
    repo.set_ticker_category("ANA.MC", "Energy")
    repo.set_ticker_category("AGG", "Cash")
    repo.set_ticker_category("CHEM.DE", "Tech")
    assert repo.delete_ticker_category("ANA.MC", reclassify=True)["new_category"] == "Core Spain"
    assert repo.delete_ticker_category("AGG", reclassify=True)["new_category"] == "Global Bonds"
    assert repo.delete_ticker_category("CHEM.DE", reclassify=True)["new_category"] == "Petchem"


def test_troweprice_tx_and_holdings_csv_pii_free_and_filtered(tmp_path: Path) -> None:
    """T. Rowe Price CSV parser filters account types, normalizes signs, and never stores PII."""
    import json
    import math

    repo = LedgerRepository(tmp_path / "trowe.db")
    repo.upsert_fx_rate("2026-12-04", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "troweprice",
            "name": "T. Rowe Price",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": 1,
            "enabled": 1,
            "config_json": '{"exclude_account_types": ["Trust", "UGMA_UTMA", "UGMA/UTMA"]}',
        }
    )

    imports = tmp_path / "imports"
    imports.mkdir()

    tx_csv = imports / "troweprice_transaction_history_3yr_2026-12-07.csv"
    tx_csv.write_text(
        '"Account Type","Trade Date","Transaction Type","Transaction Details","Account Name","Account Ticker","Account Number","Owners","Net Dollar Amount","Quantity","Price","Cost Basis"\n'
        '"Trust","12/04/2026","CASH DIVIDEND RECEIVED","100 SHRS ACME CORP","Brokerage - Trust","ACME","1000000001-1","John Doe, Mary Doe","$50.00","0.0000","$0.00",\n'
        '"UGMA_UTMA","12/03/2026","INCOME REINVEST","Dividend Reinv","Equity Index 500 Fund","PREIX","2000000002-2","Child Doe, Jane Doe","$12.34","0.0650","$189.65",\n'
        '"Traditional IRA","11/05/2026","XXXX CONTRIBUTION","CONTRIBUTION","Equity Index 500 Fund - I Class","PRUIX","3000000003-3","Jane Doe","$625.00","3.2730","$190.95",\n'
        '"Roth IRA","07/20/2026","ROTH CONVERSION EXCHANGE IN","CONVERSION IN","Equity Index 500 Fund - I Class","PRUIX","4000000004-4","Jane Doe","$15,000.00","77.6200","$193.25",\n'
        '"Traditional IRA","07/20/2026","ROTH CONVERSION EXCHANGE OUT","CONVERSION OUT","Equity Index 500 Fund - I Class","PRUIX","3000000003-3","Jane Doe","$15,000.00","77.6200","$193.25",\n'
        '"Rollover IRA","06/26/2026","INCOME REINVEST","Dividend Reinv","Growth Stock Fund - I Class","PRUFX","5000000005-5","Jane Doe","$176.58","1.7665","$99.96",\n'
        '"Rollover IRA","05/01/2026","DIRECT REGISTRATION FEE","ANNUAL FEE","Growth Stock Fund - I Class","PRUFX","5000000005-5","Jane Doe","$20.00","0.2000","$100.00",\n'
        '"Rollover IRA","04/15/2026","INTEREST PAYMENT","MONEY MARKET INTEREST","U.S. Treasury Money Fund","PRTXX","5000000005-5","Jane Doe","$14.25","14.2500","$1.00",\n'
        '"Rollover IRA","04/15/2026","TAX WITHHELD","FEDERAL WITHHOLDING","U.S. Treasury Money Fund","PRTXX","5000000005-5","Jane Doe","$0.00","0.0000","$1.00",\n'
        '"Rollover IRA","04/14/2026","DIVIDEND WITHHOLDING","NONRESIDENT TAX","Growth Stock Fund - I Class","PRUFX","5000000005-5","Jane Doe","$15.00","0.0000","$1.00",\n'
        '"Rollover IRA","03/10/2026","SELL","REDEMPTION","Growth Stock Fund - I Class","PRUFX","5000000005-5","Jane Doe","$500.00","5.0000","$100.00",\n'
        '"Rollover IRA","03/01/2026","TRANSFER OUT","OUTGOING TRANSFER","Growth Stock Fund - I Class","PRUFX","5000000005-5","Jane Doe","$250.00","2.5000","$100.00",\n'
        '"Rollover IRA","02/15/2026","TRANSFER FROM OTHER ACCOUNT","INCOMING TRANSFER","Growth Stock Fund - I Class","PRUFX","5000000005-5","Jane Doe","$1,000.00","10.0000","$100.00",\n'
        '"Roth IRA","02/10/2026","TAX-EXEMPT DIVIDEND","TAX FREE INCOME","Tax-Free Income Fund","PRTAX","4000000008-8","Jane Doe","$12.00","1.2000","$10.00",\n'
        '"Traditional IRA","02/05/2026","ROTH CONVERSION","CONVERSION","Equity Index 500 Fund - I Class","PRUIX","3000000003-3","Jane Doe","$1,500.00","7.5000","$200.00",\n'
        '"Roth IRA","02/05/2026","ROTH CONVERSION","CONVERSION","Equity Index 500 Fund - I Class","PRUIX","4000000004-4","Jane Doe","$1,500.00","7.5000","$200.00",\n'
        '"Rollover IRA","02/01/2026","BUY","PURCHASE","Growth Stock Fund - I Class","PRUFX","5000000005-5","Jane Doe","$300.00","3.0000","$100.00",\n',
        encoding="utf-8",
    )

    hold_csv = imports / "troweprice_holdings_2026-12-04.csv"
    hold_csv.write_text(
        '"Account Type","Account Name","Account Ticker","Account Number","Owners","Quantity","Price","Market Value"\n'
        '"Trust","Brokerage - Trust","ACME","1000000001-1","John Doe, Mary Doe","100.0","$50.00","$5,000.00"\n'
        '"Rollover IRA","Equity Index 500 Fund - I Class","PRUIX","5000000006-6","Jane Doe","345.713","$189.73","$65,592.13"\n'
        '"Roth IRA","Latin America Fund","PRLAX","4000000007-7","Jane Doe","450.971","$21.77","$9,817.64"\n',
        encoding="utf-8",
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(tx_csv), "filename": tx_csv.name},
            {"local_path": str(hold_csv), "filename": hold_csv.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 2
    assert res["needs_review_count"] == 0

    accts = {a["id"]: a for a in repo.list_accounts(active_only=False)}
    assert set(accts.keys()) == {
        "troweprice_rollover_ira",
        "troweprice_roth_ira",
        "troweprice_traditional_ira",
    }
    assert accts["troweprice_rollover_ira"]["account_type"] == "traditional_ira"
    assert accts["troweprice_rollover_ira"]["tax_bucket"] == "tax_deferred"
    assert accts["troweprice_roth_ira"]["account_type"] == "roth_ira"
    assert accts["troweprice_roth_ira"]["tax_bucket"] == "tax_free"
    assert accts["troweprice_traditional_ira"]["institution_id"] == "troweprice"

    txs = repo.list_transactions()
    assert len(txs) == 16
    by_type_date = {(t["account_id"], t["tx_type"], t["booking_date"]): t["amount_local"] for t in txs}
    assert by_type_date[("troweprice_traditional_ira", "deposit", "2026-11-05")] == 625.00
    # Funded contribution also books the buy leg so wash-sale detection sees the acquisition
    assert by_type_date[("troweprice_traditional_ira", "buy", "2026-11-05")] == -625.00
    assert by_type_date[("troweprice_roth_ira", "transfer", "2026-07-20")] == 15000.00
    assert by_type_date[("troweprice_traditional_ira", "transfer", "2026-07-20")] == -15000.00
    assert by_type_date[("troweprice_rollover_ira", "dividend", "2026-06-26")] == 176.58
    assert by_type_date[("troweprice_rollover_ira", "fee", "2026-05-01")] == -20.00
    assert by_type_date[("troweprice_rollover_ira", "interest", "2026-04-15")] == 14.25
    assert by_type_date[("troweprice_rollover_ira", "tax", "2026-04-15")] == 0.0
    assert not math.copysign(1.0, by_type_date[("troweprice_rollover_ira", "tax", "2026-04-15")]) < 0
    assert by_type_date[("troweprice_rollover_ira", "tax", "2026-04-14")] == -15.00
    # Ledger-wide cash sign convention: sells are proceeds (+), buys are outflows (-)
    assert by_type_date[("troweprice_rollover_ira", "sell", "2026-03-10")] == 500.00
    assert by_type_date[("troweprice_rollover_ira", "buy", "2026-02-01")] == -300.00
    # External transfers are deposit/withdrawal so TWR/Modified Dietz sees them as cashflows
    assert by_type_date[("troweprice_rollover_ira", "withdrawal", "2026-03-01")] == -250.00
    assert by_type_date[("troweprice_rollover_ira", "deposit", "2026-02-15")] == 1000.00
    # Tax-exempt income stays a dividend, not a negative tax payment
    assert by_type_date[("troweprice_roth_ira", "dividend", "2026-02-10")] == 12.00
    # Direction-less Roth conversion: Traditional side is the outflow, Roth side the inflow
    assert by_type_date[("troweprice_traditional_ira", "transfer", "2026-02-05")] == -1500.00
    assert by_type_date[("troweprice_roth_ira", "transfer", "2026-02-05")] == 1500.00
    # Transaction Type is preserved in the description so DRIP / wash-sale detection sees REINVEST
    reinv = [t for t in txs if t["account_id"] == "troweprice_rollover_ira" and t["booking_date"] == "2026-06-26"]
    assert reinv and "REINVEST" in reinv[0]["description"].upper()

    # Re-import idempotency: zero duplicate transactions or holdings
    res_re = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(tx_csv), "filename": tx_csv.name},
            {"local_path": str(hold_csv), "filename": hold_csv.name},
        ],
        allowed_root=imports,
    )
    assert res_re["skipped_duplicate"] == 2
    assert len(repo.list_transactions()) == 16

    holdings = repo.list_latest_holdings(primary_only=False)
    assert len(holdings) == 2
    assert {h["normalized_ticker"] for h in holdings} == {"PRUIX", "PRLAX"}

    # Zero-PII check across accounts, transactions, holdings, and extracted_summary_json
    with repo.connect() as conn:
        docs = [dict(r) for r in conn.execute("SELECT extracted_summary_json FROM ingested_documents").fetchall()]
    summaries = [json.loads(d["extracted_summary_json"]) for d in docs]
    assert summaries[0]["skipped_filtered_rows"] == 2
    assert summaries[1]["skipped_filtered_rows"] == 1
    blob = repr(accts) + repr(txs) + repr(holdings) + repr(docs)
    for pii_token in ("John Doe", "Mary Doe", "Jane Doe", "Child Doe", "1000000001", "2000000002", "3000000003", "4000000004", "5000000005"):
        assert pii_token not in blob

    # Filtered-all-rows case + include_account_types allowlist still marks document parsed (not needs_review)
    with repo.connect() as conn:
        conn.execute(
            "UPDATE institutions SET config_json = ? WHERE id = ?",
            ('{"include_account_types": ["Roth IRA"]}', "troweprice"),
        )
        conn.commit()
    all_filtered_csv = imports / "troweprice_trust_only_2026-12-07.csv"
    all_filtered_csv.write_text(
        '"Account Type","Trade Date","Transaction Type","Transaction Details","Account Name","Account Ticker","Account Number","Owners","Net Dollar Amount","Quantity","Price","Cost Basis"\n'
        '"Trust","12/04/2026","CASH DIVIDEND RECEIVED","100 SHRS ACME CORP","Brokerage - Trust","ACME","1000000001-1","John Doe","$50.00","0.0000","$0.00",\n',
        encoding="utf-8",
    )
    res_filtered = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(all_filtered_csv), "filename": all_filtered_csv.name}],
        allowed_root=imports,
    )
    assert res_filtered["parsed"] == 1
    assert res_filtered["needs_review_count"] == 0

    # Filters configured but no Account Type column: nothing imported, routed to needs_review
    no_type_csv = imports / "troweprice_no_type_2026-12-07.csv"
    no_type_csv.write_text(
        '"Account Number","Fund Name","Ticker","Shares","Share Price","Balance"\n'
        '"999888777","Blue Chip Growth","TRBCX","10.0","$100.00","$1,000.00"\n',
        encoding="utf-8",
    )
    res_no_type = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(no_type_csv), "filename": no_type_csv.name}],
        allowed_root=imports,
    )
    assert res_no_type["parsed"] == 0
    assert res_no_type["needs_review_count"] == 1
    assert not any(h["normalized_ticker"] == "TRBCX" for h in repo.list_latest_holdings(primary_only=False))

    # Without filters, a legacy no-Account-Type file falls back to masked account numbers (full number never stored)
    with repo.connect() as conn:
        conn.execute("UPDATE institutions SET config_json = ? WHERE id = ?", ("{}", "troweprice"))
        conn.commit()
    no_type_csv2 = imports / "troweprice_no_type_unfiltered_2026-12-07.csv"
    no_type_csv2.write_text(
        '"Account Number","Fund Name","Ticker","Shares","Share Price","Balance"\n'
        '"999888777","Blue Chip Growth","TRBCX","10.0","$100.00","$1,000.00"\n'
        '"111222333","Blue Chip Growth","TRBCX","5.0","$100.00","$500.00"\n',
        encoding="utf-8",
    )
    res_no_type2 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(no_type_csv2), "filename": no_type_csv2.name}],
        allowed_root=imports,
    )
    assert res_no_type2["parsed"] == 1
    trbcx = [h for h in repo.list_latest_holdings(primary_only=False) if h["normalized_ticker"] == "TRBCX"]
    assert len({h["account_id"] for h in trbcx}) == 2
    acct_blob = repr(repo.list_accounts(active_only=False))
    assert "999888777" not in acct_blob and "111222333" not in acct_blob
    with repo.connect() as conn:
        warn_row = conn.execute(
            "SELECT extracted_summary_json FROM ingested_documents WHERE filename = ?", (no_type_csv2.name,)
        ).fetchone()
    assert "no 'Account Type' column" in warn_row["extracted_summary_json"]

    # Same Account Type with different owners warns (owners compared only as in-memory digests)
    multi_owner_csv = imports / "troweprice_multi_owner_2026-12-07.csv"
    multi_owner_csv.write_text(
        '"Account Type","Account Name","Account Ticker","Account Number","Owners","Quantity","Price","Market Value"\n'
        '"Joint","Equity Index 500 Fund","PREIX","6000000001-1","Alice Example","1.0","$100.00","$100.00"\n'
        '"Joint","Equity Index 500 Fund","PREIX","6000000002-2","Bob Example","2.0","$100.00","$200.00"\n'
        '"Mystery Plan","Equity Index 500 Fund","PREIX","6000000003-3","Alice Example","1.0","$100.00","$100.00"\n',
        encoding="utf-8",
    )
    res_multi = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(multi_owner_csv), "filename": multi_owner_csv.name}],
        allowed_root=imports,
    )
    assert res_multi["parsed"] == 1
    with repo.connect() as conn:
        multi_row = conn.execute(
            "SELECT extracted_summary_json FROM ingested_documents WHERE filename = ?", (multi_owner_csv.name,)
        ).fetchone()
    multi_summary = multi_row["extracted_summary_json"]
    assert "troweprice_joint" in multi_summary and "different owner registrations" in multi_summary
    assert "Unrecognized T. Rowe Price account type for 'troweprice_mystery_plan'" in multi_summary
    assert "Alice" not in multi_summary and "Bob" not in multi_summary

    # Negative-match isolation: generic CSV with Account Type + Net Dollar Amount is not misclassified as T. Rowe Price
    generic_bank = imports / "generic_checking_2026-12-07.csv"
    generic_bank.write_text(
        '"Account Type","Date","Description","Net Dollar Amount"\n'
        '"Checking","12/01/2026","Coffee Shop","-5.25"\n',
        encoding="utf-8",
    )
    res_gen = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(generic_bank), "filename": generic_bank.name, "account_id": "gen_chk"}],
        allowed_root=imports,
    )
    assert res_gen["parsed"] == 1
    assert any(t["account_id"] == "gen_chk" for t in repo.list_transactions())

    # Backup & main institution config validation preserves exclude_account_types / include_account_types
    from financial_planner.backup import (
        ALLOWED_CONFIG_KEYS_BY_CONNECTOR as BACKUP_ALLOWED_KEYS,
        validate_and_sanitize_institution,
    )
    from financial_planner.main import ALLOWED_CONFIG_KEYS_BY_CONNECTOR as MAIN_ALLOWED_KEYS

    filter_keys = {"include_account_types", "exclude_account_types"}
    assert filter_keys <= BACKUP_ALLOWED_KEYS["browser_fallback"]
    assert filter_keys <= MAIN_ALLOWED_KEYS["browser_fallback"]
    # Not accepted where the parser never reads them (would be silently ignored)
    for conn_type in ("gdrive_folder", "manual"):
        assert not (filter_keys & BACKUP_ALLOWED_KEYS[conn_type])
        assert not (filter_keys & MAIN_ALLOWED_KEYS[conn_type])

    sanitized_inst, _ = validate_and_sanitize_institution(
        {
            "id": "troweprice",
            "name": "T. Rowe Price",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "config_json": '{"exclude_account_types": ["Trust", "UGMA_UTMA", "trust"]}',
        },
        strip_ledger_coupled=False,
    )
    assert sanitized_inst["config"] == {"exclude_account_types": ["Trust", "UGMA_UTMA"]}


@pytest.mark.parametrize(
    ("action", "amount", "account_type", "expected"),
    [
        ("BUY", 300.0, "taxable", ("buy", -300.0)),
        ("SELL", 500.0, "taxable", ("sell", 500.0)),
        ("SHARES PURCHASED", 500.0, "taxable", ("buy", -500.0)),
        ("SHARES PURCHASED ACH", 250.0, "taxable", ("buy", -250.0)),
        ("PERIODIC PURCHASE - ACH", 100.0, "taxable", ("buy", -100.0)),
        ("WIRE PURCHASE", 100.0, "taxable", ("buy", -100.0)),
        ("SHARES REDEEMED ACH", 145.75, "taxable", ("sell", 145.75)),
        ("WITHDRAWAL PAYMENT", 238.73, "taxable", ("sell", 238.73)),
        ("XXXX CONTRIBUTION", 625.0, "traditional_ira", ("buy", -625.0)),
        ("PRE TAX CONTRIBUTION", 100.0, "401k", ("buy", -100.0)),
        ("AFTER TAX CONTRIBUTION", 100.0, "401k", ("buy", -100.0)),
        ("CASH DIVIDEND REINVESTED", 21.57, "taxable", ("dividend", 21.57)),
        ("PARTNERSHIP DISTRIBUTION", 269.32, "taxable", ("dividend", 269.32)),
        ("CAP GAIN DISTRIBUTION", 100.0, "taxable", ("dividend", 100.0)),
        ("TAX-EXEMPT DIVIDEND", 12.0, "taxable", ("dividend", 12.0)),
        ("TAX FREE INCOME DIVIDEND", 12.0, "taxable", ("dividend", 12.0)),
        ("FEDERAL TAX-EXEMPT DIVIDEND", 100.0, "taxable", ("dividend", 100.0)),
        ("STATE TAX-FREE INCOME", 100.0, "taxable", ("dividend", 100.0)),
        ("INTEREST INCOME", 5.0, "taxable", ("interest", 5.0)),
        ("FOREIGN TAX PAID", 3.0, "taxable", ("tax", -3.0)),
        ("TAX ON DIVIDEND", 3.0, "taxable", ("tax", -3.0)),
        ("DIVIDEND WITHHOLDING", 15.0, "taxable", ("tax", -15.0)),
        ("SWEEP TO BROKERAGE ACCOUNT", 1000.0, "taxable", ("transfer", -1000.0)),
        ("PURCHASED FROM BRKGE ACCT", 5.5, "taxable", ("transfer", 5.5)),
        ("EXCHANGE TO FUND XX", 10768.84, "roth_ira", ("sell", 10768.84)),
        ("EXCHANGE FROM FUND XX", 10768.84, "roth_ira", ("buy", -10768.84)),
        ("EXCHANGE PURCHASE", 500.0, "taxable", ("buy", -500.0)),
        ("AMA CONVERSION", 52514.19, "traditional_ira", ("sell", 52514.19)),
        ("NON_TAX CONV {FMACCOUNT}", 52514.19, "traditional_ira", ("buy", -52514.19)),
        ("ROTH CONVERSION", 1500.0, "traditional_ira", ("transfer", -1500.0)),
        ("ROTH CONVERSION", 1500.0, "roth_ira", ("transfer", 1500.0)),
        ("ROTH CONVERSION DISTRIBUTION", 1500.0, "traditional_ira", ("transfer", -1500.0)),
        ("ROTH CONVERSION EXCHANGE IN", 1500.0, "roth_ira", ("transfer", 1500.0)),
        ("TRANSFER FROM OTHER ACCOUNT", 1000.0, "traditional_ira", ("deposit", 1000.0)),
        ("TRANSFER TO XXXXXXXXXX", 0.0, "taxable", ("withdrawal", 0.0)),
        ("ROLLOVER CONTRIBUTION", 100000.0, "traditional_ira", ("buy", -100000.0)),
        ("INCOMING ROLLOVER", 100000.0, "traditional_ira", ("deposit", 100000.0)),
        ("EXCESS CONTRIBUTION RETURN", 200.0, "roth_ira", ("sell", 200.0)),
        ("CONTRIBUTION REVERSAL", 200.0, "traditional_ira", ("sell", 200.0)),
        ("CONVERSION CONTRIBUTION", 1500.0, "roth_ira", ("transfer", 1500.0)),
        ("WITHDRAWAL FEE", 10.0, "taxable", ("fee", -10.0)),
        ("WIRE REDEMPTION FEE", 10.0, "taxable", ("fee", -10.0)),
        ("INTEREST WITHDRAWAL", 10.0, "taxable", ("interest", 10.0)),
        ("FOREIGN TAX PAID ON DIVIDEND", 4.0, "taxable", ("tax", -4.0)),
        ("FEDERAL INCOME TAX", 100.0, "traditional_ira", ("tax", -100.0)),
        ("STATE INCOME TAX", 50.0, "traditional_ira", ("tax", -50.0)),
        ("DIVIDEND FEDERAL TAX", 4.0, "taxable", ("tax", -4.0)),
        ("ROTH CONV FED TAX", 100.0, "traditional_ira", ("tax", -100.0)),
        ("CONTRIBUTION", 0.0, "traditional_ira", ("buy", 0.0)),
        ("SECURITY RECEIVED", 0.0, "taxable", ("deposit", 0.0)),
        ("SECURITY RECEIVED", 750.0, "taxable", ("deposit", 750.0)),
        ("REVERSE SPLIT", 25.0, "taxable", ("corporate_action", 0.0)),
        ("STOCK SPIN-OFF RECEIVED", 0.0, "taxable", ("corporate_action", 0.0)),
        ("TAX REFUND", 50.0, "taxable", ("tax", 50.0)),
        ("STATE TAX REFUND", 50.0, "taxable", ("tax", 50.0)),
        ("TAX PAYMENT REVERSAL", 50.0, "taxable", ("tax", -50.0)),
        ("FEE REFUND", 20.0, "taxable", ("fee", 20.0)),
        ("SECURITIES DELIVERED", 750.0, "taxable", ("withdrawal", -750.0)),
        ("AUTOMATIC REINVESTMENT", 12.0, "taxable", ("dividend", 12.0)),
        ("FED TAX-DEFERRED", 10.0, "traditional_ira", ("corporate_action", 10.0)),
        ("SYSTEMATIC PURCHASE", 100.0, "taxable", ("buy", -100.0)),
        ("TELEPHONE REDEMPTION", 100.0, "taxable", ("sell", 100.0)),
        ("PURCHASE CANCELLED", 100.0, "taxable", ("sell", 100.0)),
        ("SOMETHING NEW", 5.0, "taxable", ("corporate_action", 5.0)),
    ],
)
def test_troweprice_action_sign_mapping(action: str, amount: float, account_type: str, expected: tuple[str, float]) -> None:
    """T. Rowe Price actions follow the ledger-wide cash sign convention and never emit -0.0."""
    import math

    from financial_planner.connectors.statement_parsers.troweprice_csv import (
        normalize_troweprice_tx_action_and_amount,
    )

    tx_type, _cat, signed = normalize_troweprice_tx_action_and_amount(
        action, amount, has_symbol=True, account_type=account_type
    )
    assert (tx_type, signed) == expected
    if signed == 0.0:
        assert math.copysign(1.0, signed) > 0


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("XXXX CONTRIBUTION", ("deposit", 1)),
        ("SHARES PURCHASED ACH", ("deposit", 1)),
        ("WIRE PURCHASE", ("deposit", 1)),
        ("SYSTEMATIC PURCHASE", ("deposit", 1)),
        ("TELEPHONE REDEMPTION", ("withdrawal", -1)),
        ("ACH PURCHASE CANCELLED", ("withdrawal", -1)),
        ("REVERSE SPLIT", None),
        ("AUTOMATIC REINVESTMENT", None),
        ("SHARES REDEEMED ACH", ("withdrawal", -1)),
        ("WITHDRAWAL PAYMENT", ("withdrawal", -1)),
        ("EXCESS CONTRIBUTION RETURN", ("withdrawal", -1)),
        ("WITHDRAWAL FEE", None),
        ("PURCHASE CHECK FEE", None),
        ("INTEREST WITHDRAWAL", None),
        ("ROTH CONVERSION CONTRIBUTION", None),
        ("FEDERAL TAX WITHHELD", None),
        ("BUY", None),
        ("EXCHANGE PURCHASE", None),
    ],
)
def test_troweprice_external_cash_leg(action: str, expected: tuple[str, int] | None) -> None:
    """Only externally funded purchases / paid-out redemptions get a deposit/withdrawal cash leg."""
    from financial_planner.connectors.statement_parsers.troweprice_csv import troweprice_external_cash_leg

    assert troweprice_external_cash_leg(action) == expected


def test_troweprice_tx_csv_cash_legs_wash_sale_and_missing_account_type(tmp_path: Path) -> None:
    """Funded purchases book buy + deposit legs; tx CSVs without Account Type fall back or need review."""
    import re

    from financial_planner.engines.tax_planner import _is_wash_sale_acquisition_tx

    repo = LedgerRepository(tmp_path / "trowe_tx.db")
    repo.upsert_institution(
        {
            "id": "troweprice",
            "name": "T. Rowe Price",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": 1,
            "enabled": 1,
            "config_json": "{}",
        }
    )
    imports = tmp_path / "imports"
    imports.mkdir()
    header = (
        '"Account Type","Trade Date","Transaction Type","Transaction Details","Account Name",'
        '"Account Ticker","Account Number","Owners","Net Dollar Amount","Quantity","Price","Cost Basis"\n'
    )
    tx_csv = imports / "troweprice_ach_2026-12-07.csv"
    tx_csv.write_text(
        header
        + '"Individual","06/26/2026","SHARES PURCHASED ACH","ACH PURCHASE","Equity Index 500 Fund","PREIX",'
        '"7000000001-1","Pat Example","$250.00","1.2500","$200.00",\n'
        + '"Individual","06/20/2026","SHARES REDEEMED ACH","ACH REDEMPTION","Equity Index 500 Fund","PREIX",'
        '"7000000001-1","Pat Example","$400.00","2.0000","$200.00",\n',
        encoding="utf-8",
    )
    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(tx_csv), "filename": tx_csv.name}],
        allowed_root=imports,
    )
    assert res["parsed"] == 1
    txs = repo.list_transactions()
    legs = sorted((t["booking_date"], t["tx_type"], t["amount_local"]) for t in txs)
    assert legs == [
        ("2026-06-20", "sell", 400.0),
        ("2026-06-20", "withdrawal", -400.0),
        ("2026-06-26", "buy", -250.0),
        ("2026-06-26", "deposit", 250.0),
    ]
    buy_leg = next(t for t in txs if t["tx_type"] == "buy")
    assert _is_wash_sale_acquisition_tx(buy_leg, [re.compile(r"\bPREIX\b")])

    # Re-import of a modified copy (new document hash) upserts both legs idempotently by external_tx_id
    tx_csv_copy = imports / "troweprice_ach_copy_2026-12-07.csv"
    tx_csv_copy.write_text(
        tx_csv.read_text(encoding="utf-8")
        + '"Individual","06/27/2026","WITHDRAWAL FEE","FEE","Equity Index 500 Fund","PREIX",'
        '"7000000001-1","Pat Example","$10.00","0.0000","$0.00",\n',
        encoding="utf-8",
    )
    ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(tx_csv_copy), "filename": tx_csv_copy.name}],
        allowed_root=imports,
    )
    after = sorted((t["booking_date"], t["tx_type"], t["amount_local"]) for t in repo.list_transactions())
    # Original 4 legs unchanged; the fee row adds only a fee (no fake withdrawal cash leg)
    assert after == sorted(legs + [("2026-06-27", "fee", -10.0)])

    # Transaction CSV without Account Type: masked-number fallback + warning (no filters configured)
    no_type_header = (
        '"Trade Date","Transaction Type","Transaction Details","Account Ticker","Account Number",'
        '"Net Dollar Amount","Quantity","Price"\n'
    )
    no_type_tx = imports / "troweprice_no_type_tx_2026-12-07.csv"
    no_type_tx.write_text(
        no_type_header + '"05/01/2026","BUY","PURCHASE","PRUFX","888777666","$100.00","1.0000","$100.00"\n',
        encoding="utf-8",
    )
    res_nt = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(no_type_tx), "filename": no_type_tx.name}],
        allowed_root=imports,
    )
    assert res_nt["parsed"] == 1
    assert "888777666" not in repr(repo.list_accounts(active_only=False))
    with repo.connect() as conn:
        row = conn.execute(
            "SELECT extracted_summary_json FROM ingested_documents WHERE filename = ?", (no_type_tx.name,)
        ).fetchone()
    assert "no 'Account Type' column" in row["extracted_summary_json"]

    # Same file shape with filters configured: nothing imported, routed to needs_review
    with repo.connect() as conn:
        conn.execute(
            "UPDATE institutions SET config_json = ? WHERE id = ?",
            ('{"exclude_account_types": ["Trust"]}', "troweprice"),
        )
        conn.commit()
    no_type_tx2 = imports / "troweprice_no_type_tx_filtered_2026-12-07.csv"
    no_type_tx2.write_text(
        no_type_header + '"05/02/2026","BUY","PURCHASE","PRUFX","888777666","$100.00","1.0000","$100.00"\n',
        encoding="utf-8",
    )
    before = len(repo.list_transactions())
    res_nt2 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(no_type_tx2), "filename": no_type_tx2.name}],
        allowed_root=imports,
    )
    assert res_nt2["parsed"] == 0
    assert res_nt2["needs_review_count"] == 1
    assert len(repo.list_transactions()) == before


def test_browser_download_updates_portal_institution_sync_state(tmp_path: Path) -> None:
    """browser_download ingestion with portal_id marks matching browser_fallback institutions and portals fresh."""
    repo = LedgerRepository(tmp_path / "portal_sync_state.db")
    imports = tmp_path / "imports"
    pm_dir = imports / "manual" / "appfolio_synth"
    pm_dir.mkdir(parents=True)

    repo.upsert_institution(
        {
            "id": "appfolio_synth",
            "name": "AppFolio Synthetic PM",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": True,
            "enabled": True,
            "portal_url": "https://example.appfolio.com/oportal/users/log_in",
        }
    )
    repo.upsert_institution(
        {
            "id": "schwab_api",
            "name": "Schwab API",
            "connector_type": "schwab_api",
            "country_group": "US",
            "require_vpn_match": True,
            "enabled": True,
        }
    )
    repo.upsert_property_portal(
        {
            "id": "appfolio_synth",
            "name": "AppFolio Synthetic PM",
            "portal_kind": "property_manager",
            "platform": "appfolio",
            "portal_url": "https://example.appfolio.com/oportal/users/log_in",
            "country_group": "US",
            "require_vpn_match": True,
            "parser_hint": "appfolio_pdf",
            "active": True,
        }
    )
    repo.upsert_property(
        {
            "id": "prop_maple",
            "name": "456 Maple Ave",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 200000.0,
            "property_manager": "Synthetic PM",
            "pm_portal_id": "appfolio_synth",
            "statement_match_aliases": ["456 Maple Ave"],
        }
    )

    pm_csv = pm_dir / "2026-11_owner_statement_101.csv"
    pm_csv.write_text(
        "Month,Property,Gross Rent,Management Fee,Repairs,Owner Draw\n"
        "2026-11,456 Maple Ave,$1800.00,$144.00,$0.00,$1656.00\n",
        encoding="utf-8",
    )
    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(pm_csv), "filename": pm_csv.name, "portal_id": "appfolio_synth"}],
        allowed_root=imports,
    )
    assert res["parsed"] == 1

    inst = repo.get_institution("appfolio_synth")
    assert inst is not None
    assert inst["last_synced_at"] is not None
    assert inst["last_sync_status"] == "ok"

    portal = repo.get_property_portal("appfolio_synth")
    assert portal is not None
    assert portal["last_synced_at"] is not None
    assert portal["last_sync_status"] == "ok"

    # Non-browser_fallback institution must NOT have its sync state mutated when passed as portal_id.
    # A same-id `property_portals` row exists so the explicit `schwab_api` id resolves to a configured
    # portal and reaches the `connector_type` guard (not just the configured-portal gate).
    repo.upsert_property_portal(
        {
            "id": "schwab_api",
            "name": "Synthetic Same-Id Portal",
            "portal_kind": "property_manager",
            "platform": "appfolio",
            "portal_url": "https://example.appfolio.com/oportal/users/log_in",
            "country_group": "US",
            "parser_hint": "appfolio_pdf",
            "active": True,
        }
    )
    other_dir = imports / "manual" / "schwab_api"
    other_dir.mkdir(parents=True)
    pm_csv2 = other_dir / "2026-10_owner_statement_100.csv"
    pm_csv2.write_text(
        "Month,Property,Gross Rent,Management Fee,Repairs,Owner Draw\n"
        "2026-10,456 Maple Ave,$1800.00,$144.00,$0.00,$1656.00\n",
        encoding="utf-8",
    )
    res2 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(pm_csv2), "filename": pm_csv2.name, "portal_id": "schwab_api"}],
        allowed_root=imports,
    )
    assert res2["parsed"] == 1
    schwab = repo.get_institution("schwab_api")
    assert schwab is not None
    assert schwab["last_synced_at"] is None
    assert schwab["last_sync_status"] is None


def _seed_browser_fallback_portal(repo: LedgerRepository, portal_id: str, *, with_portal_row: bool) -> None:
    repo.upsert_institution(
        {
            "id": portal_id,
            "name": f"Synthetic {portal_id}",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": True,
            "enabled": True,
            "portal_url": "https://example.appfolio.com/oportal/users/log_in",
        }
    )
    if with_portal_row:
        repo.upsert_property_portal(
            {
                "id": portal_id,
                "name": f"Synthetic {portal_id}",
                "portal_kind": "property_manager",
                "platform": "appfolio",
                "portal_url": "https://example.appfolio.com/oportal/users/log_in",
                "country_group": "US",
                "parser_hint": "appfolio_pdf",
                "active": True,
            }
        )
    repo.upsert_property(
        {
            "id": f"prop_{portal_id}",
            "name": "456 Maple Ave",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 200000.0,
            "property_manager": "Synthetic PM",
            "pm_portal_id": portal_id if with_portal_row else None,
            "statement_match_aliases": ["456 Maple Ave"],
        }
    )


@pytest.mark.parametrize(
    ("case", "source", "with_portal_row", "property_name", "expect_portal_status"),
    [
        # Unmatched property queues needs_review: portal shows needs_review, institution is never marked fresh
        ("needs_review", "browser_download", True, "999 Unknown St", "needs_review"),
        # Non-browser_download sources still refresh the portal row but never the institution
        ("local_import", "local_import", True, "456 Maple Ave", "ok"),
        # A raw manifest portal_id with no configured property_portals row never marks an institution fresh
        ("raw_portal_id", "browser_download", False, "456 Maple Ave", None),
    ],
)
def test_browser_fallback_institution_freshness_requires_clean_browser_download_on_configured_portal(
    tmp_path: Path,
    case: str,
    source: str,
    with_portal_row: bool,
    property_name: str,
    expect_portal_status: str | None,
) -> None:
    """Only a clean browser_download parse on a configured portal marks the same-id browser_fallback institution fresh."""
    repo = LedgerRepository(tmp_path / f"portal_guard_{case}.db")
    imports = tmp_path / "imports"
    drop_dir = imports / "manual" / "unrelated_folder"
    drop_dir.mkdir(parents=True)
    portal_id = "appfolio_guard"
    _seed_browser_fallback_portal(repo, portal_id, with_portal_row=with_portal_row)

    pm_csv = drop_dir / "2026-11_owner_statement_200.csv"
    pm_csv.write_text(
        "Month,Property,Gross Rent,Management Fee,Repairs,Owner Draw\n"
        f"2026-11,{property_name},$1800.00,$144.00,$0.00,$1656.00\n",
        encoding="utf-8",
    )
    res = ingest_document_manifest(
        repo,
        source=source,
        manifest=[{"local_path": str(pm_csv), "filename": pm_csv.name, "portal_id": portal_id}],
        allowed_root=imports,
    )
    assert res["parsed"] == (0 if case == "needs_review" else 1)

    inst = repo.get_institution(portal_id)
    assert inst is not None
    assert inst["last_synced_at"] is None
    assert inst["last_sync_status"] is None
    portal = repo.get_property_portal(portal_id)
    if expect_portal_status is None:
        assert portal is None
    else:
        assert portal is not None
        assert portal["last_sync_status"] == expect_portal_status


def test_rocket_mortgage_statement_text_parsing() -> None:
    """Rocket Mortgage letterhead fallback, newline-separated Statement Date, and Regular Monthly Payment - Escrow P&I derivation."""
    from financial_planner.connectors.statement_parsers.mortgage_tax_pdf import parse_tax_or_mortgage_text

    parsed_rocket = parse_tax_or_mortgage_text(
        "Rocket Mortgage, LLC\n"
        "Statement date\n"
        "12/02/2026\n"
        "Loan Number: 123459999\n"
        "Interest bearing principal balance: $100,000.00\n"
        "Interest rate 5.500%\n"
        "Escrow balance: $2,500.00\n"
        "Escrow amount (taxes & insurance): $300.00\n"
        "Regular monthly payment: $1,000.00\n",
        filename="rocket_mortgage_stmt.pdf",
        parser_hint="mortgage_pdf",
    )
    assert parsed_rocket is not None
    assert parsed_rocket[0] == "mortgage_pdf"
    assert parsed_rocket[1]["servicer"] == "Rocket Mortgage"
    assert parsed_rocket[1]["statement_date"] == "2026-12-02"
    assert parsed_rocket[1]["loan_suffix"] == "...9999"
    assert parsed_rocket[1]["principal_balance"] == 100000.0
    assert parsed_rocket[1]["interest_rate_pct"] == 5.5
    assert parsed_rocket[1]["monthly_escrow"] == 300.0
    assert parsed_rocket[1]["monthly_pi"] == 700.0
    assert parsed_rocket[1]["monthly_pi_derived"] is True
    assert parsed_rocket[1]["servicer_inferred"] is True
    assert parsed_rocket[1]["escrow_balance"] == 2500.0

    # Negative-match & precedence edge cases for Rocket/mortgage_pdf derivation:
    # - Explicit Principal & Interest takes precedence over Regular - Escrow
    # - Regular Monthly Payment is used; a fee-inflated Total Monthly Payment never is
    # - Negative escrow or regular <= escrow does not derive bogus monthly_pi
    # - 1099 mentioning Rocket Mortgage without Payer: is not attributed to Rocket Mortgage
    parsed_explicit_pi = parse_tax_or_mortgage_text(
        "Rocket Mortgage, LLC\n"
        "Loan Number: 123459999\n"
        "Principal Balance: $100,000.00\n"
        "Principal & Interest: $650.00\n"
        "Total Monthly Payment: $1,200.00\n"
        "Regular Monthly Payment: $1,000.00\n"
        "Escrow Payment: $300.00\n",
        parser_hint="mortgage_pdf",
    )
    assert parsed_explicit_pi is not None
    assert parsed_explicit_pi[1]["monthly_pi"] == 650.0
    assert parsed_explicit_pi[1]["monthly_pi_derived"] is False

    parsed_regular_wins = parse_tax_or_mortgage_text(
        "Loan Number: 123459999\n"
        "Principal Balance: $100,000.00\n"
        "Total Monthly Payment: $1,250.00\n"
        "Regular Monthly Payment: $1,000.00\n"
        "Escrow Payment: $300.00\n",
        parser_hint="mortgage_pdf",
    )
    assert parsed_regular_wins is not None
    assert parsed_regular_wins[1]["monthly_pi"] == 700.0

    parsed_bad_escrow = parse_tax_or_mortgage_text(
        "Loan Number: 123459999\n"
        "Principal Balance: $100,000.00\n"
        "Regular Monthly Payment: $300.00\n"
        "Escrow Payment: $300.00\n",
        parser_hint="mortgage_pdf",
    )
    assert parsed_bad_escrow is not None
    assert parsed_bad_escrow[1]["monthly_pi"] is None

    parsed_1099_rocket_mention = parse_tax_or_mortgage_text(
        "Form 1099-DIV\n"
        "1a Total ordinary dividends $120.00\n"
        "Includes distribution from Rocket Mortgage (RKT) holdings.\n",
        filename="2026_1099_div.pdf",
    )
    assert parsed_1099_rocket_mention is not None
    assert parsed_1099_rocket_mention[0] == "tax_doc_pdf"
    assert parsed_1099_rocket_mention[1]["payer"] is None

    # A colon followed by a line break before the date still parses (pre-existing behavior)
    for header in ("Statement Date:\n12/02/2026\n", "Statement Date -\nDecember 2, 2026\n"):
        parsed_colon_nl = parse_tax_or_mortgage_text(
            header + "Loan Number: 123459999\nPrincipal Balance: $100,000.00\nInterest Rate: 5.5%\n",
            parser_hint="mortgage_pdf",
        )
        assert parsed_colon_nl is not None
        assert parsed_colon_nl[1]["statement_date"] == "2026-12-02"

    # Another servicer's statement that only mentions Rocket Mortgage inline (servicing transfer) is not attributed to Rocket
    for transfer_text in (
        "Demo Loan Servicer\nYour loan was transferred from Rocket Mortgage on 11/01/2026.\n",
        "Welcome! Your prior servicer Rocket\nMortgage, LLC transferred servicing to us.\n",
    ):
        parsed_transfer = parse_tax_or_mortgage_text(
            transfer_text + "Loan Number: 123459999\nPrincipal Balance: $100,000.00\nEscrow Payment: $300.00\n",
            parser_hint="mortgage_pdf",
        )
        assert parsed_transfer is not None
        assert parsed_transfer[1]["servicer"] is None

    # An explicit Servicer: label wins over the Rocket letterhead fallback
    parsed_labeled = parse_tax_or_mortgage_text(
        "Rocket Mortgage, LLC\nServicer: Demo Loan Servicer\nLoan Number: 123459999\n"
        "Principal Balance: $100,000.00\nEscrow Payment: $300.00\n",
        parser_hint="mortgage_pdf",
    )
    assert parsed_labeled is not None
    assert parsed_labeled[1]["servicer"] == "Demo Loan Servicer"

    # Negative (credit) escrow never derives monthly_pi from Regular Monthly Payment
    parsed_neg_escrow = parse_tax_or_mortgage_text(
        "Loan Number: 123459999\nPrincipal Balance: $100,000.00\n"
        "Escrow Payment: ($300.00)\nRegular Monthly Payment: $1,000.00\n",
        parser_hint="mortgage_pdf",
    )
    assert parsed_neg_escrow is not None
    assert parsed_neg_escrow[1]["monthly_escrow"] == -300.0
    assert parsed_neg_escrow[1]["monthly_pi"] is None


_MTG_BASE = "Loan Number: 123459999\nPrincipal Balance: $100,000.00\n"


@pytest.mark.parametrize(
    ("body", "expected_pi", "expected_derived"),
    [
        # Total Monthly Payment alone never derives P&I (it can include fees / past-due amounts)
        ("Total Monthly Payment: $1,250.00\nEscrow Payment: $300.00\n", None, False),
        # Zero escrow (>= boundary) derives the full regular payment as P&I
        ("Regular Monthly Payment: $1,000.00\nEscrow Payment: $0.00\n", 1000.0, True),
        # Missing escrow never derives P&I
        ("Regular Monthly Payment: $1,000.00\nInterest Rate: 5.00%\n", None, False),
        # New/Revised Regular Monthly Payment from an escrow analysis is never paired with current escrow
        ("New Regular Monthly Payment: $1,100.00\nEscrow Payment: $300.00\n", None, False),
        ("Revised Regular Monthly Payment: $1,100.00\nEscrow Payment: $300.00\n", None, False),
    ],
)
def test_mortgage_pdf_monthly_pi_derivation_guards(body: str, expected_pi: float | None, expected_derived: bool) -> None:
    """`monthly_pi` derives only from Regular Monthly Payment minus a non-negative escrow, and is flagged as derived."""
    from financial_planner.connectors.statement_parsers.mortgage_tax_pdf import parse_tax_or_mortgage_text

    parsed = parse_tax_or_mortgage_text(_MTG_BASE + body, parser_hint="mortgage_pdf")
    assert parsed is not None
    assert parsed[0] == "mortgage_pdf"
    assert parsed[1]["monthly_pi"] == expected_pi
    assert parsed[1]["monthly_pi_derived"] is expected_derived


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Statement Date: 12/18/2026", "2026-12-18"),
        ("Statement Date\n12/18/2026", "2026-12-18"),
        ("Statement\nDate: 12/18/2026", "2026-12-18"),
        ("Statement Date - 2026-12-18", "2026-12-18"),
        ("Statement Date 12/18/2026", None),
    ],
)
def test_mortgage_pdf_statement_date_layouts(label: str, expected: str | None) -> None:
    """Statement Date accepts colon/dash separators, label-then-newline, and a label wrapped across lines."""
    from financial_planner.connectors.statement_parsers.mortgage_tax_pdf import parse_tax_or_mortgage_text

    parsed = parse_tax_or_mortgage_text(f"{label}\n{_MTG_BASE}Interest Rate: 5.00%\n", parser_hint="mortgage_pdf")
    assert parsed is not None
    assert parsed[1]["statement_date"] == expected


def test_parse_mortgage_pdf_keeps_stored_pi_and_servicer_over_inferred_values(tmp_path: Path) -> None:
    """A derived P&I never overwrites a configured monthly_pi, and an inferred servicer never renames a mortgage."""
    repo = LedgerRepository(tmp_path / "rocket_guard.db")
    imports = tmp_path / "imports"
    mtg_dir = imports / "manual" / "rocket_synth"
    mtg_dir.mkdir(parents=True)
    repo.upsert_property(
        {
            "id": "prop_synth",
            "name": "100 Example Way",
            "property_role": "self_managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 250000.0,
        }
    )
    repo.upsert_mortgage(
        {
            "id": "mtg_configured",
            "property_id": "prop_synth",
            "servicer": "Example Home Servicing",
            "loan_suffix": "...9999",
            "currency": "USD",
            "principal_balance": 190000.0,
            "interest_rate_pct": 5.5,
            "monthly_pi": 950.0,
            "monthly_escrow": 280.0,
            "balance_as_of": "2026-01-01",
        }
    )
    repo.upsert_mortgage(
        {
            "id": "mtg_unset_pi",
            "property_id": "prop_synth",
            "servicer": "Example Second Servicing",
            "loan_suffix": "...8888",
            "currency": "USD",
            "principal_balance": 90000.0,
            "interest_rate_pct": 6.0,
            "monthly_pi": 0.0,
            "monthly_escrow": 0.0,
            "balance_as_of": "2026-01-01",
        }
    )

    def _statement(suffix: str, balance: str) -> list[str]:
        return [
            "Rocket Mortgage, LLC",
            "Statement Date:",
            "December 18, 2026",
            f"Loan Number: XXXXX{suffix}",
            f"Unpaid Principal Balance: ${balance}",
            "Interest Rate: 5.50%",
            "Escrow Payment: $300.00",
            "Regular Monthly Payment: $1,000.00",
        ]

    pdf_a = mtg_dir / "2026-12_rocket_a.pdf"
    pdf_a.write_bytes(build_minimal_pdf(_statement("9999", "180,000.00")))
    pdf_b = mtg_dir / "2026-12_rocket_b.pdf"
    pdf_b.write_bytes(build_minimal_pdf(_statement("8888", "85,000.00")))
    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(pdf_a), "filename": pdf_a.name, "parser_hint": "mortgage_pdf"},
            {"local_path": str(pdf_b), "filename": pdf_b.name, "parser_hint": "mortgage_pdf"},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 2

    configured = repo.get_mortgage("mtg_configured")
    assert configured is not None
    assert configured["principal_balance"] == pytest.approx(180000.0)
    assert configured["balance_as_of"] == "2026-12-18"
    assert configured["monthly_pi"] == pytest.approx(950.0)
    assert configured["monthly_escrow"] == pytest.approx(300.0)
    assert configured["servicer"] == "Example Home Servicing"

    unset_pi = repo.get_mortgage("mtg_unset_pi")
    assert unset_pi is not None
    assert unset_pi["principal_balance"] == pytest.approx(85000.0)
    assert unset_pi["monthly_pi"] == pytest.approx(700.0)
    assert unset_pi["servicer"] == "Example Second Servicing"


def test_santander_pension_and_seguros_pdf_parsers_and_holding_snapshot_autocreate(tmp_path: Path) -> None:
    """Santander Pensiones + Seguros PDFs parse into eu_pension accounts/holdings/txs, handle 0 EUR transfer-outs, isolate negative matches, and holding_snapshot auto-creates missing accounts when institution_id is provided."""
    from financial_planner.connectors.gdrive_statements import commit_reviewed_statement, ingest_document_manifest
    from financial_planner.connectors.statement_parsers.santander_pension_pdf import parse_santander_pension_text

    # 1. Negative-match isolation on unrelated PDFs
    assert parse_santander_pension_text("AppFolio Owner Statement\nEnding Balance: $1,200.00") is None
    assert parse_santander_pension_text("EXTRACTO DE MOVIMIENTOS\nBanco Generico\nSaldo: 100,00") is None

    imports = tmp_path / "imports"
    san_dir = imports / "manual" / "santanderassetmanagement"
    san_dir.mkdir(parents=True)

    repo = LedgerRepository(tmp_path / "santander.db")
    repo.upsert_fx_rate("2026-10-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "santanderassetmanagement",
            "name": "Santander Pension",
            "connector_type": "browser_fallback",
            "country_group": "ES",
        }
    )

    plan_active_pdf = san_dir / "demo_pension_2026q3.pdf"
    plan_active_pdf.write_bytes(
        build_minimal_pdf(
            [
                "EXTRACTO DE MOVIMIENTOS 12/12/2026",
                "FONDO 104 SANTANDER COLECTIVOS RV DEMO 2  DEMO HOLDER",
                "PLAN 040 PPEPC EMPLEADOS DEMO  DEMO STREET 10",
                "002 DEMO EMPLOYER S.L.  MADRID",
                "OPERACIONES REALIZADAS DESDE 01.07.2026 HASTA 30.09.2026",
                "01.07.2026 01.07.2026 SALDO ANTERIOR 20.000,00 10.000,00000 2,00000",
                "31.07.2026 10.08.2026 AP. PROMOTOR SERV. CORRIENTES 500,00 250,00000 2,00000",
                "20.08.2026 20.08.2026 TRASLADO ENTRADA 1.000,00 500,00000 2,00000",
                "99.99.9999 99.99.9999 TOTALES PERIODO 1.500,00 10.750,00000 2,01000",
                "DATOS ECONOMICOS AL 30.09.2026",
                "Derecho consolidado al final del período 21.607,50",
                "Unidades de Cuenta Totales 10.750,00000",
                "Valor Unidad de Cuenta al final del período 2,01000",
                "Aportaciones totales 5.000,00 1.500,00",
                "Ingreso por Traspaso D.C. 15.000,00 1.000,00",
            ]
        )
    )

    plan_closed_pdf = san_dir / "demo_closed_2025q4.pdf"
    plan_closed_pdf.write_bytes(
        build_minimal_pdf(
            [
                "EXTRACTO DE MOVIMIENTOS 12/12/2026",
                "FONDO 104 SANTANDER COLECTIVOS RV DEMO 2  DEMO HOLDER",
                "PLAN 036 PPPC DEMO EMPRESAS  DEMO STREET 10",
                "035 DEMO EMPLOYER S.L.  MADRID",
                "OPERACIONES REALIZADAS DESDE 01.10.2025 HASTA 31.12.2025",
                "20.10.2025 20.10.2025 SALIDA POR TRASPASO -15.000,00 -7.500,00000 2,00000",
                "DATOS ECONOMICOS AL 31.12.2025",
                "Derecho consolidado al final del período 0,00",
                "Unidades de Cuenta Totales 0,00000",
                "Valor Unidad de Cuenta al final del período 2,00000",
            ]
        )
    )

    seguros_pdf = san_dir / "demo_seguros_2026q3.pdf"
    seguros_pdf.write_bytes(
        build_minimal_pdf(
            [
                "DEMO HOLDER  Periodo de 01/07/2026 hasta 30/09/2026",
                "Tomador: DEMO EMPLOYER, S.L",
                "Nº Póliza: 9.001.234",
                "SEGURO MIXTO DONDE EL TOMADOR ASUME EL RIESGO DE LA INVERSIÓN",
                "EXTRACTO DE OPERACIONES",
                "ENTIDAD ASEGURADORA: SANTANDER SEGUROS Y REASEGUROS, S.A.",
                "Fondo individual acumulado a 30/09/2026: 425,50 €",
            ]
        )
    )

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(plan_active_pdf), "filename": plan_active_pdf.name},
            {"local_path": str(plan_closed_pdf), "filename": plan_closed_pdf.name},
            {"local_path": str(seguros_pdf), "filename": seguros_pdf.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 3
    assert res["needs_review_count"] == 0

    accounts = {a["id"]: a for a in repo.list_accounts(active_only=False)}
    assert "santander_pension_104_040_002" in accounts
    assert accounts["santander_pension_104_040_002"]["account_type"] == "eu_pension"
    assert accounts["santander_pension_104_040_002"]["tax_bucket"] == "eu_pension"
    assert accounts["santander_pension_104_040_002"]["institution_id"] == "santanderassetmanagement"
    assert "santander_seguros_1234" in accounts
    assert accounts["santander_seguros_1234"]["name"] == "Santander Seguros (...1234)"

    holdings = {h["account_id"]: h for h in repo.list_latest_holdings(primary_only=False)}
    assert holdings["santander_pension_104_040_002"]["ticker"] == "MANUAL:SANTANDER_FP_104_040"
    assert holdings["santander_pension_104_040_002"]["asset_category"] == "European Equity"
    assert holdings["santander_pension_104_040_002"]["market_value_local"] == pytest.approx(21607.50)
    assert holdings["santander_pension_104_040_002"]["market_value_usd"] == pytest.approx(21607.50 * 1.10)
    assert holdings["santander_pension_104_040_002"]["market_price_local"] == pytest.approx(2.01)
    assert holdings["santander_pension_104_040_002"]["quantity"] == pytest.approx(10750.0)
    assert holdings["santander_pension_104_040_002"]["cost_basis_local"] == pytest.approx(20000.0)
    assert "santander_pension_104_036_035" not in holdings
    with repo.connect() as conn:
        closed_row = conn.execute(
            "SELECT market_value_local, quantity FROM holdings WHERE account_id = 'santander_pension_104_036_035'"
        ).fetchone()
    assert closed_row is not None
    assert closed_row["market_value_local"] == pytest.approx(0.0)
    assert closed_row["quantity"] == pytest.approx(0.0)
    closed_txs = repo.list_transactions(account_ids=["santander_pension_104_036_035"])
    assert len(closed_txs) == 1
    assert closed_txs[0]["tx_type"] == "transfer"
    assert closed_txs[0]["amount_local"] == pytest.approx(-15000.0)
    assert holdings["santander_seguros_1234"]["ticker"] == "MANUAL:SANTANDER_SEG_1234"
    assert holdings["santander_seguros_1234"]["market_value_local"] == pytest.approx(425.50)

    txs = repo.list_transactions(account_ids=["santander_pension_104_040_002"])
    assert {t["tx_type"] for t in txs} == {"deposit", "transfer"}

    inst = repo.get_institution("santanderassetmanagement")
    assert inst is not None and inst["last_sync_status"] == "ok"

    # 2. Re-ingesting the same active PDF is idempotent (no duplicate transactions)
    res_dup = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(plan_active_pdf), "filename": plan_active_pdf.name}],
        allowed_root=imports,
    )
    assert res_dup["skipped_duplicate"] == 1
    assert len(repo.list_transactions(account_ids=["santander_pension_104_040_002"])) == 2

    # 3. record_parsed_statement(holding_snapshot) auto-creates account when institution_id is supplied
    nr_doc_id = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "filename": "manual_pension_snapshot.pdf",
            "file_hash_sha256": "b" * 64,
            "status": "needs_review",
        }
    )
    with pytest.raises(ValueError, match="Account 'missing_no_inst' not found"):
        commit_reviewed_statement(
            repo,
            document_id=nr_doc_id,
            record_type="holding_snapshot",
            payload={
                "account_id": "missing_no_inst",
                "as_of_date": "2026-12-10",
                "ticker": "DEMO_PENSION",
                "quantity": 100.0,
                "market_value_local": 500.0,
                "currency": "EUR",
            },
        )
    committed = commit_reviewed_statement(
        repo,
        document_id=nr_doc_id,
        record_type="holding_snapshot",
        payload={
            "account_id": "santander_manual_snapshot",
            "institution_id": "santanderassetmanagement",
            "account_name": "Demo Manual Pension",
            "account_type": "eu_pension",
            "as_of_date": "2026-12-10",
            "ticker": "DEMO_PENSION",
            "quantity": 100.0,
            "market_value_local": 500.0,
            "currency": "EUR",
        },
    )
    assert committed["status"] == "parsed"
    auto_acct = repo.get_account("santander_manual_snapshot")
    assert auto_acct is not None
    assert auto_acct["account_type"] == "eu_pension"
    assert auto_acct["tax_bucket"] == "eu_pension"


def test_santander_pension_edge_cases_negative_isolation_out_of_order_and_institution_collision(
    tmp_path: Path,
) -> None:
    """Exercise negative isolation, invalid calendar dates, fallback NAV, closed-plan clamps, same-day ops, registry hints, institution collision, and out-of-order ingestion."""
    from financial_planner.connectors.gdrive_statements import ingest_document_manifest
    from financial_planner.connectors.statement_parsers.registry import dispatch_statement_parser
    from financial_planner.connectors.statement_parsers.santander_pension_pdf import (
        MAX_SANTANDER_PDF_BYTES,
        parse_santander_pension_pdf,
        parse_santander_pension_text,
    )

    # 1. Negative-match isolation (non-Santander Spanish pension, empty, missing metrics/dates, Seguros without markers)
    assert parse_santander_pension_text("") is None
    assert parse_santander_pension_text("   \n  ") is None
    assert (
        parse_santander_pension_text(
            "EXTRACTO DE MOVIMIENTOS 12/12/2026\n"
            "FONDO 104 BANCO DEMO RV\n"
            "DATOS ECONOMICOS AL 30.09.2026\n"
            "Derecho consolidado al final del período 10.000,00\n"
            "Unidades de Cuenta Totales 5.000,00000\n"
        )
        is None
    )
    assert (
        parse_santander_pension_text(
            "EXTRACTO DE MOVIMIENTOS 12/12/2026\n"
            "FONDO 104 SANTANDER COLECTIVOS\n"
            "DATOS ECONOMICOS AL 30.09.2026\n"
            "Unidades de Cuenta Totales 5.000,00000\n"
        )
        is None
    )
    assert (
        parse_santander_pension_text(
            "EXTRACTO DE MOVIMIENTOS\n"
            "FONDO 104 SANTANDER COLECTIVOS\n"
            "Derecho consolidado al final del período 10.000,00\n"
            "Unidades de Cuenta Totales 5.000,00000\n"
        )
        is None
    )
    assert (
        parse_santander_pension_text(
            "SANTANDER SEGUROS Y REASEGUROS, S.A.\n"
            "Nº Póliza: 9.001.234\n"
            "Saldo: 100,00\n"
        )
        is None
    )
    assert (
        parse_santander_pension_text(
            "SANTANDER SEGUROS Y REASEGUROS, S.A.\n"
            "EXTRACTO DE OPERACIONES\n"
            "Nº Póliza: ABC\n"
            "Fondo individual acumulado a 30/09/2026: 425,50 €\n"
        )
        is None
    )

    # 2. Invalid calendar dates rejected in headers and skipped in operations
    assert (
        parse_santander_pension_text(
            "EXTRACTO DE MOVIMIENTOS 31/02/2026\n"
            "FONDO 104 SANTANDER COLECTIVOS\n"
            "Derecho consolidado al final del período 1.000,00\n"
            "Unidades de Cuenta Totales 500,00000\n"
        )
        is None
    )
    assert (
        parse_santander_pension_text(
            "SANTANDER SEGUROS Y REASEGUROS, S.A.\n"
            "EXTRACTO DE OPERACIONES\n"
            "Nº Póliza: 9 001 234\n"
            "Fondo individual acumulado a 31/02/2026: 425,50 €\n"
        )
        is None
    )

    # 3. Fallback NAV calculation (omitted Valor Unidad), Multi-Asset, withdrawal, same-day identical ops, and invalid op date skip
    parsed_fallback = parse_santander_pension_text(
        "EXTRACTO DE MOVIMIENTOS 15/10/2026\n"
        "FONDO 205 SANTANDER MIXTO ESPAÑA  DEMO HOLDER\n"
        "PLAN 012 PP DEMO MIXTO  PASEO CASTELLANA 10\n"
        "OPERACIONES REALIZADAS DESDE 01.07.2026 HASTA 30.09.2026\n"
        "31.02.2026 31.02.2026 APORTACION INVALIDA 100,00 50,00000 2,00000\n"
        "10.08.2026 10.08.2026 AP. VOLUNTARIA 250,00 100,00000 2,50000\n"
        "10.08.2026 10.08.2026 AP. VOLUNTARIA 250,00 100,00000 2,50000\n"
        "15.08.2026 15.08.2026 RESCATE PARCIAL -100,00 -40,00000 2,50000\n"
        "Derecho consolidado al final del período 1.000,00\n"
        "Unidades de Cuenta Totales 400,00000\n"
    )
    assert parsed_fallback is not None
    assert parsed_fallback["as_of_date"] == "2026-09-30"
    assert parsed_fallback["market_price_local"] == pytest.approx(2.5)
    assert parsed_fallback["fund_name"] == "SANTANDER MIXTO ESPAÑA"
    assert parsed_fallback["plan_name"] == "PP DEMO MIXTO"
    assert len(parsed_fallback["operations"]) == 3
    assert parsed_fallback["operations"][2]["tx_type"] == "withdrawal"

    # Zero-unit fallback NAV guard
    parsed_zero_units = parse_santander_pension_text(
        "EXTRACTO DE MOVIMIENTOS 30/09/2026\n"
        "FONDO 205 SANTANDER MIXTO\n"
        "Derecho consolidado al final del período 0,00\n"
        "Unidades de Cuenta Totales 0,00000\n"
    )
    assert parsed_zero_units is not None
    assert parsed_zero_units["market_price_local"] == pytest.approx(0.0)

    # Seguros with space-separated policy digits and 0,00 balance
    parsed_seg_zero = parse_santander_pension_text(
        "SANTANDER SEGUROS\n"
        "EXTRACTO DE OPERACIONES\n"
        "N.º Póliza: 9 005 678\n"
        "Fondo individual acumulado a 30/09/2026: 0,00 €\n"
    )
    assert parsed_seg_zero is not None
    assert parsed_seg_zero["policy_digits"] == "9005678"
    assert parsed_seg_zero["market_value_local"] == pytest.approx(0.0)

    # 4. File-level guards, registry hint fast-path, institution collision, and out-of-order ingestion
    imports = tmp_path / "imports"
    san_dir = imports / "manual" / "santanderassetmanagement"
    san_dir.mkdir(parents=True)
    repo = LedgerRepository(tmp_path / "san_edge.db")
    repo.upsert_fx_rate("2026-10-01", "EUR", "USD", 1.10, "test")
    # Configure BOTH `santander` (bank) and `santanderassetmanagement` (pension)
    repo.upsert_institution(
        {
            "id": "santander",
            "name": "Banco Santander",
            "connector_type": "enable_banking",
            "country_group": "ES",
        }
    )
    repo.upsert_institution(
        {
            "id": "santanderassetmanagement",
            "name": "Santander Pension",
            "connector_type": "browser_fallback",
            "country_group": "ES",
        }
    )

    with repo.connect() as conn:
        assert (
            parse_santander_pension_pdf(
                tmp_path / "missing.pdf",
                repo,
                document_id=1,
                conn=conn,
            )
            is None
        )
        corrupt_pdf = san_dir / "corrupt.pdf"
        corrupt_pdf.write_bytes(b"not a real pdf")
        assert parse_santander_pension_pdf(corrupt_pdf, repo, document_id=1, conn=conn) is None
        non_san_pdf = san_dir / "other.pdf"
        non_san_pdf.write_bytes(build_minimal_pdf(["Generic Statement", "Balance: 100.00"]))
        assert (
            dispatch_statement_parser(
                non_san_pdf,
                repo,
                document_id=1,
                parser_hint="santander_pension_pdf",
                conn=conn,
            )
            is None
        )
        oversize_pdf = san_dir / "oversize.pdf"
        oversize_pdf.write_bytes(b"%PDF-1.4\n")
        with mock.patch.object(Path, "lstat", return_value=os.stat_result((0o100644, 0, 0, 1, 0, 0, MAX_SANTANDER_PDF_BYTES + 1, 0, 0, 0))):
            assert parse_santander_pension_pdf(oversize_pdf, repo, document_id=1, conn=conn) is None

    # Ingest Q3 2026 (newer) FIRST, then Q1 2026 (older) for the same plan (without subplan)
    q3_pdf = san_dir / "mixto_2026q3.pdf"
    q3_pdf.write_bytes(
        build_minimal_pdf(
            [
                "EXTRACTO DE MOVIMIENTOS 10/10/2026",
                "FONDO 205 SANTANDER MIXTO",
                "PLAN 012 PP DEMO MIXTO",
                "OPERACIONES REALIZADAS DESDE 01.07.2026 HASTA 30.09.2026",
                "10.08.2026 10.08.2026 AP. VOLUNTARIA 250,00 100,00000 2,50000",
                "10.08.2026 10.08.2026 AP. VOLUNTARIA 250,00 100,00000 2,50000",
                "15.08.2026 15.08.2026 RESCATE PARCIAL -100,00 -40,00000 2,50000",
                "DATOS ECONOMICOS AL 30.09.2026",
                "Derecho consolidado al final del período 1.000,00",
                "Unidades de Cuenta Totales 400,00000",
                "Aportaciones totales 800,00 500,00",
            ]
        )
    )
    q1_pdf = san_dir / "mixto_2026q1.pdf"
    q1_pdf.write_bytes(
        build_minimal_pdf(
            [
                "EXTRACTO DE MOVIMIENTOS 10/04/2026",
                "FONDO 205 SANTANDER MIXTO",
                "PLAN 012 PP DEMO MIXTO",
                "OPERACIONES REALIZADAS DESDE 01.01.2026 HASTA 31.03.2026",
                "10.02.2026 10.02.2026 AP. VOLUNTARIA 300,00 150,00000 2,00000",
                "DATOS ECONOMICOS AL 31.03.2026",
                "Derecho consolidado al final del período 600,00",
                "Unidades de Cuenta Totales 300,00000",
                "Valor Unidad de Cuenta al final del período 2,00000",
                "Aportaciones totales 500,00 300,00",
            ]
        )
    )
    # Closed plan with non-zero units & Aportaciones totales in text must clamp to 0.0
    closed_clamp_pdf = san_dir / "closed_clamp.pdf"
    closed_clamp_pdf.write_bytes(
        build_minimal_pdf(
            [
                "EXTRACTO DE MOVIMIENTOS 10/04/2026",
                "FONDO 205 SANTANDER MIXTO",
                "PLAN 099 PP DEMO CLOSED",
                "DATOS ECONOMICOS AL 31.03.2026",
                "Derecho consolidado al final del período 0,00",
                "Unidades de Cuenta Totales 10,00000",
                "Aportaciones totales 500,00 0,00",
            ]
        )
    )

    res_q3 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(q3_pdf), "filename": q3_pdf.name}],
        allowed_root=imports,
    )
    assert res_q3["parsed"] == 1
    res_q1 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[
            {"local_path": str(q1_pdf), "filename": q1_pdf.name},
            {"local_path": str(closed_clamp_pdf), "filename": closed_clamp_pdf.name},
        ],
        allowed_root=imports,
    )
    assert res_q1["parsed"] == 2

    acct = repo.get_account("santander_pension_205_012")
    assert acct is not None
    assert acct["institution_id"] == "santanderassetmanagement"
    assert acct["balance_as_of"] == "2026-09-30"

    latest = {h["account_id"]: h for h in repo.list_latest_holdings(primary_only=False)}
    assert latest["santander_pension_205_012"]["as_of_date"] == "2026-09-30"
    assert latest["santander_pension_205_012"]["market_value_local"] == pytest.approx(1000.0)
    assert latest["santander_pension_205_012"]["asset_category"] == "Multi-Asset"
    assert "santander_pension_205_099" not in latest
    with repo.connect() as conn:
        clamp_row = conn.execute(
            "SELECT quantity, cost_basis_local FROM holdings WHERE account_id = 'santander_pension_205_099'"
        ).fetchone()
    assert clamp_row is not None
    assert clamp_row["quantity"] == pytest.approx(0.0)
    assert clamp_row["cost_basis_local"] == pytest.approx(0.0)

    all_txs = repo.list_transactions(account_ids=["santander_pension_205_012"])
    # 2 identical AP. VOLUNTARIA on 2026-08-10 + 1 RESCATE PARCIAL + 1 Q1 AP. VOLUNTARIA = 4
    assert len(all_txs) == 4
    assert {t["tx_type"] for t in all_txs} == {"deposit", "withdrawal"}


def test_commit_reviewed_statement_holding_snapshot_autocreate_and_sync_state(tmp_path: Path) -> None:
    """Verify holding_snapshot auto-creation defaults, validation errors, and browser_fallback sync-state updates."""
    from financial_planner.connectors.gdrive_statements import commit_reviewed_statement

    repo = LedgerRepository(tmp_path / "commit_hs.db")
    repo.upsert_fx_rate("2026-10-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "fresh_browser_portal",
            "name": "Fresh Browser Portal",
            "connector_type": "browser_fallback",
            "country_group": "ES",
        }
    )
    repo.upsert_institution(
        {
            "id": "market_data_global",
            "name": "Market Data",
            "connector_type": "market_data",
            "country_group": "GLOBAL",
        }
    )

    doc_browser_id = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "extracted_summary_json": {"portal_id": "fresh_browser_portal"},
            "filename": "portal_snap.pdf",
            "file_hash_sha256": "c" * 64,
            "status": "needs_review",
        }
    )
    doc_gdrive_id = repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "filename": "gdrive_snap.pdf",
            "file_hash_sha256": "d" * 64,
            "status": "needs_review",
        }
    )

    # Error paths
    with pytest.raises(ValueError, match="<= 80 chars"):
        commit_reviewed_statement(
            repo,
            document_id=doc_browser_id,
            record_type="holding_snapshot",
            payload={
                "account_id": "x" * 81,
                "as_of_date": "2026-12-10",
                "ticker": "T1",
                "quantity": 1.0,
                "market_value_local": 10.0,
            },
        )
    with pytest.raises(ValueError, match="Institution 'no_such_inst' not found"):
        commit_reviewed_statement(
            repo,
            document_id=doc_browser_id,
            record_type="holding_snapshot",
            payload={
                "account_id": "acc_bad_inst",
                "institution_id": "no_such_inst",
                "as_of_date": "2026-12-10",
                "ticker": "T1",
                "quantity": 1.0,
                "market_value_local": 10.0,
            },
        )
    with pytest.raises(ValueError, match="market_data institution"):
        commit_reviewed_statement(
            repo,
            document_id=doc_browser_id,
            record_type="holding_snapshot",
            payload={
                "account_id": "acc_md_inst",
                "institution_id": "market_data_global",
                "as_of_date": "2026-12-10",
                "ticker": "T1",
                "quantity": 1.0,
                "market_value_local": 10.0,
            },
        )
    with pytest.raises(ValueError, match="Unsupported account_type"):
        commit_reviewed_statement(
            repo,
            document_id=doc_browser_id,
            record_type="holding_snapshot",
            payload={
                "account_id": "acc_bad_type",
                "institution_id": "fresh_browser_portal",
                "account_type": "magic_vault",
                "as_of_date": "2026-12-10",
                "ticker": "T1",
                "quantity": 1.0,
                "market_value_local": 10.0,
            },
        )
    with pytest.raises(ValueError, match="Unsupported tax_bucket"):
        commit_reviewed_statement(
            repo,
            document_id=doc_browser_id,
            record_type="holding_snapshot",
            payload={
                "account_id": "acc_bad_bucket",
                "institution_id": "fresh_browser_portal",
                "account_type": "roth_ira",
                "tax_bucket": "fantasy_bucket",
                "as_of_date": "2026-12-10",
                "ticker": "T1",
                "quantity": 1.0,
                "market_value_local": 10.0,
            },
        )

    # Non-browser_download does NOT mark browser_fallback institution fresh
    commit_reviewed_statement(
        repo,
        document_id=doc_gdrive_id,
        record_type="holding_snapshot",
        payload={
            "account_id": "acc_roth_gdrive",
            "institution_id": "fresh_browser_portal",
            "account_type": "roth_ira",
            "as_of_date": "2026-12-10",
            "ticker": "VTI",
            "quantity": 10.0,
            "market_value_local": 2500.0,
            "currency": "USD",
        },
    )
    roth_acct = repo.get_account("acc_roth_gdrive")
    assert roth_acct is not None
    assert roth_acct["tax_bucket"] == "tax_free"
    assert roth_acct["institution_locked"] is True
    inst_before = repo.get_institution("fresh_browser_portal")
    assert inst_before is not None and inst_before["last_sync_status"] is None

    # browser_download with doc.portal_id fallback marks browser_fallback institution "ok"
    commit_reviewed_statement(
        repo,
        document_id=doc_browser_id,
        record_type="holding_snapshot",
        payload={
            "account_id": "acc_portal_fallback",
            "as_of_date": "2026-12-10",
            "ticker": "MANUAL:PENSION_1",
            "quantity": 5.0,
            "market_value_local": 500.0,
            "currency": "EUR",
        },
    )
    inst_after = repo.get_institution("fresh_browser_portal")
    assert inst_after is not None
    assert inst_after["last_sync_status"] == "ok"
    assert inst_after["last_synced_at"] is not None


@given(raw_text=st.text(max_size=400))
@settings(max_examples=60, deadline=None)
def test_prop_santander_pension_text_never_crashes(raw_text: str) -> None:
    """Arbitrary text never raises unhandled exceptions in parse_santander_pension_text."""
    from financial_planner.connectors.statement_parsers.santander_pension_pdf import parse_santander_pension_text

    res = parse_santander_pension_text(raw_text)
    assert res is None or isinstance(res, dict)


@given(
    eur_cents=st.integers(min_value=0, max_value=50_000_000),
    units_x1e5=st.integers(min_value=1, max_value=10_000_000),
)
@settings(max_examples=40, deadline=None)
def test_prop_santander_pension_fuzzed_eu_amounts(eur_cents: int, units_x1e5: int) -> None:
    """Valid EU-formatted Derecho consolidado and Unidades parse deterministically with fallback NAV."""
    from financial_planner.connectors.statement_parsers.santander_pension_pdf import parse_santander_pension_text

    def _fmt_eu(val: float, dec: int) -> str:
        s = f"{val:,.{dec}f}"
        return s.replace(",", "_").replace(".", ",").replace("_", ".")

    mv_eur = eur_cents / 100.0
    units = units_x1e5 / 100_000.0
    text = (
        "EXTRACTO DE MOVIMIENTOS 12/12/2026\n"
        "FONDO 104 SANTANDER COLECTIVOS RV\n"
        "PLAN 040 PPEPC EMPLEADOS\n"
        "DATOS ECONOMICOS AL 30.09.2026\n"
        f"Derecho consolidado al final del período {_fmt_eu(mv_eur, 2)}\n"
        f"Unidades de Cuenta Totales {_fmt_eu(units, 5)}\n"
    )
    parsed = parse_santander_pension_text(text)
    assert parsed is not None
    assert parsed["market_value_local"] == pytest.approx(mv_eur, abs=1e-6)
    assert parsed["quantity"] == pytest.approx(units, abs=1e-6)
    assert parsed["market_price_local"] == pytest.approx(round(mv_eur / units, 5), abs=1e-6)


def test_sold_property_statements_do_not_fall_back_onto_active_property(tmp_path: Path) -> None:
    """Marking 1 of 2 properties sold must not collapse lender/portal/HOA fallbacks onto the remaining active property."""
    from financial_planner.connectors.statement_parsers.appfolio_pdf import resolve_matching_property_id
    from financial_planner.connectors.statement_parsers.mortgage_tax_pdf import resolve_matching_mortgage
    from financial_planner.connectors.statement_parsers.property_statements import _resolve_hoa_property_id

    repo = LedgerRepository(tmp_path / "sold_match.db")
    repo.upsert_property_portal(
        {"id": "pt_pm", "name": "Demo PM", "portal_kind": "property_manager", "portal_url": "https://pm.example/"}
    )
    repo.upsert_property_portal(
        {"id": "pt_hoa", "name": "Demo HOA", "portal_kind": "hoa", "portal_url": "https://hoa.example/"}
    )
    repo.upsert_property_portal(
        {"id": "pt_mtg", "name": "Demo Lender", "portal_kind": "mortgage_servicer", "portal_url": "https://lender.example/"}
    )
    repo.upsert_property(
        {
            "id": "prop_oak",
            "name": "123 Oak St",
            "property_role": "managed_rental",
            "country": "US",
            "pm_portal_id": "pt_pm",
            "hoa_portal_id": "pt_hoa",
            "hoa_name": "Shared Condos HOA",
            "active": False,
        }
    )
    repo.upsert_property(
        {
            "id": "prop_elm",
            "name": "456 Elm Ave",
            "property_role": "managed_rental",
            "country": "US",
            "pm_portal_id": "pt_pm",
            "hoa_portal_id": "pt_hoa",
            "hoa_name": "Shared Condos HOA",
            "active": True,
        }
    )
    repo.upsert_mortgage(
        {
            "id": "mtg_oak",
            "property_id": "prop_oak",
            "portal_id": "pt_mtg",
            "servicer": "Demo Servicing Co",
            "loan_suffix": "1111",
            "principal_balance": 100000.0,
            "interest_rate_pct": 5.0,
            "monthly_pi": 800.0,
        }
    )
    repo.upsert_mortgage(
        {
            "id": "mtg_elm",
            "property_id": "prop_elm",
            "portal_id": "pt_mtg",
            "servicer": "Demo Servicing Co",
            "loan_suffix": None,
            "principal_balance": 150000.0,
            "interest_rate_pct": 5.5,
            "monthly_pi": 1000.0,
        }
    )

    with repo.connect() as conn:
        # 1. Mortgage: sold property statement with suffix (masked or raw) & address must NOT fall through onto prop_elm
        for sfx in ("...1111", "1111"):
            assert (
                resolve_matching_mortgage(
                    conn,
                    loan_suffix=sfx,
                    servicer="Demo Servicing Co",
                    property_address="123 Oak St",
                )
                is None
            )
            # Portal-scoped match on a sold mortgage also returns None
            assert (
                resolve_matching_mortgage(
                    conn,
                    portal_id="pt_mtg",
                    loan_suffix=sfx,
                    servicer="Demo Servicing Co",
                    property_address="123 Oak St",
                )
                is None
            )
        # Conflicting/renumbered suffix on sold property must NOT drop mtg_oak and collapse servicer onto mtg_elm
        assert (
            resolve_matching_mortgage(
                conn,
                loan_suffix="...9999",
                servicer="Demo Servicing Co",
                property_address="123 Oak St",
            )
            is None
        )
        assert (
            resolve_matching_mortgage(
                conn,
                loan_suffix="...9999",
                servicer="Demo Servicing Co",
            )
            is None
        )
        # Servicer-only and portal-only fallbacks see 2 mortgages (sold + active) and refuse to guess
        assert resolve_matching_mortgage(conn, servicer="Demo Servicing Co") is None
        assert resolve_matching_mortgage(conn, portal_id="pt_mtg") is None
        # Explicit sold property_id is rejected
        assert resolve_matching_mortgage(conn, default_property_id="prop_oak") is None
        # Active property still matches unambiguously by address (without leaking internal helper column)
        matched_elm = resolve_matching_mortgage(
            conn,
            servicer="Demo Servicing Co",
            property_address="456 Elm Ave",
            portal_id="pt_mtg",
        )
        assert matched_elm is not None
        assert matched_elm["id"] == "mtg_elm"
        assert "property_active" not in matched_elm

        # 1b. Deactivated mortgage (mortgages.active = 0) stays in disambiguation pool so servicer never collapses onto active
        repo.upsert_property({"id": "prop_oak", "name": "123 Oak St", "property_role": "managed_rental", "country": "US", "active": True})
        repo.upsert_mortgage({"id": "mtg_oak", "property_id": "prop_oak", "active": False})
        assert (
            resolve_matching_mortgage(
                conn,
                loan_suffix="...1111",
                servicer="Demo Servicing Co",
                property_address="123 Oak St",
            )
            is None
        )
        assert resolve_matching_mortgage(conn, servicer="Demo Servicing Co") is None
        # Restore prop_oak=sold, mtg_oak=active for remaining checks
        repo.upsert_property({"id": "prop_oak", "name": "123 Oak St", "property_role": "managed_rental", "country": "US", "active": False})
        repo.upsert_mortgage({"id": "mtg_oak", "property_id": "prop_oak", "active": True})

        # 1c. body_hits with 2 mortgages on sold prop_oak must NOT fall through to unrelated active mtg_elm via servicer,
        # and active prop_elm with 1 inactive + 1 active mortgage of distinct servicers still narrows by servicer in raw_text
        repo.upsert_mortgage(
            {
                "id": "mtg_oak_heloc",
                "property_id": "prop_oak",
                "servicer": "Legacy Bank",
                "principal_balance": 20000.0,
                "interest_rate_pct": 6.0,
                "monthly_pi": 250.0,
            }
        )
        repo.upsert_mortgage(
            {
                "id": "mtg_oak",
                "property_id": "prop_oak",
                "servicer": "Legacy Bank",
            }
        )
        assert (
            resolve_matching_mortgage(
                conn,
                servicer="Demo Servicing Co",
                raw_text="Mortgage Statement for 123 Oak St. Servicer: Demo Servicing Co",
            )
            is None
        )
        repo.upsert_mortgage(
            {
                "id": "mtg_elm_old",
                "property_id": "prop_elm",
                "servicer": "Old Refi Bank",
                "principal_balance": 0.0,
                "interest_rate_pct": 4.0,
                "monthly_pi": 0.0,
                "active": False,
            }
        )
        repo.upsert_property(
            {
                "id": "prop_cedar",
                "name": "999 Cedar Ct",
                "property_role": "managed_rental",
                "country": "US",
                "active": True,
            }
        )
        repo.upsert_mortgage(
            {
                "id": "mtg_cedar",
                "property_id": "prop_cedar",
                "servicer": "Demo Servicing Co",
                "principal_balance": 120000.0,
                "interest_rate_pct": 5.25,
                "monthly_pi": 850.0,
            }
        )
        matched_refi_elm = resolve_matching_mortgage(
            conn,
            servicer="Demo Servicing Co",
            raw_text="Mortgage Statement for 456 Elm Ave. Servicer: Demo Servicing Co",
        )
        assert matched_refi_elm is not None
        assert matched_refi_elm["id"] == "mtg_elm"
        assert "property_active" not in matched_refi_elm
        # Clean up extra test rows so remaining portal/HOA checks stay focused
        conn.execute("DELETE FROM mortgages WHERE id IN ('mtg_oak_heloc', 'mtg_elm_old', 'mtg_cedar')")
        conn.execute("DELETE FROM properties WHERE id = 'prop_cedar'")
        repo.upsert_mortgage({"id": "mtg_oak", "property_id": "prop_oak", "servicer": "Demo Servicing Co"}, conn=conn)
        conn.commit()

        # 2. PM / owner statements: portal linked to sold + active must NOT auto-attach nameless statement to active
        assert resolve_matching_property_id(conn, default_property_id=None, property_name="123 Oak St", portal_id="pt_pm") is None
        assert resolve_matching_property_id(conn, default_property_id=None, property_name="123 Oak St") is None
        assert resolve_matching_property_id(conn, default_property_id=None, property_name=None, portal_id="pt_pm") is None
        assert resolve_matching_property_id(conn, default_property_id="prop_oak", property_name=None) is None
        assert (
            resolve_matching_property_id(conn, default_property_id=None, property_name="456 Elm Ave", portal_id="pt_pm")
            == "prop_elm"
        )

        # 2b. Single-property sold portal must NOT attach nameless statement OR escape to another active property/primary
        repo.upsert_property_portal(
            {"id": "pt_sold_only_pm", "name": "Sold PM", "portal_kind": "property_manager", "portal_url": "https://soldpm.example/"}
        )
        repo.upsert_property_portal(
            {"id": "pt_sold_only_hoa", "name": "Sold HOA", "portal_kind": "hoa", "portal_url": "https://soldhoa.example/"}
        )
        repo.upsert_property_portal(
            {"id": "pt_sold_only_mtg", "name": "Sold Lender", "portal_kind": "mortgage_servicer", "portal_url": "https://soldmtg.example/"}
        )
        repo.upsert_property(
            {
                "id": "prop_home",
                "name": "100 Home Lane",
                "property_role": "primary_residence",
                "country": "US",
                "active": True,
            }
        )
        repo.upsert_property(
            {
                "id": "prop_pine",
                "name": "789 Pine Rd",
                "property_role": "managed_rental",
                "country": "US",
                "pm_portal_id": "pt_sold_only_pm",
                "hoa_portal_id": "pt_sold_only_hoa",
                "hoa_name": "Pine HOA",
                "active": False,
            }
        )
        repo.upsert_mortgage(
            {
                "id": "mtg_pine",
                "property_id": "prop_pine",
                "portal_id": "pt_sold_only_mtg",
                "servicer": "Pine Bank Corp",
                "principal_balance": 90000.0,
                "interest_rate_pct": 4.5,
                "monthly_pi": 600.0,
            }
        )
        # Sole-sold-property portals reject nameless fallback AND never escape to global pool
        assert resolve_matching_property_id(conn, default_property_id=None, property_name=None, portal_id="pt_sold_only_pm") is None
        assert (
            resolve_matching_property_id(
                conn,
                default_property_id=None,
                property_name="Oak Meadows HOA",
                raw_text="Bill To: 100 Home Lane",
                portal_id="pt_sold_only_hoa",
                exclude_primary=False,
            )
            is None
        )
        assert resolve_matching_mortgage(conn, portal_id="pt_sold_only_mtg") is None
        assert (
            resolve_matching_mortgage(
                conn,
                portal_id="pt_sold_only_mtg",
                servicer="Demo Servicing Co",
                property_address="456 Elm Ave",
            )
            is None
        )
        assert (
            _resolve_hoa_property_id(
                conn,
                default_property_id=None,
                portal_id="pt_sold_only_hoa",
                hoa_name="Shared Condos HOA",
                raw_text="Shared Condos HOA Monthly Dues",
            )
            is None
        )

        # 3. HOA statements: shared HOA name across sold + active stays ambiguous instead of mis-attaching to active
        assert (
            _resolve_hoa_property_id(
                conn,
                default_property_id=None,
                portal_id="pt_hoa",
                hoa_name="Shared Condos HOA",
                raw_text="Shared Condos HOA Monthly Dues",
            )
            is None
        )
        assert (
            _resolve_hoa_property_id(
                conn,
                default_property_id=None,
                portal_id=None,
                hoa_name="Shared Condos HOA",
                raw_text="Shared Condos HOA Monthly Dues",
            )
            is None
        )
        # Distinct HOA name on active unit: sold property's HOA name still returns None (scoped & unscoped),
        # AND a statement explicitly naming the sold address in raw_text must NOT fall through to active unit's hoa_name
        repo.upsert_property(
            {
                "id": "prop_elm",
                "name": "456 Elm Ave",
                "property_role": "managed_rental",
                "country": "US",
                "pm_portal_id": "pt_pm",
                "hoa_portal_id": "pt_hoa",
                "hoa_name": "Elm Terrace HOA",
                "active": True,
            }
        )
        assert (
            _resolve_hoa_property_id(
                conn,
                default_property_id=None,
                portal_id="pt_hoa",
                hoa_name="Shared Condos HOA",
                raw_text="Shared Condos HOA Monthly Dues",
            )
            is None
        )
        assert (
            _resolve_hoa_property_id(
                conn,
                default_property_id=None,
                portal_id=None,
                hoa_name="Shared Condos HOA",
                raw_text="Shared Condos HOA Monthly Dues",
            )
            is None
        )
        # Sold address in raw_text + active property's hoa_name -> must NOT fall through to prop_elm!
        for pt in ("pt_hoa", None):
            assert (
                _resolve_hoa_property_id(
                    conn,
                    default_property_id=None,
                    portal_id=pt,
                    hoa_name="Elm Terrace HOA",
                    raw_text="Elm Terrace HOA Dues for 123 Oak St",
                )
                is None
            )
        assert (
            _resolve_hoa_property_id(
                conn,
                default_property_id=None,
                portal_id="pt_hoa",
                hoa_name="Elm Terrace HOA",
                raw_text="Elm Terrace HOA Monthly Dues",
            )
            == "prop_elm"
        )

