"""Tests for the native Propertyware Owner Statement PDF parser (`propertyware_pdf.py`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from financial_planner.connectors.statement_parsers.appfolio_pdf import (
    is_native_propertyware_layout,
    parse_appfolio_owner_text,
    persist_parsed_owner_summary,
)
from financial_planner.connectors.statement_parsers.propertyware_pdf import parse_propertyware_owner_text
from financial_planner.db.repository import LedgerRepository

SINGLE_PROPERTY_PW_TEXT = """\
Acme Property Management
P O Box 100
Dallas, TX 75201
Jane Doe OWNER STATEMENT
123 Main St
01/01/2026 - 01/31/2026
Austin, TX 78701 United States
Portfolio Summary
Previous Balance $ 100.00
Income
General $ 0.00
100 Maple Street $ 2,000.00
Total Income $ 2,000.00
Expense
General $ 0.00
100 Maple Street $ 450.00
Total Expense $ 450.00
Other Income
General $ 0.00
100 Maple Street $ 0.00
Total Other Income $ 0.00
Other Expense
General $ 0.00
100 Maple Street $ 0.00
GGeenneerraatteedd 0022//0033//22002266,, 1100::0000 AAMM PPaaggee 11
Total Other Expense $ 0.00
Owner Contributions $ 50.00
Owner Draws $ -1,500.00
Ending Balance $ 200.00
Income And Expenses: 100 Maple Street
Income
Type Description Comments Date
Rent Tenant A 01/01/2026 $ 2,000.00
Total Income $ 2,000.00
Expense
Type Description Comments Date
Management Fees 01/20/2026 $ 200.00
Repairs-Maintenance Plumbing fix 01/15/2026 $ 150.00
Insurance:Insurance Admin Fee
Bank Transfer 01/06/2026 $ 100.00
Total Expense $ 450.00
Net Operating Income $ 1,550.00
Other Income
No Items
Total Other Income $ 0.00
Other Expense
No Items
Total Other Expense $ 0.00
Total Net Income $ 1,550.00
"""

MULTI_PROPERTY_PW_TEXT = """\
Acme Property Management
Jane Doe OWNER STATEMENT
10/01/2026 - 10/31/2026
Portfolio Summary
Previous Balance $ 500.00
Income
General $ 0.00
100 Maple Street $ 2,450.00
200 Oak Avenue $ 1,550.00
Total Income $ 4,000.00
Expense
General $ 0.00
100 Maple Street $ 810.00
200 Oak Avenue $ -122.50
Total Expense $ 687.50
Other Income
Total Other Income $ 0.00
Other Expense
Total Other Expense $ 0.00
Owner Contributions $ 0.00
Owner Draws $ -3,000.00
Ending Balance $ 812.50
Income And Expenses: 100 Maple Street
Income
Type Description Comments Date
Move Out Repairs - Resident(s) 10/27/2026 $ 1,840.00
Security Deposit Forfeit 10/27/2026 $ 610.00
Total Income $ 2,450.00
Expense
Type Description Comments Date
Security Deposit Tenant A - Security Deposit Refund
10/27/2026 $ 610.00
Refund
Repairs-Move Out Rekey locks 10/10/2026 $ 200.00
Total Expense $ 810.00
Net Operating Income $ 1,640.00
Other Income
Total Other Income $ 0.00
Other Expense
Total Other Expense $ 0.00
GGeenneerraatteedd 1111//0033//22002266,, 33::5555 PPMM PPaaggee 33
Total Net Income $ 1,640.00
Income And Expenses: 200 Oak Avenue
Income
Type Description Comments Date
Rent Tenant B 10/01/2026 $ 1,550.00
Total Income $ 1,550.00
Expense
Type Description Comments Date
Management Fee Reduction of Mgmt Fee
Jane Doe 10/05/2026 $ -200.00
Credits Credit
Management Fees 10/21/2026 $ 77.50
Total Expense $ -122.50
Net Operating Income $ 1,672.50
Other Income
Total Other Income $ 0.00
Other Expense
Total Other Expense $ 0.00
Total Net Income $ 1,672.50
"""


def test_propertyware_single_property_monthly_statement_and_checksum() -> None:
    """Single-property Propertyware statement parses line items and verifies Golden Vector #5."""
    parsed = parse_propertyware_owner_text(
        SINGLE_PROPERTY_PW_TEXT,
        filename="Owner_Statement__01_01_2026_-_01_31_2026_.pdf",
        parser_hint="propertyware_pdf",
    )
    assert parsed is not None
    parser_name, summary = parsed
    assert parser_name == "propertyware_pdf"
    assert summary["month"] == "2026-01"
    assert summary["property_name"] == "100 Maple Street"
    assert summary["gross_rent"] == 2000.00
    assert summary["management_fee"] == 300.00
    assert summary["repairs_maintenance"] == 150.00
    assert summary["taxes_insurance_hoa"] == 0.00
    assert summary["utilities_other"] == 0.00
    assert summary["noi"] == 1550.00
    assert summary["beginning_reserve"] == 100.00
    assert summary["owner_contribution"] == 50.00
    assert summary["owner_draw"] == 1500.00
    assert summary["ending_reserve"] == 200.00
    assert summary["checksum_verified"] is True
    assert summary["warnings"] == []


def test_propertyware_multi_property_wrapped_prefix_and_negative_credit(tmp_path: Path) -> None:
    """Consolidated 2-property statement splits sections, handles dateless-prefix lines & negative credits, and persists."""
    parsed = parse_propertyware_owner_text(
        MULTI_PROPERTY_PW_TEXT,
        filename="Owner_Statement__10_01_2026_-_10_31_2026_.pdf",
        parser_hint="propertyware_pdf",
    )
    assert parsed is not None
    _, summary = parsed
    assert summary["multi_property"] is True
    assert summary["sections_count"] == 2
    assert summary["month"] == "2026-10"
    assert summary["checksum_verified"] is True
    assert summary["warnings"] == []

    s1, s2 = summary["sections"]
    assert s1["property_name"] == "100 Maple Street"
    assert s1["gross_rent"] == 2450.00
    assert s1["repairs_maintenance"] == 200.00
    assert s1["utilities_other"] == 610.00
    assert s1["noi"] == 1640.00

    assert s2["property_name"] == "200 Oak Avenue"
    assert s2["gross_rent"] == 1550.00
    assert s2["management_fee"] == -122.50
    assert s2["noi"] == 1672.50

    repo = LedgerRepository(tmp_path / "ledger.db")
    with repo.connect() as conn:
        conn.execute(
            "INSERT INTO property_portals (id, name, portal_kind, platform, portal_url, country_group, parser_hint) "
            "VALUES ('pw_portal', 'Propertyware Test', 'property_manager', 'propertyware', 'https://example.test/pw', 'US', 'propertyware_pdf')"
        )
        conn.execute(
            "INSERT INTO properties (id, name, property_role, country, currency, estimated_value, pm_portal_id, statement_match_aliases_json) "
            "VALUES ('prop_maple', '100 Maple Street', 'managed_rental', 'US', 'USD', 200000, 'pw_portal', '[\"100 Maple Street\"]')"
        )
        conn.execute(
            "INSERT INTO properties (id, name, property_role, country, currency, estimated_value, pm_portal_id, statement_match_aliases_json) "
            "VALUES ('prop_oak', '200 Oak Avenue', 'managed_rental', 'US', 'USD', 180000, 'pw_portal', '[\"200 Oak Avenue\"]')"
        )
        conn.execute(
            "INSERT INTO ingested_documents (source_type, filename, file_hash_sha256, status, ingested_at) "
            "VALUES ('browser_download', 'Owner_Statement__10_01_2026_-_10_31_2026_.pdf', 'abc123', 'parsed', '2026-12-12T11:00:00Z')"
        )
        doc_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

        persisted = persist_parsed_owner_summary(
            conn,
            summary=summary,
            source_tag="propertyware_pdf",
            document_id=doc_id,
            full_text=MULTI_PROPERTY_PW_TEXT,
            portal_id="pw_portal",
        )
        assert persisted["persisted_to_cashflows"] is True
        assert persisted["matched_property_ids"] == ["prop_maple", "prop_oak"]
        rows = conn.execute(
            "SELECT property_id, month, gross_rent, management_fee, repairs_maintenance, utilities_other, checksum_verified "
            "FROM property_cashflows ORDER BY property_id"
        ).fetchall()
        assert len(rows) == 2
        assert (rows[0]["property_id"], rows[0]["month"], rows[0]["gross_rent"], rows[0]["utilities_other"]) == (
            "prop_maple",
            "2026-10",
            2450.0,
            610.0,
        )
        assert (rows[1]["property_id"], rows[1]["month"], rows[1]["gross_rent"], rows[1]["management_fee"]) == (
            "prop_oak",
            "2026-10",
            1550.0,
            -122.5,
        )


def test_propertyware_rejects_annual_statement_and_ytd_report() -> None:
    """Annual Owner Statements and YTD Cash Flow reports must return None instead of corrupting a single month."""
    annual_text = SINGLE_PROPERTY_PW_TEXT.replace("01/01/2026 - 01/31/2026", "01/01/2024 - 12/31/2024").replace(
        "Plumbing fix", "Inspection - Feb 2024"
    )
    assert (
        parse_propertyware_owner_text(
            annual_text,
            filename="Owner_Statement__01_01_2024_-_12_31_2024_.pdf",
            parser_hint="propertyware_pdf",
        )
        is None
    )

    ytd_report = "Cash Flow Detail Report - YTD\nReport Period: 01/01/2026 - 12/31/2026\nTotal Income $42,000.00"
    assert (
        parse_propertyware_owner_text(
            ytd_report,
            filename="Cash_Flow_Detail_Report_-_YTD.pdf",
            parser_hint="propertyware_pdf",
        )
        is None
    )


def test_propertyware_flags_checksum_mismatch_warning() -> None:
    """Portfolio reserve balance mismatch > $0.05 sets checksum_verified=False with a warning."""
    broken = SINGLE_PROPERTY_PW_TEXT.replace("Ending Balance $ 200.00", "Ending Balance $ 999.00")
    parsed = parse_propertyware_owner_text(broken, filename="Owner_Statement.pdf", parser_hint="propertyware_pdf")
    assert parsed is not None
    _, summary = parsed
    assert summary["checksum_verified"] is False
    assert any("checksum mismatch" in w.lower() for w in summary["warnings"])


def test_propertyware_auto_hint_white_labeled_and_negative_isolation() -> None:
    """`parser_hint='auto'` accepts white-labeled Propertyware statements and rejects AppFolio/generic text."""
    parsed = parse_propertyware_owner_text(
        SINGLE_PROPERTY_PW_TEXT,
        filename="Statement.pdf",
        parser_hint="auto",
    )
    assert parsed is not None
    assert parsed[0] == "propertyware_pdf"
    assert parsed[1]["month"] == "2026-01"

    appfolio_text = "AppFolio Owner Statement\nProperty: 100 Maple St\nStatement Period: 01/01/2026 - 01/31/2026\nTotal Income: $1,500.00"
    assert parse_propertyware_owner_text(appfolio_text, filename="Owner_Packet.pdf", parser_hint="auto") is None

    generic_text = "Monthly Brokerage Statement\nAccount Balance: $10,000.00"
    assert parse_propertyware_owner_text(generic_text, filename="broker.pdf", parser_hint="auto") is None


def test_propertyware_expense_total_mismatch_warning() -> None:
    """Discrepancy between parsed expense line items and stated Total Expense emits a warning."""
    mismatched = SINGLE_PROPERTY_PW_TEXT.replace("Total Expense $ 450.00", "Total Expense $ 950.00")
    parsed = parse_propertyware_owner_text(mismatched, filename="Owner_Statement.pdf", parser_hint="propertyware_pdf")
    assert parsed is not None
    _, summary = parsed
    assert any("expense total mismatch" in w.lower() for w in summary["warnings"])


def test_auto_chain_appfolio_declines_rejected_native_propertyware_annual_statement() -> None:
    """A rejected annual native Propertyware statement must not fall through to the AppFolio parser under `auto`."""
    annual_text = SINGLE_PROPERTY_PW_TEXT.replace("01/01/2026 - 01/31/2026", "01/01/2024 - 12/31/2024")
    assert parse_propertyware_owner_text(annual_text, filename="Statement.pdf", parser_hint="auto") is None
    assert parse_appfolio_owner_text(annual_text, filename="Statement.pdf", parser_hint="auto") is None
    # The monthly native statement is likewise left to the Propertyware parser.
    assert parse_appfolio_owner_text(SINGLE_PROPERTY_PW_TEXT, filename="Statement.pdf", parser_hint="auto") is None
    assert is_native_propertyware_layout(SINGLE_PROPERTY_PW_TEXT)
    # An AppFolio-branded statement is never claimed as native Propertyware.
    assert not is_native_propertyware_layout("AppFolio\n" + SINGLE_PROPERTY_PW_TEXT)


def test_propertyware_single_property_general_line_fails_row_checksum() -> None:
    """Portfolio-level `General` expense absent from the property section must fail the persisted row's checksum."""
    with_general = SINGLE_PROPERTY_PW_TEXT.replace(
        "Expense\nGeneral $ 0.00\n100 Maple Street $ 450.00\nTotal Expense $ 450.00",
        "Expense\nGeneral $ 25.00\n100 Maple Street $ 450.00\nTotal Expense $ 475.00",
    ).replace("Ending Balance $ 200.00", "Ending Balance $ 175.00")
    parsed = parse_propertyware_owner_text(with_general, filename="Statement.pdf", parser_hint="propertyware_pdf")
    assert parsed is not None
    _, summary = parsed
    assert summary["ending_reserve"] == 175.00
    assert summary["checksum_verified"] is False
    assert summary["checksum_discrepancy"] == 25.00
    assert any("checksum mismatch" in w.lower() for w in summary["warnings"])


def test_propertyware_multi_property_sections_must_sum_to_portfolio_totals() -> None:
    """Sections that do not sum to the portfolio Total Expense flag every row unverified with a warning."""
    with_general = MULTI_PROPERTY_PW_TEXT.replace(
        "Expense\nGeneral $ 0.00\n100 Maple Street $ 810.00",
        "Expense\nGeneral $ 40.00\n100 Maple Street $ 810.00",
    ).replace("Total Expense $ 687.50\nOther Income", "Total Expense $ 727.50\nOther Income").replace(
        "Ending Balance $ 812.50", "Ending Balance $ 772.50"
    )
    parsed = parse_propertyware_owner_text(with_general, filename="Statement.pdf", parser_hint="propertyware_pdf")
    assert parsed is not None
    _, summary = parsed
    assert summary["checksum_verified"] is False
    assert all(sec["checksum_verified"] is False for sec in summary["sections"])
    assert any("do not sum to portfolio total expense" in w.lower() for w in summary["warnings"])


def test_propertyware_debt_service_and_word_bounded_hoa_classification() -> None:
    """Mortgage lines go to `debt_service` (outside NOI) and `hoa` only matches as a whole word."""
    text = SINGLE_PROPERTY_PW_TEXT.replace(
        "Repairs-Maintenance Plumbing fix 01/15/2026 $ 150.00",
        "Mortgage Payment Loan 01/15/2026 $ 100.00\nShoal Creek Lawn Service 01/16/2026 $ 50.00",
    )
    parsed = parse_propertyware_owner_text(text, filename="Statement.pdf", parser_hint="propertyware_pdf")
    assert parsed is not None
    _, summary = parsed
    assert summary["debt_service"] == 100.00
    assert summary["management_fee"] == 300.00  # Management Fees + Insurance Admin Fee
    assert summary["taxes_insurance_hoa"] == 0.00
    assert summary["utilities_other"] == 50.00
    assert summary["noi"] == 2000.00 - 300.00 - 50.00
    assert summary["net_cashflow"] == summary["noi"] - 100.00
    assert summary["checksum_verified"] is True


def test_propertyware_centered_wrapped_row_owns_its_trailing_line() -> None:
    """A vertically centered wrapped Type cell's trailing line belongs to its own row, not the next one."""
    text = SINGLE_PROPERTY_PW_TEXT.replace(
        "Repairs-Maintenance Plumbing fix 01/15/2026 $ 150.00",
        "Repairs-\nAcme Plumbing 01/10/2026 $ 70.00\nMaintenance\nUtilities City Water 01/12/2026 $ 80.00",
    )
    parsed = parse_propertyware_owner_text(text, filename="Statement.pdf", parser_hint="propertyware_pdf")
    assert parsed is not None
    _, summary = parsed
    assert summary["repairs_maintenance"] == 70.00
    assert summary["utilities_other"] == 80.00
    assert summary["warnings"] == []


def test_pm_insurance_admin_and_renewal_fees_vs_actual_insurance_premium() -> None:
    """PM-charged insurance admin/convenience/renewal fees map to `management_fee`; policy premiums stay in `taxes_insurance_hoa`."""
    pw_text = SINGLE_PROPERTY_PW_TEXT.replace(
        "Repairs-Maintenance Plumbing fix 01/15/2026 $ 150.00",
        "Landlord Insurance Renewal 01/15/2026 $ 150.00",
    ).replace(
        "Insurance:Insurance Admin Fee\nBank Transfer 01/06/2026 $ 100.00",
        "Insurance:Insurance Insurance Convenience\nBank Transfer 01/06/2026 $ 100.00\nAdministration Fee Fee",
    )
    parsed = parse_propertyware_owner_text(pw_text, filename="Statement.pdf", parser_hint="propertyware_pdf")
    assert parsed is not None
    _, summary = parsed
    assert summary["management_fee"] == 300.00  # $200 Management Fees + $100 Insurance Admin/Convenience Fee
    assert summary["taxes_insurance_hoa"] == 150.00  # $150 Landlord Insurance Renewal (no 'fee')
    assert summary["noi"] == 1550.00

    # Also test `Insurance Convenience Fee` independently (without `Administration Fee`)
    pw_conv = SINGLE_PROPERTY_PW_TEXT.replace(
        "Insurance:Insurance Admin Fee\nBank Transfer 01/06/2026 $ 100.00",
        "Insurance Convenience Fee 01/06/2026 $ 100.00",
    )
    conv_parsed = parse_propertyware_owner_text(pw_conv, filename="Statement.pdf", parser_hint="propertyware_pdf")
    assert conv_parsed is not None
    assert conv_parsed[1]["management_fee"] == 300.00
    assert conv_parsed[1]["taxes_insurance_hoa"] == 0.00

    # AppFolio ledger layout: Insurance Contract Renewal Fee -> management_fee; Property Insurance -> taxes_insurance_hoa
    af_text = """\
AppFolio Property Manager - Owner Statement
Statement Period: 01/01/2026 - 01/31/2026
Property: 100 Maple Street
Beginning Cash Balance $100.00
01/01/2026 Rent Income $2,000.00
01/06/2026 Insurance Contract Renewal Fee $100.00
01/15/2026 Landlord Insurance Renewal $150.00
01/20/2026 Management Fees $200.00
01/25/2026 Owner Distribution $1,500.00
Ending Cash Balance $150.00
"""
    af_parsed = parse_appfolio_owner_text(af_text, filename="AppFolio_2026_01.pdf", parser_hint="appfolio_pdf")
    assert af_parsed is not None
    _, af_summary = af_parsed
    assert af_summary["management_fee"] == 300.00
    assert af_summary["taxes_insurance_hoa"] == 150.00
    assert af_summary["noi"] == 1550.00


def _parse_single_expense_row(layout: str, label: str) -> dict[str, Any]:
    """Parse a statement whose only $100.00 non-management, non-repair expense row is `label`."""
    if layout == "propertyware":
        text = SINGLE_PROPERTY_PW_TEXT.replace(
            "Insurance:Insurance Admin Fee\nBank Transfer 01/06/2026 $ 100.00",
            f"{label} 01/06/2026 $ 100.00",
        )
        parsed = parse_propertyware_owner_text(text, filename="Statement.pdf", parser_hint="propertyware_pdf")
    else:
        text = f"""\
AppFolio Property Manager - Owner Statement
Statement Period: 01/01/2026 - 01/31/2026
Property: 100 Maple Street
Beginning Cash Balance $100.00
01/01/2026 Rent Income $2,000.00
01/06/2026 {label} $100.00
01/15/2026 Plumbing repair $150.00
01/20/2026 Management Fees $200.00
01/25/2026 Owner Distribution $1,500.00
Ending Cash Balance $150.00
"""
        parsed = parse_appfolio_owner_text(text, filename="AppFolio_2026_01.pdf", parser_hint="appfolio_pdf")
    assert parsed is not None
    return parsed[1]


@pytest.mark.parametrize("layout", ["propertyware", "appfolio"])
def test_insurance_administrative_fee_is_a_management_fee(layout: str) -> None:
    """The full word `Administrative` is recognized, not only `Admin`/`Administration`."""
    summary = _parse_single_expense_row(layout, "Insurance Administrative Fee")
    assert summary["management_fee"] == 300.00
    assert summary["taxes_insurance_hoa"] == 0.00


@pytest.mark.parametrize("layout", ["propertyware", "appfolio"])
@pytest.mark.parametrize(
    ("label", "bucket", "noi"),
    [
        ("Landlord Insurance Premium incl. processing fee", "taxes_insurance_hoa", 1550.00),
        ("Mortgage Payment with insurance escrow and service fee", "debt_service", 1650.00),
        ("Loan Payment with insurance escrow and service fee", "debt_service", 1650.00),
        ("Principal and insurance escrow with processing fee", "debt_service", 1650.00),
        ("Interest and insurance escrow with processing fee", "debt_service", 1650.00),
    ],
)
def test_premium_or_debt_row_mentioning_a_fee_keeps_its_bucket(layout: str, label: str, bucket: str, noi: float) -> None:
    """An ancillary fee never moves an insurance premium or loan payment into `management_fee`."""
    summary = _parse_single_expense_row(layout, label)
    assert summary[bucket] == 100.00
    assert summary["management_fee"] == 200.00
    assert summary["noi"] == noi


def test_appfolio_debt_service_row_mentioning_a_fee_stays_debt_service() -> None:
    """AppFolio's extra `debt service` keyword gets the same protection as `mortgage`/`loan payment`."""
    summary = _parse_single_expense_row("appfolio", "Debt Service with insurance escrow and processing fee")
    assert summary["debt_service"] == 100.00
    assert summary["management_fee"] == 200.00
