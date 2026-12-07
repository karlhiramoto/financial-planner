"""Unit and parity tests for `financial_planner.util.dates` calendar and ISO-date helpers."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from financial_planner.engines.real_estate import _add_months as real_estate_add_months
from financial_planner.engines.real_estate import _month_shift as real_estate_month_shift
from financial_planner.engines.spending import _parse_row_date as spending_parse_row_date
from financial_planner.engines.spending import _parse_strict_iso_date as spending_parse_strict
from financial_planner.engines.tax_planner import _parse_iso_date as tax_parse_iso_date
from financial_planner.util.dates import (
    ISO_DATE_RE,
    add_months,
    month_shift,
    parse_iso_date_lenient,
    parse_iso_date_strict,
)


@pytest.mark.parametrize(
    ("start", "months", "expected"),
    [
        (date(2026, 1, 31), 1, date(2026, 2, 28)),
        (date(2024, 1, 31), 1, date(2024, 2, 29)),
        (date(2026, 3, 31), -1, date(2026, 2, 28)),
        (date(2026, 12, 15), 1, date(2027, 1, 15)),
        (date(2026, 1, 15), -13, date(2024, 12, 15)),
        (date(2026, 5, 31), 0, date(2026, 5, 31)),
        (date(2026, 8, 31), 360, date(2056, 8, 31)),
    ],
)
def test_add_months_clamps_and_matches_engine_copy(start: date, months: int, expected: date) -> None:
    """`add_months` clamps month-end days and matches the real-estate engine copy."""
    assert add_months(start, months) == expected
    assert add_months(start, months) == real_estate_add_months(start, months)


@pytest.mark.parametrize(("ym", "delta"), [("2026-01", -1), ("2026-12", 1), ("2026-06", -18), ("2026-06", 0)])
def test_month_shift_matches_engine_copy(ym: str, delta: int) -> None:
    """`month_shift` matches the real-estate engine copy across year boundaries."""
    assert month_shift(ym, delta) == real_estate_month_shift(ym, delta)
    assert month_shift("2026-01", -1) == "2025-12"


LENIENT_INPUTS: list[Any] = [
    None,
    "",
    "2026-02-28",
    " 2026-02-28 ",
    "2026-02-28T13:45:00Z",
    "2026-02-30",
    "02/28/2026",
    "garbage",
]


@pytest.mark.parametrize("raw", LENIENT_INPUTS)
def test_parse_iso_date_lenient_matches_engine_copies(raw: Any) -> None:
    """Lenient parsing matches both the spending and tax-planner copies."""
    assert parse_iso_date_lenient(raw) == spending_parse_row_date(raw)
    assert parse_iso_date_lenient(raw) == tax_parse_iso_date(raw)


def _outcome(fn: Any, *args: Any) -> tuple[str, Any]:
    try:
        return ("ok", fn(*args))
    except ValueError as exc:
        return ("err", str(exc))


@pytest.mark.parametrize("raw", [None, "2026-02-28", " 2026-02-28 ", "2026-02-30", "2026-2-28", "2026-02-28T00:00", ""])
def test_parse_iso_date_strict_matches_spending_copy(raw: Any) -> None:
    """Strict parsing returns or raises with the same message as the spending engine copy."""
    assert _outcome(parse_iso_date_strict, "start_date", raw) == _outcome(spending_parse_strict, "start_date", raw)


def test_strict_parser_rejects_timestamps_and_iso_regex_is_date_only() -> None:
    """Strict parsing and `ISO_DATE_RE` both reject time components."""
    with pytest.raises(ValueError, match="start_date must be a valid YYYY-MM-DD date"):
        parse_iso_date_strict("start_date", "2026-02-28T00:00:00")
    assert ISO_DATE_RE.match("2026-02-28")
    assert not ISO_DATE_RE.match("2026-02-28T00:00:00")
