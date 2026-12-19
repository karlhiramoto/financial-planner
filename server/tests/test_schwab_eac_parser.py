"""Synthetic unit tests for IBKR cost-basis/lot parsing, Schwab EAC PDF/CSV parsing, and TLH coverage."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from financial_planner.connectors.ibkr import parse_ibkr_flex_xml
from financial_planner.connectors.statement_parsers.ibkr_statement import parse_ibkr_activity_csv
from financial_planner.connectors.statement_parsers.registry import dispatch_statement_parser
from financial_planner.connectors.statement_parsers.schwab_eac import (
    parse_schwab_eac_csv,
    parse_schwab_eac_pdf,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.tax_planner import analyze_tax_loss_harvesting
from financial_planner.profile import UserProfile


def _make_repo(tmp_path: Path) -> LedgerRepository:
    return LedgerRepository(tmp_path / "ledger.db")


def _seed_doc(repo: LedgerRepository, filename: str, mime: str = ".pdf") -> int:
    return repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "filename": filename,
            "mime_type": mime,
            "file_hash_sha256": f"hash_{filename}",
            "status": "parsed",
        }
    )


class _FakePdfPage:
    def __init__(self, text: str) -> None:
        self._text = text

    def extract_text(self) -> str:
        return self._text


class _FakePdfDoc:
    def __init__(self, pages: list[str]) -> None:
        self.pages = [_FakePdfPage(p) for p in pages]

    def __enter__(self) -> _FakePdfDoc:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None


def test_ibkr_flex_xml_cost_basis_fallbacks_and_lot_rollup() -> None:
    """Verify openPrice, fifoPnlUnrealized, LOT-to-SUMMARY rollup, and zero warnings when complete."""
    xml = """
    <FlexQueryResponse>
      <FlexStatements>
        <FlexStatement accountId="U9990001" toDate="20261216">
          <AccountInformation accountId="U9990001" acctAlias="Demo Trust" accountType="Trust" currency="USD" />
          <OpenPositions>
            <OpenPosition levelOfDetail="SUMMARY" symbol="VTI" description="VANGUARD TOTAL STOCK" assetCategory="STK"
                          currency="USD" position="100" markPrice="250" positionValue="25000" />
            <OpenPosition levelOfDetail="LOT" symbol="VTI" description="VANGUARD TOTAL STOCK" assetCategory="STK"
                          currency="USD" position="60" openPrice="200" markPrice="250" positionValue="15000"
                          openDateTime="20240115;093000" fxRateToBase="1" />
            <OpenPosition levelOfDetail="LOT" symbol="VTI" description="VANGUARD TOTAL STOCK" assetCategory="STK"
                          currency="USD" position="40" markPrice="250" positionValue="10000" fifoPnlUnrealized="-1200"
                          openDateTime="20260901;093000" fxRateToBase="1" />
          </OpenPositions>
        </FlexStatement>
      </FlexStatements>
    </FlexQueryResponse>
    """
    parsed = parse_ibkr_flex_xml(xml)
    assert len(parsed["tax_lots"]) == 2
    assert parsed["tax_lots"][0]["cost_basis_local"] == pytest.approx(12000.0)
    assert parsed["tax_lots"][1]["cost_basis_local"] == pytest.approx(11200.0)
    assert len(parsed["holdings"]) == 1
    assert parsed["holdings"][0]["cost_basis_local"] == pytest.approx(23200.0)
    assert parsed["warnings"] == []


def test_ibkr_flex_xml_emits_warnings_when_basis_and_lots_missing() -> None:
    """Verify actionable Flex Query warnings fire when SUMMARY omits cost basis and no LOT rows exist."""
    xml = """
    <FlexQueryResponse>
      <FlexStatements>
        <FlexStatement accountId="U9990002" toDate="20261216">
          <AccountInformation accountId="U9990002" acctAlias="Demo Taxable" accountType="Individual" currency="USD" />
          <OpenPositions>
            <OpenPosition levelOfDetail="SUMMARY" symbol="BND" description="VANGUARD TOTAL BOND" assetCategory="STK"
                          currency="USD" position="100" markPrice="70" positionValue="7000" />
          </OpenPositions>
        </FlexStatement>
      </FlexStatements>
    </FlexQueryResponse>
    """
    parsed = parse_ibkr_flex_xml(xml)
    assert parsed["tax_lots"] == []
    assert parsed["holdings"][0]["cost_basis_local"] == 0.0
    assert any("$0 cost basis" in w for w in parsed["warnings"])
    assert any("Level of Detail: Lot" in w for w in parsed["warnings"])

    # When IBKR sends fifoPnlUnrealized="0" alongside costBasisMoney="0", it must NOT fabricate cost_basis = positionValue
    xml_zero_pnl = """
    <FlexQueryResponse>
      <FlexStatements>
        <FlexStatement accountId="U9990003" toDate="20261217">
          <AccountInformation accountId="U9990003" acctAlias="Demo Taxable" accountType="Individual" currency="USD" />
          <OpenPositions>
            <OpenPosition levelOfDetail="SUMMARY" symbol="BND" description="VANGUARD TOTAL BOND" assetCategory="STK"
                          currency="USD" position="100" markPrice="70" positionValue="7000"
                          openPrice="0" costBasisPrice="0" costBasisMoney="0" fifoPnlUnrealized="0" />
          </OpenPositions>
        </FlexStatement>
      </FlexStatements>
    </FlexQueryResponse>
    """
    parsed_zero = parse_ibkr_flex_xml(xml_zero_pnl)
    assert parsed_zero["holdings"][0]["cost_basis_local"] == 0.0
    assert any("$0 cost basis" in w for w in parsed_zero["warnings"])

    # Genuine breakeven lot (costBasisMoney omitted, fifoPnlUnrealized="0") keeps positionValue - 0.0
    xml_breakeven = """
    <FlexQueryResponse>
      <FlexStatements>
        <FlexStatement accountId="U9990004" toDate="20261217">
          <AccountInformation accountId="U9990004" acctAlias="Demo Taxable" accountType="Individual" currency="USD" />
          <OpenPositions>
            <OpenPosition levelOfDetail="LOT" symbol="BND" description="VANGUARD TOTAL BOND" assetCategory="STK"
                          currency="USD" position="100" markPrice="70" positionValue="7000"
                          fifoPnlUnrealized="0" openDateTime="20261217;093000" fxRateToBase="1" />
          </OpenPositions>
        </FlexStatement>
      </FlexStatements>
    </FlexQueryResponse>
    """
    parsed_be = parse_ibkr_flex_xml(xml_breakeven)
    assert parsed_be["holdings"][0]["cost_basis_local"] == pytest.approx(7000.0)
    assert parsed_be["tax_lots"][0]["cost_basis_local"] == pytest.approx(7000.0)


def test_ibkr_activity_csv_parses_lot_rows_and_cost_price_fallback(tmp_path: Path) -> None:
    """Verify IBKR Activity Statement CSV extracts Open Positions Lot rows and Cost Price fallback."""
    repo = _make_repo(tmp_path)
    csv_path = tmp_path / "ibkr_activity_2026.csv"
    csv_path.write_text(
        "\n".join(
            [
                "Statement,Header,Field Name,Field Value",
                "Statement,Data,BrokerName,Interactive Brokers LLC",
                "Statement,Data,Period,January 1, 2026 - December 16, 2026",
                "Account Information,Header,Field Name,Field Value",
                "Account Information,Data,Account,U8880001",
                "Account Information,Data,Account Type,Individual",
                "Account Information,Data,Base Currency,USD",
                "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,Cost Price,Cost Basis,Close Price,Value,Open Date/Time",
                "Open Positions,Data,Summary,Stocks,USD,BND,100,1,,,70.00,7000.00,",
                'Open Positions,Data,Lot,Stocks,USD,BND,60,1,74.00,4440.00,70.00,4200.00,"2025-03-10, 09:30:00"',
                'Open Positions,Data,Lot,Stocks,USD,BND,40,1,76.50,,70.00,2800.00,"2026-08-15, 09:30:00"',
                "Open Positions,Data,Summary,Equity and Index Options,USD,OPT:TEST261218C00100000,2,100,3.50,,4.00,800.00,",
            ]
        ),
        encoding="utf-8",
    )
    doc_id = _seed_doc(repo, csv_path.name, ".csv")
    with repo.connect() as conn:
        res = parse_ibkr_activity_csv(csv_path, repo, document_id=doc_id, conn=conn)
    assert res is not None
    profile, _summary = res
    assert profile == "ibkr_activity_csv"

    lots = repo.list_open_tax_lots(primary_only=True)
    assert len(lots) == 2
    assert sorted(lot["cost_basis_local"] for lot in lots) == [3060.0, 4440.0]
    assert sorted(lot["acquired_date"] for lot in lots) == ["2025-03-10", "2026-08-15"]
    holdings = {h["normalized_ticker"]: h for h in repo.list_latest_holdings(primary_only=True)}
    # Summary row had blank Cost Basis and blank Cost Price, so 7500.0 can only come from lot rollup
    assert holdings["BND"]["cost_basis_local"] == pytest.approx(7500.0)
    # Option Summary row had Cost Price=3.50, Qty=2, Mult=100 -> 700.0 (not 7.0)
    assert holdings["OPT:TEST261218C00100000"]["cost_basis_local"] == pytest.approx(700.0)

    # Importing an IBKR Flex XML snapshot for the same account must replace ibkr_activity_csv open lots (no double-counting)
    from financial_planner.connectors.broker_snapshot import persist_broker_snapshot

    flex_xml = """
    <FlexQueryResponse>
      <FlexStatements>
        <FlexStatement accountId="U8880001" toDate="20261217">
          <AccountInformation accountId="U8880001" acctAlias="Demo" accountType="Individual" currency="USD" />
          <OpenPositions>
            <OpenPosition levelOfDetail="LOT" symbol="BND" description="VANGUARD TOTAL BOND" assetCategory="STK"
                          currency="USD" position="100" costBasisMoney="7500" markPrice="70" positionValue="7000"
                          openDateTime="20250310;093000" fxRateToBase="1" />
          </OpenPositions>
        </FlexStatement>
      </FlexStatements>
    </FlexQueryResponse>
    """
    flex_parsed = parse_ibkr_flex_xml(flex_xml)
    persist_broker_snapshot(repo, inst_id="statement_imports", source_tag="ibkr_flex", parsed=flex_parsed)
    lots_after = repo.list_open_tax_lots(primary_only=True)
    assert len(lots_after) == 1
    assert lots_after[0]["source"] == "ibkr_flex"


def test_schwab_eac_pdf_parses_deposits_sales_and_tlh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify synthetic Schwab EAC PDF parses wrapped 2026 rows, matches sales, deduplicates, and feeds TLH."""
    repo = _make_repo(tmp_path)
    pdf_path = tmp_path / "Account Statement_2026-09-30.PDF"
    pdf_path.write_bytes(b"%PDF-1.4\nsynthetic")

    pages = [
        "\n".join(
            [
                "Page1of4",
                "Account Statement",
                "DemoCorpClassC",
                "ForPeriod:07/01/2026-09/30/2026",
                "Account Summary: ACME",
                "StockSummary:",
                "Opening Closing SharePrice Value",
                "0.0000 15.0000 $270.00 $4,050.00",
                "Cash Summary:",
                "$0.00 $100.00 $100.00",
                "Total: $4,150.00",
            ]
        ),
        "©2018CharlesSchwab&Co.,Inc.Allrightsreserved.MemberSIPC.",
        "\n".join(
            [
                "Stock Transaction Summary: ACME",
                "Transaction Purchase/ Purchase Acquisition Subscription Sale Gross",
                "Activity Description Shares",
                "Date VestDate Price FMV FMV Price Proceeds",
                "2026-09-29",
                "Deposit RS72475 09/25/26 -- $340.00 $0.00 15.0000 -- --",
                "06:38:28",
                "2026-09-14",
                "Sale RS71811 07/25/26 -- $320.00 $0.00 (10.0000) $345.00 $3,450.00",
                "13:09:21",
            ]
        ),
        # Continuation page WITHOUT repeated "Stock Transaction Summary:" header
        "\n".join(
            [
                "2026-07-29",
                "Deposit RS71811 07/25/26 -- $320.00 $0.00 10.0000 -- --",
                "06:53:03",
                "Page4of5",
            ]
        ),
        "\n".join(
            [
                "Cash Transaction Summary",
                "2026-09-14",
                "$45.00 Dividend --",
                "00:00:00",
                "2026-09-15",
                "($3,449.50) Journal --",
                "11:35:03",
            ]
        ),
    ]

    import pdfplumber

    monkeypatch.setattr(pdfplumber, "open", lambda _p: _FakePdfDoc(pages))

    # A Plaid aggregator named Schwab must NOT claim schwab_equity_awards
    repo.upsert_institution(
        {
            "id": "plaid_schwab",
            "name": "Charles Schwab (Plaid)",
            "connector_type": "plaid",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
        }
    )

    doc_id = _seed_doc(repo, pdf_path.name, ".pdf")
    with repo.connect() as conn:
        res = dispatch_statement_parser(pdf_path, repo, document_id=doc_id, conn=conn)
    assert res is not None
    parser_name, summary = res
    assert parser_name == "schwab_eac_pdf"
    assert summary["institution_id"] == "statement_imports"
    assert summary["open_lots_count"] == 1
    assert summary["closed_lots_count"] == 1
    assert summary["open_shares"] == pytest.approx(15.0)
    assert summary["open_cost_basis_usd"] == pytest.approx(5100.0)
    assert summary["holding_basis_updated"] is True

    # First-import cash balance must be persisted (not blocked by today's balance_as_of)
    eac_acct = repo.get_account("schwab_equity_awards")
    assert eac_acct is not None
    assert eac_acct["balance_local"] == pytest.approx(100.0)
    assert eac_acct["balance_as_of"] == "2026-09-30"

    # Two-leg RSU vest: verify matching external deposit contribution leg exists for TWR
    txs = [t for t in repo.list_transactions() if t["account_id"] == "schwab_equity_awards"]
    vest_contribs = [t for t in txs if str(t.get("external_tx_id") or "").startswith("schwab_eac_vest_contrib_")]
    assert len(vest_contribs) == 2
    assert sorted(t["amount_local"] for t in vest_contribs) == [3200.0, 5100.0]

    # Importing a CSV with the same 2026-09-15 -$3,449.50 Journal under a different description must dedup (not double-count)
    same_journal_csv = tmp_path / "EquityAwardsCenter_Transactions_20260930.csv"
    same_journal_csv.write_text(
        '"Transaction Details for Equity Awards Center account as of 09/30/2026"\n'
        '"Date","Action","Symbol","Description","Quantity","Fees & Commissions","Disbursement Election","Amount"\n'
        '"09/15/2026","Journal","ACME","Journal To Account ...458","","","","-$3449.50"\n',
        encoding="utf-8",
    )
    doc_id_csv = _seed_doc(repo, same_journal_csv.name, ".csv")
    with repo.connect() as conn:
        csv_res = parse_schwab_eac_csv(same_journal_csv, repo, document_id=doc_id_csv, conn=conn)
    assert csv_res is not None
    assert csv_res[1]["cash_events_ingested"] == 1
    withdrawals = [
        t for t in repo.list_transactions()
        if t["account_id"] == "schwab_equity_awards" and t["tx_type"] == "withdrawal"
    ]
    assert len(withdrawals) == 1

    # Re-importing a duplicate copy of the exact same PDF must stay 100% idempotent
    dup_path = tmp_path / "Account Statement_2026-09-30 (1).PDF"
    dup_path.write_bytes(b"%PDF-1.4\nsynthetic")
    doc_id_2 = _seed_doc(repo, dup_path.name, ".pdf")
    with repo.connect() as conn:
        res2 = parse_schwab_eac_pdf(dup_path, repo, document_id=doc_id_2, conn=conn)
    assert res2 is not None
    assert res2[1]["open_lots_count"] == 1
    assert res2[1]["open_shares"] == pytest.approx(15.0)

    # Negative-match isolation: standard brokerage PDF without Stock Summary/Stock Transaction Summary must return None
    non_eac_pdf = tmp_path / "Schwab_Brokerage_Statement_2026-11-30.PDF"
    non_eac_pdf.write_bytes(b"%PDF-1.4\nsynthetic")
    monkeypatch.setattr(
        pdfplumber,
        "open",
        lambda _p: _FakePdfDoc(["Charles Schwab Brokerage Account Statement\nAccount Summary\nTotal Value $100,000.00"]),
    )
    with repo.connect() as conn:
        assert parse_schwab_eac_pdf(non_eac_pdf, repo, document_id=doc_id, conn=conn) is None

    # Verify TLH engine detects the $1,050 unrealized loss on the 15-share RSU lot ($5,100 basis vs $4,050 MV)
    tlh = analyze_tax_loss_harvesting(
        repo,
        UserProfile(tax_residency_pack="US"),
        min_loss_usd=500.0,
        min_loss_pct=5.0,
        as_of_date="2026-12-17",
    )
    assert tlh["summary"]["harvestable_lots_count"] == 1
    opp = tlh["opportunities"][0]
    assert opp["ticker"] == "ACME"
    assert opp["unrealized_gain_usd"] == pytest.approx(-1050.0)
    assert opp["status"] == "ready"


def test_schwab_eac_csv_parses_hierarchical_rows_and_isolates_generic_csv(tmp_path: Path) -> None:
    """Verify Schwab EAC hierarchical CSV parses Vest FMV sub-rows and rejects non-EAC CSVs."""
    repo = _make_repo(tmp_path)
    csv_path = tmp_path / "EquityAwardsCenter_Transactions_20260321.csv"
    csv_path.write_text(
        "\n".join(
            [
                '"Transaction Details for Equity Awards Center account as of 03/21/2026 04:23:51 PM ET"',
                '"Date","Action","Symbol","Description","Quantity","Fees & Commissions","Disbursement Election","Amount"',
                '"03/01/2026","Deposit","ACME","RS","20","","",""',
                '"","Award Date","Award ID","Vest Date","Vest FMV",',
                '"","01/05/2023","C100001","02/25/2026","$150.00",',
                '"03/10/2026","Sale","ACME","Share Sale","8","$0.25","Journal","$1,280.00"',
                '"","Type","Shares","Sale Price","Grant Id","Vest Date","Vest FMV","Gross Proceeds",',
                '"","RS","8","$160.00","C100001","02/25/2026","$150.00","$1,280.00",',
                '"03/15/2026","Deposit","BETA","RS","5","","",""',
                '"","Award Date","Award ID","Vest Date","Vest FMV",',
                '"","01/05/2024","C200002","03/10/2026","$200.00",',
            ]
        ),
        encoding="utf-8",
    )
    doc_id = _seed_doc(repo, csv_path.name, ".csv")
    with repo.connect() as conn:
        res = dispatch_statement_parser(csv_path, repo, document_id=doc_id, conn=conn)
    assert res is not None
    parser_name, summary = res
    assert parser_name == "schwab_eac_csv"
    assert summary["account_id"] == "schwab_equity_awards"
    assert summary["tickers"] == ["ACME", "BETA"]
    assert summary["open_lots_count"] == 2
    assert summary["open_shares"] == pytest.approx(17.0)
    assert summary["open_cost_basis_usd"] == pytest.approx(2800.0)
    open_by_ticker = {lot["normalized_ticker"]: lot for lot in repo.list_open_tax_lots(primary_only=True)}
    assert open_by_ticker["ACME"]["quantity"] == pytest.approx(12.0)
    assert open_by_ticker["ACME"]["cost_basis_usd"] == pytest.approx(1800.0)
    assert open_by_ticker["BETA"]["quantity"] == pytest.approx(5.0)
    assert open_by_ticker["BETA"]["cost_basis_usd"] == pytest.approx(1000.0)

    # Negative-match isolation: standard brokerage CSV must NOT match parse_schwab_eac_csv
    generic_csv = tmp_path / "Living_Trust_Transactions.csv"
    generic_csv.write_text(
        '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
        '"03/01/2026","Buy","VOO","VANGUARD S&P 500","10","$500.00","$0.00","-$5,000.00"\n',
        encoding="utf-8",
    )
    with repo.connect() as conn:
        assert parse_schwab_eac_csv(generic_csv, repo, document_id=doc_id, conn=conn) is None


def test_schwab_eac_csv_2026_flat_header_format(tmp_path: Path) -> None:
    """Verify Schwab EAC 2026 26-column flat-header CSV format parses deposits, sales, and dividends."""
    repo = _make_repo(tmp_path)
    csv_path = tmp_path / "EquityAwardsCenter_Transactions_20261218.csv"
    csv_path.write_text(
        "\n".join(
            [
                '"Date","Action","Symbol","Description","Quantity","FeesAndCommissions","DisbursementElection","Amount","AwardDate","AwardId","VestDate","VestFairMarketValue","Type","Shares","SalePrice","SubscriptionDate","SubscriptionFairMarketValue","PurchaseDate","PurchasePrice","PurchaseFairMarketValue","DispositionType","GrantId","GrossProceeds","TotalCostBasis","RealizedGainLoss","HoldingPeriod"',
                '"12/14/2026","Dividend","ACME","Credit","","","","$91.15","","","","","","","","","","","","","","","","","",""',
                '"11/30/2026","Deposit","ACME","RS","10.0","","","","","","","","","","","","","","","","","","","","",""',
                '"","","","","","","","","03/08/2023","C100001","11/25/2026","$276.58","","","","","","","","","","","","","",""',
                '"12/05/2026","Sale","ACME","Share Sale","4.0","$0.10","Journal","$1,200.00","","","","","","","","","","","","","","","","","",""',
                '"","","","","","","","","","","11/25/2026","$276.58","RS","4.0","$300.00","","","","","","","C100001","$1,200.00","","",""',
                '"12/10/2026","Deposit","ACME","RS","2.0","","","","03/08/2023","C100001","12/08/2026","$280.00","","2.0","","","","","","","","","","","",""',
            ]
        ),
        encoding="utf-8",
    )
    doc_id = _seed_doc(repo, csv_path.name, ".csv")
    with repo.connect() as conn:
        res = dispatch_statement_parser(csv_path, repo, document_id=doc_id, conn=conn)
    assert res is not None
    parser_name, summary = res
    assert parser_name == "schwab_eac_csv"
    assert summary["open_lots_count"] == 2
    assert summary["closed_lots_count"] == 1
    assert summary["open_shares"] == pytest.approx(8.0)
    assert summary["open_cost_basis_usd"] == pytest.approx(6.0 * 276.58 + 2.0 * 280.0, abs=0.02)


def test_ibkr_multi_account_activity_csv_preserves_both_accounts(tmp_path: Path) -> None:
    """Verify multi-account IBKR Activity CSV (MULTI_*.csv) keeps each account's holdings separate."""
    repo = _make_repo(tmp_path)
    csv_path = tmp_path / "MULTI_20261217.csv"
    csv_path.write_text(
        "\n".join(
            [
                "Statement,Header,Field Name,Field Value",
                "Statement,Data,BrokerName,Interactive Brokers LLC",
                "Statement,Data,Period,December 17, 2026",
                "Account Information,Header,Field Name,Field Value",
                "Account Information,Data,Account Alias,Trust",
                "Account Information,Data,Account,U7770001",
                "Account Information,Data,Account Type,Individual",
                "Account Information,Data,Base Currency,USD",
                "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,Cost Price,Cost Basis,Close Price,Value",
                "Open Positions,Data,Summary,Stocks,USD,BND,100,1,73.00,7300.00,70.00,7000.00",
                "Account Information,Header,Field Name,Field Value",
                "Account Information,Data,Account Alias,Roth IRA",
                "Account Information,Data,Account,U7770002",
                "Account Information,Data,Account Type,Individual",
                "Account Information,Data,Base Currency,USD",
                "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Mult,Cost Price,Cost Basis,Close Price,Value",
                "Open Positions,Data,Summary,Stocks,USD,VNQ,50,1,80.00,4000.00,90.00,4500.00",
            ]
        ),
        encoding="utf-8",
    )
    doc_id = _seed_doc(repo, csv_path.name, ".csv")
    with repo.connect() as conn:
        res = parse_ibkr_activity_csv(csv_path, repo, document_id=doc_id, conn=conn)
    assert res is not None
    assert res[1]["accounts_updated"] == 2
    accts = {a["external_id"]: a for a in repo.list_accounts()}
    assert set(accts.keys()) == {"U7770001", "U7770002"}
    for ext_id, acct in accts.items():
        assert ext_id.lower() not in acct["id"].lower()
        assert acct["id"].startswith("statement_imports_bh_")
    id_trust = accts["U7770001"]["id"]
    id_roth = accts["U7770002"]["id"]
    assert accts["U7770001"]["name"] == "Trust"
    assert accts["U7770001"]["tax_bucket"] == "taxable"
    assert accts["U7770002"]["name"] == "Roth IRA"
    assert accts["U7770002"]["tax_bucket"] == "tax_free"
    by_acct = {h["account_id"]: h for h in repo.list_latest_holdings(primary_only=True)}
    assert set(by_acct.keys()) == {id_trust, id_roth}
    assert by_acct[id_trust]["normalized_ticker"] == "BND"
    assert by_acct[id_trust]["cost_basis_local"] == pytest.approx(7300.0)
    assert by_acct[id_roth]["normalized_ticker"] == "VNQ"
    assert by_acct[id_roth]["cost_basis_local"] == pytest.approx(4000.0)


def test_tlh_warns_on_position_level_loss_without_tax_lots(tmp_path: Path) -> None:
    """Verify analyze_tax_loss_harvesting surfaces a warning when a losing taxable holding lacks tax_lots."""
    repo = _make_repo(tmp_path)
    repo.upsert_institution(
        {
            "id": "demo_broker",
            "name": "Demo Broker",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
        }
    )
    repo.upsert_account(
        {
            "id": "demo_taxable",
            "institution_id": "demo_broker",
            "name": "Demo Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
            "balance_as_of": "2026-12-17",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "demo_taxable",
            "as_of_date": "2026-12-17",
            "ticker": "SCYB",
            "normalized_ticker": "SCYB",
            "name": "Demo High Yield Bond ETF",
            "asset_category": "US Fixed Income",
            "currency": "USD",
            "quantity": 1000.0,
            "cost_basis_local": 26000.0,
            "market_price_local": 24.0,
            "market_value_local": 24000.0,
            "market_value_usd": 24000.0,
            "market_value_eur": 22400.0,
            "source": "csv_statement",
        }
    )
    tlh = analyze_tax_loss_harvesting(repo, UserProfile(tax_residency_pack="US"), as_of_date="2026-12-17")
    assert tlh["summary"]["harvestable_lots_count"] == 0
    assert any("Position-level unrealized loss without tax lots: SCYB" in w for w in tlh["warnings"])
