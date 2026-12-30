"""Offline tests for Phase 5: AppFolio/Propertyware PDF parsers, Real Estate, Accumulation, and Drawdown.

All tests run strictly offline using anonymized synthetic fixtures and deterministic seeds.
Covers Golden Vector #5 (`design/06`), Primary Residence exclusion, mortgage amortization &
negative-amortization guard, Working-Years Accumulation, and Seeded Monte Carlo Drawdown
with rental mortgage payoff step-ups, IRS age-73 RMDs, strategies, FX stress, and historical stress.
"""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import pytest

from factories import build_minimal_pdf

from financial_planner.connectors.statement_parsers import appfolio_pdf, mortgage_tax_pdf
from financial_planner.connectors.statement_parsers.appfolio_pdf import (
    parse_appfolio_owner_pdf,
    parse_appfolio_owner_text,
)
from financial_planner.connectors.statement_parsers.propertyware_pdf import (
    parse_propertyware_owner_pdf,
    parse_propertyware_owner_text,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import DEMO_FX_USD_PER_EUR, seed_demo_data
from financial_planner.engines.accumulation import simulate_working_years_plan
from financial_planner.engines.drawdown import simulate_retirement_drawdown
from financial_planner.engines.real_estate import (
    compute_amortization_schedule,
    get_real_estate_summary,
)
from financial_planner.profile import UserProfile


# ── Golden Vector #5: AppFolio & Propertyware PDF Parsers ──────────────────


def test_golden_vector_5_appfolio_and_propertyware_checksum_and_pdf_upsert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = LedgerRepository(tmp_path / "re_pdf.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")
    repo.upsert_property(
        {
            "id": "demo_us_rental_1",
            "name": "Demo Sunbelt Single-Family Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 285000.0,
            "property_manager": "appfolio",
        }
    )

    # 1. Golden Vector #5 balanced AppFolio PDF (500 + 2000 - 200 - 150 - 1650 = 500 -> checksum_verified=True)
    appfolio_path = tmp_path / "2026-05_AppFolio_Owner_Statement.pdf"
    appfolio_path.write_bytes(
        build_minimal_pdf(
            [
                "AppFolio Property Manager - Owner Statement",
                "Statement Period: 2026-05",
                "Property: Demo Sunbelt Single-Family Rental Acct # 99887766",
                "Beginning Reserve: $500.00",
                "Gross Rent: $2,000.00",
                "Management Fee: $200.00",
                "Repairs & Maintenance: $150.00",
                "Owner Draw: $1,650.00",
                "Ending Reserve: $500.00",
            ]
        )
    )
    doc_id = repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "DEMO_APPFOLIO_202605",
            "source_url": "https://drive.google.com/file/d/DEMO_APPFOLIO_202605/view",
            "filename": appfolio_path.name,
            "mime_type": "application/pdf",
            "file_hash_sha256": "1" * 64,
            "status": "parsed",
        }
    )
    with repo.connect() as conn:
        parsed_ok = parse_appfolio_owner_pdf(appfolio_path, repo, document_id=doc_id, conn=conn)
    assert parsed_ok is not None
    assert parsed_ok[0] == "appfolio_pdf"
    summary_ok = parsed_ok[1]
    assert summary_ok["month"] == "2026-05"
    assert summary_ok["property_name"] == "Demo Sunbelt Single-Family Rental"
    assert "99887766" not in str(summary_ok)
    assert summary_ok["gross_rent"] == pytest.approx(2000.0)
    assert summary_ok["management_fee"] == pytest.approx(200.0)
    assert summary_ok["repairs_maintenance"] == pytest.approx(150.0)
    assert summary_ok["owner_draw"] == pytest.approx(1650.0)
    assert summary_ok["checksum_verified"] is True
    assert summary_ok["checksum_discrepancy"] == pytest.approx(0.0)
    assert summary_ok["warnings"] == []
    assert summary_ok["persisted_to_cashflows"] is True
    assert summary_ok["property_id"] == "demo_us_rental_1"

    # 2. Golden Vector #5 mismatch ($10 off -> checksum_verified=False + warning!)
    mismatch_text = """
    AppFolio Owner Statement
    Period: May 2026
    Property: Demo Sunbelt Single-Family Rental
    Beginning Reserve: $500.00
    Gross Rent: $2,000.00
    Management Fee: $200.00
    Repairs & Maintenance: $150.00
    Owner Draw: $1,650.00
    Ending Reserve: $490.00
    """
    parsed_bad = parse_appfolio_owner_text(mismatch_text, filename="2026-05_bad.pdf")
    assert parsed_bad is not None
    assert parsed_bad[1]["checksum_verified"] is False
    assert parsed_bad[1]["checksum_discrepancy"] == pytest.approx(10.0)
    assert any("mismatch" in w.lower() for w in parsed_bad[1]["warnings"])

    # 3. Propertyware Owner Statement Detail real PDF via pdfplumber
    pw_path = tmp_path / "2026-04_Propertyware_Statement.pdf"
    pw_path.write_bytes(
        build_minimal_pdf(
            [
                "Propertyware Owner Statement Detail",
                "Statement Period: 04/01/2026 - 04/30/2026",
                "Portfolio: Demo Sunbelt Single-Family Rental",
                "Beginning Cash Balance: $500.00",
                "Rental Income: $2,150.00",
                "Property Management Fee: $172.00",
                "Repairs & Maintenance: $120.00",
                "Taxes, Insurance, HOA: $475.00",
                "Debt Service: $1,080.00",
                "Owner Distribution: $303.00",
                "Ending Cash Balance: $500.00",
            ]
        )
    )
    doc_id_pw = repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "DEMO_PW_202604",
            "source_url": "https://drive.google.com/file/d/DEMO_PW_202604/view",
            "filename": pw_path.name,
            "mime_type": "application/pdf",
            "file_hash_sha256": "2" * 64,
            "status": "parsed",
        }
    )
    with repo.connect() as conn:
        parsed_pw = parse_propertyware_owner_pdf(pw_path, repo, document_id=doc_id_pw, conn=conn)
    assert parsed_pw is not None
    assert parsed_pw[0] == "propertyware_pdf"
    assert parsed_pw[1]["month"] == "2026-04"
    assert parsed_pw[1]["checksum_verified"] is True
    assert parsed_pw[1]["persisted_to_cashflows"] is True

    # AppFolio skips Propertyware (incl. Portfolio Balance Summary) and never matches 'Current:' as 'Rent' (B1, S1)
    pw_summary_text = "Owner Statement\nPortfolio Balance Summary\nPeriod: 2026-04\nGross Rent: $2,000.00"
    assert parse_appfolio_owner_text(pw_summary_text) is None
    assert parse_propertyware_owner_text(pw_summary_text) is not None
    assert parse_propertyware_owner_text("Random unrelated memo without markers") is None

    current_rent_text = (
        "AppFolio Owner Statement\nPeriod: 2026-05\n"
        "Current: $0.00\nGross Rent: $2,000.00\nOwner Draw: $2,000.00\n"
    )
    parsed_cr = parse_appfolio_owner_text(current_rent_text)
    assert parsed_cr is not None
    assert parsed_cr[1]["gross_rent"] == pytest.approx(2000.0)

    # S2: Primary residence excluded from rental auto-matching + short substring blocked + warning on unmatched property
    repo.upsert_property(
        {
            "id": "prim_home",
            "name": "Coastal Home Residence",
            "property_role": "primary_residence",
            "country": "US",
            "currency": "USD",
            "estimated_value": 500000.0,
        }
    )
    unmatched_pdf = tmp_path / "2026-05_Unmatched.pdf"
    unmatched_pdf.write_bytes(
        build_minimal_pdf(
            [
                "AppFolio Owner Statement",
                "Statement Period: 2026-05",
                "Property: Coastal Home Residence",
                "Gross Rent: $1,500.00",
                "Owner Draw: $1,500.00",
            ]
        )
    )
    with repo.connect() as conn:
        res_unm = parse_appfolio_owner_pdf(unmatched_pdf, repo, document_id=doc_id, conn=conn)
    assert res_unm is not None
    assert res_unm[1]["property_id"] is None
    assert res_unm[1]["persisted_to_cashflows"] is False
    assert any("unmatched rental property" in w.lower() for w in res_unm[1]["warnings"])

    # 4. Corrupt and oversized PDFs return None cleanly
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.4\ncorrupt\x00bytes")
    with repo.connect() as conn:
        assert parse_appfolio_owner_pdf(corrupt, repo, document_id=doc_id, conn=conn) is None
        monkeypatch.setattr(appfolio_pdf, "MAX_PDF_BYTES", 50)
        assert parse_appfolio_owner_pdf(appfolio_path, repo, document_id=doc_id, conn=conn) is None
        monkeypatch.setattr(mortgage_tax_pdf, "MAX_PDF_BYTES", 50)


def test_appfolio_cash_summary_and_transactions_ledger_layouts() -> None:
    """AppFolio Property Cash Summary + Transactions ledger handles multi-receipt rent, wrapped rows, and date ranges."""
    # 1. Modern AppFolio layout: Property Cash Summary + split Rent Income receipts + wrapped expense rows
    modern_text = """
    Demo PM Group LLC
    Owner Statement
    Nov 10, 2026 - Dec 09, 2026
    789 Demo Pine St, Unit 101, Austin, TX 78701
    Property Cash Summary
    Beginning Balance 0.00
    Cash In 1,800.00
    Cash Out -274.00
    Owner Disbursements -1,526.00
    Ending Cash Balance 0.00
    Transactions
    Date Payee / Payer Type Reference Description Cash In Cash Out Balance
    Beginning Cash Balance as of 11/10/2026 0.00
    Demo HVAC Services CFDE- HVAC (Heat, Ventilation, Air) - System
    11/21/2026 eCheck 100.00 -100.00
    LLC DB50 Tune-Up
    11/21/2026 Demo Dispatch eCheck 1ADB-4D00 Dispatch - Supervisor - Tune-up 30.00 -130.00
    12/01/2026 Tenant A Receipt Rent Income 600.00 470.00
    12/01/2026 Tenant A Receipt Rent Income 600.00 1,070.00
    12/01/2026 Tenant A Receipt Rent Income 600.00 1,670.00
    Demo PM Group Management fees - Management fees for 12/
    12/09/2026 Check 50441 144.00 1,526.00
    LLC 2026
    12/09/2026 Demo Owner eCheck 2FA9-D0F7 Owner Distribution - Owner payment 1,526.00 0.00
    Ending Cash Balance 0.00
    """
    parsed_modern = parse_appfolio_owner_text(modern_text, filename="Owner_Packet.pdf", parser_hint="appfolio_pdf")
    assert parsed_modern is not None
    s = parsed_modern[1]
    assert s["month"] == "2026-12"
    assert s["beginning_reserve"] == pytest.approx(0.0)
    assert s["gross_rent"] == pytest.approx(1800.0)
    assert s["management_fee"] == pytest.approx(144.0)
    assert s["repairs_maintenance"] == pytest.approx(130.0)
    assert s["owner_draw"] == pytest.approx(1526.0)
    assert s["ending_reserve"] == pytest.approx(0.0)
    assert s["checksum_verified"] is True

    # 2. Legacy AppFolio layout: no Cash In/Out summary, wrapped Beginning Cash Balance date, day-first Period range
    legacy_text = """
    Demo PM Group LLC
    Period:12 Jul 2020-14 Aug 2020
    Owner Statement
    Properties: 789 Demo Pine St, Unit 101
    Date Payee / Payer Type Reference Description Income Expense Balance
    Beginning Cash Balance as of 07/12/
    1,200.00
    2020
    07/12/2020 Demo PM Group Check 45115 Management fees - Management fees for 07/2020 96.00 1,104.00
    07/12/2020 Demo Owner eCheck C900-8E0C Owner Distribution - Owner payment 1,104.00 0.00
    08/01/2020 Tenant A Receipt Rent Income 1,200.00 1,200.00
    08/14/2020 Demo PM Group Check 45283 Management fees - Management fees for 08/2020 96.00 1,104.00
    08/14/2020 Demo Owner eCheck 4E1D-F0AE Owner Distribution - Owner payment 1,104.00 0.00
    Ending Cash Balance 0.00
    """
    parsed_legacy = parse_appfolio_owner_text(legacy_text, filename="Jul_12_2020_to_Aug_14_2020.pdf", parser_hint="appfolio_pdf")
    assert parsed_legacy is not None
    sl = parsed_legacy[1]
    assert sl["month"] == "2020-08"
    assert sl["beginning_reserve"] == pytest.approx(1200.0)
    assert sl["gross_rent"] == pytest.approx(1200.0)
    assert sl["management_fee"] == pytest.approx(192.0)
    assert sl["owner_draw"] == pytest.approx(2208.0)
    assert sl["ending_reserve"] == pytest.approx(0.0)
    assert sl["checksum_verified"] is True

    # 3. Mismatched Property Cash Summary flags checksum_verified=False
    bad_summary_text = modern_text.replace("Ending Cash Balance 0.00", "Ending Cash Balance 50.00")
    parsed_bad = parse_appfolio_owner_text(bad_summary_text, filename="bad_summary.pdf", parser_hint="appfolio_pdf")
    assert parsed_bad is not None
    assert parsed_bad[1]["checksum_verified"] is False
    assert parsed_bad[1]["checksum_discrepancy"] == pytest.approx(-50.0)

    # 4. Parenthesized accounting negatives in Property Cash Summary + Owner Contribution in Transactions
    paren_text = """
    Demo PM Group LLC
    Owner Statement
    Nov 10, 2026 - Dec 09, 2026
    789 Demo Pine St, Unit 101, Austin, TX 78701
    Property Cash Summary
    Beginning Balance 0.00
    Cash In 2,300.00
    Cash Out ($274.00)
    Owner Disbursements (1,526.00)
    Ending Cash Balance 500.00
    Transactions
    Date Payee / Payer Type Reference Description Cash In Cash Out Balance
    Beginning Cash Balance as of 11/10/2026 0.00
    11/15/2026 Demo Owner eCheck 1111 Owner Contribution 500.00 500.00
    12/01/2026 Tenant A Receipt Rent Income 1,800.00 2,300.00
    12/09/2026 Demo PM Group Check 50441 Management fees 144.00 2,156.00
    12/09/2026 Demo Vendor Check 50442 Repairs 130.00 2,026.00
    12/09/2026 Demo Owner eCheck 2FA9 Owner Distribution 1,526.00 500.00
    Ending Cash Balance 500.00
    """
    parsed_paren = parse_appfolio_owner_text(paren_text, filename="paren.pdf", parser_hint="appfolio_pdf")
    assert parsed_paren is not None
    sp = parsed_paren[1]
    assert sp["owner_contribution"] == pytest.approx(500.0)
    assert sp["gross_rent"] == pytest.approx(1800.0)
    assert sp["management_fee"] == pytest.approx(144.0)
    assert sp["repairs_maintenance"] == pytest.approx(130.0)
    assert sp["owner_draw"] == pytest.approx(1526.0)
    assert sp["checksum_verified"] is True

    # 5. Propertyware detail-line isolation + body date-range non-hijacking
    pw_with_tx = (
        "Propertyware Owner Statement Detail\n"
        "Period: May 2026\n"
        "Portfolio: Demo Sunbelt Single-Family Rental\n"
        "Beginning Cash Balance: $500.00\n"
        "Rental Income: $2,150.00\n"
        "Vacancy Loss: $100.00\n"
        "Property Management Fee: $172.00\n"
        "Debt Service: $1,080.00\n"
        "Owner Distribution: $798.00\n"
        "Ending Cash Balance: $500.00\n"
        + ("Note: prior lease term\n" * 80)
        + "01/01/2025 - 12/31/2025 historical note 100.00 500.00\n"
    )
    parsed_pw_iso = parse_propertyware_owner_text(pw_with_tx, filename="pw_iso.pdf")
    assert parsed_pw_iso is not None
    assert parsed_pw_iso[1]["month"] == "2026-05"
    assert parsed_pw_iso[1]["vacancy_loss"] == pytest.approx(100.0)
    assert parsed_pw_iso[1]["debt_service"] == pytest.approx(1080.0)
    assert parsed_pw_iso[1]["checksum_verified"] is True


def test_appfolio_ledger_parser_review_regressions() -> None:
    """AppFolio ledger parser: summary-line fallback, wrapped balances, signs, categories, wraps, and month guards."""
    # 1. Summary-line statement with a stray date-led line (no money) keeps its summary values incl. debt service,
    #    and a colon-less `Owner Disbursements` line never opts into the ledger path on its own.
    summary_line_text = (
        "Owner Statement\n"
        "Period: May 2026\n"
        "Beginning Cash Balance: $500.00\n"
        "12/05/2026 10:32 AM\n"
        "Total Income: $2,150.00\n"
        "Debt Service: $1,080.00\n"
        "Owner Disbursements 1,070.00\n"
        "Ending Cash Balance: $500.00\n"
    )
    parsed_sl = parse_appfolio_owner_text(summary_line_text, filename="summary.pdf", parser_hint="appfolio_pdf")
    assert parsed_sl is not None
    s1 = parsed_sl[1]
    assert s1["gross_rent"] == pytest.approx(2150.0)
    assert s1["debt_service"] == pytest.approx(1080.0)
    assert s1["owner_draw"] == pytest.approx(1070.0)
    assert s1["checksum_verified"] is True

    # 2. Wrapped `Beginning Cash Balance as of` never captures the year as the balance (amount or year on next line).
    for begin_block in ("as of 11/10/2026\n1,200.00", "as of 11/10/\n2026\n1,200.00"):
        wrapped_text = (
            "Owner Statement\n"
            "Nov 10, 2026 - Dec 09, 2026\n"
            "Date Payee / Payer Type Reference Description Income Expense Balance\n"
            f"Beginning Cash Balance {begin_block}\n"
            "12/01/2026 Tenant A Receipt Rent Income 1,200.00 2,400.00\n"
            "12/09/2026 Demo Owner eCheck 2FA9 Owner Distribution - Owner payment 2,400.00 0.00\n"
            "Ending Cash Balance 0.00\n"
        )
        parsed_w = parse_appfolio_owner_text(wrapped_text, filename="wrapped.pdf", parser_hint="appfolio_pdf")
        assert parsed_w is not None
        assert parsed_w[1]["beginning_reserve"] == pytest.approx(1200.0)
        assert parsed_w[1]["gross_rent"] == pytest.approx(1200.0)
        assert parsed_w[1]["checksum_verified"] is True

    # 3. Parenthesized negative running balance in a ledger row is an outflow, not rent.
    paren_bal_text = (
        "Owner Statement\n"
        "Nov 10, 2026 - Dec 09, 2026\n"
        "Date Payee / Payer Type Reference Description Cash In Cash Out Balance\n"
        "Beginning Cash Balance as of 11/10/2026 0.00\n"
        "11/21/2026 Demo HVAC eCheck 1ADB HVAC repair 100.00 (100.00)\n"
        "12/01/2026 Tenant A Receipt Rent Income 1,800.00 1,700.00\n"
        "12/09/2026 Demo Owner eCheck 2FA9 Owner Distribution 1,700.00 0.00\n"
        "Ending Cash Balance 0.00\n"
    )
    parsed_pb = parse_appfolio_owner_text(paren_bal_text, filename="paren_bal.pdf", parser_hint="appfolio_pdf")
    assert parsed_pb is not None
    assert parsed_pb[1]["gross_rent"] == pytest.approx(1800.0)
    assert parsed_pb[1]["repairs_maintenance"] == pytest.approx(100.0)
    assert parsed_pb[1]["checksum_verified"] is True

    # 4. Mortgage -> debt service, deposit excluded from rent, refunds offset expenses, word-bounded keywords.
    mixed_text = (
        "Owner Statement\n"
        "Nov 10, 2026 - Dec 09, 2026\n"
        "Date Payee / Payer Type Reference Description Cash In Cash Out Balance\n"
        "Beginning Cash Balance as of 11/10/2026 0.00\n"
        "12/01/2026 Tenant A Receipt Rent Income 1,800.00 1,800.00\n"
        "12/01/2026 Tenant B Receipt Security Deposit 1,500.00 3,300.00\n"
        "12/03/2026 Hoang Plumbing LLC Check 50443 Repairs - leak 220.00 3,080.00\n"
        "12/04/2026 Austin Energy Electric Service Check 50444 Utility bill 90.00 2,990.00\n"
        "12/04/2026 Block Supply Co Check 50445 Window blinds 40.00 2,950.00\n"
        "12/05/2026 Demo Bank Check 50450 Mortgage Payment 1,080.00 1,870.00\n"
        "12/06/2026 Demo HVAC Receipt Vendor refund - HVAC repair 20.00 1,890.00\n"
        "12/09/2026 Demo Owner eCheck 2FA9 Owner Distribution - Owner payment 390.00 1,500.00\n"
        "Ending Cash Balance 1,500.00\n"
    )
    parsed_mx = parse_appfolio_owner_text(mixed_text, filename="mixed.pdf", parser_hint="appfolio_pdf")
    assert parsed_mx is not None
    mx = parsed_mx[1]
    assert mx["gross_rent"] == pytest.approx(1800.0)
    assert mx["owner_contribution"] == pytest.approx(1500.0)
    assert mx["repairs_maintenance"] == pytest.approx(200.0)
    assert mx["taxes_insurance_hoa"] == pytest.approx(0.0)
    assert mx["utilities_other"] == pytest.approx(130.0)
    assert mx["debt_service"] == pytest.approx(1080.0)
    assert mx["owner_draw"] == pytest.approx(390.0)
    assert mx["noi"] == pytest.approx(1470.0)
    assert mx["checksum_verified"] is True
    assert any("security deposit" in w for w in mx["warnings"])

    # 5. Summary mismatches are reported instead of silently plugged; summary-only totals are never "verified".
    summary_block = (
        "Owner Statement\n"
        "Nov 10, 2026 - Dec 09, 2026\n"
        "Property Cash Summary\n"
        "Beginning Balance 0.00\n"
        "Cash In 1,800.00\n"
        "Cash Out -274.00\n"
        "Owner Disbursements -1,526.00\n"
        "Ending Cash Balance 0.00\n"
    )
    dropped_row_text = summary_block + (
        "Transactions\n"
        "Date Payee / Payer Type Reference Description Cash In Cash Out Balance\n"
        "Beginning Cash Balance as of 11/10/2026 0.00\n"
        "12/01/2026 Tenant A Receipt Rent Income 1,800.00 1,800.00\n"
        "12/05/2026 Demo Vendor Check 50442 Repairs\n"
        "12/09/2026 Demo PM Group Check 50441 Management fees 144.00 1,526.00\n"
        "12/09/2026 Demo Owner eCheck 2FA9 Owner Distribution 1,526.00 0.00\n"
        "Ending Cash Balance 0.00\n"
    )
    parsed_dr = parse_appfolio_owner_text(dropped_row_text, filename="dropped.pdf", parser_hint="appfolio_pdf")
    assert parsed_dr is not None
    assert parsed_dr[1]["utilities_other"] == pytest.approx(0.0)
    assert parsed_dr[1]["checksum_verified"] is False
    assert any("Cash Out" in w for w in parsed_dr[1]["warnings"])

    parsed_so = parse_appfolio_owner_text(summary_block, filename="summary_only.pdf", parser_hint="appfolio_pdf")
    assert parsed_so is not None
    assert parsed_so[1]["gross_rent"] == pytest.approx(1800.0)
    assert parsed_so[1]["owner_draw"] == pytest.approx(1526.0)
    assert parsed_so[1]["checksum_verified"] is False
    assert any("no Transactions rows" in w for w in parsed_so[1]["warnings"])

    # 6. A row that wraps only below keeps its own tail; the next row is not misclassified.
    below_wrap_text = (
        "Owner Statement\n"
        "Nov 10, 2026 - Dec 09, 2026\n"
        "Date Payee / Payer Type Reference Description Cash In Cash Out Balance\n"
        "Beginning Cash Balance as of 11/10/2026 1,800.00\n"
        "12/09/2026 Demo PM Group Check 50441 Management fees - 144.00 1,656.00\n"
        "Management fees for 12/2026\n"
        "12/09/2026 Demo Vendor Check 50442 Repairs 130.00 1,526.00\n"
        "12/09/2026 Demo Owner eCheck 2FA9 Owner Distribution 1,526.00 0.00\n"
        "Ending Cash Balance 0.00\n"
    )
    parsed_bw = parse_appfolio_owner_text(below_wrap_text, filename="below_wrap.pdf", parser_hint="appfolio_pdf")
    assert parsed_bw is not None
    assert parsed_bw[1]["management_fee"] == pytest.approx(144.0)
    assert parsed_bw[1]["repairs_maintenance"] == pytest.approx(130.0)

    # 7. In-body or standalone unlabeled date ranges never outrank a labeled statement period.
    month_text = (
        "Owner Statement\n"
        "Statement Period: 11/30/2026\n"
        "Prepaid rent 01/01/2027 - 01/31/2027 1,200.00\n"
    )
    assert appfolio_pdf._extract_statement_month(month_text, "stmt.pdf") == "2026-11"

    standalone_range_text = (
        "Owner Statement\n"
        "Period: May 2026\n"
        "01/01/2027 - 12/31/2027\n"
    )
    assert appfolio_pdf._extract_statement_month(standalone_range_text, "stmt.pdf") == "2026-05"


# ── Real Estate Amortization & Primary Residence Separation Tests ──────────


def test_mortgage_amortization_exact_zero_apr_and_negative_amort_guard() -> None:
    # Standard 6% APR, $100,000 balance, $1,000/mo P&I -> ~139 months exact
    res = compute_amortization_schedule(100000.0, 6.0, 1000.0, start_date="2026-01-01")
    assert res["amortizing"] is True
    assert res["months_remaining"] == 139
    assert res["projected_payoff_date"] == "2037-08-01"
    assert res["schedule"][0]["interest"] == pytest.approx(500.0)
    assert res["schedule"][0]["principal"] == pytest.approx(500.0)
    assert res["schedule"][-1]["ending_balance"] == pytest.approx(0.0)

    # 0% APR -> exact 10 months for $10,000 at $1,000/mo
    zero = compute_amortization_schedule(10000.0, 0.0, 1000.0, start_date="2026-01-01")
    assert zero["amortizing"] is True
    assert zero["months_remaining"] == 10
    assert zero["total_interest_remaining"] == pytest.approx(0.0)

    # Negative amortization guard: $100,000 at 6% APR has $500/mo interest; $450/mo P&I never amortizes!
    neg = compute_amortization_schedule(100000.0, 6.0, 450.0, start_date="2026-01-01")
    assert neg["amortizing"] is False
    assert neg["projected_payoff_date"] is None
    assert neg["months_remaining"] is None
    assert "negative amortization" in (neg["warning"] or "").lower()


def test_real_estate_summary_excludes_primary_residence_from_rental_noi(tmp_path: Path) -> None:
    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "re_summary.db")
    seed_demo_data(repo, UserProfile(), reference_date=ref_date)

    res = get_real_estate_summary(repo, currency="USD")
    assert res["fx_usd_per_eur"] == pytest.approx(DEMO_FX_USD_PER_EUR)
    assert res["summary"]["primary_residence_count"] == 1
    assert res["summary"]["rental_count"] == 2

    # Primary residence MUST be strictly separated and excluded from rental NOI
    primary = res["primary_residences"][0]
    assert primary["id"] == "demo_primary_home"
    assert primary["excluded_from_rental_noi"] is True
    assert primary["equity_usd"] == pytest.approx((420000.0 - 165000.0) * DEMO_FX_USD_PER_EUR, abs=0.1)
    assert primary["mortgages"][0]["projected_payoff_date"] is not None

    # Rental properties: managed (observed_statements + Drive PDF provenance) vs self-managed (estimated_targets)
    rentals_by_id = {r["id"]: r for r in res["rentals"]}
    us_rental = rentals_by_id["demo_us_rental_1"]
    assert us_rental["cashflow_basis"] == "observed_statements"
    assert us_rental["months_observed"] == 3
    # Demo AppFolio month: rent 2150 - mgmt 172 - repairs 120 - tax/ins/hoa 475 = 1383/mo -> 16596/yr NOI
    assert us_rental["annual_noi_usd"] == pytest.approx(1383.0 * 12.0)
    assert us_rental["annual_debt_service_usd"] == pytest.approx(1080.0 * 12.0)
    assert us_rental["annual_net_cashflow_usd"] == pytest.approx((1383.0 - 1080.0) * 12.0)
    assert us_rental["cap_rate_pct"] == pytest.approx(16596.0 / 285000.0 * 100.0, abs=0.05)
    assert us_rental["dscr"] == pytest.approx(1383.0 / 1080.0, abs=0.02)
    assert us_rental["recent_statements"][0]["repairs"] == pytest.approx(120.0)
    assert us_rental["recent_statements"][0]["checksum_verified"] is True
    assert us_rental["recent_statements"][0]["source_url"] == "https://drive.google.com/file/d/DEMO_DRIVE_FILE_001/view"

    eu_rental = rentals_by_id["demo_eu_rental_1"]
    assert eu_rental["cashflow_basis"] == "estimated_targets"
    # Summary rental NOI equals strictly sum of rental NOIs (never includes primary residence!)
    assert res["summary"]["rental_annual_noi_usd"] == pytest.approx(
        us_rental["annual_noi_usd"] + eu_rental["annual_noi_usd"], abs=0.05
    )

    with pytest.raises(ValueError, match="Unsupported currency"):
        get_real_estate_summary(repo, currency="CAD")


# ── Working-Years Accumulation Tests ───────────────────────────────────────


def test_working_years_accumulation_waterfall_mortgage_vs_invest_and_rsu_diversification(tmp_path: Path) -> None:
    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "accum.db")
    profile = UserProfile()
    seed_demo_data(repo, profile, reference_date=ref_date)

    plan = simulate_working_years_plan(
        repo,
        profile,
        monthly_surplus_usd=4500.0,
        horizon_years=10,
        extra_mortgage_usd=500.0,
        emergency_fund_months=6,
        swr_pct=4.0,
        target_single_stock_pct=10.0,
    )

    # Waterfall allocates exact 100% of monthly surplus
    wf_sum = sum(step["monthly_usd"] for step in plan["waterfall"])
    assert wf_sum == pytest.approx(4500.0)
    wf_by_step = {s["step"]: s for s in plan["waterfall"]}
    assert wf_by_step["extra_mortgage_paydown"]["monthly_usd"] == pytest.approx(500.0)

    # Mortgage vs. invest picks highest-APR mortgage (demo_mtg_us1 at 4.25% APR)
    mvi = plan["mortgage_vs_invest"]
    assert mvi["target_mortgage_id"] == "demo_mtg_us1"
    assert mvi["mortgage_apr_pct"] == pytest.approx(4.25)
    assert mvi["interest_saved_usd"] > 0.0
    assert mvi["months_shaved"] > 0
    assert mvi["projected_invest_value_usd"] > 500.0 * 120

    # Concentrated single stock ACME (~$118k > 10% of portfolio) produces multi-year read-only tranches
    div_tickers = {d["ticker"]: d for d in plan["diversification_schedule"]}
    assert "ACME" in div_tickers
    acme = div_tickers["ACME"]
    assert acme["current_weight_pct"] > 10.0
    assert len(acme["annual_tranches"]) >= 2
    assert sum(t["sell_usd"] for t in acme["annual_tranches"]) == pytest.approx(acme["excess_value_usd"], abs=1.0)
    assert all(t["est_ltcg_tax_usd"] >= 0.0 for t in acme["annual_tranches"])

    # FI & Coast-FI trajectory
    assert len(plan["trajectory"]) == 11  # years 0..10
    assert plan["trajectory"][-1]["projected_portfolio_usd"] > plan["trajectory"][0]["projected_portfolio_usd"]
    assert plan["summary"]["fi_target_usd"] > 0.0
    assert plan["summary"]["coast_fi_target_usd"] < plan["summary"]["fi_target_usd"]

    # Validation guards
    with pytest.raises(ValueError, match="monthly_surplus_usd"):
        simulate_working_years_plan(repo, profile, monthly_surplus_usd=-100.0)
    with pytest.raises(ValueError, match="horizon_years"):
        simulate_working_years_plan(repo, profile, monthly_surplus_usd=1000.0, horizon_years=0)
    with pytest.raises(ValueError, match="extra_mortgage_usd"):
        simulate_working_years_plan(repo, profile, monthly_surplus_usd=1000.0, extra_mortgage_usd=math.nan)


# ── Seeded Monte Carlo Retirement Drawdown Tests ───────────────────────────


def test_retirement_drawdown_reproducibility_mortgage_payoff_stepup_rmd_strategies_and_stress(tmp_path: Path) -> None:
    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "drawdown.db")
    profile = UserProfile()
    seed_demo_data(repo, profile, reference_date=ref_date)

    # 1. Seeded reproducibility (seed=42 produces bit-for-bit identical results!)
    sim1 = simulate_retirement_drawdown(
        repo,
        profile,
        retirement_age=50,
        life_expectancy=90,
        annual_spend_usd=45000.0,
        annual_spend_eur=36000.0,
        strategy="guardrails",
        runs=500,
        seed=42,
    )
    sim2 = simulate_retirement_drawdown(
        repo,
        profile,
        retirement_age=50,
        life_expectancy=90,
        annual_spend_usd=45000.0,
        annual_spend_eur=36000.0,
        strategy="guardrails",
        runs=500,
        seed=42,
    )
    assert sim1 == sim2
    assert 0.0 <= sim1["summary"]["success_probability_pct"] <= 100.0
    assert len(sim1["trajectories"]) == 41  # ages 50..90
    assert len(sim1["cashflow_bridge"]) == 41

    # 2. Rental mortgage payoff step-up verified directly in `cashflow_bridge`!
    rental_events = [e for e in sim1["summary"]["mortgage_payoff_events"] if e["property_role"] != "primary_residence"]
    assert len(rental_events) >= 1
    # Check an event occurring strictly inside retirement window (e.g. demo_us_rental_1 pays off ~2049)
    bridge_by_year = {row["year"]: row for row in sim1["cashflow_bridge"]}
    in_ret_rental_events = [e for e in rental_events if (e["payoff_year"] - 1) in bridge_by_year and e["payoff_year"] in bridge_by_year]
    assert len(in_ret_rental_events) >= 1
    ev = in_ret_rental_events[0]
    before_net = bridge_by_year[ev["payoff_year"] - 1]["rental_net_usd"]
    after_net = bridge_by_year[ev["payoff_year"]]["rental_net_usd"]
    assert after_net - before_net == pytest.approx(ev["annual_cashflow_stepup_usd"], abs=1.0)
    assert bridge_by_year[ev["payoff_year"]]["mortgage_payoff_note"] is not None

    # 3. IRS Uniform Lifetime Table RMD activates strictly at age 73
    bridge_by_age = {row["age"]: row for row in sim1["cashflow_bridge"]}
    assert bridge_by_age[72]["rmd_usd"] == 0.0
    assert bridge_by_age[73]["rmd_usd"] > 0.0

    # 4. All 3 withdrawal strategies (`fixed_real`, `guardrails`, `vpw`) work cleanly
    sim_fixed = simulate_retirement_drawdown(
        repo, profile, retirement_age=50, life_expectancy=90,
        annual_spend_usd=45000.0, annual_spend_eur=36000.0, strategy="fixed_real", runs=300, seed=42,
    )
    sim_vpw = simulate_retirement_drawdown(
        repo, profile, retirement_age=50, life_expectancy=90,
        annual_spend_usd=45000.0, annual_spend_eur=36000.0, strategy="vpw", runs=300, seed=42,
    )
    assert sim_fixed["inputs"]["strategy"] == "fixed_real"
    assert sim_vpw["inputs"]["strategy"] == "vpw"
    # VPW dynamically adapts spending to portfolio balance -> never hits 0% survival
    assert sim_vpw["summary"]["success_probability_pct"] >= sim_fixed["summary"]["success_probability_pct"]

    # 5. FX stress test scales EUR spending & EUR pensions accurately
    sim_fx_up = simulate_retirement_drawdown(
        repo, profile, retirement_age=50, life_expectancy=90,
        annual_spend_usd=45000.0, annual_spend_eur=36000.0, strategy="fixed_real", runs=300, seed=42, fx_stress_pct=15.0,
    )
    assert sim_fx_up["summary"]["fx_usd_per_eur_stressed"] == pytest.approx(DEMO_FX_USD_PER_EUR * 1.15, abs=1e-4)
    assert sim_fx_up["inputs"]["total_annual_spend_usd"] > sim_fixed["inputs"]["total_annual_spend_usd"]

    # 6. Historical sequence stress tests include all 4 canonical scenarios
    stress_years = {s["start_year"] for s in sim1["historical_stress"]}
    assert stress_years == {1966, 2000, 2008, 2022}

    # 7. Strict input validation guards
    with pytest.raises(ValueError, match="life_expectancy"):
        simulate_retirement_drawdown(repo, profile, retirement_age=65, life_expectancy=65)
    with pytest.raises(ValueError, match="runs"):
        simulate_retirement_drawdown(repo, profile, retirement_age=55, life_expectancy=90, runs=50)
    with pytest.raises(ValueError, match="fx_stress_pct"):
        simulate_retirement_drawdown(repo, profile, retirement_age=55, life_expectancy=90, fx_stress_pct=75.0)
    with pytest.raises(ValueError, match="Unsupported strategy"):
        simulate_retirement_drawdown(repo, profile, retirement_age=55, life_expectancy=90, strategy="invalid")  # type: ignore[arg-type]

    # S5 regression: omitting annual_spend / life_expectancy uses profile.planning_assumptions defaults
    sim_defaults = simulate_retirement_drawdown(repo, profile, runs=100, seed=42)
    assert sim_defaults["inputs"]["annual_spend"] == pytest.approx(profile.planning_assumptions.annual_spend)
    assert sim_defaults["inputs"]["annual_spend_currency"] == profile.planning_assumptions.annual_spend_currency
    assert sim_defaults["inputs"]["life_expectancy"] == profile.planning_assumptions.life_expectancy


def test_retirement_drawdown_safe_withdrawal_guide_roundtrip_and_vpw_rate(tmp_path: Path) -> None:
    """SWR guide tiers are monotonic, invariant to annual_spend, satisfy Apply round-trips across currencies/FX, and VPW reports Year-1 rate."""
    from financial_planner.engines.drawdown import _vpw_rate

    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "drawdown_swr.db")
    profile = UserProfile()
    seed_demo_data(repo, profile, reference_date=ref_date)

    # 1. Fixed Real & Guardrails target-success tiers: monotonic, annual_spend-invariant, and Apply round-trip verified
    for strat in ("fixed_real", "guardrails"):
        sim_a = simulate_retirement_drawdown(
            repo,
            profile,
            retirement_age=55,
            life_expectancy=92,
            annual_spend=60_000.0,
            annual_spend_currency="USD",
            strategy=strat,
            runs=400,
            seed=42,
        )
        sim_b = simulate_retirement_drawdown(
            repo,
            profile,
            retirement_age=55,
            life_expectancy=92,
            annual_spend=220_000.0,
            annual_spend_currency="USD",
            strategy=strat,
            runs=400,
            seed=42,
        )
        guide_a = sim_a["safe_withdrawal_guide"]
        guide_b = sim_b["safe_withdrawal_guide"]
        assert guide_a["mode"] == "target_success"
        assert guide_a["spend_currency"] == "USD"
        assert guide_a == guide_b  # Strictly invariant to current annual_spend

        tiers = guide_a["tiers"]
        assert [t["target_success_pct"] for t in tiers] == [95, 90, 85]
        assert all(t["achievable"] is True for t in tiers)
        spends = [float(t["safe_annual_spend_in_spend_ccy"]) for t in tiers]
        assert 0.0 < spends[0] <= spends[1] <= spends[2]

        # Apply round-trip invariant: re-running with each tier's exact whole-unit spend achieves >= target_success_pct
        for tier in tiers:
            applied = simulate_retirement_drawdown(
                repo,
                profile,
                retirement_age=55,
                life_expectancy=92,
                annual_spend=tier["safe_annual_spend_in_spend_ccy"],
                annual_spend_currency="USD",
                strategy=strat,
                runs=400,
                seed=42,
            )
            assert applied["summary"]["success_probability_pct"] >= tier["target_success_pct"]
            assert applied["summary"]["initial_withdrawal_rate_pct"] == pytest.approx(
                tier["safe_initial_withdrawal_rate_pct"], abs=0.02
            )
            assert applied["safe_withdrawal_guide"] == guide_a

    # Guardrails allows higher or equal 90% safe spend than rigid Fixed Real on the same scenarios
    fixed_90 = simulate_retirement_drawdown(
        repo, profile, retirement_age=55, life_expectancy=92, annual_spend=80_000.0,
        annual_spend_currency="USD", strategy="fixed_real", runs=400, seed=42,
    )["safe_withdrawal_guide"]["tiers"][1]["safe_annual_spend_usd"]
    guard_90 = simulate_retirement_drawdown(
        repo, profile, retirement_age=55, life_expectancy=92, annual_spend=80_000.0,
        annual_spend_currency="USD", strategy="guardrails", runs=400, seed=42,
    )["safe_withdrawal_guide"]["tiers"][1]["safe_annual_spend_usd"]
    assert guard_90 >= fixed_90

    # 2. Non-USD currency + FX stress (EUR +15% FX, JPY -10% FX) across both fixed_real & guardrails
    for strat in ("fixed_real", "guardrails"):
        for ccy, fx_stress in (("EUR", 15.0), ("JPY", -10.0)):
            sim_fx = simulate_retirement_drawdown(
                repo,
                profile,
                retirement_age=55,
                life_expectancy=92,
                annual_spend=70_000.0 if ccy == "EUR" else 10_000_000.0,
                annual_spend_currency=ccy,
                strategy=strat,
                runs=300,
                seed=42,
                fx_stress_pct=fx_stress,
            )
            fx_tiers = sim_fx["safe_withdrawal_guide"]["tiers"]
            assert sim_fx["safe_withdrawal_guide"]["spend_currency"] == ccy
            assert all(t["achievable"] is True for t in fx_tiers)
            fx_spends = [float(t["safe_annual_spend_in_spend_ccy"]) for t in fx_tiers]
            assert 0.0 < fx_spends[0] <= fx_spends[1] <= fx_spends[2]

            t90 = fx_tiers[1]
            assert t90["safe_annual_spend_in_spend_ccy"] == int(t90["safe_annual_spend_in_spend_ccy"])
            applied_fx = simulate_retirement_drawdown(
                repo,
                profile,
                retirement_age=55,
                life_expectancy=92,
                annual_spend=t90["safe_annual_spend_in_spend_ccy"],
                annual_spend_currency=ccy,
                strategy=strat,
                runs=300,
                seed=42,
                fx_stress_pct=fx_stress,
            )
            assert t90["safe_annual_spend_usd"] == pytest.approx(
                applied_fx["inputs"]["total_annual_spend_usd"], abs=0.02
            )
            assert applied_fx["summary"]["success_probability_pct"] >= 90.0
            assert applied_fx["summary"]["initial_withdrawal_rate_pct"] == pytest.approx(
                t90["safe_initial_withdrawal_rate_pct"], abs=0.02
            )

    # 3. Legacy dual-currency & EUR-only legacy paths preserve valid safe_withdrawal_guide
    sim_legacy_dual = simulate_retirement_drawdown(
        repo, profile, retirement_age=55, life_expectancy=92,
        annual_spend_usd=40_000.0, annual_spend_eur=25_000.0, strategy="fixed_real",
        runs=200, seed=42, fx_stress_pct=10.0,
    )
    assert sim_legacy_dual["safe_withdrawal_guide"]["spend_currency"] == "USD"
    assert all(t["achievable"] is True for t in sim_legacy_dual["safe_withdrawal_guide"]["tiers"])

    sim_legacy_eur = simulate_retirement_drawdown(
        repo, profile, retirement_age=55, life_expectancy=92,
        annual_spend_usd=0.0, annual_spend_eur=50_000.0, strategy="fixed_real",
        runs=200, seed=42, fx_stress_pct=10.0,
    )
    assert sim_legacy_eur["safe_withdrawal_guide"]["spend_currency"] == "EUR"
    t90_leg = sim_legacy_eur["safe_withdrawal_guide"]["tiers"][1]
    assert t90_leg["achievable"] is True
    assert t90_leg["safe_annual_spend_usd"] == pytest.approx(
        t90_leg["safe_annual_spend_in_spend_ccy"] * sim_legacy_eur["summary"]["spend_fx_usd_stressed"], abs=0.05
    )

    # 4. VPW reports actual Year-1 annuity-due rate in initial_withdrawal_rate_pct (independent of annual_spend),
    # supports non-USD FX stress & JPY 0-decimal rounding, and handles $0 portfolio cleanly
    sim_vpw_low = simulate_retirement_drawdown(
        repo, profile, retirement_age=55, life_expectancy=92,
        annual_spend=20_000.0, annual_spend_currency="USD", strategy="vpw", runs=200, seed=42,
    )
    sim_vpw_high = simulate_retirement_drawdown(
        repo, profile, retirement_age=55, life_expectancy=92,
        annual_spend=250_000.0, annual_spend_currency="USD", strategy="vpw", runs=200, seed=42,
    )
    mu_port = sim_vpw_low["inputs"]["expected_real_return_pct"] / 100.0
    expected_vpw_pct = round(_vpw_rate(92 - 55 + 2, mu_port) * 100.0, 2)
    assert sim_vpw_low["summary"]["initial_withdrawal_rate_pct"] == pytest.approx(expected_vpw_pct, abs=0.02)
    assert sim_vpw_high["summary"]["initial_withdrawal_rate_pct"] == sim_vpw_low["summary"]["initial_withdrawal_rate_pct"]

    vpw_guide = sim_vpw_low["safe_withdrawal_guide"]
    assert vpw_guide["mode"] == "dynamic_vpw"
    assert vpw_guide["tiers"] == []
    assert vpw_guide["vpw_initial_rate_pct"] == sim_vpw_low["summary"]["initial_withdrawal_rate_pct"]
    assert vpw_guide["vpw_year1_withdrawal_usd"] == pytest.approx(
        sim_vpw_low["cashflow_bridge"][0]["portfolio_withdrawal_usd"], abs=1.0
    )
    assert vpw_guide["vpw_year1_withdrawal_in_spend_ccy"] == pytest.approx(
        vpw_guide["vpw_year1_withdrawal_usd"], abs=0.02
    )
    assert vpw_guide["vpw_year1_total_spend_usd"] == pytest.approx(
        sim_vpw_low["cashflow_bridge"][0]["total_spend_usd"], abs=1.0
    )

    sim_vpw_jpy = simulate_retirement_drawdown(
        repo, profile, retirement_age=55, life_expectancy=92,
        annual_spend=10_000_000.0, annual_spend_currency="JPY", strategy="vpw",
        runs=150, seed=42, fx_stress_pct=-10.0,
    )
    vpw_jpy = sim_vpw_jpy["safe_withdrawal_guide"]
    jpy_stressed = sim_vpw_jpy["summary"]["spend_fx_usd_stressed"]
    assert vpw_jpy["spend_currency"] == "JPY"
    assert vpw_jpy["vpw_year1_withdrawal_in_spend_ccy"] == int(vpw_jpy["vpw_year1_withdrawal_in_spend_ccy"])
    assert vpw_jpy["vpw_year1_total_spend_in_spend_ccy"] == int(vpw_jpy["vpw_year1_total_spend_in_spend_ccy"])
    assert vpw_jpy["vpw_year1_withdrawal_in_spend_ccy"] == pytest.approx(
        vpw_jpy["vpw_year1_withdrawal_usd"] / jpy_stressed, rel=1e-4
    )
    assert vpw_jpy["vpw_year1_total_spend_in_spend_ccy"] == pytest.approx(
        vpw_jpy["vpw_year1_total_spend_usd"] / jpy_stressed, rel=1e-4
    )

    # 5. $0 starting portfolio marks all target-success tiers unachievable & VPW rate/draw 0.0 without NaN/errors
    empty_repo = LedgerRepository(tmp_path / "empty_swr.db")
    empty_sim = simulate_retirement_drawdown(
        empty_repo, profile, retirement_age=55, life_expectancy=92,
        annual_spend=60_000.0, annual_spend_currency="USD", strategy="guardrails", runs=100, seed=42,
    )
    empty_guide = empty_sim["safe_withdrawal_guide"]
    assert empty_guide["mode"] == "target_success"
    assert len(empty_guide["tiers"]) == 3
    assert all(t["achievable"] is False and t["safe_annual_spend_usd"] is None for t in empty_guide["tiers"])

    empty_vpw = simulate_retirement_drawdown(
        empty_repo, profile, retirement_age=55, life_expectancy=92,
        annual_spend=60_000.0, annual_spend_currency="USD", strategy="vpw", runs=100, seed=42,
    )
    assert empty_vpw["summary"]["initial_withdrawal_rate_pct"] == 0.0
    assert empty_vpw["safe_withdrawal_guide"]["vpw_initial_rate_pct"] == 0.0
    assert empty_vpw["safe_withdrawal_guide"]["vpw_year1_withdrawal_usd"] == 0.0


def test_safe_withdrawal_guide_ieee754_monotonicity_stepdown_and_negative_offsets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct invariant tests for IEEE-754 float floor drift, Guyton-Klinger step-down clamping, prob_at_zero < target, and VPW negative offsets."""
    import numpy as np

    from financial_planner.engines import drawdown as dd_mod

    init_buckets = np.array([100_000.0, 0.0, 0.0, 0.0], dtype=np.float64)
    port_returns = np.zeros((100, 10), dtype=np.float64)
    ages = list(range(60, 70))
    zeros = [0.0] * 10

    # 1. IEEE-754 float-division trap (`math.floor((57 * 1.14) / 1.14) == 56 < 57`) + non-monotonic notch at `floored_ccy`
    # Tier 1 (95%) lands on exact integer 57 EUR; Tier 2 (90%) stays at the 57 EUR cliff (so without `min_ccy = prev_lo_ccy`,
    # re-dividing `57 * 1.14 / 1.14` would drop Tier 2 to 56 EUR); Tier 3 (85%) hits a notch at 62 EUR and steps down cleanly >= 57 EUR.
    fx_trap = 1.14

    def _mock_mc_trap(
        *,
        base_spend_usd: float,
        **_: object,
    ) -> tuple[None, np.ndarray]:
        if base_spend_usd <= 57.8 * fx_trap:
            ok = 96
        elif abs(base_spend_usd - 62.0 * fx_trap) < 1e-6:
            ok = 84  # Triggers step-down at floored 62 EUR for 85% tier
        elif base_spend_usd <= 62.8 * fx_trap:
            ok = 86
        else:
            ok = 50
        mask = np.zeros(100, dtype=bool)
        mask[:ok] = True
        return None, mask

    monkeypatch.setattr(dd_mod, "_run_mc_vectorized", _mock_mc_trap)
    guide_trap = dd_mod._compute_safe_withdrawal_guide(
        init_buckets=init_buckets,
        port_returns=port_returns,
        ages=ages,
        ret_age=60,
        life_exp=69,
        mu_port=0.05,
        strategy="guardrails",
        spend_ccy="EUR",
        spend_fx_stressed=fx_trap,
        rental_net_by_year=zeros,
        pensions_by_year=zeros,
    )
    spends = [t["safe_annual_spend_in_spend_ccy"] for t in guide_trap["tiers"]]
    assert spends[0] == 57.0
    assert spends[1] == 57.0  # Must NOT drop to 56.0 from IEEE-754 floor drift
    assert spends[1] <= spends[2] <= 61.0  # Stepped down from notched 62.0 without dropping below 57.0
    assert all(t["achievable"] and t["achieved_success_pct"] >= t["target_success_pct"] for t in guide_trap["tiers"])

    # 2. Partial achievability when `prob_at_zero` is between 85% and 95% (e.g., negative rental cash flow)
    def _mock_mc_partial(*, base_spend_usd: float, **_: object) -> tuple[None, np.ndarray]:
        ok = 88 if base_spend_usd <= 10_000.0 else 40
        mask = np.zeros(100, dtype=bool)
        mask[:ok] = True
        return None, mask

    monkeypatch.setattr(dd_mod, "_run_mc_vectorized", _mock_mc_partial)
    guide_partial = dd_mod._compute_safe_withdrawal_guide(
        init_buckets=init_buckets,
        port_returns=port_returns,
        ages=ages,
        ret_age=60,
        life_exp=69,
        mu_port=0.05,
        strategy="fixed_real",
        spend_ccy="USD",
        spend_fx_stressed=1.0,
        rental_net_by_year=zeros,
        pensions_by_year=zeros,
    )
    assert guide_partial["tiers"][0]["achievable"] is False  # 95%
    assert guide_partial["tiers"][1]["achievable"] is False  # 90%
    assert guide_partial["tiers"][2]["achievable"] is True   # 85%
    assert 9_999.0 <= guide_partial["tiers"][2]["safe_annual_spend_in_spend_ccy"] <= 10_000.0

    # 3. VPW with severe negative Year-1 rental offset aligns `vpw_year1_withdrawal_usd` with `cashflow_bridge[0]`
    neg_rentals = [-20_000.0] + [0.0] * 9
    vpw_neg = dd_mod._compute_safe_withdrawal_guide(
        init_buckets=init_buckets,
        port_returns=port_returns,
        ages=ages,
        ret_age=60,
        life_exp=69,
        mu_port=0.05,
        strategy="vpw",
        spend_ccy="EUR",
        spend_fx_stressed=1.20,
        rental_net_by_year=neg_rentals,
        pensions_by_year=zeros,
    )
    _, bridge_neg, _, _ = dd_mod._simulate_single_path(
        init_buckets=init_buckets,
        returns=np.full(10, 0.05, dtype=np.float64),
        ages=ages,
        years=list(range(2030, 2040)),
        base_spend_usd=0.0,
        rental_net_by_year=neg_rentals,
        pensions_by_year=zeros,
        payoff_notes_by_year={},
        strategy="vpw",
        mu_port=0.05,
        life_expectancy=69,
    )
    assert vpw_neg["vpw_year1_total_spend_usd"] == 0.0
    assert vpw_neg["vpw_year1_withdrawal_usd"] == pytest.approx(bridge_neg[0]["portfolio_withdrawal_usd"], abs=0.01)
    assert vpw_neg["vpw_year1_withdrawal_in_spend_ccy"] == pytest.approx(
        vpw_neg["vpw_year1_withdrawal_usd"] / 1.20, abs=0.02
    )

    # 4. Extreme negative rental offset exceeding portfolio caps VPW Year-1 draw at `starting_portfolio_at_ret`
    extreme_neg_rentals = [-250_000.0] + [0.0] * 9
    vpw_capped = dd_mod._compute_safe_withdrawal_guide(
        init_buckets=init_buckets,
        port_returns=port_returns,
        ages=ages,
        ret_age=60,
        life_exp=69,
        mu_port=0.05,
        strategy="vpw",
        spend_ccy="USD",
        spend_fx_stressed=1.0,
        rental_net_by_year=extreme_neg_rentals,
        pensions_by_year=zeros,
    )
    assert vpw_capped["vpw_year1_withdrawal_usd"] == pytest.approx(100_000.0, abs=0.01)

    # 5. All step-down candidates fail -> else-fallback cleanly reuses `prev_lo_ccy` (never drops below prior tier)
    def _mock_mc_all_steps_fail(*, base_spend_usd: float, **_: object) -> tuple[None, np.ndarray]:
        if base_spend_usd <= 100.8:
            ok = 96
        elif abs(base_spend_usd - round(base_spend_usd)) < 1e-6 and base_spend_usd > 100.5:
            # Every integer spend > 100 fails 90% target while fractional midpoints pass up to 200
            ok = 80
        elif base_spend_usd <= 200.0:
            ok = 92
        else:
            ok = 50
        mask = np.zeros(100, dtype=bool)
        mask[:ok] = True
        return None, mask

    monkeypatch.setattr(dd_mod, "_run_mc_vectorized", _mock_mc_all_steps_fail)
    guide_fallback = dd_mod._compute_safe_withdrawal_guide(
        init_buckets=init_buckets,
        port_returns=port_returns,
        ages=ages,
        ret_age=60,
        life_exp=69,
        mu_port=0.05,
        strategy="guardrails",
        spend_ccy="USD",
        spend_fx_stressed=1.0,
        rental_net_by_year=zeros,
        pensions_by_year=zeros,
    )
    assert guide_fallback["tiers"][0]["safe_annual_spend_in_spend_ccy"] == 100.0
    assert guide_fallback["tiers"][1]["safe_annual_spend_in_spend_ccy"] == 100.0
    assert guide_fallback["tiers"][1]["achieved_success_pct"] >= 90.0


def test_b4_b5_paid_off_non_amortizing_mortgages_and_matched_horizon_mortgage_vs_invest(tmp_path: Path) -> None:
    """Regressions for B4 (paid-off & non-amortizing mortgages), Nit 7 (role norm), and B5 (matched-horizon MvI)."""
    repo = LedgerRepository(tmp_path / "b4b5.db")
    profile = UserProfile()
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")

    # Mixed-case primary residence (Nit 7) + rental with paid-off mortgage + rental with non-amortizing mortgage (B4)
    repo.upsert_property({"id": "p_home", "name": "Home", "property_role": " Primary_Residence ", "country": "US", "currency": "USD", "estimated_value": 400000.0})
    repo.upsert_property({"id": "r_paidoff", "name": "PaidOff Rental", "property_role": "managed_rental", "country": "US", "currency": "USD", "estimated_value": 250000.0, "monthly_rent_target": 2000.0})
    repo.upsert_property({"id": "r_negamort", "name": "NegAmort Rental", "property_role": "managed_rental", "country": "US", "currency": "USD", "estimated_value": 250000.0, "monthly_rent_target": 2000.0})

    repo.upsert_mortgage({"id": "m_zero", "property_id": "r_paidoff", "currency": "USD", "principal_balance": 0.0, "interest_rate_pct": 4.5, "monthly_pi": 1200.0, "maturity_date": "2040-01-01"})
    repo.upsert_mortgage({"id": "m_neg", "property_id": "r_negamort", "currency": "USD", "principal_balance": 200000.0, "interest_rate_pct": 6.0, "monthly_pi": 500.0, "maturity_date": "2040-01-01"})

    re_res = get_real_estate_summary(repo, currency="USD")
    assert re_res["summary"]["primary_residence_count"] == 1
    rentals = {r["id"]: r for r in re_res["rentals"]}
    # Paid-off mortgage must NOT charge phantom 12 * $1,200 debt service!
    assert rentals["r_paidoff"]["annual_debt_service_usd"] == pytest.approx(0.0)

    # Drawdown must skip both paid-off (principal=0) and non-amortizing (amortizing=False) mortgages!
    dd = simulate_retirement_drawdown(repo, profile, retirement_age=50, life_expectancy=85, annual_spend_usd=30000.0, annual_spend_eur=0.0, runs=100, seed=42)
    assert dd["summary"]["mortgage_payoff_events"] == []

    # B5 Case 1: Low-APR 20y mortgage (2.5% APR) over short horizon (3y) -> MUST favor investing (net_invest_advantage_usd > 0)!
    repo_low = LedgerRepository(tmp_path / "low_apr.db")
    repo_low.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")
    repo_low.upsert_property({"id": "p1", "name": "Low APR Home", "property_role": "primary_residence", "country": "US", "currency": "USD", "estimated_value": 400000.0})
    repo_low.upsert_mortgage({"id": "m_low", "property_id": "p1", "currency": "USD", "principal_balance": 200000.0, "interest_rate_pct": 2.5, "monthly_pi": 1060.0})
    plan_low = simulate_working_years_plan(repo_low, profile, monthly_surplus_usd=3000.0, horizon_years=3, extra_mortgage_usd=500.0)
    assert plan_low["mortgage_vs_invest"]["net_invest_advantage_usd"] > 0.0

    # B5 Case 2: High-APR short-remaining mortgage (8.5% APR) over long horizon (20y) -> MUST favor paydown (net_invest_advantage_usd < 0)!
    repo_hi = LedgerRepository(tmp_path / "hi_apr.db")
    repo_hi.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")
    repo_hi.upsert_property({"id": "p2", "name": "High APR Home", "property_role": "primary_residence", "country": "US", "currency": "USD", "estimated_value": 400000.0})
    repo_hi.upsert_mortgage({"id": "m_hi", "property_id": "p2", "currency": "USD", "principal_balance": 35000.0, "interest_rate_pct": 8.5, "monthly_pi": 1105.0})
    plan_hi = simulate_working_years_plan(repo_hi, profile, monthly_surplus_usd=3000.0, horizon_years=20, extra_mortgage_usd=500.0)
    assert plan_hi["mortgage_vs_invest"]["net_invest_advantage_usd"] < 0.0


def test_multi_property_propertyware_pdf_splitting_aliases_and_unmatched_needs_review(tmp_path: Path) -> None:
    """One Propertyware portal managing 2 homes splits consolidated PDFs accurately and never guesses on unknown homes."""
    from financial_planner.connectors.gdrive_statements import ingest_document_manifest

    repo = LedgerRepository(tmp_path / "pw_multi.db")
    imports = tmp_path / "imports" / "manual" / "pm_pw_demo"
    imports.mkdir(parents=True)

    repo.upsert_property_portal(
        {
            "id": "pm_pw_demo",
            "name": "Demo Regional Propertyware PM",
            "portal_kind": "property_manager",
            "platform": "propertyware",
            "portal_url": "https://app.propertyware.com/pw/index.html#/login/owner/demo_pm",
            "country_group": "US",
            "parser_hint": "propertyware_pdf",
        }
    )
    repo.upsert_property(
        {
            "id": "prop_maple",
            "name": "Maple Duplex",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 240000.0,
            "pm_portal_id": "pm_pw_demo",
            "property_manager": "propertyware",
            "statement_match_aliases": ["101 Maple St", "101 Maple Street"],
        }
    )
    repo.upsert_property(
        {
            "id": "prop_cedar",
            "name": "Cedar Bungalow",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 210000.0,
            "pm_portal_id": "pm_pw_demo",
            "property_manager": "propertyware",
            "statement_match_aliases": ["202 Cedar Ave", "202 Cedar Avenue"],
        }
    )

    # 1. Consolidated 2-property Propertyware PDF splits & persists BOTH properties with verified checksums
    consolidated_pdf = imports / "2025-11_consolidated_owner_statement.pdf"
    consolidated_pdf.write_bytes(
        build_minimal_pdf(
            [
                "Propertyware Owner Statement Detail",
                "Statement Period: November 2025",
                "Building: 101 Maple Street",
                "Beginning Cash: $500.00",
                "Gross Rent: $1,800.00",
                "Management Fee: $180.00",
                "Repairs & Maintenance: $120.00",
                "Owner Distribution: $1,500.00",
                "Ending Cash: $500.00",
                "Building: 202 Cedar Avenue",
                "Beginning Cash: $400.00",
                "Gross Rent: $1,600.00",
                "Management Fee: $160.00",
                "Owner Distribution: $1,440.00",
                "Ending Cash: $400.00",
            ]
        )
    )
    res_ok = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(consolidated_pdf), "filename": consolidated_pdf.name}],
        allowed_root=tmp_path / "imports",
    )
    assert res_ok["parsed"] == 1
    assert res_ok["needs_review_count"] == 0
    # Portal sync timestamp stamped via inferred folder slug 'pm_pw_demo'
    pt = repo.get_property_portal("pm_pw_demo")
    assert pt is not None and pt["last_sync_status"] == "ok" and pt["last_synced_at"] is not None

    with repo.connect() as conn:
        cfs = {str(r["property_id"]): dict(r) for r in conn.execute("SELECT * FROM property_cashflows").fetchall()}
    assert set(cfs.keys()) == {"prop_maple", "prop_cedar"}
    assert cfs["prop_maple"]["gross_rent"] == pytest.approx(1800.0)
    assert cfs["prop_maple"]["checksum_verified"] == 1
    assert cfs["prop_cedar"]["gross_rent"] == pytest.approx(1600.0)
    assert cfs["prop_cedar"]["checksum_verified"] == 1

    # 2. PDF containing an unknown property on a 2-property portal MUST NOT guess -> routes to needs_review!
    unknown_pdf = imports / "2025-12_unmatched_owner_statement.pdf"
    unknown_pdf.write_bytes(
        build_minimal_pdf(
            [
                "Propertyware Owner Statement Detail",
                "Statement Period: December 2025",
                "Building: 999 Mystery Boulevard",
                "Beginning Cash: $500.00",
                "Gross Rent: $2,000.00",
                "Management Fee: $200.00",
                "Owner Distribution: $1,800.00",
                "Ending Cash: $500.00",
            ]
        )
    )
    res_unmatched = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(unknown_pdf), "filename": unknown_pdf.name}],
        allowed_root=tmp_path / "imports",
    )
    assert res_unmatched["needs_review_count"] == 1
    assert res_unmatched["parsed"] == 0


def test_real_estate_four_payment_models_zero_double_counting_multi_year_and_bank_reconciliation(
    tmp_path: Path,
) -> None:
    """Verifies all 4 rental payment models, multi-year rollups, quarterly HOA math, bank cross-check, and Net Worth portal exclusion."""
    from financial_planner.engines.net_worth import infer_empty_institution_kind

    repo = LedgerRepository(tmp_path / "re_four_models.db")
    repo.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.10, "test")

    # Ensure browser_fallback institution with real-estate parser_hint NEVER shows as a $0 Broker!
    assert infer_empty_institution_kind({"connector_type": "browser_fallback", "config": {"parser_hint": "appfolio_pdf"}}) is None
    assert infer_empty_institution_kind({"connector_type": "browser_fallback", "config": {"parser_hint": "propertyware_pdf"}}) is None
    assert infer_empty_institution_kind({"connector_type": "browser_fallback", "config": {"parser_hint": "mortgage_pdf"}}) is None
    assert infer_empty_institution_kind({"connector_type": "browser_fallback", "config": {"parser_hint": "hoa_statement"}}) is None
    assert infer_empty_institution_kind({"connector_type": "browser_fallback", "config": {}}) == "broker"

    # Model 1: Escrowed tax/insurance + owner-direct quarterly HOA + PM statements (2024 & 2025) + bank cross-check
    repo.upsert_property(
        {
            "id": "r_escrow_hoa",
            "name": "Escrow + Quarterly HOA Home",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 300000.0,
            "tax_insurance_paid_by": "escrow",
            "hoa_paid_by": "owner_direct",
            "hoa_billing_frequency": "quarterly",
            "annual_property_tax": 3600.0,
            "annual_insurance": 1200.0,
            "monthly_hoa": 100.0,
        }
    )
    repo.upsert_mortgage(
        {
            "id": "m_escrow",
            "property_id": "r_escrow_hoa",
            "servicer": "Demo Loan Servicer",
            "currency": "USD",
            "principal_balance": 200000.0,
            "interest_rate_pct": 4.5,
            "monthly_pi": 1000.0,
            "monthly_escrow": 400.0,
            "balance_as_of": "2025-12-01",
        }
    )
    # 3 months in 2025 (Oct-Dec) + 12 months in 2024
    for yr, mos in [(2024, range(1, 13)), (2025, range(10, 13))]:
        for mo in mos:
            ym = f"{yr:04d}-{mo:02d}"
            repo.upsert_property_cashflow(
                {
                    "property_id": "r_escrow_hoa",
                    "month": ym,
                    "currency": "USD",
                    "gross_rent": 2500.0,
                    "management_fee": 250.0,
                    "repairs_maintenance": 50.0,
                    "taxes_insurance_hoa": 0.0,
                    "owner_draw": 2200.0,
                    "checksum_verified": True,
                    "source": "appfolio_pdf",
                }
            )
            repo.upsert_property_ledger_entry(
                {
                    "property_id": "r_escrow_hoa",
                    "mortgage_id": "m_escrow",
                    "entry_date": f"{ym}-01",
                    "period_month": ym,
                    "entry_type": "mortgage_payment",
                    "currency": "USD",
                    "amount_total": 1400.0,
                    "principal_amount": 300.0,
                    "interest_amount": 700.0,
                    "escrow_amount": 400.0,
                    "source": "mortgage_csv",
                }
            )
    # 1 quarterly HOA payment ($300) in Q4 2025 + 4 quarterly payments ($1200) in 2024
    repo.upsert_property_ledger_entry(
        {
            "property_id": "r_escrow_hoa",
            "entry_date": "2025-10-05",
            "period_month": "2025-10",
            "entry_type": "hoa_dues",
            "currency": "USD",
            "amount_total": 300.0,
            "source": "hoa_csv",
        }
    )
    for q_mo in ("2024-01", "2024-04", "2024-07", "2024-10"):
        repo.upsert_property_ledger_entry(
            {
                "property_id": "r_escrow_hoa",
                "entry_date": f"{q_mo}-05",
                "period_month": q_mo,
                "entry_type": "hoa_dues",
                "currency": "USD",
                "amount_total": 300.0,
                "source": "hoa_csv",
            }
        )

    # Tagged bank transactions matching Q4 2025 PM draws (3 * $2200 = $6600) and outflows (3 * $1400 + $300 = $4500)
    repo.upsert_institution({"id": "b_recon", "name": "Recon Bank", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "a_recon", "institution_id": "b_recon", "name": "Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 10000.0})
    for idx, mo in enumerate(("2025-10", "2025-11", "2025-12")):
        repo.upsert_transaction({"account_id": "a_recon", "external_tx_id": f"draw_{idx}", "booking_date": f"{mo}-15", "amount_local": 2200.0, "currency": "USD", "merchant": "PM Draw", "tx_type": "rent", "property_id": "r_escrow_hoa", "source": "manual"})
        repo.upsert_transaction({"account_id": "a_recon", "external_tx_id": f"mtg_{idx}", "booking_date": f"{mo}-01", "amount_local": -1400.0, "currency": "USD", "merchant": "Mtg Pay", "tx_type": "property_expense", "property_id": "r_escrow_hoa", "source": "manual"})
    repo.upsert_transaction({"account_id": "a_recon", "external_tx_id": "hoa_q4", "booking_date": "2025-10-06", "amount_local": -300.0, "currency": "USD", "merchant": "HOA Q4", "tx_type": "property_expense", "property_id": "r_escrow_hoa", "source": "manual"})

    # Model 2: PM deducts taxes/ins/HOA directly on statement (configured fallbacks MUST NOT double-count)
    repo.upsert_property(
        {
            "id": "r_pm_paid",
            "name": "PM Deducted Home",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 200000.0,
            "tax_insurance_paid_by": "property_manager",
            "hoa_paid_by": "property_manager",
            "annual_property_tax": 9999.0,  # Fallback estimate must NOT be double-counted!
            "monthly_hoa": 999.0,
        }
    )
    repo.upsert_property_cashflow(
        {
            "property_id": "r_pm_paid",
            "month": "2025-12",
            "currency": "USD",
            "gross_rent": 2000.0,
            "management_fee": 200.0,
            "taxes_insurance_hoa": 350.0,
            "owner_draw": 1450.0,
            "checksum_verified": True,
            "source": "appfolio_pdf",
        }
    )

    # Model 3: Free-and-clear, no HOA
    repo.upsert_property(
        {
            "id": "r_free_clear",
            "name": "Free & Clear No HOA",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 180000.0,
            "tax_insurance_paid_by": "owner_direct",
            "hoa_paid_by": "none",
            "hoa_billing_frequency": "none",
            "annual_property_tax": 2400.0,
            "annual_insurance": 1200.0,
            "monthly_hoa": 200.0,  # Ignored when hoa_paid_by='none'!
        }
    )
    repo.upsert_property_cashflow(
        {
            "property_id": "r_free_clear",
            "month": "2025-12",
            "currency": "USD",
            "gross_rent": 1500.0,
            "management_fee": 150.0,
            "owner_draw": 1350.0,
            "checksum_verified": True,
            "source": "propertyware_pdf",
        }
    )

    # Model 4: Mixed (PM + direct insurance + mortgage escrow)
    repo.upsert_property(
        {
            "id": "r_mixed",
            "name": "Mixed Cost Home",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 220000.0,
            "tax_insurance_paid_by": "mixed",
            "hoa_paid_by": "none",
        }
    )
    repo.upsert_mortgage(
        {
            "id": "m_mixed",
            "property_id": "r_mixed",
            "servicer": "Mixed Bank",
            "currency": "USD",
            "principal_balance": 100000.0,
            "interest_rate_pct": 5.0,
            "monthly_pi": 600.0,
            "monthly_escrow": 200.0,
            "balance_as_of": "2025-12-01",
        }
    )
    repo.upsert_property_cashflow(
        {
            "property_id": "r_mixed",
            "month": "2025-12",
            "currency": "USD",
            "gross_rent": 1800.0,
            "management_fee": 180.0,
            "taxes_insurance_hoa": 100.0,
            "owner_draw": 1520.0,
            "checksum_verified": True,
            "source": "appfolio_pdf",
        }
    )
    repo.upsert_property_ledger_entry(
        {
            "property_id": "r_mixed",
            "entry_date": "2025-12-10",
            "period_month": "2025-12",
            "entry_type": "insurance",
            "currency": "USD",
            "amount_total": 600.0,
            "source": "manual",
        }
    )

    # Check period='2025'
    res_2025 = get_real_estate_summary(repo, currency="USD", period="2025")
    assert res_2025["period"] == "2025"
    assert res_2025["available_years"] == [2025, 2024]
    by_id_2025 = {r["id"]: r for r in res_2025["rentals"]}

    # Model 1 in 2025 (3 months observed):
    # Rent = 2500*12 = 30000; Mgmt+Rep = 300*12 = 3600; Escrow = 400*12 = 4800;
    # Quarterly HOA = 300 * (12 / max(3, 3)) = 1200 (NOT over-extrapolated to 3600!);
    # NOI = 30000 - 3600 - 4800 - 1200 = 20400; Debt P&I = 1000*12 = 12000 (escrow NOT double-counted in debt!);
    # Net CF = 8400; Principal Paydown = 300*12 = 3600; Total Return ROE = (8400 + 3600) / 100000 = 12.0%
    r1 = by_id_2025["r_escrow_hoa"]
    assert r1["annual_gross_rent_usd"] == pytest.approx(30000.0)
    assert r1["expense_breakdown"]["taxes_insurance_usd"] == pytest.approx(4800.0)
    assert r1["expense_breakdown"]["hoa_usd"] == pytest.approx(1200.0)
    assert r1["annual_noi_usd"] == pytest.approx(20400.0)
    assert r1["annual_debt_service_usd"] == pytest.approx(12000.0)
    assert r1["annual_net_cashflow_usd"] == pytest.approx(8400.0)
    assert r1["annual_mortgage_principal_usd"] == pytest.approx(3600.0)
    assert r1["total_return_roe_pct"] == pytest.approx(12.0)
    assert r1["cost_sources"] == {
        "tax_insurance_basis": "observed_escrow",
        "hoa_basis": "observed_ledger",
        "debt_service_basis": "observed_ledger",
    }
    assert r1["bank_reconciliation"] is not None
    assert r1["bank_reconciliation"]["reconciled"] is True

    # Annual history MUST report exact un-extrapolated calendar actuals for 2025 (3m) and 2024 (12m)!
    hist_by_yr = {h["year"]: h for h in r1["annual_history"]}
    assert hist_by_yr[2025]["months_observed"] == 3
    assert hist_by_yr[2025]["gross_rent_usd"] == pytest.approx(7500.0)
    assert hist_by_yr[2025]["hoa_usd"] == pytest.approx(300.0)
    assert hist_by_yr[2025]["mortgage_interest_usd"] == pytest.approx(2100.0)
    assert hist_by_yr[2024]["months_observed"] == 12
    assert hist_by_yr[2024]["gross_rent_usd"] == pytest.approx(30000.0)
    assert hist_by_yr[2024]["hoa_usd"] == pytest.approx(1200.0)
    assert len(res_2025["portfolio_annual_history"]) == 2

    # Model 2 (PM deducted): Taxes/Ins = 350*12 = 4200, HOA = 0 (included in PM line), no double-counting!
    r2 = by_id_2025["r_pm_paid"]
    assert r2["expense_breakdown"]["taxes_insurance_usd"] == pytest.approx(4200.0)
    assert r2["expense_breakdown"]["hoa_usd"] == pytest.approx(0.0)
    assert r2["annual_noi_usd"] == pytest.approx((2000.0 - 200.0 - 350.0) * 12.0)

    # Model 3 (Free & Clear, no HOA): Debt Service = 0, DSCR = None, HOA = 0, Tax/Ins = $3600 configured estimate
    r3 = by_id_2025["r_free_clear"]
    assert r3["dscr"] is None
    assert r3["annual_debt_service_usd"] == pytest.approx(0.0)
    assert r3["expense_breakdown"]["hoa_usd"] == pytest.approx(0.0)
    assert r3["expense_breakdown"]["taxes_insurance_usd"] == pytest.approx(3600.0)
    assert r3["cost_sources"]["debt_service_basis"] == "free_and_clear"

    # Model 4 (Mixed): PM (100*12=1200) + Configured Escrow (200*12=2400) + Direct Insurance ($600 lump sum, NOT *12!) = 4200
    r4 = by_id_2025["r_mixed"]
    assert r4["expense_breakdown"]["taxes_insurance_usd"] == pytest.approx(4200.0)
    assert r4["cost_sources"]["tax_insurance_basis"] == "mixed"


async def test_mcp_manage_real_estate_asset_and_app_crud_tools(tmp_path: Path) -> None:
    """In-process FastMCP round-trip for manage_real_estate_asset and all 8 app_* real estate CRUD tools."""
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    runtime.repo.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.10, "test")

    # 1. Create portal + 2 properties + mortgage + ledger entry via model tool `manage_real_estate_asset`
    p1 = await mcp.call_tool(
        "manage_real_estate_asset",
        {
            "action": "upsert_portal",
            "payload": {
                "id": "pm_shared",
                "name": "Demo Shared PM",
                "portal_kind": "property_manager",
                "platform": "propertyware",
                "portal_url": "https://app.propertyware.com/pw/index.html#/login/owner/demo_shared",
                "country_group": "US",
                "parser_hint": "propertyware_pdf",
            },
        },
    )
    assert p1.structured_content["status"] == "saved"

    for pid, pname in [("prop_a", "101 Maple St"), ("prop_b", "202 Cedar Ave")]:
        pr = await mcp.call_tool(
            "manage_real_estate_asset",
            {
                "action": "upsert_property",
                "payload": {
                    "id": pid,
                    "name": pname,
                    "property_role": "managed_rental",
                    "country": "US",
                    "currency": "USD",
                    "estimated_value": 250000.0,
                    "pm_portal_id": "pm_shared",
                    "statement_match_aliases": [pname],
                },
            },
        )
        assert pr.structured_content["status"] == "saved"

    m_res = await mcp.call_tool(
        "manage_real_estate_asset",
        {
            "action": "upsert_mortgage",
            "payload": {
                "id": "mtg_a",
                "property_id": "prop_a",
                "servicer": "Demo Lender",
                "loan_suffix": "12345678904821",
                "currency": "USD",
                "principal_balance": 150000.0,
                "interest_rate_pct": 4.75,
                "monthly_pi": 950.0,
                "monthly_escrow": 325.0,
            },
        },
    )
    assert m_res.structured_content["mortgage"]["loan_suffix"] == "...4821"

    l_res = await mcp.call_tool(
        "manage_real_estate_asset",
        {
            "action": "record_ledger_entries",
            "payload": {
                "entries": [
                    {
                        "property_id": "prop_a",
                        "entry_date": "2026-03-01",
                        "entry_type": "hoa_dues",
                        "currency": "USD",
                        "amount_total": 125.0,
                        "payee": "Maple HOA",
                    }
                ]
            },
        },
    )
    assert l_res.structured_content["recorded_count"] == 1
    entry_id = l_res.structured_content["entry_ids"][0]

    # 2. Verify get_real_estate_summary & app_get_dashboard_state reflect 1-to-many portal links & Net Worth equity
    re_sum = (await mcp.call_tool("get_real_estate_summary", {"currency": "USD", "period": "ALL"})).structured_content
    assert re_sum["summary"]["rental_count"] == 2
    assert re_sum["summary"]["rental_equity_usd"] == pytest.approx(350000.0)
    shared_portal = next(pt for pt in re_sum["portals"] if pt["id"] == "pm_shared")
    assert set(shared_portal["linked_property_ids"]) == {"prop_a", "prop_b"}

    # 3. Exercise all 8 app_* CRUD tools cleanly (relinking portal, editing property/mortgage, recording & deleting)
    up_pt = (
        await mcp.call_tool(
            "app_upsert_property_portal",
            {
                "payload": {
                    "id": "pm_shared",
                    "name": "Demo Shared PM Updated",
                    "portal_kind": "property_manager",
                    "platform": "propertyware",
                    "portal_url": "https://app.propertyware.com/pw/index.html#/login/owner/demo_shared",
                    "linked_property_ids": ["prop_a"],
                },
                "currency": "USD",
                "period": "ALL",
            },
        )
    ).structured_content
    assert up_pt["status"] == "saved"
    assert next(pt for pt in up_pt["real_estate"]["portals"] if pt["id"] == "pm_shared")["linked_property_ids"] == ["prop_a"]

    up_prop = (
        await mcp.call_tool(
            "app_upsert_property",
            {
                "payload": {
                    "id": "prop_b",
                    "name": "202 Cedar Ave Updated",
                    "property_role": "managed_rental",
                    "country": "US",
                    "currency": "USD",
                    "estimated_value": 265000.0,
                },
                "currency": "USD",
            },
        )
    ).structured_content
    assert up_prop["net_worth"]["totals"]["rental_real_estate_net_usd"] == pytest.approx(365000.0)

    up_mtg = (
        await mcp.call_tool(
            "app_upsert_mortgage",
            {
                "payload": {
                    "id": "mtg_a",
                    "property_id": "prop_a",
                    "servicer": "Demo Lender",
                    "currency": "USD",
                    "principal_balance": 145000.0,
                    "interest_rate_pct": 4.75,
                    "monthly_pi": 950.0,
                },
                "currency": "USD",
            },
        )
    ).structured_content
    assert up_mtg["real_estate"]["summary"]["total_mortgage_debt_usd"] == pytest.approx(145000.0)

    up_led = (
        await mcp.call_tool(
            "app_upsert_property_ledger_entry",
            {
                "payload": {
                    "property_id": "prop_a",
                    "entry_date": "2026-04-01",
                    "entry_type": "hoa_dues",
                    "currency": "USD",
                    "amount_total": 125.0,
                },
                "currency": "USD",
            },
        )
    ).structured_content
    assert up_led["status"] == "saved"

    del_led = (await mcp.call_tool("app_delete_property_ledger_entry", {"entry_id": entry_id})).structured_content
    assert del_led["status"] == "deleted"

    del_mtg = (await mcp.call_tool("app_delete_mortgage", {"mortgage_id": "mtg_a"})).structured_content
    assert del_mtg["status"] == "deleted"
    assert del_mtg["real_estate"]["summary"]["total_mortgage_debt_usd"] == pytest.approx(0.0)

    del_prop = (await mcp.call_tool("app_delete_property", {"property_id": "prop_b"})).structured_content
    assert del_prop["status"] == "deleted"
    assert del_prop["real_estate"]["summary"]["rental_count"] == 1

    del_pt = (await mcp.call_tool("app_delete_property_portal", {"portal_id": "pm_shared"})).structured_content
    assert del_pt["status"] == "deleted"
    assert del_pt["real_estate"]["portals"] == []


async def test_real_estate_loop1_validation_edge_math_and_parser_regressions(tmp_path: Path) -> None:
    """Covers Loop 1 validation, partial-update semantics, multi-page/separate-line PM PDFs,
    strict TTM 12-month anchor, multi-cycle quarterly HOA scaling, ledger-only annual_history,
    bank_transactions + ledger composition, single-side bank_reconciliation, and P/I apportionment."""
    from financial_planner.connectors.statement_parsers.appfolio_pdf import (
        parse_appfolio_owner_text,
        persist_parsed_owner_summary,
    )
    from financial_planner.connectors.statement_parsers.propertyware_pdf import parse_propertyware_owner_text
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    repo = runtime.repo
    repo.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.10, "test")

    # 1. Input validation matrix across manage_real_estate_asset & app_* CRUD tools
    for bad_url in (
        "javascript:alert(1)",
        "ftp://example.com/login",
        "https://user:pass@example.com/login",
        "https://example.com/has space",
    ):
        with pytest.raises(Exception):
            await mcp.call_tool(
                "manage_real_estate_asset",
                {
                    "action": "upsert_portal",
                    "payload": {"id": "bad_pt", "name": "Bad", "portal_kind": "hoa", "portal_url": bad_url},
                },
            )

    # GLOBAL country_group forces require_vpn_match=False
    g_pt = (
        await mcp.call_tool(
            "manage_real_estate_asset",
            {
                "action": "upsert_portal",
                "payload": {
                    "id": "pt_global_hoa",
                    "name": "Global HOA",
                    "portal_kind": "hoa",
                    "portal_url": "https://hoa.example.com/login",
                    "country_group": "GLOBAL",
                    "require_vpn_match": True,
                },
            },
        )
    ).structured_content
    assert g_pt["portal"]["require_vpn_match"] is False

    # Create primary residence + verify PM portal link is rejected on primary_residence
    await mcp.call_tool(
        "manage_real_estate_asset",
        {
            "action": "upsert_portal",
            "payload": {
                "id": "pt_pm1",
                "name": "Demo PM",
                "portal_kind": "property_manager",
                "platform": "propertyware",
                "portal_url": "https://app.propertyware.com/pw/index.html#/login/owner/demo",
            },
        },
    )
    with pytest.raises(Exception, match="Primary residences cannot"):
        await mcp.call_tool(
            "app_upsert_property",
            {
                "payload": {
                    "id": "home_primary",
                    "name": "Primary Home",
                    "property_role": "primary_residence",
                    "country": "US",
                    "currency": "USD",
                    "estimated_value": 500000.0,
                    "pm_portal_id": "pt_pm1",
                }
            },
        )

    # Primary residence with escrow-only tax/insurance includes monthly_escrow*12 in annual_carrying_cost_usd
    await mcp.call_tool(
        "app_upsert_property",
        {
            "payload": {
                "id": "home_primary",
                "name": "Primary Home",
                "property_role": "primary_residence",
                "country": "US",
                "currency": "USD",
                "estimated_value": 500000.0,
                "tax_insurance_paid_by": "escrow",
                "annual_property_tax": 0.0,
                "annual_insurance": 0.0,
                "monthly_hoa": 100.0,
            }
        },
    )
    await mcp.call_tool(
        "app_upsert_mortgage",
        {
            "payload": {
                "id": "mtg_primary",
                "property_id": "home_primary",
                "servicer": "Primary Servicer",
                "currency": "USD",
                "principal_balance": 250000.0,
                "interest_rate_pct": 3.5,
                "monthly_pi": 1500.0,
                "monthly_escrow": 400.0,
            }
        },
    )
    # Invalid mortgage values (negative / APR > 50 / bad currency / NaN) rejected
    with pytest.raises(Exception):
        await mcp.call_tool(
            "app_upsert_mortgage",
            {
                "payload": {
                    "id": "mtg_bad",
                    "property_id": "home_primary",
                    "currency": "USD",
                    "principal_balance": 100000.0,
                    "interest_rate_pct": 75.0,
                    "monthly_pi": 500.0,
                }
            },
        )
    with pytest.raises(Exception):
        await mcp.call_tool(
            "app_upsert_property",
            {
                "payload": {
                    "id": "bad_ccy",
                    "name": "Bad Currency",
                    "property_role": "managed_rental",
                    "currency": "US1",
                }
            },
        )

    # Create rental property linked to pt_pm1, then verify changing pt_pm1 portal_kind -> 'hoa' clears pm_portal_id!
    await mcp.call_tool(
        "app_upsert_property",
        {
            "payload": {
                "id": "rental_maple",
                "name": "101 Maple St",
                "property_role": "managed_rental",
                "country": "US",
                "currency": "USD",
                "estimated_value": 300000.0,
                "pm_portal_id": "pt_pm1",
                "tax_insurance_paid_by": "escrow",
                "annual_insurance": 1200.0,
                "hoa_paid_by": "owner_direct",
                "hoa_billing_frequency": "quarterly",
                "monthly_rent_target": 2500.0,
                "statement_match_aliases": ["101 Maple St"],
            }
        },
    )
    # Partial update preserving existing pm_portal_id & tax_insurance_paid_by
    await mcp.call_tool(
        "app_upsert_property",
        {
            "payload": {
                "id": "rental_maple",
                "name": "101 Maple St",
                "property_role": "managed_rental",
                "estimated_value": 305000.0,
            }
        },
    )
    assert repo.get_property("rental_maple")["pm_portal_id"] == "pt_pm1"
    assert repo.get_property("rental_maple")["tax_insurance_paid_by"] == "escrow"

    # Changing portal_kind clears stale cross-kind FK!
    await mcp.call_tool(
        "app_upsert_property_portal",
        {
            "payload": {
                "id": "pt_pm1",
                "name": "Demo PM Turned HOA",
                "portal_kind": "hoa",
                "portal_url": "https://hoa.example.com/login",
            }
        },
    )
    assert repo.get_property("rental_maple")["pm_portal_id"] is None
    # Delete non-existent returns not_found
    nf_res = (await mcp.call_tool("app_delete_property", {"property_id": "does_not_exist"})).structured_content
    assert nf_res["status"] == "not_found"

    # 2. Multi-page merge + Portfolio banner skip + non-tautological street-suffix match + separate Tax/Ins/HOA lines
    pw_text = (
        "Propertyware Owner Statement Detail\n"
        "Portfolio: Demo Multi-Home Portfolio\n"
        "Statement Period: 2026-04\n"
        "Property: 101 Maple Street Unit B\n"
        "Beginning Reserve Balance: $500.00\n"
        "Owner Contribution: $100.00\n"
        "Gross Rent: $2,200.00\n"
        "Management Fee: $180.00\n"
        "Leasing Fee: $120.00\n"
        "Property: 101 Maple Street Unit B\n"
        "Property Taxes: $150.00\n"
        "Landlord Insurance: $100.00\n"
        "HOA Dues: $50.00\n"
        "Owner Draw: $1,700.00\n"
        "Ending Reserve Balance: $500.00\n"
        "Property: 999 Unmatched Lane\n"
        "Beginning Reserve Balance: $500.00\n"
        "Gross Rent: $1,800.00\n"
        "Management Fee: $180.00\n"
        "Owner Draw: $1,620.00\n"
        "Ending Reserve Balance: $500.00\n"
    )
    parsed_pw = parse_propertyware_owner_text(pw_text, filename="2026-04_pw.pdf")
    assert parsed_pw is not None
    assert parsed_pw[1]["sections_count"] == 2  # Portfolio banner skipped & 2-page Maple merged!
    maple_sec = parsed_pw[1]["sections"][0]
    assert maple_sec["management_fee"] == pytest.approx(300.0)  # 180 + 120 leasing fee
    assert maple_sec["taxes_insurance_hoa"] == pytest.approx(300.0)  # 150 + 100 + 50 summed!
    assert maple_sec["checksum_verified"] is True  # 500 + 100 + 2200 - 300 - 300 - 1700 == 500

    with repo.connect() as conn:
        doc_id = repo.record_ingested_document(
            {
                "source_type": "browser_download",
                "filename": "2026-04_pw.pdf",
                "file_hash_sha256": "pw_hash_loop1_test",
                "status": "needs_review",
            },
            conn=conn,
        )
        persisted_pw = persist_parsed_owner_summary(
            conn,
            summary=parsed_pw[1],
            source_tag="propertyware_pdf",
            document_id=doc_id,
            full_text=pw_text,
        )
    # 101 Maple Street Unit B matched '101 Maple St' via street signature; 999 Unmatched Lane triggered requires_review!
    assert persisted_pw["matched_property_ids"] == ["rental_maple"]
    assert persisted_pw["unmatched_sections"] == ["999 Unmatched Lane"]
    assert persisted_pw["requires_review"] is True

    # AppFolio multi-property check (separate Tax + Insurance lines)
    af_res = parse_appfolio_owner_text(
        "AppFolio Owner Statement\nStatement Period: 2026-05\nProperty: 101 Maple St\n"
        "Beginning Reserve: $500.00\nGross Rent: $2,200.00\nManagement Fee: $200.00\n"
        "Property Taxes: $100.00\nHazard Insurance: $80.00\nOwner Draw: $1,820.00\nEnding Reserve: $500.00\n"
    )
    assert af_res is not None and af_res[1]["taxes_insurance_hoa"] == pytest.approx(180.0) and af_res[1]["checksum_verified"] is True

    # 3. Strict TTM 12-month gap anchor + multi-cycle quarterly HOA scaling + escrow_includes_insurance=False + P/I apportionment + ledger-only year!
    repo.upsert_mortgage(
        {
            "id": "mtg_maple",
            "property_id": "rental_maple",
            "servicer": "Maple Lender",
            "currency": "USD",
            "principal_balance": 180000.0,
            "interest_rate_pct": 5.0,
            "monthly_pi": 1000.0,
            "monthly_escrow": 250.0,
            "escrow_includes_tax": True,
            "escrow_includes_insurance": False,  # Insurance NOT in escrow -> uncovered $1,200/yr MUST be added!
        }
    )
    # Add 2 more 2026 PM months (total 3 months in 2026: 2026-04, 2026-05, 2026-06) + 1 old PM month in 2024-01 (>12m gap!)
    for mo in ("2026-05", "2026-06", "2024-01"):
        repo.upsert_property_cashflow(
            {
                "property_id": "rental_maple",
                "month": mo,
                "currency": "USD",
                "gross_rent": 2200.0,
                "management_fee": 200.0,
                "owner_draw": 2000.0,
                "checksum_verified": True,
                "source": "appfolio_pdf",
            }
        )
    # 2 quarterly HOA dues payments ($300 each = $600) in 2026 -> over 3 PM months, hoa_factor = 12/max(3, 2*3) = 2.0 -> $1,200/yr (NOT $2,400!)
    repo.upsert_property_ledger_entry(
        {
            "property_id": "rental_maple",
            "entry_date": "2026-01-15",
            "period_month": "2026-01",
            "entry_type": "hoa_dues",
            "currency": "USD",
            "amount_total": 300.0,
            "source": "hoa_csv",
        }
    )
    repo.upsert_property_ledger_entry(
        {
            "property_id": "rental_maple",
            "entry_date": "2026-04-15",
            "period_month": "2026-04",
            "entry_type": "hoa_dues",
            "currency": "USD",
            "amount_total": 300.0,
            "source": "hoa_csv",
        }
    )
    # Mortgage payment entry in 2026-06 WITHOUT explicit P/I split -> MUST apportion via schedule!
    repo.upsert_property_ledger_entry(
        {
            "property_id": "rental_maple",
            "mortgage_id": "mtg_maple",
            "entry_date": "2026-06-01",
            "period_month": "2026-06",
            "entry_type": "mortgage_payment",
            "currency": "USD",
            "amount_total": 1250.0,
            "principal_amount": 0.0,
            "interest_amount": 0.0,
            "escrow_amount": 250.0,
            "source": "mortgage_pdf",
        }
    )
    # Ledger-only year 2025 (no PM statements, no bank txs) -> annual_history[2025] MUST NOT fabricate target rent!
    repo.upsert_property_ledger_entry(
        {
            "property_id": "rental_maple",
            "entry_date": "2025-07-01",
            "period_month": "2025-07",
            "entry_type": "hoa_dues",
            "currency": "USD",
            "amount_total": 300.0,
            "source": "hoa_csv",
        }
    )

    re_ttm = get_real_estate_summary(repo, currency="USD", period="TTM")
    # Primary residence carrying cost includes 100*12 HOA + 400*12 escrow + 1500*12 P&I = 24,000
    assert re_ttm["primary_residences"][0]["annual_carrying_cost_usd"] == pytest.approx(24000.0)
    r_maple = next(r for r in re_ttm["rentals"] if r["id"] == "rental_maple")
    # Strict TTM excludes 2024-01 (>12m before 2026-06), so months_observed == 3!
    assert r_maple["months_observed"] == 3
    # Multi-cycle quarterly HOA: $600 * (12 / max(3, 2*3)) = $1,200/yr!
    assert r_maple["expense_breakdown"]["hoa_usd"] == pytest.approx(1200.0)
    # Escrow ($250 * 12 = $3,000) + uncovered insurance ($1,200) = $4,200!
    assert r_maple["expense_breakdown"]["taxes_insurance_usd"] == pytest.approx(4200.0)
    # Mortgage P/I split apportioned from amortization schedule (>0 interest & >0 principal, summing to $12,000)
    assert r_maple["annual_debt_service_usd"] == pytest.approx(12000.0)
    assert r_maple["annual_mortgage_interest_usd"] > 0.0
    assert r_maple["annual_mortgage_principal_usd"] > 0.0
    assert (r_maple["annual_mortgage_interest_usd"] + r_maple["annual_mortgage_principal_usd"]) == pytest.approx(12000.0, abs=1.0)

    # Ledger-only 2025 in annual_history MUST report exact $0 rent and $300 HOA (no fabricated target rent!)
    hist_by_yr = {h["year"]: h for h in r_maple["annual_history"]}
    assert hist_by_yr[2025]["gross_rent_usd"] == pytest.approx(0.0)
    assert hist_by_yr[2025]["hoa_usd"] == pytest.approx(300.0)
    assert hist_by_yr[2025]["months_observed"] == 1

    # Invalid period rejected via dashboard tool; valid period round-trips cleanly
    with pytest.raises(Exception, match="Unsupported period"):
        await mcp.call_tool("app_get_dashboard_state", {"tab": "real_estate", "filters": {"period": "INVALID"}})
    re_all_state = (
        await mcp.call_tool("app_get_dashboard_state", {"tab": "real_estate", "currency": "USD", "filters": {"period": "ALL"}})
    ).structured_content
    assert re_all_state["real_estate"]["period"] == "ALL"

    # 4. Self-managed bank_transactions branch incorporates ledger escrow/HOA + deduplicates matching bank outflow
    repo.upsert_property(
        {
            "id": "rental_self",
            "name": "505 Birch Self-Managed",
            "property_role": "self_managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 200000.0,
        }
    )
    repo.upsert_institution({"id": "bank_chk", "name": "Demo Checking Bank", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "chk_1", "institution_id": "bank_chk", "name": "Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD"})
    repo.upsert_transaction(
        {
            "account_id": "chk_1",
            "external_tx_id": "self_rent_1",
            "booking_date": "2026-06-02",
            "amount_local": 1800.0,
            "currency": "USD",
            "merchant": "Tenant Rent",
            "tx_type": "rent",
            "property_id": "rental_self",
            "source": "manual",
        }
    )
    # Bank debit matching HOA ledger ($150) + non-ledger plumber ($200)
    repo.upsert_transaction(
        {
            "account_id": "chk_1",
            "external_tx_id": "self_hoa_bank",
            "booking_date": "2026-06-05",
            "amount_local": -150.0,
            "currency": "USD",
            "merchant": "Birch HOA",
            "tx_type": "property_expense",
            "property_id": "rental_self",
            "source": "manual",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "chk_1",
            "external_tx_id": "self_plumb_bank",
            "booking_date": "2026-06-12",
            "amount_local": -200.0,
            "currency": "USD",
            "merchant": "Plumber",
            "tx_type": "property_expense",
            "property_id": "rental_self",
            "source": "manual",
        }
    )
    repo.upsert_property_ledger_entry(
        {
            "property_id": "rental_self",
            "entry_date": "2026-06-05",
            "period_month": "2026-06",
            "entry_type": "hoa_dues",
            "currency": "USD",
            "amount_total": 150.0,
            "source": "hoa_csv",
        }
    )
    re_self = get_real_estate_summary(repo, property_id="rental_self", currency="USD", period="2026")
    rs = re_self["rentals"][0]
    assert rs["cashflow_basis"] == "bank_transactions"
    assert rs["expense_breakdown"]["hoa_usd"] == pytest.approx(1800.0)  # 150 * 12
    assert rs["expense_breakdown"]["utilities_other_usd"] == pytest.approx(2400.0)  # 200 * 12 (HOA NOT double-counted!)
    # Bank reconciliation compares ONLY outflow side (no PM draws -> draw_variance_usd is None; $350 bank vs $150 ledger -> variance $200!)
    assert rs["bank_reconciliation"] is not None
    assert rs["bank_reconciliation"]["draw_variance_usd"] is None
    assert rs["bank_reconciliation"]["outflow_variance_usd"] == pytest.approx(200.0)
    assert rs["bank_reconciliation"]["reconciled"] is False


async def test_loop2_real_estate_engine_and_mcp_hardening(tmp_path: Path) -> None:
    """Loop 2 regressions: explicit-None partial updates, unified TTM anchor, HOA distinct-month cycles, mixed P/I apportionment, component-wise owner_direct, escrowed-only flags, primary HOA/escrow, YTD, mortgage dedup, role switch."""
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    data_dir = tmp_path / "data"
    mcp, runtime = create_server(data_dir=data_dir, secret_store=MemorySecretStore())
    repo = runtime.repo
    repo.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.10, "test")

    # 1. Explicit None on non-nullable fields MUST preserve existing values across portal, property, and mortgage upserts
    await mcp.call_tool(
        "app_upsert_property_portal",
        {
            "payload": {
                "id": "pm_keep",
                "name": "Keep PM",
                "portal_kind": "property_manager",
                "platform": "appfolio",
                "portal_url": "https://demo.appfolio.com/oportal/users/log_in",
                "country_group": "ES",
                "require_vpn_match": True,
                "parser_hint": "appfolio_pdf",
                "notes": "Initial notes",
            }
        },
    )
    await mcp.call_tool(
        "app_upsert_property_portal",
        {
            "payload": {
                "id": "pm_keep",
                "name": None,
                "portal_kind": None,
                "portal_url": None,
                "country_group": None,
                "require_vpn_match": None,
                "parser_hint": None,
                "notes": None,  # nullable -> cleared
            }
        },
    )
    pt = repo.get_property_portal("pm_keep")
    assert pt is not None
    assert pt["name"] == "Keep PM"
    assert pt["portal_kind"] == "property_manager"
    assert pt["country_group"] == "ES"
    assert pt["require_vpn_match"] is True
    assert pt["parser_hint"] == "appfolio_pdf"
    assert pt["notes"] is None

    await mcp.call_tool(
        "app_upsert_property",
        {
            "payload": {
                "id": "prop_es",
                "name": "Valencia Rental",
                "property_role": "managed_rental",
                "country": "ES",
                "currency": "EUR",
                "estimated_value": 300000.0,
                "monthly_rent_target": 1500.0,
                "annual_property_tax": 1200.0,
                "annual_insurance": 600.0,
                "monthly_hoa": 80.0,
                "hoa_billing_frequency": "quarterly",
                "hoa_paid_by": "owner_direct",
                "tax_insurance_paid_by": "owner_direct",
                "pm_portal_id": "pm_keep",
                "property_manager": "appfolio",
            }
        },
    )
    # Explicit None on non-nullable fields preserves existing values
    await mcp.call_tool(
        "app_upsert_property",
        {
            "payload": {
                "id": "prop_es",
                "name": None,
                "property_role": None,
                "country": None,
                "currency": None,
                "estimated_value": None,
                "monthly_rent_target": None,
                "annual_property_tax": None,
                "annual_insurance": None,
                "monthly_hoa": None,
                "hoa_billing_frequency": None,
                "hoa_paid_by": None,
                "tax_insurance_paid_by": None,
            }
        },
    )
    prop_es = repo.get_property("prop_es")
    assert prop_es is not None
    assert prop_es["name"] == "Valencia Rental"
    assert prop_es["currency"] == "EUR"
    assert prop_es["estimated_value"] == pytest.approx(300000.0)
    assert prop_es["hoa_billing_frequency"] == "quarterly"
    assert prop_es["tax_insurance_paid_by"] == "owner_direct"

    # Mortgage & ledger currency default to property currency (EUR), signed escrow_balance & ending_balance accepted, reassignment rejected
    await mcp.call_tool(
        "app_upsert_mortgage",
        {
            "payload": {
                "id": "mtg_es",
                "property_id": "prop_es",
                "servicer": "Iberia Bank",
                "principal_balance": 150000.0,
                "interest_rate_pct": 3.5,
                "monthly_pi": 750.0,
                "escrow_balance": -250.0,
                "escrow_includes_tax": False,
                "escrow_includes_insurance": True,
            }
        },
    )
    mtg_es = repo.get_mortgage("mtg_es")
    assert mtg_es is not None
    assert mtg_es["currency"] == "EUR"
    assert mtg_es["escrow_balance"] == pytest.approx(-250.0)
    assert mtg_es["escrow_includes_tax"] is False

    # Partial update with explicit None preserves mortgage numeric/bool fields
    await mcp.call_tool(
        "app_upsert_mortgage",
        {
            "payload": {
                "id": "mtg_es",
                "property_id": None,
                "currency": None,
                "principal_balance": None,
                "interest_rate_pct": None,
                "monthly_pi": None,
                "escrow_includes_tax": None,
            }
        },
    )
    mtg_es2 = repo.get_mortgage("mtg_es")
    assert mtg_es2 is not None
    assert mtg_es2["principal_balance"] == pytest.approx(150000.0)
    assert mtg_es2["currency"] == "EUR"
    assert mtg_es2["escrow_includes_tax"] is False

    # Reject reassigning existing mortgage to a different property
    repo.upsert_property({"id": "prop_other", "name": "Other Rental", "property_role": "managed_rental", "country": "US"})
    with pytest.raises(Exception):
        await mcp.call_tool("app_upsert_mortgage", {"payload": {"id": "mtg_es", "property_id": "prop_other"}})

    # Ledger entry defaults currency to EUR and accepts negative HOA credit ending_balance
    await mcp.call_tool(
        "app_upsert_property_ledger_entry",
        {
            "payload": {
                "property_id": "prop_es",
                "entry_date": "2026-06-05",
                "entry_type": "hoa_dues",
                "amount_total": 240.0,
                "ending_balance": -120.0,
            }
        },
    )
    es_led = repo.list_property_ledger_entries(property_id="prop_es")
    assert len(es_led) == 1 and es_led[0]["currency"] == "EUR" and es_led[0]["ending_balance"] == pytest.approx(-120.0)

    # Switching rental -> primary_residence clears pm_portal_id, property_manager, and monthly_rent_target even without pm_portal_id in payload
    await mcp.call_tool(
        "app_upsert_property",
        {"payload": {"id": "prop_es", "property_role": "primary_residence"}},
    )
    prop_es_primary = repo.get_property("prop_es")
    assert prop_es_primary is not None
    assert prop_es_primary["property_role"] == "primary_residence"
    assert prop_es_primary["pm_portal_id"] is None
    assert prop_es_primary["property_manager"] is None
    assert prop_es_primary["monthly_rent_target"] == pytest.approx(0.0)

    # 2. Unified TTM anchor + Master/Sub HOA distinct-month cycle + component-wise owner_direct + mixed P/I + cross-source mortgage dedup + curtailment
    repo2 = LedgerRepository(tmp_path / "engine_loop2.db")
    repo2.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.10, "test")
    cur_yr = date.today().year

    repo2.upsert_property(
        {
            "id": "r_complex",
            "name": "Complex Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 350000.0,
            "annual_property_tax": 3600.0,
            "annual_insurance": 1200.0,
            "hoa_billing_frequency": "quarterly",
            "hoa_paid_by": "owner_direct",
            "tax_insurance_paid_by": "owner_direct",
        }
    )
    repo2.upsert_mortgage(
        {
            "id": "m_complex",
            "property_id": "r_complex",
            "servicer": "First Lender",
            "currency": "USD",
            "principal_balance": 200000.0,
            "interest_rate_pct": 6.0,
            "monthly_pi": 1200.0,
            "monthly_escrow": 0.0,
        }
    )
    # PM statements for Jan..Mar of current year (3 months), plus a newer Apr ledger entry (unified TTM anchor includes BOTH!)
    for mo_num in (1, 2, 3):
        repo2.upsert_property_cashflow(
            {
                "property_id": "r_complex",
                "month": f"{cur_yr:04d}-{mo_num:02d}",
                "gross_rent": 2500.0,
                "management_fee": 250.0,
                "owner_draw": 2250.0,
                "checksum_verified": True,
                "source": "appfolio_pdf",
            }
        )
    # Master + Sub HOA in SAME month (cur_yr-04) -> 1 distinct quarterly cycle (NOT 2!)
    repo2.upsert_property_ledger_entry(
        {
            "property_id": "r_complex",
            "entry_date": f"{cur_yr:04d}-04-02",
            "period_month": f"{cur_yr:04d}-04",
            "entry_type": "hoa_dues",
            "amount_total": 300.0,
            "description": "Master HOA Q2",
            "source": "hoa_csv",
        }
    )
    repo2.upsert_property_ledger_entry(
        {
            "property_id": "r_complex",
            "entry_date": f"{cur_yr:04d}-04-05",
            "period_month": f"{cur_yr:04d}-04",
            "entry_type": "hoa_dues",
            "amount_total": 150.0,
            "description": "Sub HOA Q2",
            "source": "hoa_csv",
        }
    )
    # Component-wise owner_direct: direct property_tax paid ($3,600), insurance NOT yet in ledger -> keeps configured $1,200 insurance!
    repo2.upsert_property_ledger_entry(
        {
            "property_id": "r_complex",
            "entry_date": f"{cur_yr:04d}-02-15",
            "period_month": f"{cur_yr:04d}-02",
            "entry_type": "property_tax",
            "amount_total": 3600.0,
            "source": "manual",
        }
    )
    # Mixed split + unsplit mortgage ledger + cross-source CSV vs PDF dedup + same-month curtailment preservation!
    # Month 1: mortgage_csv (split + extra curtailment) AND duplicate mortgage_pdf -> CSV wins, both CSV rows kept!
    repo2.upsert_property_ledger_entry(
        {
            "property_id": "r_complex",
            "mortgage_id": "m_complex",
            "entry_date": f"{cur_yr:04d}-01-01",
            "period_month": f"{cur_yr:04d}-01",
            "entry_type": "mortgage_payment",
            "amount_total": 1200.0,
            "principal_amount": 200.0,
            "interest_amount": 1000.0,
            "source": "mortgage_csv",
            "external_ref": "csv_jan_reg",
        }
    )
    repo2.upsert_property_ledger_entry(
        {
            "property_id": "r_complex",
            "mortgage_id": "m_complex",
            "entry_date": f"{cur_yr:04d}-01-15",
            "period_month": f"{cur_yr:04d}-01",
            "entry_type": "mortgage_payment",
            "amount_total": 500.0,
            "principal_amount": 500.0,
            "interest_amount": 0.0,
            "source": "mortgage_csv",
            "external_ref": "csv_jan_curt",
        }
    )
    repo2.upsert_property_ledger_entry(
        {
            "property_id": "r_complex",
            "mortgage_id": "m_complex",
            "entry_date": f"{cur_yr:04d}-01-01",
            "period_month": f"{cur_yr:04d}-01",
            "entry_type": "mortgage_payment",
            "amount_total": 1200.0,
            "principal_amount": 200.0,
            "interest_amount": 1000.0,
            "source": "mortgage_pdf",
            "external_ref": "pdf_jan_dup",
        }
    )
    # Month 2: unsplit mortgage_csv row ($1,200 P&I with 0/0 split) -> remainder apportioned by schedule!
    repo2.upsert_property_ledger_entry(
        {
            "property_id": "r_complex",
            "mortgage_id": "m_complex",
            "entry_date": f"{cur_yr:04d}-02-01",
            "period_month": f"{cur_yr:04d}-02",
            "entry_type": "mortgage_payment",
            "amount_total": 1200.0,
            "source": "mortgage_csv",
            "external_ref": "csv_feb_unsplit",
        }
    )

    rep_ttm = get_real_estate_summary(repo2, property_id="r_complex", period="TTM")
    r_c = rep_ttm["rentals"][0]
    # Unified TTM anchor includes the newer Apr HOA entries alongside Jan-Mar PM statements!
    assert any(e["period_month"] == f"{cur_yr:04d}-04" for e in r_c["recent_ledger_entries"])
    assert r_c["months_observed"] == 3
    # Master ($300) + Sub ($150) = $450 in 1 distinct month (1 quarterly cycle -> denom=max(3, 1*3)=3 -> 450 * 4 = $1,800/yr)
    assert r_c["expense_breakdown"]["hoa_usd"] == pytest.approx(1800.0)
    # Component-wise owner_direct: $3,600 observed tax + $1,200 configured insurance = $4,800/yr
    assert r_c["expense_breakdown"]["taxes_insurance_usd"] == pytest.approx(4800.0)
    # Mixed split+unsplit mortgage: Jan CSV (1200 + 500 curtailment, PDF dup excluded) + Feb unsplit (1200) = 2900 across 2 mo -> * 6 = 17400/yr
    assert r_c["annual_debt_service_usd"] == pytest.approx(17400.0)
    assert r_c["annual_mortgage_interest_usd"] > 6000.0
    assert r_c["annual_mortgage_principal_usd"] > 4200.0
    assert (r_c["annual_mortgage_interest_usd"] + r_c["annual_mortgage_principal_usd"]) == pytest.approx(
        r_c["annual_debt_service_usd"], rel=1e-3
    )

    # Prior-year row added right before YTD check proves YTD excludes prior years while ALL includes all 4 months!
    prior_yr = cur_yr - 1
    repo2.upsert_property_cashflow(
        {
            "property_id": "r_complex",
            "month": f"{prior_yr:04d}-12",
            "gross_rent": 2400.0,
            "management_fee": 240.0,
            "owner_draw": 2160.0,
            "checksum_verified": True,
            "source": "appfolio_pdf",
        }
    )
    repo2.upsert_property_ledger_entry(
        {
            "property_id": "r_complex",
            "entry_date": f"{prior_yr:04d}-12-10",
            "period_month": f"{prior_yr:04d}-12",
            "entry_type": "property_tax",
            "amount_total": 3600.0,
            "source": "manual",
        }
    )
    rep_ytd = get_real_estate_summary(repo2, property_id="r_complex", period="YTD")
    assert rep_ytd["period"] == "YTD"
    assert rep_ytd["rentals"][0]["months_observed"] == 3
    assert all(not e["period_month"].startswith(f"{prior_yr:04d}-") for e in rep_ytd["rentals"][0]["recent_ledger_entries"])
    rep_all = get_real_estate_summary(repo2, property_id="r_complex", period="ALL")
    assert rep_all["rentals"][0]["months_observed"] == 4

    # 3. Escrowed-only flags (2nd mortgage HELOC without escrow must not mask uncovered insurance) & Primary Residence HOA/escrow
    repo2.upsert_property(
        {
            "id": "home_esc",
            "name": "Primary Escrowed Home",
            "property_role": "primary_residence",
            "country": "US",
            "currency": "USD",
            "estimated_value": 500000.0,
            "annual_property_tax": 6000.0,
            "annual_insurance": 1800.0,
            "monthly_hoa": 200.0,
            "hoa_paid_by": "none",
            "tax_insurance_paid_by": "auto",
        }
    )
    repo2.upsert_mortgage(
        {
            "id": "m_home_1st",
            "property_id": "home_esc",
            "servicer": "Primary Lender",
            "principal_balance": 300000.0,
            "interest_rate_pct": 5.0,
            "monthly_pi": 1610.0,
            "monthly_escrow": 500.0,  # $6,000/yr covers tax ONLY
            "escrow_includes_tax": True,
            "escrow_includes_insurance": False,
        }
    )
    repo2.upsert_mortgage(
        {
            "id": "m_home_heloc",
            "property_id": "home_esc",
            "servicer": "HELOC Bank",
            "principal_balance": 40000.0,
            "interest_rate_pct": 7.5,
            "monthly_pi": 350.0,
            "monthly_escrow": 0.0,  # unescrowed, default True/True flags must NOT mask 1st mortgage's insurance gap!
            "escrow_includes_tax": True,
            "escrow_includes_insurance": True,
        }
    )
    rep_home = get_real_estate_summary(repo2, property_id="home_esc", period="TTM")
    home_out = rep_home["primary_residences"][0]
    # Expected carrying cost: 12*(1610 + 350) P&I + 12*500 escrow (tax) + 1800 uncovered insurance + 0 HOA (hoa_paid_by='none')
    assert home_out["annual_carrying_cost_usd"] == pytest.approx(12.0 * 1960.0 + 6000.0 + 1800.0)

    # 4. Loop 3 engine regressions: available_years excludes primary residence; auto mode preserves escrow + component-wise tax/ins;
    #    escrow fallback does NOT double-count; period="ALL" 24-month lump_factor; single-mortgage empty-mortgage_id manual+CSV dedup!
    repo2.upsert_property_ledger_entry(
        {
            "property_id": "home_esc",
            "entry_date": "2021-05-01",
            "period_month": "2021-05",
            "entry_type": "hoa_dues",
            "amount_total": 100.0,
            "source": "manual",
        }
    )
    rep_all_years = get_real_estate_summary(repo2, period="ALL")
    assert 2021 not in rep_all_years["available_years"]

    repo3 = LedgerRepository(tmp_path / "engine_loop3.db")
    repo3.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.10, "test")
    # 4a. Default auto mode with escrowed tax + direct insurance bill preserves BOTH escrow and direct insurance
    repo3.upsert_property(
        {
            "id": "r_auto_esc",
            "name": "Auto Escrow Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 250000.0,
            "annual_property_tax": 3000.0,
            "annual_insurance": 1200.0,
            "tax_insurance_paid_by": "auto",
        }
    )
    repo3.upsert_mortgage(
        {
            "id": "m_auto_esc",
            "property_id": "r_auto_esc",
            "servicer": "Escrow Servicer",
            "principal_balance": 150000.0,
            "interest_rate_pct": 5.0,
            "monthly_pi": 900.0,
            "monthly_escrow": 250.0,  # $3,000/yr tax escrow
            "escrow_includes_tax": True,
            "escrow_includes_insurance": False,
        }
    )
    for m_idx in range(1, 13):
        repo3.upsert_property_cashflow(
            {
                "property_id": "r_auto_esc",
                "month": f"2025-{m_idx:02d}",
                "gross_rent": 2000.0,
                "management_fee": 200.0,
                "owner_draw": 1800.0,
                "checksum_verified": True,
                "source": "appfolio_pdf",
            }
        )
    # 2024 + 2025 annual direct insurance bills ($1,200 each) + 2024-01 mortgage payment -> 24-month calendar span!
    repo3.upsert_property_ledger_entry(
        {
            "property_id": "r_auto_esc",
            "entry_date": "2024-01-01",
            "period_month": "2024-01",
            "entry_type": "insurance",
            "amount_total": 1200.0,
            "source": "manual",
        }
    )
    repo3.upsert_property_ledger_entry(
        {
            "property_id": "r_auto_esc",
            "entry_date": "2025-12-01",
            "period_month": "2025-12",
            "entry_type": "insurance",
            "amount_total": 1200.0,
            "source": "manual",
        }
    )
    # Single-mortgage empty-mortgage_id manual payment colliding with mortgage_csv for 2025-12 -> CSV wins, no double count!
    repo3.upsert_property_ledger_entry(
        {
            "property_id": "r_auto_esc",
            "mortgage_id": None,
            "entry_date": "2025-12-01",
            "period_month": "2025-12",
            "entry_type": "mortgage_payment",
            "amount_total": 900.0,
            "principal_amount": 250.0,
            "interest_amount": 650.0,
            "source": "manual",
            "external_ref": "manual_no_mid",
        }
    )
    repo3.upsert_property_ledger_entry(
        {
            "property_id": "r_auto_esc",
            "mortgage_id": "m_auto_esc",
            "entry_date": "2025-12-01",
            "period_month": "2025-12",
            "entry_type": "mortgage_payment",
            "amount_total": 900.0,
            "principal_amount": 250.0,
            "interest_amount": 650.0,
            "source": "mortgage_csv",
            "external_ref": "csv_with_mid",
        }
    )
    rep_2025 = get_real_estate_summary(repo3, property_id="r_auto_esc", period="2025")
    r_25 = rep_2025["rentals"][0]
    # Auto mode keeps configured $3,000 escrow + $1,200 direct insurance = $4,200/yr!
    assert r_25["expense_breakdown"]["taxes_insurance_usd"] == pytest.approx(4200.0)
    # Single-mortgage empty-mortgage_id manual entry deduped against mortgage_csv -> $900 * 12 = $10,800 (NOT $21,600!)
    assert r_25["annual_debt_service_usd"] == pytest.approx(10800.0)

    # Under period="ALL", 2024-01..2025-12 spans 24 calendar months -> $2,400 direct insurance scales by 12/24 = $1,200/yr (+ $3,000 escrow = $4,200/yr!)
    rep_all_span = get_real_estate_summary(repo3, property_id="r_auto_esc", period="ALL")
    assert rep_all_span["rentals"][0]["expense_breakdown"]["taxes_insurance_usd"] == pytest.approx(4200.0)

    # 5. Loop 4 regressions: direct repository partial-update explicit-None safety, mixed mode escrow in estimated_targets, and MCP rent_credit rejection on primary_residence
    repo3.upsert_property(
        {
            "id": "r_mixed_est",
            "name": "Mixed Target Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 200000.0,
            "monthly_rent_target": 1800.0,
            "annual_property_tax": 2400.0,
            "annual_insurance": 900.0,
            "tax_insurance_paid_by": "mixed",
        }
    )
    repo3.upsert_mortgage(
        {
            "id": "m_mixed_est",
            "property_id": "r_mixed_est",
            "servicer": "Mixed Servicer",
            "principal_balance": 120000.0,
            "interest_rate_pct": 5.0,
            "monthly_pi": 700.0,
            "monthly_escrow": 200.0,  # $2,400/yr tax escrow
            "escrow_includes_tax": True,
            "escrow_includes_insurance": False,
        }
    )
    # Direct repo partial update with explicit None on NOT NULL fields MUST NOT deactivate or zero values!
    repo3.upsert_property(
        {
            "id": "r_mixed_est",
            "name": "Mixed Target Rental",
            "property_role": "managed_rental",
            "country": "US",
            "estimated_value": None,
            "active": None,
        }
    )
    repo3.upsert_mortgage(
        {
            "id": "m_mixed_est",
            "property_id": "r_mixed_est",
            "principal_balance": None,
            "escrow_includes_tax": None,
            "active": None,
        }
    )
    p_chk = repo3.get_property("r_mixed_est")
    m_chk = repo3.get_mortgage("m_mixed_est")
    assert p_chk is not None and p_chk["active"] is True and p_chk["estimated_value"] == pytest.approx(200000.0)
    assert m_chk is not None and m_chk["active"] is True and m_chk["principal_balance"] == pytest.approx(120000.0)
    assert m_chk["escrow_includes_tax"] is True

    rep_mixed = get_real_estate_summary(repo3, property_id="r_mixed_est", period="TTM")
    r_m = rep_mixed["rentals"][0]
    assert r_m["cashflow_basis"] == "estimated_targets"
    # Includes $2,400 configured escrow + $900 uncovered insurance = $3,300/yr!
    assert r_m["expense_breakdown"]["taxes_insurance_usd"] == pytest.approx(3300.0)

    # MCP app_upsert_property_ledger_entry rejects rent_credit on primary_residence
    with pytest.raises(Exception):
        await mcp.call_tool(
            "app_upsert_property_ledger_entry",
            {
                "payload": {
                    "property_id": "prop_es",  # switched to primary_residence earlier in this test
                    "entry_date": "2026-06-06",
                    "entry_type": "rent_credit",
                    "amount_total": 1000.0,
                }
            },
        )




async def test_mark_property_sold_keeps_linked_history_and_can_be_reactivated(tmp_path: Path) -> None:
    """`active=False` removes a sold rental from Net Worth and analytics while keeping its records, links, and an undo."""
    from financial_planner.engines.spending import analyze_spending
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    repo = runtime.repo
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    for prop_id, name, value in (
        ("prop_oak", "Demo Oak Rental", 300000.0),
        ("prop_elm", "Demo Elm Rental", 200000.0),
    ):
        repo.upsert_property(
            {
                "id": prop_id,
                "name": name,
                "property_role": "managed_rental",
                "country": "US",
                "currency": "USD",
                "estimated_value": value,
                "monthly_rent_target": 2000.0,
            }
        )
    repo.upsert_mortgage(
        {
            "id": "mtg_oak",
            "property_id": "prop_oak",
            "servicer": "Demo Lender",
            "currency": "USD",
            "principal_balance": 100000.0,
            "interest_rate_pct": 5.0,
            "monthly_pi": 900.0,
        }
    )
    repo.upsert_institution(
        {"id": "demo_bank", "name": "Demo Bank", "connector_type": "manual", "country_group": "US"}
    )
    repo.upsert_account(
        {"id": "chk", "institution_id": "demo_bank", "name": "Checking", "account_type": "checking", "currency": "USD"}
    )
    for ext_id, amount, tx_type, prop in (
        ("living", -100.0, "spend", None),
        ("mortgage", -1800.0, "property_expense", "prop_oak"),
    ):
        repo.upsert_transaction(
            {
                "account_id": "chk",
                "external_tx_id": ext_id,
                "booking_date": "2026-04-02",
                "amount_local": amount,
                "currency": "USD",
                "merchant": f"Demo {ext_id}",
                "category": "Housing",
                "tx_type": tx_type,
                "property_id": prop,
                "category_locked": True,
                "source": "test",
            }
        )

    def _total_spend() -> float:
        report = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30")
        return float(report["summary"]["total_spend_usd"])

    assert _total_spend() == pytest.approx(100.0)

    sold = (
        await mcp.call_tool("app_upsert_property", {"payload": {"id": "prop_oak", "active": False}, "period": "ALL"})
    ).structured_content
    assert not sold["property"]["active"]
    assert sold["property"]["estimated_value"] == pytest.approx(300000.0)
    assert [r["id"] for r in sold["real_estate"]["rentals"]] == ["prop_elm"]
    assert sold["real_estate"]["sold_properties"] == [
        {"id": "prop_oak", "name": "Demo Oak Rental", "property_role": "managed_rental", "disposed_date": None}
    ]
    assert sold["real_estate"]["summary"]["total_mortgage_debt_usd"] == pytest.approx(0.0)
    assert sold["net_worth"]["totals"]["rental_real_estate_net_usd"] == pytest.approx(200000.0)
    assert _total_spend() == pytest.approx(100.0)

    # An edit that does not mention `active` must not silently bring a sold property back into Net Worth
    edited = (
        await mcp.call_tool(
            "manage_real_estate_asset",
            {"action": "upsert_property", "payload": {"id": "prop_oak", "name": "Demo Oak Rental (2026 sale)"}},
        )
    ).structured_content
    assert not edited["property"]["active"]

    restored = (
        await mcp.call_tool("app_upsert_property", {"payload": {"id": "prop_oak", "active": True}, "period": "ALL"})
    ).structured_content
    assert {r["id"] for r in restored["real_estate"]["rentals"]} == {"prop_oak", "prop_elm"}
    assert restored["real_estate"]["sold_properties"] == []
    assert restored["real_estate"]["summary"]["total_mortgage_debt_usd"] == pytest.approx(100000.0)
    assert restored["net_worth"]["totals"]["rental_real_estate_net_usd"] == pytest.approx(400000.0)


async def test_property_active_flag_must_be_boolean(tmp_path: Path) -> None:
    """A truthy string such as "false" is rejected instead of being read as active."""
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    payload = {"id": "prop_oak", "name": "Demo Oak Rental"}
    created = (await mcp.call_tool("app_upsert_property", {"payload": payload})).structured_content
    assert created["property"]["active"]

    with pytest.raises(Exception, match="active must be a boolean"):
        await mcp.call_tool("app_upsert_property", {"payload": {**payload, "active": "false"}})
    stored = runtime.repo.get_property("prop_oak")
    assert stored is not None
    assert stored["active"]


@pytest.mark.parametrize(("kind", "column"), [("property_manager", "pm_portal_id"), ("hoa", "hoa_portal_id")])
async def test_editing_a_portal_keeps_its_sold_property_linked(tmp_path: Path, kind: str, column: str) -> None:
    """The portal form cannot show sold properties, so saving its link list must not unlink them."""
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    for prop_id in ("prop_sold", "prop_kept", "prop_removed"):
        await mcp.call_tool("app_upsert_property", {"payload": {"id": prop_id, "name": prop_id}})
    portal = {"id": "portal_a", "name": "Demo Portal", "portal_kind": kind, "portal_url": "https://portal.example.com/"}
    await mcp.call_tool(
        "app_upsert_property_portal",
        {"payload": {**portal, "linked_property_ids": ["prop_sold", "prop_kept", "prop_removed"]}},
    )
    await mcp.call_tool("app_upsert_property", {"payload": {"id": "prop_sold", "active": False}})

    await mcp.call_tool("app_upsert_property_portal", {"payload": {**portal, "linked_property_ids": ["prop_kept"]}})

    links = {}
    for prop_id in ("prop_sold", "prop_kept", "prop_removed"):
        row = runtime.repo.get_property(prop_id)
        assert row is not None
        links[prop_id] = row[column]
    assert links == {"prop_sold": "portal_a", "prop_kept": "portal_a", "prop_removed": None}


def test_stabilized_rental_projections_and_real_estate_actuals_isolation(tmp_path: Path) -> None:
    """project_stabilized_rental_cashflows replaces TTM variable costs cleanly, applies fallback PM fee only to self-managed rentals, compounds rent, and leaves Real Estate actuals untouched."""
    from financial_planner.engines.real_estate import project_stabilized_rental_cashflows
    from financial_planner.profile import PlanningAssumptions

    repo = LedgerRepository(tmp_path / "stab_re.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.20, "test")

    # 1. Managed USD rental with observed AppFolio statements (including huge one-off TTM repair spike + observed 10% PM fee)
    repo.upsert_property(
        {
            "id": "r_managed",
            "name": "Managed US Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 300_000.0,
            "monthly_rent_target": 2_000.0,
            "annual_property_tax": 2_400.0,
            "annual_insurance": 1_200.0,
            "tax_insurance_paid_by": "owner_direct",
            "hoa_paid_by": "none",
        }
    )
    repo.upsert_mortgage(
        {
            "id": "m_managed",
            "property_id": "r_managed",
            "currency": "USD",
            "principal_balance": 30_000.0,
            "interest_rate_pct": 0.0,
            "monthly_pi": 1_000.0,  # pays off in 30 months
            "maturity_date": "2029-01-01",
        }
    )
    # 12 months of observed statements: $2,000/mo gross rent ($24k/yr), $200/mo PM fee ($2.4k/yr),
    # $500/mo one-off repair ($6k/yr), $100/mo vacancy ($1.2k/yr), $200/mo CapEx ($2.4k/yr)
    for m in range(1, 13):
        repo.upsert_property_cashflow(
            {
                "property_id": "r_managed",
                "month": f"2026-{m:02d}",
                "currency": "USD",
                "gross_rent": 2_000.0,
                "vacancy_loss": 100.0,
                "management_fee": 200.0,
                "repairs_maintenance": 500.0,
                "capex": 200.0,
                "taxes_insurance_hoa": 0.0,
                "utilities_other": 0.0,
                "debt_service": 1_000.0,
                "owner_draw": 0.0,
                "source": "appfolio_pdf",
            }
        )

    # 2. Self-managed EUR rental with NO observed PM fee
    repo.upsert_property(
        {
            "id": "r_self",
            "name": "Self-Managed EU Flat",
            "property_role": "self_managed_rental",
            "country": "ES",
            "currency": "EUR",
            "estimated_value": 200_000.0,
            "monthly_rent_target": 1_000.0,  # EUR 12,000/yr = $14,400/yr at 1.20
            "annual_property_tax": 1_000.0,
            "annual_insurance": 200.0,
            "monthly_hoa": 0.0,
        }
    )

    re_before = get_real_estate_summary(repo, currency="USD")
    pa_base = PlanningAssumptions(
        rental_vacancy_rate=0.05,
        rental_maintenance_pct=0.08,
        rental_capex_pct=0.05,
        rental_management_fee_pct=0.0,
        rental_real_growth_rate=0.0,
    )
    pa_strict = PlanningAssumptions(
        rental_vacancy_rate=0.10,
        rental_maintenance_pct=0.15,
        rental_capex_pct=0.10,
        rental_management_fee_pct=0.10,
        rental_real_growth_rate=0.02,
    )

    # Real Estate tab historical actuals MUST stay completely untouched regardless of PlanningAssumptions
    re_after = get_real_estate_summary(repo, currency="USD")
    assert re_after["summary"]["rental_annual_net_cashflow_usd"] == pytest.approx(
        re_before["summary"]["rental_annual_net_cashflow_usd"]
    )

    years = [2026, 2027, 2030, 2031]
    proj_base, events_base, _ = project_stabilized_rental_cashflows(re_before, pa_base, years=years, base_year=2026)
    proj_high_vac, _, _ = project_stabilized_rental_cashflows(
        re_before,
        PlanningAssumptions(
            rental_vacancy_rate=0.15,
            rental_maintenance_pct=0.08,
            rental_capex_pct=0.05,
            rental_management_fee_pct=0.0,
            rental_real_growth_rate=0.0,
        ),
        years=years,
        base_year=2026,
    )
    proj_fallback_pm, _, _ = project_stabilized_rental_cashflows(
        re_before,
        PlanningAssumptions(
            rental_vacancy_rate=0.05,
            rental_maintenance_pct=0.08,
            rental_capex_pct=0.05,
            rental_management_fee_pct=0.10,
            rental_real_growth_rate=0.0,
        ),
        years=years,
        base_year=2026,
    )
    proj_growth, _, _ = project_stabilized_rental_cashflows(
        re_before,
        PlanningAssumptions(
            rental_vacancy_rate=0.05,
            rental_maintenance_pct=0.08,
            rental_capex_pct=0.05,
            rental_management_fee_pct=0.0,
            rental_real_growth_rate=0.03,
        ),
        years=years,
        base_year=2026,
    )

    # Check exact stabilized Year-0 math on managed ($24k gross) + self ($14.4k gross):
    # Managed: 24000 * (1 - 0.05 - 0.08 - 0.05) - 2400 (obs PM on 95% EGI) - 3600 (tax/ins) - 12000 (P&I) = 1680
    # Self:    14400 * (1 - 0.05 - 0.08 - 0.05) - 0 (PM) - 1440 (tax/ins) - 0 (P&I) = 10368
    # Total Year-0 = 12048 (notice the $6,000 one-off TTM repair spike was NOT double-counted!)
    assert proj_base[0] == pytest.approx(12_048.0, abs=1.0)

    # Increasing vacancy by +10% lowers EGI on both rentals (and lowers managed EGI-based PM proportionally):
    # Managed delta = -2400 * (1 - 2400/22800) = -2147.37; Self delta = -1440.00 -> Total delta = -3587.37
    assert proj_base[0] - proj_high_vac[0] == pytest.approx(3_587.37, abs=1.0)

    # Management fee fallback (10% of EGI) applies ONLY to self-managed ($14,400 * 0.95 * 10% = $1,368), NOT managed (already has obs PM)
    assert proj_base[0] - proj_fallback_pm[0] == pytest.approx(1_368.0, abs=1.0)

    # Positive real rent growth strictly increases later-year net cash flow vs 0% growth
    assert proj_growth[0] == pytest.approx(proj_base[0], abs=1.0)
    assert proj_growth[-1] > proj_base[-1]

    # Mortgage payoff step-up occurs once m_managed is paid off (+$12,000/yr)
    assert len(events_base) == 1
    assert events_base[0]["annual_cashflow_stepup_usd"] == pytest.approx(12_000.0, abs=1.0)
    assert proj_base[-1] - proj_base[0] == pytest.approx(12_000.0, abs=1.0)

    # FX scale affects only the EUR self-managed rental
    proj_fx, _, _ = project_stabilized_rental_cashflows(re_before, pa_base, years=years, base_year=2026, fx_scale=0.8)
    assert proj_base[0] - proj_fx[0] == pytest.approx(10_368.0 * 0.2, abs=1.0)

    # Accumulation engine picks up stabilized rental offset and custom capital_gains_tax_rate
    acc_base = simulate_working_years_plan(repo, UserProfile(planning_assumptions=pa_base), monthly_surplus_usd=2_000.0, horizon_years=5)
    acc_strict = simulate_working_years_plan(repo, UserProfile(planning_assumptions=pa_strict), monthly_surplus_usd=2_000.0, horizon_years=5)
    assert acc_base["summary"]["rental_offset_annual_usd"] == pytest.approx(12_048.0, abs=1.0)
    assert acc_strict["summary"]["rental_offset_annual_usd"] < acc_base["summary"]["rental_offset_annual_usd"]


def test_drawdown_yearly_table_category_routing_accounting_and_tax_grossup(tmp_path: Path) -> None:
    """Yearly Drawdown & Tax Schedule routes all 6 asset categories cleanly, excludes primary residence, enforces exact-cent row sums, and grosses up Cap Gains & Income taxes."""
    from financial_planner.profile import PlanningAssumptions

    repo = LedgerRepository(tmp_path / "dd_table.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    repo.upsert_institution({"id": "bank_us", "name": "Demo Bank", "connector_type": "manual", "country_group": "US"})
    repo.upsert_institution({"id": "broker_us", "name": "Demo Broker", "connector_type": "manual", "country_group": "US"})

    # 1. Cash ($55k checking - $5k credit card = $50k net cash)
    repo.upsert_account({"id": "chk", "institution_id": "bank_us", "name": "Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 55_000.0})
    repo.upsert_account({"id": "cc", "institution_id": "bank_us", "name": "Card", "account_type": "credit_card", "tax_bucket": "debt", "currency": "USD", "balance_local": -5_000.0})

    # 2. Taxable Brokerage ($200k holding with exact 50% embedded gain: cost_basis = $100k)
    repo.upsert_account({"id": "tax_acct", "institution_id": "broker_us", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 0.0})
    repo.upsert_holding(
        {
            "account_id": "tax_acct",
            "as_of_date": "2026-06-15",
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "name": "S&P 500 ETF",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 400.0,
            "cost_basis_local": 100_000.0,
            "market_price_local": 500.0,
            "market_value_local": 200_000.0,
            "market_value_usd": 200_000.0,
            "market_value_eur": round(200_000.0 / 1.15, 2),
            "source": "test",
        }
    )

    # 3. Other Investments ($80k private_note + $20k bond = $100k)
    repo.upsert_account({"id": "note_acct", "institution_id": "broker_us", "name": "Private Note", "account_type": "private_note", "tax_bucket": "taxable", "currency": "USD", "balance_local": 80_000.0})
    repo.upsert_account({"id": "bond_acct", "institution_id": "broker_us", "name": "Treasury Bond", "account_type": "bond", "tax_bucket": "taxable", "currency": "USD", "balance_local": 20_000.0})

    # 4. Private Pensions (Traditional IRA $700k + 401k $200k + EU Pension €50k + Roth IRA $150k)
    repo.upsert_account({"id": "ira_acct", "institution_id": "broker_us", "name": "Trad IRA", "account_type": "traditional_ira", "tax_bucket": "tax_deferred", "currency": "USD", "balance_local": 700_000.0})
    repo.upsert_account({"id": "k401_acct", "institution_id": "broker_us", "name": "401k", "account_type": "401k", "tax_bucket": "tax_deferred", "currency": "USD", "balance_local": 200_000.0})
    repo.upsert_account({"id": "eu_pen_acct", "institution_id": "broker_us", "name": "EU Pension", "account_type": "eu_pension", "tax_bucket": "eu_pension", "currency": "EUR", "balance_local": 50_000.0})
    repo.upsert_account({"id": "roth_acct", "institution_id": "broker_us", "name": "Roth IRA", "account_type": "roth_ira", "tax_bucket": "tax_free", "currency": "USD", "balance_local": 150_000.0})

    # 5. Primary Residence ($900k equity — MUST be excluded from starting portfolio!) + Rental Property
    repo.upsert_property({"id": "p_home", "name": "Primary Home", "property_role": "primary_residence", "country": "US", "currency": "USD", "estimated_value": 900_000.0})
    repo.upsert_property({"id": "r_rent", "name": "Demo Rental", "property_role": "managed_rental", "country": "US", "currency": "USD", "estimated_value": 300_000.0, "monthly_rent_target": 2_000.0, "annual_property_tax": 2_400.0, "annual_insurance": 1_200.0})

    base_pa = PlanningAssumptions(
        current_age=60,
        retirement_age=60,
        life_expectancy=85,
        annual_spend=100_000.0,
        annual_spend_currency="USD",
        expected_equity_return_real=0.05,
        expected_bond_return_real=0.02,
        social_security_age=67,
        social_security_annual_usd=30_000.0,
        eu_pension_age=65,
        eu_pension_annual_eur=10_000.0,
        rental_vacancy_rate=0.05,
        rental_maintenance_pct=0.08,
        rental_capex_pct=0.05,
        effective_income_tax_rate=0.25,
        capital_gains_tax_rate=0.20,
    )
    zero_tax_pa = base_pa.model_copy(update={"effective_income_tax_rate": 0.0, "capital_gains_tax_rate": 0.0})

    sim_tax = simulate_retirement_drawdown(repo, UserProfile(planning_assumptions=base_pa), strategy="fixed_real", runs=200, seed=42)
    sim_zero = simulate_retirement_drawdown(repo, UserProfile(planning_assumptions=zero_tax_pa), strategy="fixed_real", runs=200, seed=42)

    # Verify exact 6-bucket starting split (Primary Residence $900k excluded!)
    sb = sim_tax["summary"]["starting_buckets_usd"]
    assert sb["cash"] == pytest.approx(50_000.0, abs=0.01)
    assert sb["taxable_brokerage"] == pytest.approx(200_000.0, abs=0.01)
    assert sb["other_investments"] == pytest.approx(100_000.0, abs=0.01)
    assert sb["private_pensions"] == pytest.approx(700_000.0 + 200_000.0 + 50_000.0 * 1.15 + 150_000.0, abs=0.5)
    assert sim_tax["inputs"]["initial_taxable_gain_ratio_pct"] == pytest.approx(50.0, abs=0.1)

    # Verify exact-cent per-row identity across every year in cashflow_bridge
    bridge = sim_tax["cashflow_bridge"]
    assert len(bridge) == 26  # ages 60..85 inclusive
    for row in bridge:
        cat_sum = round(
            row["taxable_brokerage_usd"]
            + row["cash_usd"]
            + row["private_pensions_usd"]
            + row["govt_pension_usd"]
            + row["rental_properties_usd"]
            + row["other_investments_usd"],
            2,
        )
        assert row["total_withdraw_usd"] == pytest.approx(cat_sum, abs=0.005)
        assert row["estimated_cap_gains_tax_usd"] >= 0.0
        assert row["estimated_income_tax_usd"] >= 0.0
        assert row["excess_reinvested_usd"] >= 0.0
        if row["ending_balance_usd"] > 0.01:
            net_after_tax = row["total_withdraw_usd"] - row["estimated_cap_gains_tax_usd"] - row["estimated_income_tax_usd"]
            assert net_after_tax == pytest.approx(row["total_spend_usd"] + row["excess_reinvested_usd"], abs=0.05)

    # Year 1 (age 60): Cash ($50k) drawn first at 0% tax, then Taxable Brokerage (50% gain @ 20% CG = 10% eff tax)
    # Rental gross $24,000 * (1 - 0.18) - $3,600 = $16,080; income tax on rental = $16,080 * 0.25 = $4,020 -> net rental = $12,060
    # After-tax gap = $100,000 - $12,060 = $87,940; Cash covers $50,000 (0 tax); remaining $37,940 from Taxable Brokerage
    # Gross taxable draw = 37,940 / (1 - 0.50 * 0.20) = 37,940 / 0.90 = 42,155.56; CG tax = 4,215.56
    row0 = bridge[0]
    assert row0["cash_usd"] == pytest.approx(50_000.0, abs=0.05)
    assert row0["rental_properties_usd"] == pytest.approx(16_080.0, abs=0.5)
    assert row0["govt_pension_usd"] == pytest.approx(0.0)
    assert row0["estimated_income_tax_usd"] == pytest.approx(4_020.0, abs=0.5)
    assert row0["taxable_brokerage_usd"] == pytest.approx(42_155.56, abs=1.0)
    assert row0["estimated_cap_gains_tax_usd"] == pytest.approx(4_215.56, abs=1.0)
    assert row0["private_pensions_usd"] == pytest.approx(0.0)
    assert row0["other_investments_usd"] == pytest.approx(0.0)

    # Govt pension activates at age 65 (EU) and 67 (SS + EU); RMDs activate at age 73
    by_age = {r["age"]: r for r in bridge}
    assert by_age[65]["govt_pension_usd"] == pytest.approx(10_000.0 * 1.15, abs=0.5)
    assert by_age[67]["govt_pension_usd"] == pytest.approx(30_000.0 + 10_000.0 * 1.15, abs=0.5)
    assert by_age[73]["rmd_usd"] > 0.0
    assert by_age[73]["private_pensions_usd"] >= by_age[73]["rmd_usd"]

    # Lifetime summary totals match bridge column sums
    assert sim_tax["summary"]["lifetime_total_withdraw_usd"] == pytest.approx(
        sum(r["total_withdraw_usd"] for r in bridge), abs=0.10
    )
    assert sim_tax["summary"]["lifetime_estimated_cap_gains_tax_usd"] == pytest.approx(
        sum(r["estimated_cap_gains_tax_usd"] for r in bridge), abs=0.10
    )
    assert sim_tax["summary"]["lifetime_estimated_income_tax_usd"] == pytest.approx(
        sum(r["estimated_income_tax_usd"] for r in bridge), abs=0.10
    )

    # Taxes strictly increase total withdrawals and reduce median ending balance & SWR tiers vs 0% taxes
    assert sim_tax["summary"]["lifetime_total_withdraw_usd"] > sim_zero["summary"]["lifetime_total_withdraw_usd"]
    assert sim_tax["summary"]["median_ending_balance_usd"] < sim_zero["summary"]["median_ending_balance_usd"]
    assert sim_zero["summary"]["lifetime_estimated_cap_gains_tax_usd"] == pytest.approx(0.0)
    assert sim_zero["summary"]["lifetime_estimated_income_tax_usd"] == pytest.approx(0.0)
    for t_tax, t_zero in zip(sim_tax["safe_withdrawal_guide"]["tiers"], sim_zero["safe_withdrawal_guide"]["tiers"], strict=True):
        if t_tax["achievable"] and t_zero["achievable"]:
            assert t_tax["safe_annual_spend_usd"] <= t_zero["safe_annual_spend_usd"]

    # Excess RMD / passive cash-flow reinvestment test (huge IRA + low spend -> age-73 RMD exceeds spend -> excess_reinvested_usd > 0)
    repo_excess = LedgerRepository(tmp_path / "dd_excess.db")
    repo_excess.upsert_institution({"id": "b1", "name": "B1", "connector_type": "manual", "country_group": "US"})
    repo_excess.upsert_account({"id": "big_ira", "institution_id": "b1", "name": "Big IRA", "account_type": "traditional_ira", "tax_bucket": "tax_deferred", "currency": "USD", "balance_local": 3_000_000.0})
    pa_excess = PlanningAssumptions(
        current_age=73,
        retirement_age=73,
        life_expectancy=80,
        annual_spend=30_000.0,
        annual_spend_currency="USD",
        social_security_age=67,
        social_security_annual_usd=25_000.0,
        eu_pension_annual_eur=0.0,
        effective_income_tax_rate=0.20,
        capital_gains_tax_rate=0.15,
    )
    sim_ex = simulate_retirement_drawdown(repo_excess, UserProfile(planning_assumptions=pa_excess), strategy="fixed_real", runs=100, seed=42)
    assert sim_ex["cashflow_bridge"][0]["rmd_usd"] > 100_000.0
    assert sim_ex["cashflow_bridge"][0]["excess_reinvested_usd"] > 50_000.0

    # Roth-only portfolio incurs $0 tax on discretionary draws
    repo_roth = LedgerRepository(tmp_path / "dd_roth.db")
    repo_roth.upsert_institution({"id": "b2", "name": "B2", "connector_type": "manual", "country_group": "US"})
    repo_roth.upsert_account({"id": "only_roth", "institution_id": "b2", "name": "Roth", "account_type": "roth_ira", "tax_bucket": "tax_free", "currency": "USD", "balance_local": 500_000.0})
    pa_roth = PlanningAssumptions(
        current_age=60,
        retirement_age=60,
        life_expectancy=65,
        annual_spend=40_000.0,
        annual_spend_currency="USD",
        social_security_annual_usd=0.0,
        eu_pension_annual_eur=0.0,
        effective_income_tax_rate=0.30,
        capital_gains_tax_rate=0.20,
    )
    sim_roth = simulate_retirement_drawdown(repo_roth, UserProfile(planning_assumptions=pa_roth), strategy="fixed_real", runs=100, seed=42)
    for r in sim_roth["cashflow_bridge"]:
        assert r["private_pensions_usd"] == pytest.approx(40_000.0, abs=0.05)
        assert r["estimated_cap_gains_tax_usd"] == pytest.approx(0.0)
        assert r["estimated_income_tax_usd"] == pytest.approx(0.0)


def test_drawdown_underwater_basis_rental_debt_and_accumulation_cg_tax_regressions(tmp_path: Path) -> None:
    """Regressions for underwater pro-rata cost basis, rental debt-schedule accuracy, bucket edge cases, and accumulation capital_gains_tax_rate."""
    import numpy as np

    from financial_planner.engines import drawdown as dd_mod
    from financial_planner.engines.real_estate import project_stabilized_rental_cashflows
    from financial_planner.profile import PlanningAssumptions

    # 1. Underwater pro-rata cost-basis regression (scalar + vectorized parity):
    # Start $100k taxable ($100k basis), Year 0: $0 spend, -50% crash -> $50k value, $100k basis.
    # Year 1: draw $45k (90% of shares) -> $5k value, $10k true pro-rata basis; then +200% rebound -> $15k value, $10k basis.
    # Year 2: liquidate remaining $15k at 20% CG tax -> realized gain = $5k -> exact CG tax = $1,000, net after tax = $14,000.
    init_b = np.array([0.0, 100_000.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
    rets = np.array([-0.50, 2.00, 0.0], dtype=np.float64)
    step_y1 = dd_mod._execute_single_year_step(
        cash=0.0,
        taxable=50_000.0,
        taxable_basis=100_000.0,
        other_inv=0.0,
        other_basis=0.0,
        tax_def=0.0,
        eu_pen=0.0,
        tax_free=0.0,
        age=61,
        rental_net=0.0,
        govt_pension=0.0,
        target_spend=45_000.0,
        strategy="fixed_real",
        mu_port=0.05,
        life_expectancy=85,
        inc_rate=0.0,
        cg_rate=0.20,
    )
    assert step_y1["taxable"] == pytest.approx(5_000.0, abs=0.01)
    assert step_y1["taxable_basis"] == pytest.approx(10_000.0, abs=0.01)
    assert step_y1["cg_tax"] == pytest.approx(0.0, abs=0.01)

    # After +200% rebound: taxable=$15k, basis=$10k -> liquidating all $15k realizes $5k gain -> $1,000 CG tax
    step_y2 = dd_mod._execute_single_year_step(
        cash=0.0,
        taxable=step_y1["taxable"] * 3.0,
        taxable_basis=step_y1["taxable_basis"],
        other_inv=0.0,
        other_basis=0.0,
        tax_def=0.0,
        eu_pen=0.0,
        tax_free=0.0,
        age=62,
        rental_net=0.0,
        govt_pension=0.0,
        target_spend=14_000.0,
        strategy="fixed_real",
        mu_port=0.05,
        life_expectancy=85,
        inc_rate=0.0,
        cg_rate=0.20,
    )
    assert step_y2["draw_tax"] == pytest.approx(15_000.0, abs=0.01)
    assert step_y2["cg_tax"] == pytest.approx(1_000.0, abs=0.01)
    assert step_y2["taxable"] == pytest.approx(0.0, abs=0.01)

    # Verify scalar vs vectorized parity over a crash-then-rebound path
    bals_s, _, _, dep_s = dd_mod._simulate_single_path(
        init_buckets=init_b,
        returns=rets,
        ages=[60, 61, 62],
        years=[2030, 2031, 2032],
        base_spend_usd=10_000.0,
        rental_net_by_year=[0.0, 0.0, 0.0],
        pensions_by_year=[0.0, 0.0, 0.0],
        payoff_notes_by_year={},
        strategy="fixed_real",
        mu_port=0.05,
        life_expectancy=62,
        init_bases=(100_000.0, 0.0),
        income_tax_rate=0.22,
        cap_gains_tax_rate=0.20,
    )
    mat_v, surv_v = dd_mod._run_mc_vectorized(
        init_buckets=init_b,
        port_returns=rets.reshape(1, -1),
        ages=[60, 61, 62],
        base_spend_usd=10_000.0,
        rental_net_by_year=[0.0, 0.0, 0.0],
        pensions_by_year=[0.0, 0.0, 0.0],
        strategy="fixed_real",
        mu_port=0.05,
        life_exp=62,
        record_matrix=True,
        init_bases=(100_000.0, 0.0),
        income_tax_rate=0.22,
        cap_gains_tax_rate=0.20,
    )
    assert mat_v is not None
    assert np.allclose(mat_v[0], bals_s, atol=1e-4)
    assert bool(surv_v[0]) == (dep_s is None)

    # 2. Stabilized rental debt-schedule regressions:
    # (a) Cross-currency EUR rental + USD mortgage under fx_scale=1.25 -> zero phantom debt post-payoff
    # (b) TTM extra principal curtailment -> active mortgage schedule used instead of inflated TTM debt
    # (c) Recently paid-off mortgage (principal_balance=0) with TTM ledger payments -> $0 forward debt
    # (d) Explicit None debt_service_pi_usd in expense_breakdown -> no TypeError
    pa_rent = PlanningAssumptions(
        rental_vacancy_rate=0.05,
        rental_maintenance_pct=0.08,
        rental_capex_pct=0.05,
        rental_management_fee_pct=0.0,
        rental_real_growth_rate=0.0,
    )
    re_edge = {
        "primary_residences": [],
        "rentals": [
            {
                "id": "r_xc",
                "name": "Cross-CCY Rental",
                "property_role": "self_managed_rental",
                "currency": "EUR",
                "annual_gross_rent_usd": 24_000.0,
                "annual_debt_service_usd": 12_000.0,
                "expense_breakdown": {
                    "vacancy_loss_usd": 0.0,
                    "management_fee_usd": 0.0,
                    "taxes_insurance_usd": 2_400.0,
                    "hoa_usd": 0.0,
                    "utilities_other_usd": 0.0,
                    "debt_service_pi_usd": 12_000.0,
                },
                "mortgages": [
                    {
                        "id": "m_usd",
                        "currency": "USD",
                        "principal_balance_usd": 50_000.0,
                        "monthly_pi_usd": 1_000.0,
                        "months_remaining": 48,
                        "amortizing": True,
                        "projected_payoff_date": "2030-06-01",
                    }
                ],
            },
            {
                "id": "r_curtail",
                "name": "Curtailed Rental",
                "property_role": "managed_rental",
                "currency": "USD",
                "annual_gross_rent_usd": 24_000.0,
                "annual_debt_service_usd": 18_000.0,  # includes $6k one-off curtailment
                "expense_breakdown": {
                    "vacancy_loss_usd": 0.0,
                    "management_fee_usd": 0.0,
                    "taxes_insurance_usd": 0.0,
                    "hoa_usd": 0.0,
                    "utilities_other_usd": 0.0,
                    "debt_service_pi_usd": 18_000.0,
                },
                "mortgages": [
                    {
                        "id": "m_curt",
                        "currency": "USD",
                        "principal_balance_usd": 40_000.0,
                        "monthly_pi_usd": 1_000.0,
                        "months_remaining": 40,
                        "amortizing": True,
                        "projected_payoff_date": "2030-01-01",
                    }
                ],
            },
            {
                "id": "r_paid",
                "name": "Recently Paid-Off Rental",
                "property_role": "managed_rental",
                "currency": "USD",
                "annual_gross_rent_usd": 24_000.0,
                "annual_debt_service_usd": 12_000.0,
                "expense_breakdown": {
                    "vacancy_loss_usd": 0.0,
                    "management_fee_usd": 0.0,
                    "taxes_insurance_usd": 0.0,
                    "hoa_usd": 0.0,
                    "utilities_other_usd": 0.0,
                    "debt_service_pi_usd": None,
                },
                "mortgages": [
                    {
                        "id": "m_zero",
                        "currency": "USD",
                        "principal_balance_usd": 0.02,  # penny residual with months_remaining=0 must still be treated as paid off
                        "monthly_pi_usd": 1_000.0,
                        "months_remaining": 0,
                        "amortizing": True,
                        "projected_payoff_date": None,
                    }
                ],
            },
        ],
    }
    # Expected per-property (gross * 0.82):
    # r_xc (EUR, fx_scale=1.25): gross 30000*0.82 = 24600 - 3000 (tax/ins*1.25) - 12000 (USD loan) = 9600 pre, 21600 post
    # r_curtail (USD): 24000*0.82 = 19680 - 12000 (scheduled P&I, NOT 18000) = 7680 pre, 19680 post
    # r_paid (USD): 24000*0.82 = 19680 - 0 (paid off) = 19680 both years
    cf_edge, _, _ = project_stabilized_rental_cashflows(re_edge, pa_rent, years=[2026, 2031], base_year=2026, fx_scale=1.25)
    assert cf_edge[0] == pytest.approx(9_600.0 + 7_680.0 + 19_680.0, abs=0.5)
    assert cf_edge[1] == pytest.approx(21_600.0 + 19_680.0 + 19_680.0, abs=0.5)

    # 3. Bucket & cost-basis edge cases: unpriced holding, margin debit, CASH:USD, duplicate-ticker open_tax_lots,
    # shadow/excluded account omission, and actual other_investments_usd > 0 draw with embedded gain
    repo_b = LedgerRepository(tmp_path / "dd_bucket_edge.db")
    repo_b.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.10, "test")
    repo_b.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    # Taxable brokerage with $200k holding ($150k basis), unpriced $0 holding ($50k basis), CASH:USD ($10k, no basis),
    # and -$80k margin debit -> net equity $130k, true basis = $150k + $10k - $80k = $80k -> unrealized gain = $50k
    repo_b.upsert_account({"id": "tax_margin", "institution_id": "b1", "name": "Margin Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": -80_000.0})
    repo_b.upsert_holding({"account_id": "tax_margin", "as_of_date": "2026-06-15", "ticker": "VOO", "normalized_ticker": "VOO", "name": "VOO", "asset_category": "S&P 500", "currency": "USD", "quantity": 400.0, "cost_basis_local": 150_000.0, "market_price_local": 500.0, "market_value_local": 200_000.0, "market_value_usd": 200_000.0, "market_value_eur": 181_818.18, "source": "test"})
    repo_b.upsert_holding({"account_id": "tax_margin", "as_of_date": "2026-06-15", "ticker": "DELIST", "normalized_ticker": "DELIST", "name": "Unpriced", "asset_category": "US Equity", "currency": "USD", "quantity": 100.0, "cost_basis_local": 50_000.0, "market_price_local": 0.0, "market_value_local": 0.0, "market_value_usd": 0.0, "market_value_eur": 0.0, "source": "test"})
    repo_b.upsert_holding({"account_id": "tax_margin", "as_of_date": "2026-06-15", "ticker": "CASH:USD", "normalized_ticker": "CASH:USD", "name": "Sweep Cash", "asset_category": "Uncategorized", "currency": "USD", "quantity": 10_000.0, "cost_basis_local": 0.0, "market_price_local": 1.0, "market_value_local": 10_000.0, "market_value_usd": 10_000.0, "market_value_eur": 9_090.91, "source": "test"})
    # Other Investments with open_tax_lots fallback (holding has cost_basis_local=0, lot has $40k basis on $80k MV -> 50% gain)
    repo_b.upsert_account({"id": "other_bond", "institution_id": "b1", "name": "Other Inv", "account_type": "bond", "tax_bucket": "taxable", "currency": "USD", "balance_local": 0.0})
    repo_b.upsert_holding({"account_id": "other_bond", "as_of_date": "2026-06-15", "ticker": "BND", "normalized_ticker": "BND", "name": "Bond ETF", "asset_category": "US Fixed Income", "currency": "USD", "quantity": 800.0, "cost_basis_local": 0.0, "market_price_local": 100.0, "market_value_local": 80_000.0, "market_value_usd": 80_000.0, "market_value_eur": 72_727.27, "source": "test"})
    repo_b.insert_tax_lot({"account_id": "other_bond", "normalized_ticker": "BND", "acquired_date": "2020-01-01", "quantity": 800.0, "cost_basis_local": 40_000.0, "cost_basis_usd": 40_000.0, "currency": "USD", "is_open": 1, "source": "test"})
    # Shadow duplicate + user-excluded accounts MUST be omitted from starting buckets
    repo_b.upsert_account({"id": "shadow_acct", "institution_id": "b1", "name": "Shadow", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 500_000.0, "dedup_group": "g1", "is_dedup_primary": 0})
    repo_b.upsert_account({"id": "excl_acct", "institution_id": "b1", "name": "Excluded", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 500_000.0, "include_in_net_worth": 0})

    pa_edge = PlanningAssumptions(
        current_age=60,
        retirement_age=60,
        life_expectancy=62,
        annual_spend=150_000.0,  # exceeds $130k taxable so it must draw from Other Investments too!
        annual_spend_currency="USD",
        social_security_annual_usd=0.0,
        eu_pension_annual_eur=0.0,
        effective_income_tax_rate=0.0,
        capital_gains_tax_rate=0.20,
    )
    sim_edge = simulate_retirement_drawdown(repo_b, UserProfile(planning_assumptions=pa_edge), strategy="fixed_real", runs=100, seed=42)
    assert sim_edge["summary"]["starting_buckets_usd"]["taxable_brokerage"] == pytest.approx(130_000.0, abs=0.01)
    assert sim_edge["summary"]["starting_buckets_usd"]["other_investments"] == pytest.approx(80_000.0, abs=0.01)
    assert sim_edge["summary"]["starting_buckets_usd"]["cash"] == pytest.approx(0.0, abs=0.01)
    # Taxable unrealized gain = $50k on $130k -> 38.46%
    assert sim_edge["inputs"]["initial_taxable_gain_ratio_pct"] == pytest.approx((50_000.0 / 130_000.0) * 100.0, abs=0.1)
    # Year 1 drains all $130k taxable (CG tax = $50k * 20% = $10k -> $120k net) + remaining $30k net from Other (50% gain @ 20% -> $30k / 0.9 = $33,333.33 gross, $3,333.33 CG tax)
    r0 = sim_edge["cashflow_bridge"][0]
    assert r0["taxable_brokerage_usd"] == pytest.approx(130_000.0, abs=0.5)
    assert r0["other_investments_usd"] == pytest.approx(33_333.33, abs=1.0)
    assert r0["estimated_cap_gains_tax_usd"] == pytest.approx(13_333.33, abs=1.0)

    # 4. Non-vacuous accumulation.py capital_gains_tax_rate verification (mortgage_vs_invest + RSU diversification_schedule)
    repo_acc = LedgerRepository(tmp_path / "acc_cg.db")
    repo_acc.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.10, "test")
    repo_acc.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo_acc.upsert_account({"id": "t1", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 0.0})
    repo_acc.upsert_holding({"account_id": "t1", "as_of_date": "2026-06-15", "ticker": "ACME", "normalized_ticker": "ACME", "name": "Acme Corp", "asset_category": "Single Stock", "currency": "USD", "quantity": 1000.0, "cost_basis_local": 40_000.0, "market_price_local": 100.0, "market_value_local": 100_000.0, "market_value_usd": 100_000.0, "market_value_eur": 90_909.09, "source": "test"})
    repo_acc.upsert_holding({"account_id": "t1", "as_of_date": "2026-06-15", "ticker": "VOO", "normalized_ticker": "VOO", "name": "VOO", "asset_category": "S&P 500", "currency": "USD", "quantity": 200.0, "cost_basis_local": 100_000.0, "market_price_local": 500.0, "market_value_local": 100_000.0, "market_value_usd": 100_000.0, "market_value_eur": 90_909.09, "source": "test"})
    repo_acc.upsert_property({"id": "p1", "name": "Home", "property_role": "primary_residence", "country": "US", "currency": "USD", "estimated_value": 400_000.0})
    repo_acc.upsert_mortgage({"id": "m1", "property_id": "p1", "currency": "USD", "principal_balance": 200_000.0, "interest_rate_pct": 4.5, "monthly_pi": 1_200.0})

    acc_0 = simulate_working_years_plan(
        repo_acc,
        UserProfile(planning_assumptions=PlanningAssumptions(capital_gains_tax_rate=0.0)),
        monthly_surplus_usd=3_000.0,
        horizon_years=10,
        extra_mortgage_usd=500.0,
    )
    acc_30 = simulate_working_years_plan(
        repo_acc,
        UserProfile(planning_assumptions=PlanningAssumptions(capital_gains_tax_rate=0.30)),
        monthly_surplus_usd=3_000.0,
        horizon_years=10,
        extra_mortgage_usd=500.0,
    )
    assert acc_0["diversification_schedule"][0]["annual_tranches"][0]["est_ltcg_tax_usd"] == pytest.approx(0.0)
    assert acc_30["diversification_schedule"][0]["annual_tranches"][0]["est_ltcg_tax_usd"] > 0.0
    assert acc_30["mortgage_vs_invest"]["net_invest_advantage_usd"] < acc_0["mortgage_vs_invest"]["net_invest_advantage_usd"]


def test_drawdown_excess_credit_card_debt_cascades_across_buckets(tmp_path: Path) -> None:
    """Excess credit-card debt above checking/savings cash must deduct from remaining buckets rather than vanishing."""
    from financial_planner.engines.drawdown import _compute_initial_drawdown_buckets, simulate_retirement_drawdown
    from financial_planner.engines.net_worth import compute_net_worth_summary
    from financial_planner.profile import PlanningAssumptions

    pa = PlanningAssumptions(
        current_age=65,
        retirement_age=65,
        life_expectancy=70,
        annual_spend=30_000.0,
        annual_spend_currency="USD",
        social_security_annual_usd=0.0,
        eu_pension_annual_eur=0.0,
        effective_income_tax_rate=0.0,
        capital_gains_tax_rate=0.20,
    )

    # 1. PR #160 example: $5k checking, $20k card debt, $500k taxable ($300k basis -> 40% embedded gain)
    repo1 = LedgerRepository(tmp_path / "cc_excess_1.db")
    repo1.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.10, "test")
    repo1.upsert_institution({"id": "b1", "name": "Bank & Broker", "connector_type": "manual", "country_group": "US"})
    repo1.upsert_account({"id": "chk", "institution_id": "b1", "name": "Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 5_000.0})
    repo1.upsert_account({"id": "cc", "institution_id": "b1", "name": "Card", "account_type": "credit_card", "tax_bucket": "debt", "currency": "USD", "balance_local": -20_000.0})
    repo1.upsert_account({"id": "tax", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 0.0})
    repo1.upsert_holding({"account_id": "tax", "as_of_date": "2026-06-15", "ticker": "VTI", "normalized_ticker": "VTI", "name": "VTI", "asset_category": "US Equity", "currency": "USD", "quantity": 2_000.0, "cost_basis_local": 300_000.0, "market_price_local": 250.0, "market_value_local": 500_000.0, "market_value_usd": 500_000.0, "market_value_eur": 454_545.45, "source": "test"})

    nw1 = compute_net_worth_summary(repo1, currency="USD", persist_snapshot=False)
    sim1 = simulate_retirement_drawdown(repo1, UserProfile(planning_assumptions=pa), strategy="fixed_real", runs=100, seed=42)
    expected_liquid_investable = nw1["totals"]["cash_usd"] + nw1["totals"]["brokers_usd"] + nw1["totals"]["retirement_usd"]
    assert expected_liquid_investable == pytest.approx(485_000.0, abs=0.01)
    assert sim1["summary"]["starting_portfolio_at_retirement_usd"] == pytest.approx(485_000.0, abs=0.01)
    assert sim1["summary"]["starting_buckets_usd"]["cash"] == pytest.approx(0.0, abs=0.01)
    assert sim1["summary"]["starting_buckets_usd"]["taxable_brokerage"] == pytest.approx(485_000.0, abs=0.01)
    # Embedded gain ratio is preserved pro-rata (300k / 500k = 60% basis -> 40% gain)
    assert sim1["inputs"]["initial_taxable_gain_ratio_pct"] == pytest.approx(40.0, abs=0.05)

    # 2. Multi-bucket cascade: $5k checking, $60k card debt (deficit $55k) across $20k taxable, $30k other, $100k 401k
    repo2 = LedgerRepository(tmp_path / "cc_excess_2.db")
    repo2.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.10, "test")
    repo2.upsert_institution({"id": "b1", "name": "Bank & Broker", "connector_type": "manual", "country_group": "US"})
    repo2.upsert_account({"id": "chk", "institution_id": "b1", "name": "Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 5_000.0})
    repo2.upsert_account({"id": "cc", "institution_id": "b1", "name": "Card", "account_type": "credit_card", "tax_bucket": "debt", "currency": "USD", "balance_local": 60_000.0})
    repo2.upsert_account({"id": "tax", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 20_000.0})
    repo2.upsert_account({"id": "oth", "institution_id": "b1", "name": "Bond", "account_type": "bond", "tax_bucket": "taxable", "currency": "USD", "balance_local": 30_000.0})
    repo2.upsert_account({"id": "ira", "institution_id": "b1", "name": "401k", "account_type": "401k", "tax_bucket": "tax_deferred", "currency": "USD", "balance_local": 100_000.0})

    sim2 = simulate_retirement_drawdown(repo2, UserProfile(planning_assumptions=pa), strategy="fixed_real", runs=100, seed=42)
    assert sim2["summary"]["starting_portfolio_at_retirement_usd"] == pytest.approx(95_000.0, abs=0.01)
    assert sim2["summary"]["starting_buckets_usd"]["cash"] == pytest.approx(0.0, abs=0.01)
    assert sim2["summary"]["starting_buckets_usd"]["taxable_brokerage"] == pytest.approx(0.0, abs=0.01)
    assert sim2["summary"]["starting_buckets_usd"]["other_investments"] == pytest.approx(0.0, abs=0.01)
    assert sim2["summary"]["starting_buckets_usd"]["private_pensions"] == pytest.approx(95_000.0, abs=0.01)

    # 3. Total wipeout: $5k checking, $100k card debt, $50k taxable -> starting portfolio must be $0 (no fallback resurrection!)
    repo3 = LedgerRepository(tmp_path / "cc_excess_3.db")
    repo3.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.10, "test")
    repo3.upsert_institution({"id": "b1", "name": "Bank & Broker", "connector_type": "manual", "country_group": "US"})
    repo3.upsert_account({"id": "chk", "institution_id": "b1", "name": "Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 5_000.0})
    repo3.upsert_account({"id": "cc", "institution_id": "b1", "name": "Card", "account_type": "credit_card", "tax_bucket": "debt", "currency": "USD", "balance_local": -100_000.0})
    repo3.upsert_account({"id": "tax", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 50_000.0})

    sim3 = simulate_retirement_drawdown(repo3, UserProfile(planning_assumptions=pa), strategy="fixed_real", runs=100, seed=42)
    assert sim3["summary"]["starting_portfolio_at_retirement_usd"] == pytest.approx(0.0, abs=0.01)
    assert sim3["summary"]["starting_buckets_usd"]["taxable_brokerage"] == pytest.approx(0.0, abs=0.01)
    assert sim3["summary"]["success_probability_pct"] == pytest.approx(0.0, abs=0.01)

    # 4. Empty-accounts fallback path with negative nw cash_usd also deducts deficit from fallback buckets
    repo_empty = LedgerRepository(tmp_path / "cc_excess_empty.db")
    buckets_fb, tb_fb, _ = _compute_initial_drawdown_buckets(
        repo_empty,
        {
            "totals": {"cash_usd": -15_000.0, "brokers_usd": 500_000.0, "retirement_usd": 0.0},
            "tax_buckets_usd": {"taxable": 500_000.0},
        },
    )
    assert float(buckets_fb.sum()) == pytest.approx(485_000.0, abs=0.01)
    assert float(buckets_fb[0]) == pytest.approx(0.0, abs=0.01)
    assert float(buckets_fb[1]) == pytest.approx(485_000.0, abs=0.01)
    assert tb_fb == pytest.approx(485_000.0 * 0.65, abs=0.01)

    # 5. Negative non-cash bucket (underwater margin brokerage: $20k VTI - $50k margin = -$30k) deducts from positive cash
    repo_margin = LedgerRepository(tmp_path / "margin_deficit.db")
    repo_margin.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.10, "test")
    repo_margin.upsert_institution({"id": "b1", "name": "Bank & Broker", "connector_type": "manual", "country_group": "US"})
    repo_margin.upsert_account({"id": "chk", "institution_id": "b1", "name": "Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 100_000.0})
    repo_margin.upsert_account({"id": "mrg", "institution_id": "b1", "name": "Margin", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": -50_000.0})
    repo_margin.upsert_holding({"account_id": "mrg", "as_of_date": "2026-06-15", "ticker": "VTI", "normalized_ticker": "VTI", "name": "VTI", "asset_category": "US Equity", "currency": "USD", "quantity": 100.0, "cost_basis_local": 20_000.0, "market_price_local": 200.0, "market_value_local": 20_000.0, "market_value_usd": 20_000.0, "market_value_eur": 18_181.82, "source": "test"})

    nw_m = compute_net_worth_summary(repo_margin, currency="USD", persist_snapshot=False)
    sim_m = simulate_retirement_drawdown(repo_margin, UserProfile(planning_assumptions=pa), strategy="fixed_real", runs=100, seed=42)
    assert nw_m["totals"]["cash_usd"] + nw_m["totals"]["brokers_usd"] == pytest.approx(70_000.0, abs=0.01)
    assert sim_m["summary"]["starting_portfolio_at_retirement_usd"] == pytest.approx(70_000.0, abs=0.01)
    assert sim_m["summary"]["starting_buckets_usd"]["cash"] == pytest.approx(70_000.0, abs=0.01)
    assert sim_m["summary"]["starting_buckets_usd"]["taxable_brokerage"] == pytest.approx(0.0, abs=0.01)

    # 6. Underwater cost basis ($50k MV, $80k cost basis) is preserved across 10y pre-retirement compounding (no phantom gains)
    repo_uw = LedgerRepository(tmp_path / "underwater_basis.db")
    repo_uw.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.10, "test")
    repo_uw.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo_uw.upsert_account({"id": "tax", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 0.0})
    repo_uw.upsert_holding({"account_id": "tax", "as_of_date": "2026-06-15", "ticker": "VTI", "normalized_ticker": "VTI", "name": "VTI", "asset_category": "US Equity", "currency": "USD", "quantity": 500.0, "cost_basis_local": 80_000.0, "market_price_local": 100.0, "market_value_local": 50_000.0, "market_value_usd": 50_000.0, "market_value_eur": 45_454.55, "source": "test"})

    pa_uw = PlanningAssumptions(
        current_age=55,
        retirement_age=65,
        life_expectancy=67,
        annual_spend=85_000.0,
        annual_spend_currency="USD",
        social_security_annual_usd=0.0,
        eu_pension_annual_eur=0.0,
        effective_income_tax_rate=0.0,
        capital_gains_tax_rate=0.20,
    )
    sim_uw = simulate_retirement_drawdown(
        repo_uw,
        UserProfile(planning_assumptions=pa_uw),
        strategy="fixed_real",
        runs=100,
        seed=42,
        expected_real_return=0.05,
    )
    expected_ret_val = 50_000.0 * (1.05 ** 10)  # 81,444.73
    expected_gain_ratio_pct = ((expected_ret_val - 80_000.0) / expected_ret_val) * 100.0  # ~1.77%
    assert sim_uw["summary"]["starting_portfolio_at_retirement_usd"] == pytest.approx(expected_ret_val, abs=0.05)
    assert sim_uw["inputs"]["initial_taxable_gain_ratio_pct"] == pytest.approx(expected_gain_ratio_pct, abs=0.05)
    # Year-1 full liquidation CG tax is 20% of ~$1,444.73 (~$288.95), NOT 20% of $31,444.73 (~$6,288.95)
    assert sim_uw["cashflow_bridge"][0]["estimated_cap_gains_tax_usd"] == pytest.approx(
        (expected_ret_val - 80_000.0) * 0.20, abs=1.0
    )

    # 7. Underwater AT retirement (current_age == retirement_age): basis > MV must survive _normalize_bucket_inputs
    #    and simulate_retirement_drawdown into in-retirement recovery without fabricating phantom gains
    import numpy as np

    from financial_planner.engines.drawdown import _normalize_bucket_inputs

    b6_norm, tb_norm, ob_norm = _normalize_bucket_inputs(
        np.array([0.0, 50_000.0, 40_000.0, 0.0, 0.0, 0.0]), (80_000.0, 60_000.0)
    )
    assert tb_norm == pytest.approx(80_000.0, abs=0.01)
    assert ob_norm == pytest.approx(60_000.0, abs=0.01)

    pa_uw_now = PlanningAssumptions(
        current_age=65,
        retirement_age=65,
        life_expectancy=69,
        annual_spend=10_000.0,
        annual_spend_currency="USD",
        social_security_annual_usd=0.0,
        eu_pension_annual_eur=0.0,
        effective_income_tax_rate=0.0,
        capital_gains_tax_rate=0.20,
    )
    # Year 0: $50k MV, $80k basis, draw $10k (0% CG tax, remaining $40k MV / $64k basis).
    # Grow 25% -> Year 1: $50k MV, $64k basis (STILL underwater -> 0% CG tax on Year 1 draw!).
    # If basis had been clamped to $50k at retirement, Year 1 would have $40k basis on $50k MV -> 20% gain -> ~$416.67 phantom CG tax!
    sim_uw_now = simulate_retirement_drawdown(
        repo_uw,
        UserProfile(planning_assumptions=pa_uw_now),
        strategy="fixed_real",
        runs=100,
        seed=42,
        expected_real_return=0.25,
    )
    assert sim_uw_now["cashflow_bridge"][0]["estimated_cap_gains_tax_usd"] == pytest.approx(0.0, abs=0.01)
    assert sim_uw_now["cashflow_bridge"][1]["estimated_cap_gains_tax_usd"] == pytest.approx(0.0, abs=0.01)

    # 8. Empty-accounts fallback with empty tax_buckets_usd & positive cash_usd + negative/positive brokers_usd
    buckets_fb_neg, _, _ = _compute_initial_drawdown_buckets(
        repo_empty,
        {
            "totals": {"cash_usd": 100_000.0, "brokers_usd": -30_000.0, "retirement_usd": 0.0},
            "tax_buckets_usd": {},
        },
    )
    assert float(buckets_fb_neg.sum()) == pytest.approx(70_000.0, abs=0.01)
    assert float(buckets_fb_neg[0]) == pytest.approx(70_000.0, abs=0.01)
    assert float(buckets_fb_neg[1]) == pytest.approx(0.0, abs=0.01)

    buckets_fb_pos, _, _ = _compute_initial_drawdown_buckets(
        repo_empty,
        {
            "totals": {"cash_usd": 50_000.0, "brokers_usd": 200_000.0, "retirement_usd": 0.0},
            "tax_buckets_usd": {},
        },
    )
    assert float(buckets_fb_pos.sum()) == pytest.approx(250_000.0, abs=0.01)
    assert float(buckets_fb_pos[0]) == pytest.approx(50_000.0, abs=0.01)
    assert float(buckets_fb_pos[1]) == pytest.approx(200_000.0, abs=0.01)
