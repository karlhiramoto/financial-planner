"""Offline unit, regression, and Hypothesis property tests for Guideline 401(k) parsers."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

from financial_planner.connectors.gdrive_statements import ingest_document_manifest
from financial_planner.connectors.statement_parsers.guideline import (
    _clean_guideline_number,
    _map_guideline_tx_type,
    _split_holding_by_bucket,
    parse_guideline_csv,
    parse_guideline_statement_pdf,
    parse_guideline_statement_text,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.tax_planner import simulate_tax_plan
from financial_planner.profile import UserProfile

SAMPLE_GUIDELINE_TX_CSV = """Requested date,Fulfilled date,Transaction type,Pre-tax,Roth,Employer,Total,Transaction Id
"Dec 1, 2026","Dec 1, 2026",Dividend,2.50,50.00,5.00,57.50,TXN-TEST-001
"Nov 18, 2026","Nov 18, 2026",Rebalance,1.85,0.00,0.00,1.85,TXN-TEST-002
"Nov 12, 2026","Nov 17, 2026",Account Fee,30.00,0.00,0.00,30.00,TXN-TEST-003
"Jul 7, 2026","Jul 10, 2026",Payroll contribution,0.00,200.00,20.00,220.00,TXN-TEST-004
"Jun 1, 2026","Jun 1, 2026",Interest,1.25,0.00,0.00,1.25,TXN-TEST-005
"May 1, 2026","May 1, 2026",Distribution,0.00,500.00,0.00,500.00,TXN-TEST-006
"Apr 1, 2026","Apr 1, 2026",Dividend,0.00,0.00,0.00,0.00,TXN-ZERO-007
"""

SAMPLE_GUIDELINE_ANNUAL_CSV = """Category,Pre-tax,Pre-tax basis,Roth,Roth basis,After-tax,After-tax basis,Employer,Employer basis,Pending,Pending basis,Basis,Total
Payroll,0.00,0.00,8500.00,8500.00,0.00,0.00,850.00,850.00,0.00,0.00,9350.00,9350.00
Dividends,150.00,0.00,2500.00,0.00,0.00,0.00,350.00,0.00,0.00,0.00,0.00,3000.00
Account Fee,'-240.50,0.00,0.00,0.00,0.00,0.00,0.00,0.00,0.00,0.00,0.00,'-240.50
"""

SAMPLE_GUIDELINE_PDF_TEXT = """Quarterly Statement Q3 2026 Acme Corp 401(k) Plan
TOTAL RETIREMENT BALANCE
$100,000.00
ACCOUNT PARTICIPANT DATE RANGE PLAN
99A00001-1234B Alex Example July 1, 2026 - Plan Sponsor:
Roth Basis: $60,000.00 100 Main St September 30, 2026 Acme Corp
Roth Year: 2021 Anytown, NV 89000 Administrator: Gusto Retirement Services, LLC
Activity Summary
Q3 2026 2026 OVERVIEW LIFETIME
Starting Balance $95,000.00 $80,000.00 -
Contributions $220.00 $9,350.00 $90,000.00
Total Balance $100,000.00 $100,000.00 $100,000.00
Pre-tax $10,000.00 $10,000.00 $10,000.00
Roth $75,000.00 $75,000.00 $75,000.00
Employer Pre-tax $15,000.00 $15,000.00 $15,000.00
Portfolio
FUND START BOUGHT SOLD INCOME ACTIVITY END
VFIAX
$38,000.00 $40,000.00
Vanguard 500 Index Fund Admiral - -$10.00 $100.00 $1,910.00
58.000 shares 60.000 shares
Shares
VBTLX
$57,000.00 $60,000.00
Vanguard Total Bond Market Index $220.00 -$10.00 $150.00 $2,640.00
5,800.000 shares 6,000.000 shares
Fund Admiral Shares
Total $95,000.00 $220.00 -$20.00 $250.00 $4,550.00 $100,000.00
"""


def _init_repo(tmp_path: Path) -> LedgerRepository:
    repo = LedgerRepository(tmp_path / "ledger.db")
    repo.upsert_institution(
        {
            "id": "guideline",
            "name": "Guideline 401K",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": True,
            "enabled": True,
            "sync_cadence_hours": 24,
            "portal_url": "https://my.guideline.com/login",
        }
    )
    return repo


def test_guideline_transaction_csv_splits_pretax_and_roth_buckets(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    csv_path = tmp_path / "dc_participant_transaction_list.csv"
    csv_path.write_text(SAMPLE_GUIDELINE_TX_CSV, encoding="utf-8")

    res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(csv_path), "filename": csv_path.name, "mime_type": ".csv"}],
    )
    assert res["parsed"] == 1
    assert res["needs_review_count"] == 0

    accounts = {a["id"]: a for a in repo.list_accounts(active_only=False)}
    assert "guideline_401k_pretax" in accounts
    assert "guideline_401k_roth" in accounts
    assert accounts["guideline_401k_pretax"]["account_type"] == "401k"
    assert accounts["guideline_401k_pretax"]["tax_bucket"] == "tax_deferred"
    assert accounts["guideline_401k_pretax"]["institution_id"] == "guideline"
    assert accounts["guideline_401k_roth"]["account_type"] == "401k"
    assert accounts["guideline_401k_roth"]["tax_bucket"] == "tax_free"
    assert accounts["guideline_401k_roth"]["institution_id"] == "guideline"

    txs = repo.list_transactions()
    by_ext = {t["external_tx_id"]: t for t in txs}
    assert len(by_ext) == 8
    assert by_ext["guideline:TXN-TEST-001:pretax"]["tx_type"] == "dividend"
    assert by_ext["guideline:TXN-TEST-001:pretax"]["amount_local"] == 7.50
    assert by_ext["guideline:TXN-TEST-001:roth"]["amount_local"] == 50.00
    assert by_ext["guideline:TXN-TEST-002:pretax"]["tx_type"] == "transfer"
    assert by_ext["guideline:TXN-TEST-002:pretax"]["is_internal_transfer"] == 1
    assert by_ext["guideline:TXN-TEST-003:pretax"]["tx_type"] == "fee"
    assert by_ext["guideline:TXN-TEST-003:pretax"]["amount_local"] == -30.00
    assert by_ext["guideline:TXN-TEST-004:pretax"]["tx_type"] == "deposit"
    assert by_ext["guideline:TXN-TEST-004:pretax"]["amount_local"] == 20.00
    assert by_ext["guideline:TXN-TEST-004:roth"]["tx_type"] == "deposit"
    assert by_ext["guideline:TXN-TEST-004:roth"]["amount_local"] == 200.00
    assert by_ext["guideline:TXN-TEST-005:pretax"]["tx_type"] == "interest"
    assert by_ext["guideline:TXN-TEST-005:pretax"]["amount_local"] == 1.25
    assert by_ext["guideline:TXN-TEST-006:roth"]["tx_type"] == "withdrawal"
    assert by_ext["guideline:TXN-TEST-006:roth"]["amount_local"] == -500.00
    assert "guideline:TXN-ZERO-007:pretax" not in by_ext
    assert "guideline:TXN-ZERO-007:roth" not in by_ext

    # Re-ingest same file -> skipped as duplicate, no extra rows
    res2 = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(csv_path), "filename": csv_path.name, "mime_type": ".csv"}],
    )
    assert res2["skipped_duplicate"] == 1
    assert len(repo.list_transactions()) == 8


def test_guideline_annual_summary_csv_parses_with_apostrophe_negatives(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    csv_path = tmp_path / "dc_participant_annual_summary.csv"
    csv_path.write_text(SAMPLE_GUIDELINE_ANNUAL_CSV, encoding="utf-8")

    with repo.connect() as conn:
        parsed = parse_guideline_csv(csv_path, repo, document_id=1, fx_usd_per_eur=1.10, conn=conn)
    assert parsed is not None
    parser_name, summary = parsed
    assert parser_name == "guideline_csv"
    assert summary["record_type"] == "annual_summary"
    assert summary["categories"]["Payroll"]["roth"] == 8500.00
    assert summary["categories"]["Account Fee"]["pre_tax"] == -240.50
    assert summary["categories"]["Account Fee"]["total"] == -240.50


def test_guideline_statement_text_and_pdf_split_holdings_proportionally(tmp_path: Path) -> None:
    parsed = parse_guideline_statement_text(SAMPLE_GUIDELINE_PDF_TEXT)
    assert parsed is not None
    assert parsed["as_of_date"] == "2026-09-30"
    assert parsed["plan_name"] == "Acme Corp 401(k) Plan"
    assert parsed["pretax_total"] == 25000.00
    assert parsed["roth_total"] == 75000.00
    assert parsed["roth_basis"] == 60000.00
    assert len(parsed["holdings"]) == 2
    assert parsed["holdings"][0]["ticker"] == "VFIAX"
    assert parsed["holdings"][0]["quantity"] == 60.0
    assert parsed["holdings"][0]["market_value_local"] == 40000.00
    assert parsed["holdings"][1]["ticker"] == "VBTLX"
    assert parsed["holdings"][1]["quantity"] == 6000.0
    assert parsed["holdings"][1]["market_value_local"] == 60000.00

    repo = _init_repo(tmp_path)
    pdf_path = tmp_path / "Gusto-statement-2026-07-01-to-2026-09-30.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%synthetic\n")

    class _FakePdf:
        pages = [SimpleNamespace(extract_text=lambda: SAMPLE_GUIDELINE_PDF_TEXT)]

        def __enter__(self) -> _FakePdf:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    with patch("pdfplumber.open", return_value=_FakePdf()):
        res = ingest_document_manifest(
            repo,
            source="browser_download",
            manifest=[{"local_path": str(pdf_path), "filename": pdf_path.name, "mime_type": ".pdf"}],
        )
    assert res["parsed"] == 1
    assert res["needs_review_count"] == 0

    holdings = repo.list_latest_holdings(primary_only=False)
    pretax_h = {h["ticker"]: h for h in holdings if h["account_id"] == "guideline_401k_pretax"}
    roth_h = {h["ticker"]: h for h in holdings if h["account_id"] == "guideline_401k_roth"}
    assert pretax_h["VFIAX"]["market_value_local"] == 10000.00
    assert roth_h["VFIAX"]["market_value_local"] == 30000.00
    assert pretax_h["VBTLX"]["market_value_local"] == 15000.00
    assert roth_h["VBTLX"]["market_value_local"] == 45000.00
    assert pretax_h["VFIAX"]["quantity"] == 15.0
    assert roth_h["VFIAX"]["quantity"] == 45.0


def test_guideline_negative_match_isolation(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    generic_csv = tmp_path / "generic_broker.csv"
    generic_csv.write_text("Symbol,Quantity,Market Value\nVTI,10,2500.00\n", encoding="utf-8")
    with repo.connect() as conn:
        assert parse_guideline_csv(generic_csv, repo, document_id=1, fx_usd_per_eur=1.10, conn=conn) is None

    assert parse_guideline_statement_text("Generic 401(k) Statement\nTotal Balance $10,000.00") is None
    assert parse_guideline_statement_text("Gusto Retirement Services, LLC\nNo date range here") is None
    # Positive balance without a Portfolio holdings table returns None (routes to needs_review)
    assert (
        parse_guideline_statement_text(
            "Annual Statement 2026 Acme 401(k)\nJanuary 1, 2026 - December 31, 2026\n"
            "Administrator: Gusto Retirement Services, LLC\nTotal Balance $50,000.00\n"
        )
        is None
    )

    # Non-ticker uppercase heading lines before a real fund must not swallow the ticker
    heading_pdf_text = SAMPLE_GUIDELINE_PDF_TEXT.replace(
        "FUND START BOUGHT SOLD INCOME ACTIVITY END\nVFIAX",
        "FUND START BOUGHT SOLD INCOME ACTIVITY END\nUS EQUITY\nVFIAX",
    )
    parsed_heading = parse_guideline_statement_text(heading_pdf_text)
    assert parsed_heading is not None
    assert parsed_heading["holdings"][0]["ticker"] == "VFIAX"

    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"%PDF-1.4\nnot-a-valid-pdf")
    with repo.connect() as conn:
        assert parse_guideline_statement_pdf(corrupt_pdf, repo, document_id=2, conn=conn) is None

    # All-zero CSV rows must not create accounts
    zero_csv = tmp_path / "zero_tx.csv"
    zero_csv.write_text(
        "Requested date,Fulfilled date,Transaction type,Pre-tax,Roth,Employer,Total,Transaction Id\n"
        '"Dec 1, 2026","Dec 1, 2026",Dividend,0.00,0.00,0.00,0.00,TXN-Z\n',
        encoding="utf-8",
    )
    with repo.connect() as conn:
        res_zero = parse_guideline_csv(zero_csv, repo, document_id=3, fx_usd_per_eur=1.10, conn=conn)
    assert res_zero is not None
    assert res_zero[1]["transactions_ingested"] == 0
    assert repo.list_accounts(active_only=False) == []


def test_guideline_monotonic_balance_as_of_reactivation_and_non_exact_split(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    # 1/3 vs 2/3 non-exact split on $10.00
    allocs = _split_holding_by_bucket(
        total_qty=1.0,
        total_mv=10.00,
        pretax_ratio=1.0 / 3.0,
        need_pretax=True,
        need_roth=True,
        pretax_acc_id="guideline_401k_pretax",
        roth_acc_id="guideline_401k_roth",
    )
    assert allocs == [("guideline_401k_pretax", 0.333333, 3.33), ("guideline_401k_roth", 0.666667, 6.67)]

    # Single-bucket Pre-Tax-only allocation
    pt_only = _split_holding_by_bucket(
        total_qty=5.0,
        total_mv=500.0,
        pretax_ratio=1.0,
        need_pretax=True,
        need_roth=False,
        pretax_acc_id="guideline_401k_pretax",
        roth_acc_id="guideline_401k_roth",
    )
    assert pt_only == [("guideline_401k_pretax", 5.0, 500.0)]

    # Ingest Q3 2026 first, deactivate accounts, then ingest Q1 2026 -> reactivated + monotonic 2026-09-30 preserved
    q3_pdf = tmp_path / "q3.pdf"
    q3_pdf.write_bytes(b"%PDF-1.4\n%q3\n")
    q1_text = SAMPLE_GUIDELINE_PDF_TEXT.replace("July 1, 2026", "January 1, 2026").replace(
        "September 30, 2026", "March 31, 2026"
    )
    q1_pdf = tmp_path / "q1.pdf"
    q1_pdf.write_bytes(b"%PDF-1.4\n%q1\n")

    class _FakePdfText:
        def __init__(self, txt: str) -> None:
            self.pages = [SimpleNamespace(extract_text=lambda: txt)]

        def __enter__(self) -> _FakePdfText:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    with patch("pdfplumber.open", return_value=_FakePdfText(SAMPLE_GUIDELINE_PDF_TEXT)):
        ingest_document_manifest(
            repo,
            source="browser_download",
            manifest=[{"local_path": str(q3_pdf), "filename": q3_pdf.name, "mime_type": ".pdf"}],
        )

    with repo.connect() as conn:
        conn.execute("UPDATE accounts SET active = 0 WHERE institution_id = 'guideline'")

    with patch("pdfplumber.open", return_value=_FakePdfText(q1_text)):
        ingest_document_manifest(
            repo,
            source="browser_download",
            manifest=[{"local_path": str(q1_pdf), "filename": q1_pdf.name, "mime_type": ".pdf"}],
        )

    accounts = {a["id"]: a for a in repo.list_accounts(active_only=False)}
    assert accounts["guideline_401k_pretax"]["active"] is True
    assert accounts["guideline_401k_roth"]["active"] is True
    assert accounts["guideline_401k_pretax"]["balance_as_of"] == "2026-09-30"
    assert accounts["guideline_401k_roth"]["balance_as_of"] == "2026-09-30"

    # 2021-style ordinal date range + Administrator: Guideline format
    legacy_text = """Quarterly Statement Q2 2021 Acme Corp 401(k) Plan
TOTAL RETIREMENT BALANCE
$5,000.00
ACCOUNT PARTICIPANT DATE RANGE PLAN
99A00001-1234B Alex Example April 1st, 2021 - Plan Sponsor:
Roth Basis: $2,000.00 100 Main St June 30th, 2021 Acme Corp
Roth Year: 2021 Anytown, NV, 89000 Administrator: Guideline
Activity Summary
Total Balance $5,000.00 $5,000.00 $5,000.00
Pre-tax $2,500.00 $2,500.00 $2,500.00
Roth $2,000.00 $2,000.00 $2,000.00
Employer Pre-tax $500.00 $500.00 $500.00
Portfolio
FUND START BOUGHT SOLD INCOME ACTIVITY END
VGSLX $0.00 $5,000.00
$4,900.00 - $50.00 $50.00
- shares 35.000 shares
"""
    parsed_legacy = parse_guideline_statement_text(legacy_text)
    assert parsed_legacy is not None
    assert parsed_legacy["as_of_date"] == "2021-06-30"
    assert parsed_legacy["pretax_total"] == 3000.00
    assert parsed_legacy["roth_total"] == 2000.00
    assert parsed_legacy["holdings"][0]["ticker"] == "VGSLX"
    assert parsed_legacy["holdings"][0]["market_value_local"] == 5000.00
    assert parsed_legacy["holdings"][0]["quantity"] == 35.0


def test_tax_planner_excludes_roth_401k_from_tax_deferred_conversion_pool(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    repo.upsert_account(
        {
            "id": "guideline_401k_pretax",
            "institution_id": "guideline",
            "name": "Guideline 401(k) (Pre-Tax)",
            "account_type": "401k",
            "tax_bucket": "tax_deferred",
            "currency": "USD",
            "balance_local": 25000.0,
        }
    )
    repo.upsert_account(
        {
            "id": "guideline_401k_roth",
            "institution_id": "guideline",
            "name": "Guideline 401(k) (Roth)",
            "account_type": "401k",
            "tax_bucket": "tax_free",
            "currency": "USD",
            "balance_local": 75000.0,
        }
    )
    profile = UserProfile()
    plan = simulate_tax_plan(repo, profile)
    assert plan["roth_conversion_plan"]["tax_deferred_balance_usd"] == 25000.0

    # Default 'taxable' tax_bucket on a 401k must still count toward tax_deferred_balance_usd
    repo.upsert_account(
        {
            "id": "legacy_default_401k",
            "institution_id": "guideline",
            "name": "Legacy 401(k)",
            "account_type": "401k",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 10000.0,
        }
    )
    plan2 = simulate_tax_plan(repo, profile)
    assert plan2["roth_conversion_plan"]["tax_deferred_balance_usd"] == 35000.0


def test_guideline_pr42_review_regressions(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    # 1. Rollover distribution, negative contribution correction, fee refund, and content-based fallback ID
    tx_csv = tmp_path / "tx_edge.csv"
    tx_csv.write_text(
        "Requested date,Fulfilled date,Transaction type,Pre-tax,Roth,Employer,Total,Transaction Id\n"
        '"Dec 1, 2026","Dec 1, 2026",Rollover distribution,-25000.00,0.00,0.00,-25000.00,TXN-ROLL-1\n'
        '"Dec 2, 2026","Dec 2, 2026",Payroll contribution,-500.00,0.00,0.00,-500.00,TXN-CORR-1\n'
        '"Dec 3, 2026","Dec 3, 2026",Fee refund,15.00,0.00,0.00,15.00,TXN-FREF-1\n'
        '"Dec 4, 2026","Dec 4, 2026",Dividend,12.34,0.00,0.00,12.34,\n',
        encoding="utf-8",
    )
    res_tx = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(tx_csv), "filename": tx_csv.name, "mime_type": ".csv"}],
    )
    assert res_tx["parsed"] == 1
    by_ext = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert by_ext["guideline:TXN-ROLL-1:pretax"]["tx_type"] == "withdrawal"
    assert by_ext["guideline:TXN-ROLL-1:pretax"]["amount_local"] == -25000.00
    assert by_ext["guideline:TXN-CORR-1:pretax"]["tx_type"] == "deposit"
    assert by_ext["guideline:TXN-CORR-1:pretax"]["amount_local"] == -500.00
    assert by_ext["guideline:TXN-FREF-1:pretax"]["tx_type"] == "fee"
    assert by_ext["guideline:TXN-FREF-1:pretax"]["amount_local"] == 15.00

    # Re-ingest same blank-ID row at a different row index -> must not duplicate
    tx_csv_reordered = tmp_path / "tx_edge_reordered.csv"
    tx_csv_reordered.write_text(
        "Requested date,Fulfilled date,Transaction type,Pre-tax,Roth,Employer,Total,Transaction Id\n"
        '"Dec 4, 2026","Dec 4, 2026",Dividend,12.34,0.00,0.00,12.34,\n',
        encoding="utf-8",
    )
    ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(tx_csv_reordered), "filename": tx_csv_reordered.name, "mime_type": ".csv"}],
    )
    div_rows = [t for t in repo.list_transactions() if t["tx_type"] == "dividend"]
    assert len(div_rows) == 1

    # 2. After-tax CSV row and divergent-total PDF route to needs_review (return None)
    after_tax_csv = tmp_path / "after_tax.csv"
    after_tax_csv.write_text(
        "Requested date,Fulfilled date,Transaction type,Pre-tax,Roth,After-tax,Employer,Total,Transaction Id\n"
        '"Dec 1, 2026","Dec 1, 2026",Payroll contribution,0.00,0.00,1000.00,0.00,1000.00,TXN-AT-1\n',
        encoding="utf-8",
    )
    with repo.connect() as conn:
        assert parse_guideline_csv(after_tax_csv, repo, document_id=10, fx_usd_per_eur=1.10, conn=conn) is None

    divergent_pdf_text = SAMPLE_GUIDELINE_PDF_TEXT.replace("Total Balance $100,000.00", "Total Balance $125,000.00")
    assert parse_guideline_statement_text(divergent_pdf_text) is None

    # 3. Fully sold fund (`-` in END column) is skipped instead of recorded at START value
    sold_text = SAMPLE_GUIDELINE_PDF_TEXT.replace(
        "VFIAX\n$38,000.00 $40,000.00\nVanguard 500 Index Fund Admiral - -$10.00 $100.00 $1,910.00\n58.000 shares 60.000 shares",
        "VFIAX\n$38,000.00 -\nVanguard 500 Index Fund Admiral - -$38,000.00 - -\n58.000 shares -",
    )
    parsed_sold = parse_guideline_statement_text(sold_text)
    assert parsed_sold is not None
    assert [h["ticker"] for h in parsed_sold["holdings"]] == ["VBTLX"]

    # 4. Zeroed-out bucket clears stale prior-quarter holdings, and CSV reactivation preserves balance_as_of
    class _FakePdf:
        def __init__(self, txt: str) -> None:
            self.pages = [SimpleNamespace(extract_text=lambda: txt)]

        def __enter__(self) -> _FakePdf:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    q1_pdf = tmp_path / "q1_both.pdf"
    q1_pdf.write_bytes(b"%PDF-1.4\n%q1\n")
    with patch("pdfplumber.open", return_value=_FakePdf(SAMPLE_GUIDELINE_PDF_TEXT)):
        ingest_document_manifest(
            repo,
            source="browser_download",
            manifest=[{"local_path": str(q1_pdf), "filename": q1_pdf.name, "mime_type": ".pdf"}],
        )

    # Deactivate and reactivate via CSV -> balance_as_of '2026-09-30' must be preserved
    with repo.connect() as conn:
        conn.execute("UPDATE accounts SET active = 0 WHERE institution_id = 'guideline'")
    csv_react = tmp_path / "tx_react.csv"
    csv_react.write_text(
        "Requested date,Fulfilled date,Transaction type,Pre-tax,Roth,Employer,Total,Transaction Id\n"
        '"Dec 5, 2026","Dec 5, 2026",Dividend,1.00,2.00,0.00,3.00,TXN-REACT-1\n',
        encoding="utf-8",
    )
    ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(csv_react), "filename": csv_react.name, "mime_type": ".csv"}],
    )
    accts_after_csv = {a["id"]: a for a in repo.list_accounts(active_only=False)}
    assert accts_after_csv["guideline_401k_pretax"]["balance_as_of"] == "2026-09-30"
    assert accts_after_csv["guideline_401k_roth"]["balance_as_of"] == "2026-09-30"

    # Now Q4 statement where Pre-tax rolled out to $0.00 and Roth is $100,000.00
    q4_zero_pretax_text = (
        SAMPLE_GUIDELINE_PDF_TEXT.replace("July 1, 2026", "October 1, 2026")
        .replace("September 30, 2026", "December 31, 2026")
        .replace("Pre-tax $10,000.00 $10,000.00 $10,000.00", "Pre-tax $0.00 $0.00 $0.00")
        .replace("Employer Pre-tax $15,000.00 $15,000.00 $15,000.00", "Employer Pre-tax $0.00 $0.00 $0.00")
        .replace("Roth $75,000.00 $75,000.00 $75,000.00", "Roth $100,000.00 $100,000.00 $100,000.00")
    )
    q4_pdf = tmp_path / "q4_zero_pretax.pdf"
    q4_pdf.write_bytes(b"%PDF-1.4\n%q4\n")
    with patch("pdfplumber.open", return_value=_FakePdf(q4_zero_pretax_text)):
        ingest_document_manifest(
            repo,
            source="browser_download",
            manifest=[{"local_path": str(q4_pdf), "filename": q4_pdf.name, "mime_type": ".pdf"}],
        )
    latest = repo.list_latest_holdings(primary_only=False)
    pretax_mv = sum(h["market_value_local"] for h in latest if h["account_id"] == "guideline_401k_pretax")
    roth_mv = sum(h["market_value_local"] for h in latest if h["account_id"] == "guideline_401k_roth")
    assert pretax_mv == 0.0
    assert roth_mv == 100000.00


@given(
    pretax=st.floats(min_value=0.0, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    roth=st.floats(min_value=0.0, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    mv=st.floats(min_value=0.01, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    qty=st.floats(min_value=0.001, max_value=50_000.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=100)
def test_hypothesis_guideline_proportional_split_reconciles_to_cent(
    pretax: float,
    roth: float,
    mv: float,
    qty: float,
) -> None:
    pt = round(pretax, 2)
    rt = round(roth, 2)
    total_b = round(pt + rt, 2)
    if total_b <= 0.0:
        return
    ratio = pt / total_b
    mv_r = round(mv, 2)
    qty_r = round(qty, 6)
    allocs = _split_holding_by_bucket(
        total_qty=qty_r,
        total_mv=mv_r,
        pretax_ratio=ratio,
        need_pretax=True,
        need_roth=True,
        pretax_acc_id="guideline_401k_pretax",
        roth_acc_id="guideline_401k_roth",
    )
    assert len(allocs) == 2
    (_pt_id, pt_qty, pt_mv), (_rt_id, rt_qty, rt_mv) = allocs

    assert math.isfinite(pt_mv) and math.isfinite(rt_mv)
    assert abs((pt_mv + rt_mv) - mv_r) <= 1e-9
    assert abs((pt_qty + rt_qty) - qty_r) <= 1e-6


@given(
    raw_type=st.sampled_from(["Dividend", "Payroll contribution", "Account Fee", "Rebalance", "Distribution"]),
    amt=st.floats(min_value=-100_000.0, max_value=100_000.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=60)
def test_hypothesis_guideline_tx_mapping_never_produces_negative_zero(raw_type: str, amt: float) -> None:
    tx_type, _cat, signed_amt, _internal = _map_guideline_tx_type(raw_type, amt)
    assert tx_type in {"dividend", "deposit", "fee", "transfer", "withdrawal", "other"}
    assert math.isfinite(signed_amt)
    assert str(signed_amt) != "-0.0"
    if tx_type in {"fee", "withdrawal"}:
        assert signed_amt <= 0.0
    elif tx_type == "deposit":
        # Contribution/rollover-in rows preserve the CSV's own sign (allowing negative corrections)
        assert signed_amt == (0.0 if abs(amt) < 1e-9 else amt)
    assert _clean_guideline_number("'-0.00") == 0.0
    assert str(_clean_guideline_number("'-0.00")) != "-0.0"
