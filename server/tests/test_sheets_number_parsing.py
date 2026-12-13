"""Locale-safe number coercion and sheet-level locale inference for Google Sheets bootstrap exports.

Sheets JSON exports carry *formatted* cell strings, so an EU-locale sheet yields cells like
``"1.234,56"``, ``"1.250.000"``, ``"€100.000"``, ``"US$1.234,56"``, ``"1,0850"``, and ``"0,500"``.
``_clean_number`` and ``_infer_sheet_eu_locale`` preserve US decimals (``"1.234"``, ``"0.500 EUR"``)
while accurately decoding EU-formatted tabs and safely rejecting malformed/hostile cells.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from financial_planner.connectors.sheets_bootstrap import (
    _clean_number,
    _infer_sheet_eu_locale,
    import_net_worth_totals_json,
    import_tmoap_holdings_json,
    parse_rebalancing_targets_with_warnings,
)
from financial_planner.db.repository import LedgerRepository


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1.234,56", 1234.56),
        ("€1.234,56", 1234.56),
        ("1.234,56 €", 1234.56),
        ("US$1.234,56", 1234.56),
        ("1.234,56 US$", 1234.56),
        ("-US$1.234,56", -1234.56),
        ("US$-1.234,56", -1234.56),
        ("(US$1.234,56)", -1234.56),
        ("(1.234,56 US$)", -1234.56),
        ("US$(1.234,56)", -1234.56),
        ("12,5", 12.5),
        ("-1.000,25", -1000.25),
        ("(1.234,56)", -1234.56),
        ("(1.234,56 €)", -1234.56),
        ("1.234,56\u00a0€", 1234.56),
        ("1.234,56\u202f€", 1234.56),
        ("1\u202f234,56\u202f€", 1234.56),
        ("US$\u202f1.234,56", 1234.56),
        ("5,5%", 5.5),
        ("-5,5%", -5.5),
        ("(5,5%)", -5.5),
        ("3.75%", 3.75),
        ("1.250.000", 1_250_000.0),
        ("€1.250.000", 1_250_000.0),
        ("(1.250.000)", -1_250_000.0),
        ("-1.250.000", -1_250_000.0),
        ("US$1.250.000", 1_250_000.0),
        ("€100.000", 100_000.0),
        ("25.000 €", 25_000.0),
        ("25.000 EUR", 25_000.0),
        ("(25.000 EUR)", -25_000.0),
        ("-€100.000", -100_000.0),
        ("0.500 EUR", 0.5),
        ("-0.500 EUR", -0.5),
        ("1.234", 1.234),
        ("1.5e3", 1500.0),
        ("-1.5e3", -1500.0),
        ("(1.5e3)", -1500.0),
        ("1.5E-2", 0.015),
    ],
)
def test_clean_number_parses_eu_currency_scientific_and_pct_cells(raw: str, expected: float) -> None:
    assert _clean_number(raw) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("raw", "eu_locale", "expected"),
    [
        ("100.000", True, 100_000.0),
        ("100.000", False, 100.0),
        ("100.000", None, 100.0),
        ("1.234", True, 1234.0),
        ("1.234", False, 1.234),
        ("1.234", None, 1.234),
        ("0.500 EUR", True, 0.5),
        ("0.500 EUR", False, 0.5),
        ("€100.000", False, 100.0),
        ("33,333%", True, 33.333),
        ("33,333%", False, 33_333.0),
        ("0,500", True, 0.5),
        ("0,500", None, 0.0),
        ("1,0850", True, 1.085),
        ("1,085", True, 1.085),
        ("1,085", False, 1085.0),
        ("12,3456", True, 12.3456),
        ("US$100.000", True, 100_000.0),
        ("US$100.000", False, 100.0),
    ],
)
def test_clean_number_respects_explicit_eu_locale_flag(
    raw: str, eu_locale: bool | None, expected: float
) -> None:
    assert _clean_number(raw, eu_locale=eu_locale) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$10,000", 10_000.0),
        ("1,234.56", 1234.56),
        ("($1,234.56)", -1234.56),
        ("$(1,234.56)", -1234.56),
        ("(123.45)", -123.45),
        ("25%", 25.0),
        ("-", 0.0),
        ("--", 0.0),
        ("—", 0.0),
        ("–", 0.0),
        ("N/A", 0.0),
        ("#N/A", 0.0),
        ("#DIV/0!", 0.0),
        ("#REF!", 0.0),
        ("#VALUE!", 0.0),
        ("#NAME?", 0.0),
        ("NaN", 0.0),
        ("inf", 0.0),
        ("1e999", 0.0),
        ("1" + ".000" * 150 + " EUR", 0.0),
        ("", 0.0),
        (None, 0.0),
        (True, 0.0),
        (False, 0.0),
        (3, 3.0),
        (2.5, 2.5),
        (float("nan"), 0.0),
        (float("inf"), 0.0),
        (float("-inf"), 0.0),
        (10**400, 0.0),
        (-(10**400), 0.0),
    ],
)
def test_clean_number_keeps_us_overflow_and_sentinel_behaviour(raw: object, expected: float) -> None:
    res = _clean_number(raw)
    assert math.isfinite(res)
    assert res == pytest.approx(expected)


@pytest.mark.parametrize(
    "zero_input",
    [
        -0.0,
        "-0.0",
        "(0.00)",
        "(0,00)",
        "-0,00",
        "($0.00)",
        "(0,00 €)",
        "-0.0e0",
    ],
)
def test_clean_number_clamps_negative_zero_to_positive_zero(zero_input: object) -> None:
    res = _clean_number(zero_input)
    assert res == 0.0
    assert math.copysign(1.0, res) == 1.0


@pytest.mark.parametrize(
    "bad_input",
    [
        "(-1.234,56)",
        "-(1.234,56)",
        "--100",
        "(+100)",
        "((100))",
        "(-2.000 EUR)",
        "-(2.000 EUR)",
        "(-US$1.234,56)",
        "-(US$1.234,56)",
        "(US$-1.234,56)",
        "US$(-1.234,56)",
        "-US$-100",
        "US$ 100 USD",
        "USD US$100",
        "US$ 100 EUR",
        "US$ 100 US$",
        "$ 100 US$",
        "USD EUR 100",
        "EUR -USD 100",
        "$ $100",
        "12.5%%",
        "(12.5%)%",
        "100USD50",
        "1.2.3",
        "1_000",
    ],
)
def test_clean_number_rejects_conflicting_signs_and_hostile_literals(bad_input: str) -> None:
    assert _clean_number(bad_input) == 0.0
    assert _clean_number(bad_input, eu_locale=True) == 0.0


def test_infer_sheet_eu_locale_classifies_eu_us_and_ambiguous_tabs() -> None:
    assert _infer_sheet_eu_locale([["€1.234,56", "1,085"]]) is True
    assert _infer_sheet_eu_locale([["12,5", "100.000"]]) is True
    assert _infer_sheet_eu_locale([["12,50", "1,250"]]) is True
    assert _infer_sheet_eu_locale([["1,0850"]]) is True
    assert _infer_sheet_eu_locale([["0,500", "1,250"]]) is True
    assert _infer_sheet_eu_locale([["1.250.000"]]) is True
    assert _infer_sheet_eu_locale([["€100.000"]]) is True
    assert _infer_sheet_eu_locale([["25.000 EUR"]]) is True
    assert _infer_sheet_eu_locale([["$1,234.56", "1.234", "0.500 EUR"]]) is False
    assert _infer_sheet_eu_locale([["$1,250,000"]]) is False
    # Mixed EU + US markers stay conservative (None)
    assert _infer_sheet_eu_locale([["€1.234,56", "$1,234.56"]]) is None
    # Ambiguous-only or error/conflicting-sign cells do not force a locale
    assert _infer_sheet_eu_locale([["1.234", "0.500 EUR", "$10,000", "#REF!", "(-1.234,56)", 42]]) is None


def test_import_net_worth_totals_json_eu_formatted_sheet(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "nw_eu.db")
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    totals_json = imports_dir / "totals_eu.json"
    totals_json.write_text(
        json.dumps(
            [
                ["Date", "Total USD", "Total EUR", "USD/EUR", "Stock Brokers", "Cash"],
                ["31/12/2025", "US$1.250.000", "€1.152.073,73", "1,0850", "US$900.000", "US$100.000"],
                ["31/01/2026", "1.085.000,00\u202fUS$", "€100.000", "1,085", "800.000", "50.000,50"],
            ]
        ),
        encoding="utf-8",
    )

    res = import_net_worth_totals_json(repo, totals_json, allowed_root=imports_dir)
    assert res["snapshots_imported"] == 2
    snaps = {s["as_of_date"]: s for s in repo.list_net_worth_snapshots()}

    s1 = snaps["2025-12-31"]
    assert s1["total_usd"] == pytest.approx(1_250_000.0)
    assert s1["total_eur"] == pytest.approx(1_152_073.73)
    assert s1["fx_usd_per_eur"] == pytest.approx(1.085)
    assert s1["brokers_usd"] == pytest.approx(900_000.0)
    assert s1["cash_usd"] == pytest.approx(100_000.0)
    assert s1["rental_real_estate_net_usd"] == pytest.approx(250_000.0)

    s2 = snaps["2026-01-31"]
    assert s2["total_usd"] == pytest.approx(1_085_000.0)
    assert s2["total_eur"] == pytest.approx(100_000.0)
    assert s2["fx_usd_per_eur"] == pytest.approx(1.085)
    assert s2["brokers_usd"] == pytest.approx(800_000.0)
    assert s2["cash_usd"] == pytest.approx(50_000.5)


@pytest.mark.parametrize(
    ("headers", "values", "expected_retirement"),
    [
        (["Pensions"], [200.0], 200.0),
        (["401k", "Pensions"], [300.0, 200.0], 500.0),
        (["401k", "Retirement", "Pension"], [300.0, 500.0, 200.0], 500.0),
        ([], [], 0.0),
    ],
)
def test_import_net_worth_totals_json_retirement_columns(
    tmp_path: Path, headers: list[str], values: list[float], expected_retirement: float
) -> None:
    """Retirement component columns are summed, an explicit total wins, and only the remainder is real estate."""
    repo = LedgerRepository(tmp_path / "totals_retirement.db")
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    totals_json = imports_dir / "totals.json"
    totals_json.write_text(
        json.dumps(
            [
                ["Date", "Total USD", "Total EUR", "USD/EUR", "Stock Brokers", *headers, "Cash"],
                ["2025-12-31", 1000.0, 900.0, 1.1, 400.0, *values, 100.0],
            ]
        ),
        encoding="utf-8",
    )

    import_net_worth_totals_json(repo, totals_json, allowed_root=imports_dir)
    snap = repo.list_net_worth_snapshots()[0]
    assert snap["brokers_usd"] == pytest.approx(400.0)
    assert snap["retirement_usd"] == pytest.approx(expected_retirement)
    assert snap["rental_real_estate_net_usd"] == pytest.approx(500.0 - expected_retirement)


def test_import_tmoap_holdings_json_eu_fractional_shares(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "holdings_eu.db")
    repo.upsert_fx_rate("2026-02-01", "EUR", "USD", 1.10, "test")
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    holdings_json = imports_dir / "holdings_eu.json"
    holdings_json.write_text(
        json.dumps(
            [
                [
                    "Stock / ETF Ticker Symbol",
                    "Currency",
                    "Investment Category",
                    "Quantity of Units",
                    "Cost Base",
                    "Market Value (from Google Finance)",
                    "Market Value (MANUAL INPUT)",
                ],
                ["VOO", "USD", "S&P 500", "0,500", "US$400,25", "US$550,50", ""],
                ["IWDA.AS", "EUR", "International Developed", "12,3456", "85,10 €", "102,45\u202f€", ""],
                ["MSFT", "USD", "Tech", "1,250", "310,00", "420,00", ""],
            ]
        ),
        encoding="utf-8",
    )

    res = import_tmoap_holdings_json(repo, holdings_json, allowed_root=imports_dir)
    assert res["holdings_imported"] == 3
    by_ticker = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}

    assert by_ticker["VOO"]["quantity"] == pytest.approx(0.5)
    assert by_ticker["VOO"]["market_price_local"] == pytest.approx(550.5)
    assert by_ticker["VOO"]["market_value_local"] == pytest.approx(275.25)

    assert by_ticker["IWDA.AS"]["quantity"] == pytest.approx(12.3456)
    assert by_ticker["IWDA.AS"]["market_price_local"] == pytest.approx(102.45)
    assert by_ticker["IWDA.AS"]["cost_basis_local"] == pytest.approx(round(12.3456 * 85.10, 2))

    assert by_ticker["MSFT"]["quantity"] == pytest.approx(1.25)
    assert by_ticker["MSFT"]["market_value_local"] == pytest.approx(525.0)


def test_parse_rebalancing_targets_eu_decimals_and_three_decimal_percentages(tmp_path: Path) -> None:
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()

    # 1. EU decimal weights (0,125 + 0,375 + 0,500 == 1.0 -> auto-scaled to 12.5 / 37.5 / 50.0)
    rebal_dec = imports_dir / "rebal_eu_dec.json"
    rebal_dec.write_text(
        json.dumps(
            [
                ["Investment Category", "Target Asset Allocation"],
                ["S&P 500", "0,125"],
                ["International Developed", "0,375"],
                ["US Fixed Income", "0,500"],
            ]
        ),
        encoding="utf-8",
    )
    dec_parsed = parse_rebalancing_targets_with_warnings(rebal_dec, allowed_root=imports_dir)
    assert dec_parsed["warnings"] == []
    assert {t["category"]: t["target_pct"] for t in dec_parsed["targets"]} == {
        "S&P 500": pytest.approx(12.5),
        "International Developed": pytest.approx(37.5),
        "US Fixed Income": pytest.approx(50.0),
    }

    # 2. EU 3-decimal percentage targets (including standalone 33,333% without 2-decimal markers,
    # and ignoring non-numeric prose rows containing periods)
    rebal_pct = imports_dir / "rebal_eu_pct.json"
    rebal_pct.write_text(
        json.dumps(
            [
                ["Investment Category", "Your Target Asset Allocation %"],
                ["S&P 500", "33,333%"],
                ["International Developed", "33,333%"],
                ["US Fixed Income", "33,334%"],
                ["Total", "See note."],
            ]
        ),
        encoding="utf-8",
    )
    pct_parsed = parse_rebalancing_targets_with_warnings(rebal_pct, allowed_root=imports_dir)
    assert pct_parsed["warnings"] == []
    assert {t["category"]: t["target_pct"] for t in pct_parsed["targets"]} == {
        "S&P 500": pytest.approx(33.333),
        "International Developed": pytest.approx(33.333),
        "US Fixed Income": pytest.approx(33.334),
    }


def test_us_formatted_sheet_preserves_three_decimal_quantities_and_sub_unit_eur(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "holdings_us.db")
    repo.upsert_fx_rate("2026-02-01", "EUR", "USD", 1.10, "test")
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()

    # 1. US sheet with unambiguous US thousands markers (eu_locale -> False)
    holdings_json = imports_dir / "holdings_us.json"
    holdings_json.write_text(
        json.dumps(
            [
                [
                    "Stock / ETF Ticker Symbol",
                    "Currency",
                    "Investment Category",
                    "Quantity of Units",
                    "Cost Base",
                    "Market Value (from Google Finance)",
                    "Market Value (MANUAL INPUT)",
                ],
                ["VOO", "USD", "S&P 500", "1.234", "$1,000.50", "$1,234.56", ""],
                ["EU_MMF", "EUR", "Cash", "100", "0.500 EUR", "0.500 EUR", ""],
            ]
        ),
        encoding="utf-8",
    )

    res = import_tmoap_holdings_json(repo, holdings_json, allowed_root=imports_dir)
    assert res["holdings_imported"] == 2
    by_ticker = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert by_ticker["VOO"]["quantity"] == pytest.approx(1.234)
    assert by_ticker["VOO"]["market_price_local"] == pytest.approx(1234.56)
    assert by_ticker["EU_MMF"]["market_price_local"] == pytest.approx(0.5)
    assert by_ticker["EU_MMF"]["market_value_local"] == pytest.approx(50.0)

    # 2. Small US sheet without thousands markers (eu_locale -> None) still preserves "1.234" & "0.500 EUR"
    repo_small = LedgerRepository(tmp_path / "holdings_us_small.db")
    repo_small.upsert_fx_rate("2026-02-01", "EUR", "USD", 1.10, "test")
    holdings_small = imports_dir / "holdings_us_small.json"
    holdings_small.write_text(
        json.dumps(
            [
                [
                    "Stock / ETF Ticker Symbol",
                    "Currency",
                    "Investment Category",
                    "Quantity of Units",
                    "Cost Base",
                    "Market Value (from Google Finance)",
                    "Market Value (MANUAL INPUT)",
                ],
                ["VOO", "USD", "S&P 500", "1.234", "400.50", "550.25", ""],
                ["EU_MMF", "EUR", "Cash", "10", "0.500 EUR", "0.500 EUR", ""],
            ]
        ),
        encoding="utf-8",
    )
    res_small = import_tmoap_holdings_json(repo_small, holdings_small, allowed_root=imports_dir)
    assert res_small["holdings_imported"] == 2
    by_small = {h["normalized_ticker"]: h for h in repo_small.list_latest_holdings()}
    assert by_small["VOO"]["quantity"] == pytest.approx(1.234)
    assert by_small["EU_MMF"]["market_price_local"] == pytest.approx(0.5)
