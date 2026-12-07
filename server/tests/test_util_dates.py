"""Unit, parity and property tests for `financial_planner.util.dates` calendar and ISO-date helpers."""

from __future__ import annotations

import calendar
from datetime import date
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from financial_planner.connectors.statement_parsers._common import ISO_DATE_RE as common_iso_date_re
from financial_planner.engines.real_estate import _add_months as real_estate_add_months
from financial_planner.engines.real_estate import _month_shift as real_estate_month_shift
from financial_planner.engines.spending import _parse_row_date as spending_parse_row_date
from financial_planner.engines.spending import _parse_strict_iso_date as spending_parse_strict
from financial_planner.engines.tax_planner import _add_months as tax_add_months
from financial_planner.engines.tax_planner import _parse_iso_date as tax_parse_iso_date
from financial_planner.util.dates import (
    ISO_DATE_RE,
    add_months,
    month_shift,
    parse_iso_date_lenient,
    parse_iso_date_strict,
)

PROP_SETTINGS = settings(max_examples=150, deadline=None)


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
def test_add_months_clamps_and_matches_engine_copies(start: date, months: int, expected: date) -> None:
    """`add_months` clamps month-end days and matches both real-estate and tax-planner copies."""
    assert add_months(start, months) == expected
    assert add_months(start, months) == real_estate_add_months(start, months)
    assert add_months(start, months) == tax_add_months(start, months)


@pytest.mark.parametrize("bad_months", [True, False, 1.0, "1", None])
def test_add_months_rejects_non_int_months(bad_months: Any) -> None:
    """`add_months` rejects booleans and non-integer month offsets."""
    with pytest.raises(ValueError, match="months must be an integer"):
        add_months(date(2026, 1, 15), bad_months)


def test_add_months_rejects_out_of_range_year() -> None:
    """Shifting past year 1 or 9999 raises `ValueError`."""
    with pytest.raises(ValueError, match="out of range"):
        add_months(date(1, 1, 15), -1)
    with pytest.raises(ValueError, match="out of range"):
        add_months(date(9999, 12, 15), 1)


@pytest.mark.parametrize(("ym", "delta"), [("2026-01", -1), ("2026-12", 1), ("2026-06", -18), ("2026-06", 0)])
def test_month_shift_matches_engine_copy(ym: str, delta: int) -> None:
    """`month_shift` matches the real-estate engine copy across year boundaries."""
    assert month_shift(ym, delta) == real_estate_month_shift(ym, delta)
    assert month_shift("2026-01", -1) == "2025-12"


@pytest.mark.parametrize(
    "bad_ym",
    ["0000-01", "2026-13", "2026-00", "2026/01", "2026-01-01", "2026-01\n", "2026-1", "", "٢٠٢٦-٠١", 202601],
)
def test_month_shift_rejects_malformed_ym(bad_ym: Any) -> None:
    """Malformed `YYYY-MM` keys raise `ValueError` instead of silently rolling over."""
    with pytest.raises(ValueError, match="valid YYYY-MM month key"):
        month_shift(bad_ym, 12)


@pytest.mark.parametrize("bad_delta", [True, False, 1.0, "1", None])
def test_month_shift_rejects_non_int_delta(bad_delta: Any) -> None:
    """`month_shift` rejects booleans and non-integer deltas."""
    with pytest.raises(ValueError, match="delta_months must be an integer"):
        month_shift("2026-01", bad_delta)


def test_month_shift_rejects_out_of_range_year() -> None:
    """Shifting past year 1 or 9999 raises `ValueError` instead of emitting negative/5-digit years."""
    with pytest.raises(ValueError, match="out of range"):
        month_shift("0001-01", -1)
    with pytest.raises(ValueError, match="out of range"):
        month_shift("9999-12", 1)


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


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "2026-02-28",
        " 2026-02-28 ",
        "2026-02-28\n",
        "2026-02-30",
        "2026-2-28",
        "2026-02-28T00:00",
        "٢٠٢٦-٠٢-٢٨",
        "",
    ],
)
def test_parse_iso_date_strict_matches_spending_copy(raw: Any) -> None:
    """Strict parsing returns or raises with the same message as the spending engine copy."""
    assert _outcome(parse_iso_date_strict, "start_date", raw) == _outcome(spending_parse_strict, "start_date", raw)


def test_strict_parser_and_iso_regex_reject_timestamps_newlines_and_unicode_digits() -> None:
    """`ISO_DATE_RE` is strictly ASCII `YYYY-MM-DD` (rejects timestamps, trailing newlines, and non-ASCII digits)."""
    with pytest.raises(ValueError, match="start_date must be a valid YYYY-MM-DD date"):
        parse_iso_date_strict("start_date", "2026-02-28T00:00:00")
    assert ISO_DATE_RE.match("2026-02-28")
    assert bool(ISO_DATE_RE.match("2026-02-28")) == bool(common_iso_date_re.match("2026-02-28"))
    assert not ISO_DATE_RE.match("2026-02-28T00:00:00")
    assert not ISO_DATE_RE.match("2026-02-28\n")
    assert not ISO_DATE_RE.match("٢٠٢٦-٠٢-٢٨")


@PROP_SETTINGS
@given(
    year=st.integers(min_value=1900, max_value=2200),
    month=st.integers(min_value=1, max_value=12),
    delta=st.integers(min_value=-2400, max_value=2400),
)
def test_prop_month_shift_is_invertible(year: int, month: int, delta: int) -> None:
    """Shifting a `YYYY-MM` key forward and back by `delta` returns the original month key."""
    ym = f"{year:04d}-{month:02d}"
    shifted = month_shift(ym, delta)
    assert month_shift(shifted, -delta) == ym


@PROP_SETTINGS
@given(
    d=st.dates(min_value=date(1900, 1, 1), max_value=date(2200, 12, 31)),
    months=st.integers(min_value=-600, max_value=600),
)
def test_prop_add_months_preserves_clamped_day_and_month_distance(d: date, months: int) -> None:
    """`add_months` advances exact calendar months and clamps day to the target month's end."""
    out = add_months(d, months)
    assert (out.year * 12 + out.month) - (d.year * 12 + d.month) == months
    assert out.day == min(d.day, calendar.monthrange(out.year, out.month)[1])
