"""Unit, parity and property tests for `financial_planner.util.dates` calendar and ISO-date helpers."""

from __future__ import annotations

import calendar
from datetime import date, datetime, timezone
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import financial_planner.util.dates as dates_mod
from financial_planner.connectors.statement_parsers._common import ISO_DATE_RE as common_iso_date_re
from financial_planner.engines import real_estate, spending, tax_planner
from financial_planner.util.dates import (
    ISO_DATE_RE,
    add_months,
    month_shift,
    parse_iso_date_lenient,
    parse_iso_date_strict,
    utc_today,
)

PROP_SETTINGS = settings(max_examples=150, deadline=None)


@pytest.mark.parametrize(
    ("fixed_utc", "expected"),
    [
        pytest.param(datetime(2026, 2, 28, 23, 30, tzinfo=timezone.utc), date(2026, 2, 28), id="late-utc-month-end"),
        pytest.param(datetime(2026, 3, 1, 0, 30, tzinfo=timezone.utc), date(2026, 3, 1), id="early-utc-next-month"),
    ],
)
def test_utc_today_returns_utc_calendar_day(
    monkeypatch: pytest.MonkeyPatch, fixed_utc: datetime, expected: date
) -> None:
    """`utc_today` queries `datetime.now(timezone.utc)` and returns a plain `date`."""
    seen_tz: list[Any] = []

    class _FixedUtcDatetime:
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            seen_tz.append(tz)
            return fixed_utc

    monkeypatch.setattr(dates_mod, "datetime", _FixedUtcDatetime)

    result = utc_today()
    assert seen_tz == [timezone.utc]
    assert type(result) is date
    assert result == expected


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
def test_add_months_clamps_month_end(start: date, months: int, expected: date) -> None:
    """`add_months` clamps month-end days to the target month length."""
    assert add_months(start, months) == expected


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


@pytest.mark.parametrize(
    ("ym", "delta", "expected"),
    [("2026-01", -1, "2025-12"), ("2026-12", 1, "2027-01"), ("2026-06", -18, "2024-12"), ("2026-06", 0, "2026-06")],
)
def test_month_shift_crosses_year_boundaries(ym: str, delta: int, expected: str) -> None:
    """`month_shift` crosses year boundaries in both directions."""
    assert month_shift(ym, delta) == expected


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


LENIENT_CASES: list[tuple[Any, date | None]] = [
    (None, None),
    ("", None),
    ("2026-02-28", date(2026, 2, 28)),
    (" 2026-02-28 ", date(2026, 2, 28)),
    ("2026-02-28T13:45:00Z", date(2026, 2, 28)),
    ("2026-02-30", None),
    ("02/28/2026", None),
    ("garbage", None),
]


@pytest.mark.parametrize(("raw", "expected"), LENIENT_CASES)
def test_parse_iso_date_lenient_outcomes(raw: Any, expected: date | None) -> None:
    """Lenient parsing reads the leading date of timestamps and returns `None` for blank/invalid input."""
    assert parse_iso_date_lenient(raw) == expected


def _outcome(fn: Any, *args: Any) -> tuple[str, Any]:
    try:
        return ("ok", fn(*args))
    except ValueError as exc:
        return ("err", str(exc))


def _strict_err(raw: Any) -> tuple[str, Any]:
    return ("err", f"start_date must be a valid YYYY-MM-DD date (got {raw!r}).")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ("ok", None)),
        ("2026-02-28", ("ok", date(2026, 2, 28))),
        (" 2026-02-28 ", ("ok", date(2026, 2, 28))),
        ("2026-02-28\n", ("ok", date(2026, 2, 28))),
        ("2026-02-30", _strict_err("2026-02-30")),
        ("2026-2-28", _strict_err("2026-2-28")),
        ("2026-02-28T00:00", _strict_err("2026-02-28T00:00")),
        ("٢٠٢٦-٠٢-٢٨", _strict_err("٢٠٢٦-٠٢-٢٨")),
        ("", _strict_err("")),
    ],
)
def test_parse_iso_date_strict_outcomes(raw: Any, expected: tuple[str, Any]) -> None:
    """Strict parsing returns the date or raises the exact message the former spending copy raised."""
    assert _outcome(parse_iso_date_strict, "start_date", raw) == expected


@pytest.mark.parametrize(
    ("module", "attr", "expected"),
    [
        pytest.param(real_estate, "_add_months", add_months, id="real_estate._add_months"),
        pytest.param(tax_planner, "_add_months", add_months, id="tax_planner._add_months"),
        pytest.param(real_estate, "_month_shift", month_shift, id="real_estate._month_shift"),
        pytest.param(spending, "_parse_row_date", parse_iso_date_lenient, id="spending._parse_row_date"),
        pytest.param(tax_planner, "_parse_iso_date", parse_iso_date_lenient, id="tax_planner._parse_iso_date"),
        pytest.param(spending, "_parse_strict_iso_date", parse_iso_date_strict, id="spending._parse_strict_iso_date"),
    ],
)
def test_engines_use_shared_date_helpers(module: Any, attr: str, expected: Any) -> None:
    """Engine-private names are aliases of the shared helpers, not drifting copies."""
    assert getattr(module, attr) is expected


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
