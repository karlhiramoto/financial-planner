"""Per-year Cap Rate, ROE, and Maint values in Real Estate `annual_history`."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.real_estate import get_real_estate_summary

PID = "rental_hist"
THIS_YEAR = date.today().year
PAST_YEAR = THIS_YEAR - 2


def _repo(tmp_path: Path, **prop: Any) -> LedgerRepository:
    repo = LedgerRepository(tmp_path / "annual_history.db")
    repo.upsert_property(
        {
            "id": PID,
            "name": "History Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 240000.0,
            "valuation_as_of": date.today().isoformat(),
            **prop,
        }
    )
    return repo


def _add_statements(repo: LedgerRepository, year: int, months: int, *, rent: float, repairs: float = 0.0) -> None:
    for mo in range(1, months + 1):
        repo.upsert_property_cashflow(
            {
                "property_id": PID,
                "month": f"{year:04d}-{mo:02d}",
                "currency": "USD",
                "gross_rent": rent,
                "repairs_maintenance": repairs,
                "owner_draw": rent - repairs,
                "checksum_verified": True,
                "source": "appfolio_pdf",
            }
        )


def _add_ledger(repo: LedgerRepository, ym: str, entry_type: str, amount: float, **extra: Any) -> None:
    repo.upsert_property_ledger_entry(
        {
            "property_id": PID,
            "entry_date": f"{ym}-15",
            "period_month": ym,
            "entry_type": entry_type,
            "currency": "USD",
            "amount_total": amount,
            "source": "manual",
            **extra,
        }
    )


def _add_bank_tx(repo: LedgerRepository, booking_date: str, amount: float, tx_type: str) -> None:
    repo.upsert_transaction(
        {
            "account_id": "chk",
            "external_tx_id": f"{booking_date}:{tx_type}:{amount}",
            "booking_date": booking_date,
            "amount_local": amount,
            "currency": "USD",
            "amount_usd": amount,
            "amount_eur": amount,
            "merchant": "Synthetic Payee",
            "category": "Rental",
            "tx_type": tx_type,
            "property_id": PID,
            "source": "test",
        }
    )


def _add_checking(repo: LedgerRepository) -> None:
    repo.upsert_institution({"id": "bank", "name": "Synthetic Bank", "country_group": "US", "connector_type": "manual"})
    repo.upsert_account(
        {"id": "chk", "institution_id": "bank", "name": "Checking", "account_type": "checking", "currency": "USD"}
    )


def _history(repo: LedgerRepository) -> dict[int, dict[str, Any]]:
    rental = get_real_estate_summary(repo, currency="USD")["rentals"][0]
    return {row["year"]: row for row in rental["annual_history"]}


def test_partial_year_rates_are_annualized_like_the_header_while_dollars_stay_exact(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _add_statements(repo, THIS_YEAR, 3, rent=1800.0, repairs=100.0)
    _add_ledger(repo, f"{THIS_YEAR}-02", "insurance", 1200.0)  # Annual lump sum: must not be multiplied by 4

    rental = get_real_estate_summary(repo, currency="USD")["rentals"][0]
    row = rental["annual_history"][0]

    assert row["months_observed"] == 3
    assert row["noi_usd"] == pytest.approx(1700.0 * 3 - 1200.0)
    # (1,700 * 12 - 1,200) / 240,000 = 8.0%, free and clear so ROE matches
    assert row["cap_rate_pct"] == pytest.approx(8.0)
    assert row["roe_pct"] == pytest.approx(8.0)
    assert row["cap_rate_pct"] == rental["cap_rate_pct"]
    assert row["roe_pct"] == rental["cash_on_equity_roe_pct"]


def test_ledger_only_partial_year_has_no_rates_instead_of_target_rent(tmp_path: Path) -> None:
    repo = _repo(tmp_path, monthly_rent_target=2000.0)
    _add_ledger(repo, f"{THIS_YEAR}-01", "hoa_dues", 300.0)

    row = _history(repo)[THIS_YEAR]

    assert row["noi_usd"] == pytest.approx(-300.0)
    assert row["cap_rate_pct"] is None
    assert row["roe_pct"] is None


def test_past_year_rates_use_that_years_value_and_mortgage_balance(tmp_path: Path) -> None:
    repo = _repo(tmp_path, estimated_value=400000.0)
    repo.upsert_property_valuation(
        {"property_id": PID, "as_of_date": f"{PAST_YEAR}-12-31", "value_local": 200000.0, "currency": "USD"}
    )
    repo.upsert_mortgage(
        {
            "id": "mtg_hist",
            "property_id": PID,
            "servicer": "Synthetic Lender",
            "currency": "USD",
            "principal_balance": 100000.0,
            "interest_rate_pct": 4.0,
            "monthly_pi": 500.0,
            "balance_as_of": date.today().isoformat(),
        }
    )
    _add_statements(repo, PAST_YEAR, 12, rent=1000.0)
    for mo in range(1, 13):
        _add_ledger(
            repo,
            f"{PAST_YEAR}-{mo:02d}",
            "mortgage_payment",
            500.0,
            mortgage_id="mtg_hist",
            principal_amount=100.0,
            interest_amount=400.0,
            ending_balance=120000.0 + 100.0 * (12 - mo),
        )

    row = _history(repo)[PAST_YEAR]

    assert row["cap_rate_pct"] == pytest.approx(12000.0 / 200000.0 * 100.0)
    assert row["roe_pct"] == pytest.approx((12000.0 - 6000.0) / (200000.0 - 120000.0) * 100.0)
    assert row["rates_use_current_value"] is False


def test_past_year_without_valuation_history_is_flagged_as_using_current_value(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _add_statements(repo, PAST_YEAR, 12, rent=1000.0)
    _add_statements(repo, THIS_YEAR, 1, rent=1000.0)

    hist = _history(repo)

    assert hist[PAST_YEAR]["cap_rate_pct"] == pytest.approx(5.0)
    assert hist[PAST_YEAR]["rates_use_current_value"] is True
    assert hist[THIS_YEAR]["rates_use_current_value"] is False


@pytest.mark.parametrize(
    ("bank_expense", "ledger_repair", "expected"),
    [
        (400.0, None, None),  # Unclassified bank expense may be a repair: unknown, not $0
        (400.0, 150.0, 150.0),
        (None, None, 0.0),
    ],
)
def test_bank_basis_repairs_are_unknown_when_expenses_are_unclassified(
    tmp_path: Path, bank_expense: float | None, ledger_repair: float | None, expected: float | None
) -> None:
    repo = _repo(tmp_path, property_role="self_managed_rental")
    _add_checking(repo)
    _add_bank_tx(repo, f"{THIS_YEAR}-01-02", 1200.0, "rent")
    if bank_expense is not None:
        _add_bank_tx(repo, f"{THIS_YEAR}-01-10", -bank_expense, "property_expense")
    if ledger_repair is not None:
        _add_ledger(repo, f"{THIS_YEAR}-01", "repair", ledger_repair)

    row = _history(repo)[THIS_YEAR]

    assert row["repairs_usd"] == (None if expected is None else pytest.approx(expected))
    assert row["operating_expenses_usd"] == pytest.approx((bank_expense or 0.0) + (ledger_repair or 0.0))
