"""Locale-safe number coercion for one-time Google Sheets bootstrap exports.

Sheets JSON exports carry *formatted* cell strings, so a Spanish-locale sheet yields
``"1.234,56"``. ``_clean_number`` must agree with the statement parsers' ``parse_number``
instead of stripping every comma (which turned ``1.234,56`` into ``1.23456``).
"""

from __future__ import annotations

import pytest

from financial_planner.connectors.sheets_bootstrap import _clean_number


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1.234,56", 1234.56),
        ("€1.234,56", 1234.56),
        ("12,5", 12.5),
        ("-1.000,25", -1000.25),
        ("(1.234,56)", -1234.56),
    ],
)
def test_clean_number_parses_eu_formatted_cells(raw: str, expected: float) -> None:
    assert _clean_number(raw) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$10,000", 10000.0),
        ("1,234.56", 1234.56),
        ("(123.45)", -123.45),
        ("25%", 25.0),
        ("-", 0.0),
        ("--", 0.0),
        ("N/A", 0.0),
        ("#N/A", 0.0),
        ("#DIV/0!", 0.0),
        ("NaN", 0.0),
        ("inf", 0.0),
        ("", 0.0),
        (None, 0.0),
        (True, 0.0),
        (3, 3.0),
        (2.5, 2.5),
        (float("nan"), 0.0),
    ],
)
def test_clean_number_keeps_us_and_sentinel_behaviour(raw: object, expected: float) -> None:
    assert _clean_number(raw) == pytest.approx(expected)
