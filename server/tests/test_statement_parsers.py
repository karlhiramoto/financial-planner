"""Offline tests for OFX/QFX and Brokerage/Bank CSV statement parsers."""

from __future__ import annotations

from pathlib import Path

from financial_planner.connectors.gdrive_statements import ingest_document_manifest
from financial_planner.connectors.statement_parsers.broker_csv_ofx import (
    mask_account_identifier,
    normalize_date_str,
    parse_number,
)
from financial_planner.db.repository import LedgerRepository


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

