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
    assert "schwab_912" in accounts
    assert accounts["schwab_912"]["account_type"] == "taxable"
    assert accounts["schwab_912"]["balance_local"] == 1850.40
    assert accounts["schwab_912"]["balance_as_of"] == "2026-12-05"

    by_ticker = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert set(by_ticker.keys()) == {"VOO", "BND"}
    assert by_ticker["VOO"]["account_id"] == "schwab_912"
    assert by_ticker["VOO"]["as_of_date"] == "2026-12-05"
    assert by_ticker["VOO"]["asset_category"] == "S&P 500"
    assert by_ticker["VOO"]["cost_basis_local"] == 40000.0
    assert by_ticker["BND"]["asset_category"] == "US Fixed Income"

    txs = [t for t in repo.list_transactions() if t["account_id"] == "schwab_912"]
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
    acct = accounts["schwab_777"]
    assert acct["account_type"] == "roth_ira"
    assert acct["tax_bucket"] == "tax_free"
    assert acct["balance_local"] == 3456.78
    assert acct["balance_as_of"] == "2026-12-04"

    txs = [t for t in repo.list_transactions() if t["account_id"] == "schwab_777"]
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
    # 4. Placeholder non-bannered Schwab Tx CSV followed by bannered Roth IRA Positions CSV upgrades metadata
    tx_plain = imports / "Export_XXX888_Data.csv"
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
            {"local_path": str(tx_plain), "filename": tx_plain.name},
            {"local_path": str(pos_roth), "filename": pos_roth.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 4
    assert res["needs_review_count"] == 1
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts()}
    assert "imported_bank" in accounts  # from DemoBank_XXX1234_Checking.csv
    assert "schwab_999" not in accounts  # empty brokerage CSV did NOT create phantom account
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

    # 1. Schwab Checking CSV (Date, Transaction Type, Description, Amount — no Symbol/Fees/Tx-banner) -> bank_csv_ofx
    chk_csv = imports / "Schwab_Checking_XXX1234.csv"
    chk_csv.write_text(
        "Date,Transaction Type,Description,Amount\n"
        "12/04/2026,DEBIT,Corner Market,-65.00\n",
        encoding="utf-8",
    )
    # 2. Label with _2026 before ...777 must extract 777 (not 2026)
    pos_pref = imports / "Schwab_2026_Positions.csv"
    pos_pref.write_text(
        '"Positions for account Schwab_2026 ...777 as of 03:15 PM ET, 12/05/2026"\n\n'
        '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Cost Basis","Asset Type"\n'
        '"VTI","VANGUARD TOTAL STOCK","10","300.00","$3,000.00","$2,500.00","ETFs & Closed End Funds"\n',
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
            {"local_path": str(dup_tx), "filename": dup_tx.name},
        ],
        allowed_root=imports,
    )
    assert res["parsed"] == 3
    assert res["errors"] == []

    accounts = {a["id"]: a for a in repo.list_accounts()}
    assert accounts["schwab_chk_1234"]["account_type"] == "checking"
    assert "schwab_777" in accounts and "schwab_2026" not in accounts
    assert accounts["schwab_555"]["account_type"] == "roth_ira"
    assert accounts["schwab_555"]["tax_bucket"] == "tax_free"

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
    assert accounts["schwab_444"]["account_type"] == "roth_ira"
    assert accounts["schwab_444"]["tax_bucket"] == "tax_free"
    assert accounts["schwab_444"]["balance_local"] == 0.0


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
    # 3. Overlapping Transaction History CSVs with XXXX1234 filename, "from ... to ..." banner, footer Total, and rich Actions
    tx_a = imports / "Simple_Trust_XXXX1234_Tx_A.csv"
    tx_a.write_text(
        '"Transactions for account Simple Trust 5555-1234 from 11/01/2026 to 12/01/2026"\n\n'
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/01/2026","Qual Div Reinvest","VOO","REINVEST","0.1","$500.00","","-$50.00"\n'
        '"11/20/2026","Long Term Cap Gain","VOO","CAP GAIN","","","","$120.00"\n'
        '"11/10/2026","Sell","VOO","SELL VOO","2","$500.00","$0.05","$999.95"\n'
        '"Transactions Total","","","","","","","$1,069.95"\n',
        encoding="utf-8",
    )
    tx_b = imports / "Simple_Trust_XXXX1234_Tx_B.csv"
    tx_b.write_text(
        '"Transactions for account Simple Trust 5555-1234 from 11/15/2026 to 12/05/2026"\n\n'
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"12/04/2026","ADR Mgmt Fee","VOO","FEE","","","","-$5.00"\n'
        '"12/01/2026","Qual Div Reinvest","VOO","REINVEST","0.1","$500.00","","-$50.00"\n'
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
    acct = accounts["schwab_1234"]
    assert acct["account_type"] == "taxable"
    assert acct["tax_bucket"] == "taxable"
    assert "5555" not in acct["name"]
    assert "...1234" in acct["name"]
    assert acct["balance_local"] == 2500.0
    assert acct["balance_as_of"] == "2026-12-05"

    txs = [t for t in repo.list_transactions() if t["account_id"] == "schwab_1234"]
    # 3 from tx_a + 1 new from tx_b (2 overlapping rows deduplicated, footer skipped)
    assert len(txs) == 4
    by_dt = {t["booking_date"]: t["tx_type"] for t in txs}
    assert by_dt == {
        "2026-12-04": "fee",
        "2026-12-01": "buy",
        "2026-11-20": "dividend",
        "2026-11-10": "sell",
    }

    spending = analyze_spending(repo, start_date="2026-11-01", end_date="2026-12-31")
    assert spending["summary"]["total_spend_usd"] == 0.0
    assert spending["summary"]["total_income_usd"] == 0.0

