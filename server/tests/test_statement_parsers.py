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

    # "2026 401k ...777" preserved as traditional_ira / tax_deferred with tail 777 (not mangled to 6401)
    assert "schwab_2026_401k_777" in accounts
    assert "schwab_6401" not in accounts
    assert accounts["schwab_2026_401k_777"]["account_type"] == "traditional_ira"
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




