"""Hypothesis property-based & stateful invariant tests for parsers, normalizers, and repository lifecycles.

Exercises thousands of generated inputs offline (zero network traffic, strictly synthetic data)
to uncover edge cases in numeric/date parsing, ticker normalization, asset classification,
CSV/XLSX metamorphic invariants, and sync-safe account metadata / dedup state transitions.
"""

from __future__ import annotations

import math
import re
import tempfile
import time
from datetime import date
from pathlib import Path

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from factories import write_minimal_xlsx

from financial_planner.connectors.asset_classification import (
    _FUND_ASSET_CLASSES,
    GENERIC_ASSET_CATEGORIES,
    infer_asset_category,
)
from financial_planner.connectors.market_data import (
    GOOGLE_EXCHANGE_SUFFIX_MAP,
    MIC_STRIP_SUFFIXES,
    MIC_SUFFIX_MAP,
    PRESERVE_PREFIXES,
    normalize_ticker_for_yahoo,
)
from financial_planner.connectors.statement_parsers.broker_csv_ofx import (
    _parse_rounded_eu_ccy_value,
    parse_broker_or_bank_csv,
    parse_number,
)
from financial_planner.connectors.statement_parsers.clicktrade_xlsx import (
    _parse_clicktrade_xlsx_date,
    _parse_xlsx_number,
    parse_clicktrade_xlsx,
)
from financial_planner.db.enums import AccountType, TaxBucket
from financial_planner.db.repository import LedgerRepository

# Disable per-example deadlines to avoid spurious slow-IO flakes on Windows CI runners.
BASE_SETTINGS = settings(max_examples=150, deadline=None)
IO_SETTINGS = settings(
    max_examples=35,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_CURRENCIES = ["EUR", "USD", "GBP", "CHF", "$", "€", "£"]
_ISO_CURRENCIES = ["EUR", "USD", "GBP", "CHF"]
_RESERVED_GENERIC_SYMBOLS = frozenset({"NONE", "TOTAL", "CASH", "NA", "SUBTOTAL"})
_GENERIC_CSV_HEADERS: tuple[tuple[str, ...], ...] = (
    ("Symbol", "Quantity", "Current Price", "Market Value (USD)"),
    ("Ticker", "Shares", "Price", "Market Value"),
    ("Symbol", "Units", "Last Price", "Total Value"),
    ("Ticker", "Quantity", "Close Price", "Value"),
)
_NEUTRAL_CSV_FILENAMES = (
    "generic_portfolio_2026-11-15.csv",
    "broker_positions_export.csv",
    "holdings_2026-10-31.csv",
)


# ── 1. Numeric & Date Parser Properties ────────────────────────────────────


@BASE_SETTINGS
@example(raw="1e309")
@example(raw="-1e309")
@example(raw="-0.0")
@example(raw="(0.00)")
@example(raw="-1e-13")
@example(raw="inf")
@example(raw="nan")
@example(raw="-Infinity")
@given(raw=st.text(max_size=64))
def test_parse_xlsx_number_never_crashes_or_returns_nonfinite_or_neg_zero(raw: str) -> None:
    val = _parse_xlsx_number(raw)
    if val is not None:
        assert isinstance(val, float)
        assert math.isfinite(val)
        if val == 0.0:
            assert math.copysign(1.0, val) == 1.0, f"Returned -0.0 for {raw!r}"


@BASE_SETTINGS
@example(raw="INF", eu_locale=None)
@example(raw="NaN", eu_locale=None)
@example(raw="-Infinity", eu_locale=True)
@example(raw="-0.0", eu_locale=False)
@example(raw="(0.00)", eu_locale=None)
@example(raw="1e999", eu_locale=None)
@example(raw="1_000", eu_locale=None)
@example(raw="100USD50", eu_locale=None)
@example(raw="(+100)", eu_locale=None)
@example(raw="1,,,2", eu_locale=None)
@given(raw=st.text(max_size=64), eu_locale=st.one_of(st.none(), st.booleans()))
def test_broker_parse_number_never_crashes_or_returns_nonfinite(raw: str, eu_locale: bool | None) -> None:
    val = parse_number(raw, eu_locale=eu_locale)
    assert isinstance(val, float)
    assert math.isfinite(val)
    if val == 0.0:
        assert math.copysign(1.0, val) == 1.0, f"Returned -0.0 for {raw!r}"


@BASE_SETTINGS
@given(
    abs_cents=st.integers(min_value=0, max_value=99_999_999_99),
    sign_mode=st.sampled_from(["none", "plus", "minus", "parens"]),
    fmt=st.sampled_from(["us_plain", "us_thousands", "eu_comma", "eu_thousands"]),
    ccy=st.one_of(st.none(), st.sampled_from(["$", "€", "£", "USD", "EUR", "GBP"])),
    ccy_pos=st.sampled_from(["prefix_outer", "prefix_inner", "suffix"]),
)
def test_broker_parse_number_signed_roundtrip_and_hostile_rejections(
    abs_cents: int,
    sign_mode: str,
    fmt: str,
    ccy: str | None,
    ccy_pos: str,
) -> None:
    abs_val = abs_cents / 100.0
    neg = sign_mode in {"minus", "parens"}
    expected = -abs_val if (neg and abs_cents > 0) else abs_val

    if fmt == "us_plain":
        body = f"{abs_val:.2f}"
        eu_locale = False
    elif fmt == "us_thousands":
        body = f"{abs_val:,.2f}"
        eu_locale = False
    elif fmt == "eu_comma":
        body = f"{abs_val:.2f}".replace(".", ",")
        eu_locale = True
    else:
        body = f"{abs_val:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
        eu_locale = True

    if ccy is None:
        inner = body
        if sign_mode == "plus":
            text = f"+{inner}"
        elif sign_mode == "minus":
            text = f"-{inner}"
        elif sign_mode == "parens":
            text = f"({inner})"
        else:
            text = inner
    elif ccy_pos == "prefix_outer":
        signed = f"+{body}" if sign_mode == "plus" else (f"-{body}" if sign_mode == "minus" else (f"({body})" if sign_mode == "parens" else body))
        text = f"{ccy} {signed}"
    elif ccy_pos == "prefix_inner":
        decorated = f"{ccy} {body}"
        text = f"+{decorated}" if sign_mode == "plus" else (f"-{decorated}" if sign_mode == "minus" else (f"({decorated})" if sign_mode == "parens" else decorated))
    else:
        decorated = f"{body} {ccy}"
        text = f"+{decorated}" if sign_mode == "plus" else (f"-{decorated}" if sign_mode == "minus" else (f"({decorated})" if sign_mode == "parens" else decorated))

    parsed = parse_number(text, eu_locale=eu_locale)
    assert math.isclose(parsed, expected, rel_tol=1e-9, abs_tol=1e-9), f"{text!r} -> {parsed} != {expected}"
    if parsed == 0.0:
        assert math.copysign(1.0, parsed) == 1.0


def test_broker_parse_number_and_rounded_eu_reject_hostile_literals() -> None:
    assert parse_number("+1.234,56", eu_locale=True) == 1234.56
    assert parse_number("+12,50") == 12.50
    assert parse_number("0,500", eu_locale=True) == 0.5
    assert parse_number("0,500") == 0.0
    assert _parse_xlsx_number("0,500") is None
    for bad in (
        "1_000",
        "100USD50",
        "1eEUR2",
        "(+100)",
        "(-100)",
        "-(+100)",
        "-(100)",
        "((100))",
        "--100",
        "1,,,2",
        "USD 100 EUR",
        "USD EUR 100",
        "EUR -USD 100",
        "EUR (100 USD)",
    ):
        assert parse_number(bad) == 0.0, f"Expected 0.0 for hostile literal {bad!r}"
        assert _parse_xlsx_number(bad) is None, f"Expected None for hostile literal {bad!r}"
    assert _parse_rounded_eu_ccy_value("1" + ".000" * 150 + " EUR") is None


def test_number_parsers_resist_polynomial_redos() -> None:
    """Hostile long whitespace and repeated-currency payloads must reject in O(N) time (< 0.5s)."""
    spaces_payload = "1" + (" " * 10_000) + "X"
    repeated_ccy_payload = ("USD " * 2_000) + "100"

    t0 = time.perf_counter()
    assert parse_number(spaces_payload) == 0.0
    assert parse_number(repeated_ccy_payload) == 0.0
    assert _parse_xlsx_number(spaces_payload) is None
    assert _parse_xlsx_number(repeated_ccy_payload) is None
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5, f"Potential ReDoS regression: hostile payloads took {elapsed:.3f}s"


@BASE_SETTINGS
@given(
    abs_cents=st.integers(min_value=0, max_value=99_999_999_99),
    neg=st.booleans(),
    fmt=st.sampled_from(["us_plain", "us_thousands", "eu_comma", "eu_thousands", "scientific"]),
    ccy=st.one_of(st.none(), st.sampled_from(_CURRENCIES)),
    ccy_pos=st.sampled_from(["prefix_outer", "prefix_inner", "suffix"]),
    use_parens=st.booleans(),
)
def test_parse_xlsx_number_exact_roundtrip_across_locales_and_currencies(
    abs_cents: int,
    neg: bool,
    fmt: str,
    ccy: str | None,
    ccy_pos: str,
    use_parens: bool,
) -> None:
    abs_val = abs_cents / 100.0
    expected = -abs_val if (neg and abs_cents > 0) else abs_val

    if fmt == "us_plain":
        body = f"{abs_val:.2f}"
    elif fmt == "us_thousands":
        body = f"{abs_val:,.2f}"
    elif fmt == "eu_comma":
        body = f"{abs_val:.2f}".replace(".", ",")
    elif fmt == "eu_thousands":
        body = f"{abs_val:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    else:
        body = f"{abs_val:.12e}"

    if ccy is None:
        text = (f"({body})" if use_parens else f"-{body}") if neg else body
    elif ccy_pos == "prefix_outer":
        signed = (f"({body})" if use_parens else f"-{body}") if neg else body
        text = f"{ccy} {signed}"
    elif ccy_pos == "prefix_inner":
        decorated = f"{ccy} {body}"
        text = (f"({decorated})" if use_parens else f"-{decorated}") if neg else decorated
    else:
        decorated = f"{body} {ccy}"
        text = (f"({decorated})" if use_parens else f"-{decorated}") if neg else decorated

    parsed = _parse_xlsx_number(text)
    assert parsed is not None, f"Failed to parse valid number string {text!r}"
    assert math.isclose(parsed, expected, rel_tol=1e-9, abs_tol=1e-6), f"{text!r} -> {parsed} != {expected}"
    if parsed == 0.0:
        assert math.copysign(1.0, parsed) == 1.0


@BASE_SETTINGS
@given(
    whole=st.integers(min_value=1, max_value=999_999),
    frac=st.integers(min_value=0, max_value=99),
    bad_wrapper=st.sampled_from(["(-{num})", "(+{num})", "-({num})", "+({num})", "--{num}", "++{num}", "+-{num}", "-+{num}"]),
    ccy=st.one_of(st.none(), st.sampled_from(["EUR", "USD"])),
)
def test_parse_xlsx_number_rejects_conflicting_signs(
    whole: int,
    frac: int,
    bad_wrapper: str,
    ccy: str | None,
) -> None:
    core = f"{whole}.{frac:02d}"
    num_str = f"{core} {ccy}" if ccy else core
    malformed = bad_wrapper.format(num=num_str)
    assert _parse_xlsx_number(malformed) is None, f"Should reject conflicting sign cell {malformed!r}"


@BASE_SETTINGS
@given(
    thousands=st.integers(min_value=1, max_value=999),
    rem=st.integers(min_value=0, max_value=999),
    ccy=st.sampled_from(_CURRENCIES),
    neg=st.booleans(),
)
def test_parse_xlsx_number_rounded_eu_thousands_vs_leading_zero_and_bare_decimal(
    thousands: int,
    rem: int,
    ccy: str,
    neg: bool,
) -> None:
    sign = "-" if neg else ""
    # With currency token, `[1-9]\d{0,2}.\d{3} <CCY>` decodes as EU thousands integer
    eu_text = f"{sign}{thousands}.{rem:03d} {ccy}"
    expected_eu = float(thousands * 1000 + rem) * (-1.0 if neg else 1.0)
    assert _parse_xlsx_number(eu_text) == expected_eu

    # Without currency token, bare `25.000` stays a standard decimal float (`25.0`), proving `had_ccy` gating
    bare_text = f"{sign}{thousands}.{rem:03d}"
    expected_bare = float(f"{thousands}.{rem:03d}") * (-1.0 if neg else 1.0)
    parsed_bare = _parse_xlsx_number(bare_text)
    assert parsed_bare is not None
    assert math.isclose(parsed_bare, expected_bare, rel_tol=1e-9, abs_tol=1e-9)

    # Leading-zero currency decimals (`0.500 EUR`, `-0.000 EUR`) stay fractional and never produce -0.0
    dec_text = f"{sign}0.{rem:03d} {ccy}"
    expected_dec = (rem / 1000.0) * (-1.0 if neg and rem > 0 else 1.0)
    parsed_dec = _parse_xlsx_number(dec_text)
    assert parsed_dec is not None
    assert math.isclose(parsed_dec, expected_dec, rel_tol=1e-9, abs_tol=1e-9)
    if parsed_dec == 0.0:
        assert math.copysign(1.0, parsed_dec) == 1.0


@BASE_SETTINGS
@given(raw=st.text(max_size=64), date1904=st.booleans())
def test_parse_clicktrade_xlsx_date_never_crashes_and_returns_valid_iso(raw: str, date1904: bool) -> None:
    parsed = _parse_clicktrade_xlsx_date(raw, date1904=date1904)
    if parsed is not None:
        dt = date.fromisoformat(parsed)
        assert dt.isoformat() == parsed


@BASE_SETTINGS
@given(
    dt=st.dates(min_value=date(1995, 1, 1), max_value=date(2090, 12, 31)),
    date1904=st.booleans(),
)
def test_parse_clicktrade_xlsx_date_roundtrips_excel_serial_dmy_and_compact_yyyymmdd(
    dt: date,
    date1904: bool,
) -> None:
    base = date(1904, 1, 1) if date1904 else date(1899, 12, 30)
    serial = (dt - base).days
    iso = dt.isoformat()
    assert _parse_clicktrade_xlsx_date(str(serial), date1904=date1904) == iso
    assert _parse_clicktrade_xlsx_date(f"{dt.day:02d}.{dt.month:02d}.{dt.year}") == iso
    assert _parse_clicktrade_xlsx_date(f"{dt.year:04d}{dt.month:02d}{dt.day:02d}", date1904=date1904) == iso
    assert _parse_clicktrade_xlsx_date(iso) == iso


# ── 2. Ticker Normalization & Asset Classification Properties ───────────────


@BASE_SETTINGS
@example(raw="A .:XNAS")
@example(raw="0 .:a")
@example(raw="NYSE:A .")
@example(raw="A\t.:XNAS")
@example(raw="...:xlon")
@given(raw=st.text(max_size=48))
def test_normalize_ticker_for_yahoo_never_crashes_and_trims(raw: str) -> None:
    out = normalize_ticker_for_yahoo(raw)
    assert isinstance(out, str)
    assert out == out.strip()
    assert out == out.upper()


@BASE_SETTINGS
@given(
    prefix=st.sampled_from(PRESERVE_PREFIXES),
    suffix=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"), whitelist_characters="_-.:/"),
        min_size=1,
        max_size=24,
    ),
)
def test_normalize_ticker_preserves_synthetic_prefixes_verbatim(prefix: str, suffix: str) -> None:
    raw = f"  {prefix.lower()}{suffix}  "
    out = normalize_ticker_for_yahoo(raw)
    assert out == f"{prefix}{suffix.upper()}"
    assert normalize_ticker_for_yahoo(out) == out


@BASE_SETTINGS
@given(
    symbol=st.sampled_from(sorted(GOOGLE_EXCHANGE_SUFFIX_MAP.keys())),
    us_mic=st.sampled_from(sorted(MIC_STRIP_SUFFIXES)),
)
def test_normalize_ticker_us_mic_beats_three_char_exchange_symbol(symbol: str, us_mic: str) -> None:
    # US tickers whose symbols happen to equal a 3-char EU Google code (e.g., ETR:xnys, SWX:xnas)
    assert normalize_ticker_for_yahoo(f"{symbol}:{us_mic.lower()}") == symbol
    assert normalize_ticker_for_yahoo(f"{symbol}:{us_mic}") == symbol
    # Explicit NYSE/NASDAQ/BATS precedence edge cases
    assert normalize_ticker_for_yahoo(f"NYSE:{symbol}") == symbol
    assert normalize_ticker_for_yahoo(f"{symbol}:NYSE") == symbol
    assert normalize_ticker_for_yahoo("BATS:LON") == "BATS.L"
    assert normalize_ticker_for_yahoo("LON:BATS") == "BATS.L"


_ALPHA_MIC_BASE = st.from_regex(r"[A-Z]{1,5}(?:[ _][AB])?", fullmatch=True).filter(
    lambda s: not f"{s}:".startswith(PRESERVE_PREFIXES)
)
# Real Tokyo Stock Exchange codes are digit-led (e.g. `7203`, `130A`). Bare `.T` is only
# preserved for digit-led stems so US class-T shares like `FOO.T` normalize to `FOO-T`.
_TSE_CODE_BASE = st.from_regex(r"[0-9]{3}[0-9A-Z]", fullmatch=True)


@BASE_SETTINGS
@given(
    data=st.data(),
    mic=st.sampled_from(sorted(MIC_SUFFIX_MAP.keys())),
    lowercase_mic=st.booleans(),
)
def test_normalize_ticker_known_mic_mapping_is_idempotent(
    data: st.DataObject, mic: str, lowercase_mic: bool
) -> None:
    expected_sfx = MIC_SUFFIX_MAP[mic]
    base = data.draw(_TSE_CODE_BASE if expected_sfx == ".T" else _ALPHA_MIC_BASE, label="base")
    raw = f"{base}:{mic.lower() if lowercase_mic else mic}"
    first = normalize_ticker_for_yahoo(raw)
    assert first.endswith(expected_sfx), f"{raw!r} -> {first!r} missing {expected_sfx}"
    assert normalize_ticker_for_yahoo(first) == first, f"Not idempotent: {raw!r} -> {first!r}"


@BASE_SETTINGS
@given(
    left=st.from_regex(r"[A-Z]{1,5}(?:[ _][AB])?", fullmatch=True),
    right=st.from_regex(r"[a-zA-Z]{2,6}", fullmatch=True),
)
def test_normalize_ticker_general_colon_inputs_are_idempotent(left: str, right: str) -> None:
    first = normalize_ticker_for_yahoo(f"{left}:{right}")
    second = normalize_ticker_for_yahoo(first)
    assert second == first, f"Not idempotent for {left}:{right} -> {first!r} -> {second!r}"


@BASE_SETTINGS
@given(
    ticker=st.one_of(st.none(), st.text(max_size=24)),
    raw_asset_class=st.one_of(st.none(), st.text(max_size=24)),
    description=st.one_of(st.none(), st.text(max_size=64)),
    currency=st.sampled_from(["USD", "EUR", "GBP", "CHF", ""]),
    existing_category=st.one_of(st.none(), st.text(max_size=24)),
)
def test_infer_asset_category_never_crashes_and_returns_non_empty(
    ticker: str | None,
    raw_asset_class: str | None,
    description: str | None,
    currency: str,
    existing_category: str | None,
) -> None:
    cat = infer_asset_category(
        ticker,
        raw_asset_class=raw_asset_class,
        description=description,
        currency=currency,
        existing_category=existing_category,
    )
    assert isinstance(cat, str) and len(cat.strip()) > 0


@BASE_SETTINGS
@given(
    unmapped_ticker=st.from_regex(r"ZZ[A-Z]{2,4}", fullmatch=True),
    fund_class=st.sampled_from(sorted(_FUND_ASSET_CLASSES)),
    currency=st.sampled_from(["USD", "EUR", "GBP"]),
)
def test_infer_asset_category_unmapped_funds_never_classify_as_single_stock(
    unmapped_ticker: str,
    fund_class: str,
    currency: str,
) -> None:
    cat = infer_asset_category(
        unmapped_ticker,
        raw_asset_class=fund_class,
        description="Synthetic Unmapped Thematic Basket",
        currency=currency,
    )
    assert cat != "Single Stock"
    assert cat == "Uncategorized"


def _collapse_ws(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


@BASE_SETTINGS
@given(
    custom_cat=st.from_regex(r"[A-Za-z][A-Za-z0-9 \-]{2,20}", fullmatch=True).filter(
        lambda s: _collapse_ws(s).casefold() not in GENERIC_ASSET_CATEGORIES
    ),
    ticker=st.sampled_from(["VOO", "BND", "AAPL", "OPT:TEST", "CASH:USD"]),
)
@example(custom_cat="A  0", ticker="VOO")
def test_infer_asset_category_preserves_explicit_non_generic_existing(custom_cat: str, ticker: str) -> None:
    """Explicit labels are preserved with internal whitespace collapsed (matching `extract_explicit_source_category`)."""
    assert infer_asset_category(ticker, existing_category=f"  {custom_cat}  ") == _collapse_ws(custom_cat)


# ── 3. Metamorphic CSV & XLSX Parser Properties ───────────────────────────


@IO_SETTINGS
@given(
    amounts=st.lists(
        st.integers(min_value=-500_000, max_value=500_000).map(lambda c: c / 100.0),
        min_size=1,
        max_size=6,
    ),
    ccy=st.sampled_from(_ISO_CURRENCIES),
    blank_positions=st.lists(st.integers(min_value=0, max_value=6), max_size=3),
)
def test_clicktrade_audit_balance_summation_order_invariance_and_idempotency(
    amounts: list[float],
    ccy: str,
    blank_positions: list[int],
) -> None:
    """Permuting repeated Audit Balance rows, inserting blank rows, and re-importing twice yield identical balances."""
    header = ["ID de cuenta", "Divisa", "Dinero en efectivo", "Equidad total"]
    data_rows = [["12345678", ccy, f"{amt:.2f}", f"{amt:.2f}"] for amt in amounts]

    rows_forward: list[list[str]] = [header, *data_rows]
    rows_reversed: list[list[str]] = [header, *reversed(data_rows)]
    for pos in sorted(set(blank_positions), reverse=True):
        idx = min(pos + 1, len(rows_reversed))
        rows_reversed.insert(idx, ["", "", "", ""])

    expected_total = round(sum(amounts), 2)

    with tempfile.TemporaryDirectory(prefix="fp-prop-xlsx-") as td:
        tmp = Path(td)
        p_fwd = tmp / "AuditRequest_2026-11-15_fwd.xlsx"
        p_rev = tmp / "AuditRequest_2026-11-15_rev.xlsx"
        write_minimal_xlsx(p_fwd, "Resumen", rows_forward)
        write_minimal_xlsx(p_rev, "Resumen", rows_reversed)

        repo_a = LedgerRepository(tmp / "a.db")
        with repo_a.immediate_transaction() as conn:
            res1 = parse_clicktrade_xlsx(p_fwd, repo_a, document_id=1, conn=conn)
        assert res1 is not None
        acct_after_first = repo_a.get_account("clicktrade_5678")
        assert acct_after_first is not None
        assert math.isclose(float(acct_after_first["balance_local"]), expected_total, abs_tol=1e-9)

        # Idempotent re-import of the exact same file must NOT double the summed balance
        with repo_a.immediate_transaction() as conn:
            res2 = parse_clicktrade_xlsx(p_fwd, repo_a, document_id=2, conn=conn)
        assert res2 is not None
        acct_after_second = repo_a.get_account("clicktrade_5678")
        assert acct_after_second is not None
        assert math.isclose(float(acct_after_second["balance_local"]), expected_total, abs_tol=1e-9)

        # Reversed row order + injected blank rows must produce the exact same balance
        repo_b = LedgerRepository(tmp / "b.db")
        with repo_b.immediate_transaction() as conn:
            res_rev = parse_clicktrade_xlsx(p_rev, repo_b, document_id=1, conn=conn)
        assert res_rev is not None
        acct_b = repo_b.get_account("clicktrade_5678")
        assert acct_b is not None
        assert math.isclose(float(acct_b["balance_local"]), expected_total, abs_tol=1e-9)


@IO_SETTINGS
@given(
    header_cols=st.sampled_from(_GENERIC_CSV_HEADERS),
    filename=st.sampled_from(_NEUTRAL_CSV_FILENAMES),
    rows=st.lists(
        st.tuples(
            st.from_regex(r"[A-Z]{2,5}", fullmatch=True).filter(lambda s: s not in _RESERVED_GENERIC_SYMBOLS),
            st.integers(min_value=1, max_value=500),
            st.integers(min_value=100, max_value=50_000).map(lambda c: c / 100.0),
        ),
        min_size=1,
        max_size=5,
    ),
)
def test_generic_english_positions_csv_never_hijacked_as_clicktrade(
    header_cols: tuple[str, ...],
    filename: str,
    rows: list[tuple[str, int, float]],
) -> None:
    """Generic English holdings CSVs outside ClickTrade/Saxo paths must never be misclassified as clicktrade_csv."""
    lines = [",".join(header_cols)]
    expected_total_mv = 0.0
    for sym, qty, px in rows:
        mv = round(qty * px, 2)
        expected_total_mv += mv
        lines.append(f"{sym},{qty},{px:.2f},{mv:.2f}")
    csv_text = "\n".join(lines) + "\n"

    with tempfile.TemporaryDirectory(prefix="fp-prop-csv-") as td:
        tmp = Path(td)
        neutral_dir = tmp / "generic_exports"
        neutral_dir.mkdir()
        csv_path = neutral_dir / filename
        csv_path.write_text(csv_text, encoding="utf-8")
        repo = LedgerRepository(tmp / "ledger.db")
        doc_id = repo.record_ingested_document(
            {
                "source_type": "browser_download",
                "external_id": f"prop_{filename}",
                "filename": csv_path.name,
                "mime_type": "text/csv",
                "file_hash_sha256": "0" * 64,
                "status": "pending",
            }
        )
        with repo.immediate_transaction() as conn:
            parsed = parse_broker_or_bank_csv(
                csv_path,
                repo,
                document_id=doc_id,
                default_account_id=None,
                fx_usd_per_eur=1.10,
                conn=conn,
            )
        assert parsed is not None
        profile_name, _summary = parsed
        assert profile_name == "broker_csv_ofx"

        holdings = repo.list_latest_holdings(primary_only=False)
        assert len(holdings) == len({sym for sym, _, _ in rows})
        assert all(h["currency"] == "USD" for h in holdings)
        actual_total_mv = sum(float(h["market_value_local"]) for h in holdings)
        assert math.isclose(actual_total_mv, expected_total_mv, abs_tol=0.02)


# ── 4. Stateful Repository Account-Lifecycle & Dedup Machine ──────────────


class AccountLifecycleStateMachine(RuleBasedStateMachine):
    """Randomly interleaves connector syncs, metadata overrides, resets, deactivation, and institution deletion.

    Verifies core sync-safe override, origin-restoration, and dedup invariants after every transition:
    - `institution_locked=True` accounts are never moved by `upsert_account()` or deactivated by
      `deactivate_missing_institution_accounts()`, while unlocked accounts under the synced institution
      ARE deactivated and other institutions remain untouched.
    - `account_type_locked=True` accounts never have `account_type`/`tax_bucket` overwritten by `upsert_account()`,
      and `display_name`, `include_in_net_worth`, and non-NULL `origin_institution_id` are preserved.
    - `reset_overrides=True` (without replacement `institution_id`) restores live origins (unlocking),
      recreates deleted `"statement_imports"` (unlocking), or retains `institution_locked=True` when a
      non-`statement_imports` origin was deleted or `origin_institution_id IS NULL`.
    - `reset_overrides=True` combined with an explicit non-`statement_imports` `institution_id` never creates
      a phantom `statement_imports` institution row.
    - Every `dedup_group` with >= 1 active account always has exactly one active `is_dedup_primary=True`.
    """

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory(prefix="fp-state-machine-")
        self.repo = LedgerRepository(Path(self._tmp.name) / "ledger.db")
        self.acct_counter = 0
        self.live_accounts: set[str] = set()

    def teardown(self) -> None:
        self._tmp.cleanup()
        super().teardown()

    @initialize()
    def seed_institutions_and_initial_account(self) -> None:
        for inst_id, ctype in (
            ("inst_plaid", "plaid"),
            ("inst_broker", "ibkr_flex"),
            ("inst_temp", "simplefin"),
            ("statement_imports", "gdrive_folder"),
        ):
            self.repo.upsert_institution(
                {
                    "id": inst_id,
                    "name": f"Synthetic {inst_id}",
                    "connector_type": ctype,
                    "country_group": "GLOBAL",
                }
            )
        # Seed one initial account so mutation/sync/deactivation rules are immediately eligible on step 1
        self.acct_counter = 1
        self.repo.upsert_account(
            {
                "id": "acc_1",
                "institution_id": "inst_plaid",
                "name": "Account acc_1",
                "account_type": AccountType.CHECKING,
                "tax_bucket": TaxBucket.CASH,
                "currency": "USD",
                "balance_local": 1000.0,
                "dedup_group": "grp_a",
                "is_dedup_primary": True,
            }
        )
        self.live_accounts.add("acc_1")

    def _live_inst_ids(self) -> list[str]:
        return [str(i["id"]) for i in self.repo.list_institutions()]

    def _deletable_institutions(self) -> list[str]:
        return [
            inst_id
            for inst_id in ("inst_temp", "statement_imports")
            if self.repo.get_institution(inst_id) is not None
        ]

    def _legacy_null_origin_candidates(self) -> list[str]:
        return sorted(
            str(a["id"])
            for a in self.repo.list_accounts(active_only=False)
            if a["institution_locked"] and a["origin_institution_id"] is not None
        )

    @rule(
        inst_idx=st.integers(min_value=0, max_value=3),
        acct_type=st.sampled_from(list(AccountType)),
        tax_bucket=st.sampled_from(list(TaxBucket)),
        dedup_group=st.sampled_from([None, "grp_a", "grp_b"]),
        auto_attached_locked=st.booleans(),
    )
    def create_account(
        self,
        inst_idx: int,
        acct_type: AccountType,
        tax_bucket: TaxBucket,
        dedup_group: str | None,
        auto_attached_locked: bool,
    ) -> None:
        live = self._live_inst_ids()
        inst_id = live[inst_idx % len(live)]
        self.acct_counter += 1
        acc_id = f"acc_{self.acct_counter}"

        # Respect unique active dedup_primary when inserting into an existing group
        is_primary = True
        if dedup_group is not None:
            existing = [
                a for a in self.repo.list_accounts(active_only=True) if a.get("dedup_group") == dedup_group
            ]
            if any(a["is_dedup_primary"] for a in existing):
                is_primary = False

        payload: dict[str, object] = {
            "id": acc_id,
            "institution_id": inst_id,
            "name": f"Account {acc_id}",
            "account_type": acct_type,
            "tax_bucket": tax_bucket,
            "currency": "USD",
            "balance_local": 1000.0,
            "dedup_group": dedup_group,
            "is_dedup_primary": is_primary,
        }
        if auto_attached_locked and inst_id != "statement_imports":
            payload["institution_locked"] = True
            payload["origin_institution_id"] = "statement_imports"

        self.repo.upsert_account(payload)
        self.live_accounts.add(acc_id)

    @precondition(lambda self: bool(self.live_accounts))
    @rule(
        acct_idx=st.integers(min_value=0, max_value=31),
        sync_inst_idx=st.integers(min_value=0, max_value=3),
        new_type=st.sampled_from(list(AccountType)),
        new_bucket=st.sampled_from(list(TaxBucket)),
        new_balance=st.floats(min_value=-50_000.0, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    )
    def sync_upsert_existing(
        self,
        acct_idx: int,
        sync_inst_idx: int,
        new_type: AccountType,
        new_bucket: TaxBucket,
        new_balance: float,
    ) -> None:
        live_accts = sorted(self.live_accounts)
        acc_id = live_accts[acct_idx % len(live_accts)]
        before = self.repo.get_account(acc_id)
        assert before is not None
        live = self._live_inst_ids()
        sync_inst = live[sync_inst_idx % len(live)]

        with self.repo.immediate_transaction() as conn:
            self.repo.prepare_account_reactivation(conn, acc_id)
            self.repo.upsert_account(
                {
                    "id": acc_id,
                    "institution_id": sync_inst,
                    "name": f"Synced {acc_id}",
                    "account_type": new_type,
                    "tax_bucket": new_bucket,
                    "currency": "USD",
                    "balance_local": round(new_balance, 2),
                    "active": True,
                },
                conn=conn,
            )

        after = self.repo.get_account(acc_id)
        assert after is not None
        assert after["display_name"] == before["display_name"]
        assert after["include_in_net_worth"] == before["include_in_net_worth"]

        if before["institution_locked"]:
            assert after["institution_id"] == before["institution_id"]
        else:
            assert after["institution_id"] == sync_inst

        if before["origin_institution_id"] is not None:
            assert after["origin_institution_id"] == before["origin_institution_id"]
        elif before["institution_locked"] and sync_inst == before["institution_id"]:
            # Legacy NULL-origin locked row must NOT backfill origin on same-institution sync
            assert after["origin_institution_id"] is None
        else:
            # Distinct-origin sync or unlocked row backfills NULL origin_institution_id cleanly
            assert after["origin_institution_id"] == sync_inst

        if before["account_type_locked"]:
            assert after["account_type"] == before["account_type"]
            assert after["tax_bucket"] == before["tax_bucket"]
        else:
            assert after["account_type"] == new_type.value
            assert after["tax_bucket"] == new_bucket.value

    @precondition(lambda self: bool(self.live_accounts))
    @rule(
        acct_idx=st.integers(min_value=0, max_value=31),
        nickname=st.sampled_from([None, "", "Primary Checking", "Joint Brokerage"]),
        new_type=st.one_of(st.none(), st.sampled_from(list(AccountType))),
        new_bucket=st.one_of(st.none(), st.sampled_from(list(TaxBucket))),
        move_inst_idx=st.one_of(st.none(), st.integers(min_value=0, max_value=3)),
        include_nw=st.one_of(st.none(), st.booleans()),
        reset_overrides=st.booleans(),
    )
    def update_metadata(
        self,
        acct_idx: int,
        nickname: str | None,
        new_type: AccountType | None,
        new_bucket: TaxBucket | None,
        move_inst_idx: int | None,
        include_nw: bool | None,
        reset_overrides: bool,
    ) -> None:
        live_accts = sorted(self.live_accounts)
        acc_id = live_accts[acct_idx % len(live_accts)]
        before = self.repo.get_account(acc_id)
        assert before is not None
        live = self._live_inst_ids()
        target_inst = live[move_inst_idx % len(live)] if move_inst_idx is not None else None
        had_stmt_imports = self.repo.get_institution("statement_imports") is not None
        origin = before["origin_institution_id"]
        origin_live_before = origin is not None and self.repo.get_institution(origin) is not None

        updated = self.repo.update_account_metadata(
            acc_id,
            display_name=nickname,
            account_type=new_type,
            tax_bucket=new_bucket,
            institution_id=target_inst,
            include_in_net_worth=include_nw,
            reset_overrides=reset_overrides,
        )

        # Combining reset_overrides=True with an explicit non-statement_imports target must never
        # create a phantom statement_imports institution if it was previously deleted.
        if reset_overrides and target_inst is not None and target_inst != "statement_imports" and not had_stmt_imports:
            assert self.repo.get_institution("statement_imports") is None

        if reset_overrides and new_type is None and new_bucket is None:
            assert updated["account_type_locked"] is False
        if reset_overrides and nickname is None:
            assert updated["display_name"] is None

        if target_inst is not None:
            assert updated["institution_id"] == target_inst
            if not reset_overrides and target_inst != before["institution_id"]:
                assert updated["institution_locked"] is True
                if origin is not None:
                    assert updated["origin_institution_id"] == origin
        elif reset_overrides:
            # Verify all three origin-restoration branches when reset_overrides=True and no replacement target
            if origin and origin != before["institution_id"]:
                if origin_live_before:
                    assert updated["institution_id"] == origin
                    assert updated["institution_locked"] is False
                elif origin == "statement_imports":
                    assert updated["institution_id"] == "statement_imports"
                    assert updated["institution_locked"] is False
                    assert self.repo.get_institution("statement_imports") is not None
                else:
                    # Deleted non-statement_imports origin: stay on current institution and retain lock
                    assert updated["institution_id"] == before["institution_id"]
                    assert updated["institution_locked"] is True
            elif origin is None and before["institution_locked"]:
                # Legacy NULL-origin locked row retains lock on reset
                assert updated["institution_id"] == before["institution_id"]
                assert updated["institution_locked"] is True
            else:
                assert updated["institution_locked"] is False

    @rule(inst_idx=st.integers(min_value=0, max_value=3))
    def deactivate_missing(self, inst_idx: int) -> None:
        live = self._live_inst_ids()
        inst_id = live[inst_idx % len(live)]
        before_all = self.repo.list_accounts(active_only=False)
        locked_active_under = {
            a["id"] for a in before_all if a["active"] and a["institution_id"] == inst_id and a["institution_locked"]
        }
        unlocked_active_under = {
            a["id"] for a in before_all if a["active"] and a["institution_id"] == inst_id and not a["institution_locked"]
        }
        active_other_insts = {
            a["id"] for a in before_all if a["active"] and a["institution_id"] != inst_id
        }

        with self.repo.immediate_transaction() as conn:
            deactivated_count = self.repo.deactivate_missing_institution_accounts(
                conn, inst_id, ["__sentinel_kept_id__"]
            )

        assert deactivated_count == len(unlocked_active_under)
        active_after = {a["id"] for a in self.repo.list_accounts(active_only=True)}
        # Locked accounts under inst_id survive; unlocked accounts under inst_id are deactivated; others untouched
        assert locked_active_under.issubset(active_after)
        assert unlocked_active_under.isdisjoint(active_after)
        assert active_other_insts.issubset(active_after)

    @precondition(lambda self: self.acct_counter >= 2 and bool(self._deletable_institutions()))
    @rule(opt_idx=st.integers(min_value=0, max_value=1))
    def delete_optional_institution(self, opt_idx: int) -> None:
        deletable = self._deletable_institutions()
        target_inst = deletable[opt_idx % len(deletable)]
        expected_deleted_ids = {
            a["id"]
            for a in self.repo.list_accounts(active_only=False)
            if a["institution_id"] == target_inst
        }
        deleted, count = self.repo.delete_institution(target_inst)
        assert deleted is True
        assert count == len(expected_deleted_ids)
        self.live_accounts -= expected_deleted_ids

    @precondition(lambda self: bool(self._legacy_null_origin_candidates()))
    @rule(cand_idx=st.integers(min_value=0, max_value=31))
    def simulate_legacy_null_origin(self, cand_idx: int) -> None:
        """Convert a locked account into a legacy v3-migrated row (`origin_institution_id IS NULL`)."""
        cands = self._legacy_null_origin_candidates()
        acc_id = cands[cand_idx % len(cands)]
        with self.repo.connect() as conn:
            conn.execute("UPDATE accounts SET origin_institution_id = NULL WHERE id = ?", (acc_id,))

    @invariant()
    def check_dedup_primary_and_origin_invariants(self) -> None:
        live_inst_ids = set(self._live_inst_ids())
        all_accts = self.repo.list_accounts(active_only=False)
        db_acct_ids = {str(a["id"]) for a in all_accts}
        assert db_acct_ids == self.live_accounts

        by_group: dict[str, list[dict[str, object]]] = {}
        for acct in all_accts:
            assert str(acct["institution_id"]) in live_inst_ids
            if acct["origin_institution_id"] is not None:
                assert str(acct["origin_institution_id"]).strip() != ""
            grp = acct.get("dedup_group")
            if grp and acct["active"]:
                by_group.setdefault(str(grp), []).append(acct)

        for grp, members in by_group.items():
            primaries = [m for m in members if m["is_dedup_primary"]]
            assert len(primaries) == 1, f"dedup_group {grp!r} has {len(primaries)} active primaries: {members}"


TestAccountLifecycleStateMachine = AccountLifecycleStateMachine.TestCase
TestAccountLifecycleStateMachine.settings = settings(
    max_examples=40,
    stateful_step_count=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@BASE_SETTINGS
@given(
    raw_ticker=st.one_of(
        st.text(min_size=0, max_size=40),
        st.sampled_from(
            [
                "CASH:USD",
                "MANUAL:FUND",
                "TR-001",
                "OPT:AAPL:2027-01-15:C:250",
                "PLAID_1a2b3c4d",
                "AAPL260116C00200000",
                "../../v1/admin?x=1",
                "AAPL#frag",
                "AAPL\n",
                "BRK.B",
                "VOO",
                "BATS:xlon",
                "M&M.NS",
            ]
        ),
    ),
    raw_asset_class=st.one_of(st.none(), st.sampled_from(["STK", "ETF", "OPT", "BOND", "CASH", "FIXED INCOME", ""])),
    qty=st.one_of(st.floats(allow_nan=True, allow_infinity=True), st.sampled_from([0.0, 1.0, -5.0, "bad"]), st.none()),
    px=st.one_of(st.floats(allow_nan=True, allow_infinity=True), st.sampled_from([0.0, -1.0, 100.0, "bad"]), st.none()),
    mv=st.one_of(st.floats(allow_nan=True, allow_infinity=True), st.sampled_from([0.0, 5000.0, "bad"]), st.none()),
)
def test_unpriced_and_quoteable_guards_reject_hostile_symbols_and_never_crash(
    raw_ticker: str,
    raw_asset_class: str | None,
    qty: object,
    px: object,
    mv: object,
) -> None:
    """Arbitrary ticker/numeric holding dicts never crash and enforce unpriced & quoteable security invariants."""
    from financial_planner.connectors.market_data import (
        PRESERVE_PREFIXES,
        _OCC_OPTION_RE,
        _SAFE_YAHOO_SYMBOL_RE,
        is_market_quoteable_holding,
        is_unpriced_holding,
        normalize_ticker_for_yahoo,
    )

    holding = {
        "normalized_ticker": raw_ticker,
        "raw_asset_class": raw_asset_class,
        "quantity": qty,
        "market_price_local": px,
        "market_value_local": mv,
    }
    res_unp = is_unpriced_holding(holding)
    res_q = is_market_quoteable_holding(holding)
    assert isinstance(res_unp, bool)
    assert isinstance(res_q, bool)
    norm = raw_ticker.strip().upper()
    raw_cls = (raw_asset_class or "").strip().upper()
    if res_unp:
        assert norm != ""
        assert not norm.startswith("CASH:")
        assert not norm.startswith("OPT:")
        assert not _OCC_OPTION_RE.match(norm)
        assert raw_cls not in {"OPT", "CASH"}
        qty_f = float(qty or 0.0)  # type: ignore[arg-type]
        px_f = float(px or 0.0)  # type: ignore[arg-type]
        mv_f = float(mv or 0.0)  # type: ignore[arg-type]
        assert math.isfinite(qty_f) and abs(qty_f) > 1e-9
        assert not math.isfinite(px_f) or px_f <= 1e-9
        assert not math.isfinite(mv_f) or abs(mv_f) <= 1e-9
    if res_q:
        assert not norm.startswith(PRESERVE_PREFIXES)
        assert not _OCC_OPTION_RE.match(norm)
        assert raw_cls not in {"OPT", "BOND", "CASH", "FIXED INCOME"}
        yahoo_sym = normalize_ticker_for_yahoo(norm)
        assert ".." not in yahoo_sym
        assert _SAFE_YAHOO_SYMBOL_RE.match(yahoo_sym)
        assert not any(ch in yahoo_sym for ch in "/?#% \t\r\n")


# ── 6. Retirement Drawdown & Stabilized Rental Projection Invariants ─────────


@BASE_SETTINGS
@given(
    cash=st.floats(min_value=0.0, max_value=300_000.0, allow_nan=False, allow_infinity=False),
    taxable=st.floats(min_value=0.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False),
    tax_basis_ratio=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    other_inv=st.floats(min_value=0.0, max_value=300_000.0, allow_nan=False, allow_infinity=False),
    tax_def=st.floats(min_value=0.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False),
    eu_pen=st.floats(min_value=0.0, max_value=300_000.0, allow_nan=False, allow_infinity=False),
    tax_free=st.floats(min_value=0.0, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    spend=st.floats(min_value=0.0, max_value=180_000.0, allow_nan=False, allow_infinity=False),
    rental=st.floats(min_value=-20_000.0, max_value=60_000.0, allow_nan=False, allow_infinity=False),
    govt_pen=st.floats(min_value=0.0, max_value=60_000.0, allow_nan=False, allow_infinity=False),
    inc_rate=st.floats(min_value=0.0, max_value=0.55, allow_nan=False, allow_infinity=False),
    cg_rate=st.floats(min_value=0.0, max_value=0.50, allow_nan=False, allow_infinity=False),
    ret_seq=st.lists(st.floats(min_value=-0.55, max_value=0.40, allow_nan=False, allow_infinity=False), min_size=8, max_size=8),
    strategy=st.sampled_from(["fixed_real", "guardrails", "vpw"]),
)
def test_drawdown_single_path_accounting_and_tax_monotonicity_invariants(
    cash: float,
    taxable: float,
    tax_basis_ratio: float,
    other_inv: float,
    tax_def: float,
    eu_pen: float,
    tax_free: float,
    spend: float,
    rental: float,
    govt_pen: float,
    inc_rate: float,
    cg_rate: float,
    ret_seq: list[float],
    strategy: str,
) -> None:
    """Per-row category sum identity, non-negative taxes, after-tax cash-flow conservation, scalar-vs-vectorized parity, and tax monotonicity hold across crashes, buckets, rates, and strategies."""
    import numpy as np

    from financial_planner.engines.drawdown import _run_mc_vectorized, _simulate_single_path

    n_years = len(ret_seq)
    ages = list(range(70, 70 + n_years))  # spans pre-RMD and age-73+ RMD years
    years = list(range(2030, 2030 + n_years))
    buckets = np.array([cash, taxable, other_inv, tax_def, eu_pen, tax_free], dtype=np.float64)
    bases = (taxable * tax_basis_ratio, other_inv * 0.70)
    returns = np.array(ret_seq, dtype=np.float64)
    rentals = [rental] * n_years
    pensions = [govt_pen] * n_years

    bals_tax, bridge_tax, _, dep_age = _simulate_single_path(
        init_buckets=buckets,
        returns=returns,
        ages=ages,
        years=years,
        base_spend_usd=spend,
        rental_net_by_year=rentals,
        pensions_by_year=pensions,
        payoff_notes_by_year={},
        strategy=strategy,
        mu_port=0.04,
        life_expectancy=ages[-1],
        init_bases=bases,
        income_tax_rate=inc_rate,
        cap_gains_tax_rate=cg_rate,
    )
    mat_vec, surv_vec = _run_mc_vectorized(
        init_buckets=buckets,
        port_returns=returns.reshape(1, -1),
        ages=ages,
        base_spend_usd=spend,
        rental_net_by_year=rentals,
        pensions_by_year=pensions,
        strategy=strategy,
        mu_port=0.04,
        life_exp=ages[-1],
        record_matrix=True,
        init_bases=bases,
        income_tax_rate=inc_rate,
        cap_gains_tax_rate=cg_rate,
    )
    assert mat_vec is not None
    assert np.allclose(mat_vec[0], bals_tax, atol=1e-4)
    assert bool(surv_vec[0]) == (dep_age is None)
    bals_zero, _, _, _ = _simulate_single_path(
        init_buckets=buckets,
        returns=returns,
        ages=ages,
        years=years,
        base_spend_usd=spend,
        rental_net_by_year=rentals,
        pensions_by_year=pensions,
        payoff_notes_by_year={},
        strategy=strategy,
        mu_port=0.04,
        life_expectancy=ages[-1],
        init_bases=bases,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
    )

    for row in bridge_tax:
        cat_sum = round(
            row["taxable_brokerage_usd"]
            + row["cash_usd"]
            + row["private_pensions_usd"]
            + row["govt_pension_usd"]
            + row["rental_properties_usd"]
            + row["other_investments_usd"],
            2,
        )
        assert math.isclose(row["total_withdraw_usd"], cat_sum, abs_tol=0.005)
        assert row["taxable_brokerage_usd"] >= 0.0
        assert row["cash_usd"] >= 0.0
        assert row["private_pensions_usd"] >= 0.0
        assert row["other_investments_usd"] >= 0.0
        assert row["estimated_cap_gains_tax_usd"] >= 0.0
        assert row["estimated_income_tax_usd"] >= 0.0
        assert row["excess_reinvested_usd"] >= 0.0
        assert row["ending_balance_usd"] >= 0.0
        if row["ending_balance_usd"] > 0.01:
            net_after_tax = row["total_withdraw_usd"] - row["estimated_cap_gains_tax_usd"] - row["estimated_income_tax_usd"]
            assert math.isclose(net_after_tax, row["total_spend_usd"] + row["excess_reinvested_usd"], abs_tol=0.05)

    # Under fixed_real (where spending does not adapt downward), paying positive taxes can never leave a strictly higher ending balance than 0% taxes
    if strategy == "fixed_real":
        assert bals_tax[-1] <= bals_zero[-1] + 1e-3


@BASE_SETTINGS
@given(
    gross_rent=st.floats(min_value=1_000.0, max_value=100_000.0, allow_nan=False, allow_infinity=False),
    obs_pm=st.floats(min_value=0.0, max_value=10_000.0, allow_nan=False, allow_infinity=False),
    fixed_opex=st.floats(min_value=0.0, max_value=20_000.0, allow_nan=False, allow_infinity=False),
    debt_svc=st.floats(min_value=0.0, max_value=40_000.0, allow_nan=False, allow_infinity=False),
    vac1=st.floats(min_value=0.0, max_value=0.25, allow_nan=False, allow_infinity=False),
    vac_delta=st.floats(min_value=0.0, max_value=0.25, allow_nan=False, allow_infinity=False),
    maint1=st.floats(min_value=0.0, max_value=0.25, allow_nan=False, allow_infinity=False),
    maint_delta=st.floats(min_value=0.0, max_value=0.25, allow_nan=False, allow_infinity=False),
    capex1=st.floats(min_value=0.0, max_value=0.25, allow_nan=False, allow_infinity=False),
    capex_delta=st.floats(min_value=0.0, max_value=0.25, allow_nan=False, allow_infinity=False),
    pm_fallback=st.floats(min_value=0.0, max_value=0.30, allow_nan=False, allow_infinity=False),
    growth=st.floats(min_value=-0.05, max_value=0.10, allow_nan=False, allow_infinity=False),
)
def test_project_stabilized_rental_cashflows_parameter_monotonicity(
    gross_rent: float,
    obs_pm: float,
    fixed_opex: float,
    debt_svc: float,
    vac1: float,
    vac_delta: float,
    maint1: float,
    maint_delta: float,
    capex1: float,
    capex_delta: float,
    pm_fallback: float,
    growth: float,
) -> None:
    """Increasing vacancy, maintenance, or CapEx strictly decreases (or preserves) projected rental cash flow, and observed PM fees are never double-charged."""
    from financial_planner.engines.real_estate import project_stabilized_rental_cashflows
    from financial_planner.profile import PlanningAssumptions

    re_data = {
        "primary_residences": [],
        "rentals": [
            {
                "id": "r1",
                "name": "Prop",
                "property_role": "managed_rental",
                "currency": "USD",
                "annual_gross_rent_usd": gross_rent,
                "annual_debt_service_usd": debt_svc,
                "expense_breakdown": {
                    "management_fee_usd": obs_pm,
                    "taxes_insurance_usd": fixed_opex,
                    "hoa_usd": 0.0,
                    "utilities_other_usd": 0.0,
                },
                "mortgages": [],
            }
        ],
    }
    pa_lo = PlanningAssumptions(
        rental_vacancy_rate=vac1,
        rental_maintenance_pct=maint1,
        rental_capex_pct=capex1,
        rental_management_fee_pct=0.0,
        rental_real_growth_rate=growth,
    )
    pa_hi = PlanningAssumptions(
        rental_vacancy_rate=vac1 + vac_delta,
        rental_maintenance_pct=maint1 + maint_delta,
        rental_capex_pct=capex1 + capex_delta,
        rental_management_fee_pct=pm_fallback,
        rental_real_growth_rate=growth,
    )
    years = [2026, 2030, 2036]
    cf_lo, _, _ = project_stabilized_rental_cashflows(re_data, pa_lo, years=years, base_year=2026)
    cf_hi, _, _ = project_stabilized_rental_cashflows(re_data, pa_hi, years=years, base_year=2026)
    for lo_v, hi_v in zip(cf_lo, cf_hi, strict=True):
        assert math.isfinite(lo_v) and math.isfinite(hi_v)
        assert hi_v <= lo_v + 1e-6

    # When observed PM > $0.01, changing rental_management_fee_pct alone MUST NOT change projected cash flow
    if obs_pm > 0.01:
        pa_pm_only = pa_lo.model_copy(update={"rental_management_fee_pct": pm_fallback})
        cf_pm, _, _ = project_stabilized_rental_cashflows(re_data, pa_pm_only, years=years, base_year=2026)
        for a_v, b_v in zip(cf_pm, cf_lo, strict=True):
            assert math.isclose(a_v, b_v, abs_tol=1e-6)


@BASE_SETTINGS
@given(
    cash=st.floats(min_value=-500_000.0, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    taxable=st.floats(min_value=-200_000.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False),
    taxable_basis_ratio=st.floats(min_value=-0.5, max_value=2.0, allow_nan=False, allow_infinity=False),
    other_inv=st.floats(min_value=-100_000.0, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    other_basis_ratio=st.floats(min_value=-0.5, max_value=2.0, allow_nan=False, allow_infinity=False),
    tax_def=st.floats(min_value=-100_000.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False),
    eu_pen=st.floats(min_value=-100_000.0, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    tax_free=st.floats(min_value=-100_000.0, max_value=500_000.0, allow_nan=False, allow_infinity=False),
)
def test_absorb_bucket_deficits_conserves_net_worth_and_basis_ratios(
    cash: float,
    taxable: float,
    taxable_basis_ratio: float,
    other_inv: float,
    other_basis_ratio: float,
    tax_def: float,
    eu_pen: float,
    tax_free: float,
) -> None:
    """Negative bucket deficits cascade in liquidity order, conserve net liquid/investable worth, and preserve underwater basis."""
    import numpy as np

    from financial_planner.engines.drawdown import _absorb_bucket_deficits

    raw = np.array([cash, taxable, other_inv, tax_def, eu_pen, tax_free], dtype=np.float64)
    pos_raw = np.maximum(0.0, raw)
    tb0 = float(pos_raw[1]) * taxable_basis_ratio
    ob0 = float(pos_raw[2]) * other_basis_ratio

    out, tb1, ob1 = _absorb_bucket_deficits(raw, tb0, ob0)
    assert out.shape == (6,)
    assert np.all(out >= 0.0)
    assert tb1 >= 0.0
    assert ob1 >= 0.0
    if float(out[1]) <= 1e-9:
        assert tb1 == 0.0
    if float(out[2]) <= 1e-9:
        assert ob1 == 0.0

    expected_total = max(0.0, float(raw.sum()))
    assert math.isclose(float(out.sum()), expected_total, rel_tol=1e-9, abs_tol=1e-6)

    # Strict liquidity cascade order: no later bucket is reduced while an earlier bucket remains positive
    for earlier_idx in range(0, 5):
        if float(out[earlier_idx]) > 1e-6:
            for later_idx in range(earlier_idx + 1, 6):
                assert math.isclose(float(out[later_idx]), float(pos_raw[later_idx]), rel_tol=1e-9, abs_tol=1e-6)

    # Pro-rata basis preservation (including underwater basis > market value and floored negative basis)
    expected_tb_ratio = max(0.0, taxable_basis_ratio)
    expected_ob_ratio = max(0.0, other_basis_ratio)
    if float(out[1]) > 1e-3 and float(pos_raw[1]) > 1e-3:
        assert math.isclose(tb1 / float(out[1]), expected_tb_ratio, rel_tol=1e-6, abs_tol=1e-6)
    if float(out[2]) > 1e-3 and float(pos_raw[2]) > 1e-3:
        assert math.isclose(ob1 / float(out[2]), expected_ob_ratio, rel_tol=1e-6, abs_tol=1e-6)


# ── Portfolio Analyst Metric Invariants ───────────────────────────────────


@BASE_SETTINGS
@given(
    pairs=st.lists(
        st.tuples(
            st.floats(min_value=-0.45, max_value=0.45, allow_nan=False, allow_infinity=False),
            st.floats(min_value=-0.45, max_value=0.45, allow_nan=False, allow_infinity=False),
        ),
        min_size=2,
        max_size=40,
    ),
    rf=st.floats(min_value=-0.05, max_value=0.15, allow_nan=False, allow_infinity=False),
)
def test_analyst_regression_and_distribution_invariants(
    pairs: list[tuple[float, float]],
    rf: float,
) -> None:
    """OLS regression, Ulcer Index, and Return Distribution outputs stay bounded and finite."""
    from financial_planner.engines._analyst_metrics import (
        compute_benchmark_regression,
        compute_omega_ratio,
        compute_return_distribution,
        compute_ulcer_metrics,
    )

    rp = [p for p, _ in pairs]
    rb = [b for _, b in pairs]
    reg = compute_benchmark_regression(rp, rb, periods_per_year=12.0, risk_free_rate=rf)

    for key in (
        "beta",
        "alpha_ann",
        "alpha_t_stat",
        "correlation",
        "r_squared",
        "tracking_error_ann",
        "information_ratio",
        "treynor_ratio",
        "up_capture",
        "down_capture",
        "capture_ratio",
        "batting_average",
    ):
        v = reg[key]
        if v is not None:
            assert math.isfinite(v), f"Non-finite {key}={v!r}"

    if reg["correlation"] is not None:
        assert -1.0 - 1e-12 <= reg["correlation"] <= 1.0 + 1e-12
    if reg["r_squared"] is not None:
        assert 0.0 <= reg["r_squared"] <= 1.0 + 1e-12
        assert reg["low_r_squared"] == (reg["r_squared"] < 0.50)
        if reg["correlation"] is not None:
            assert math.isclose(reg["r_squared"], reg["correlation"] ** 2, abs_tol=1e-12)
    if reg["beta"] is None or reg["beta"] <= 0.05:
        assert reg["treynor_ratio"] is None
    if reg["batting_average"] is not None:
        assert 0.0 <= reg["batting_average"] <= 1.0
    assert reg["up_periods"] + reg["down_periods"] <= reg["observations"]
    if reg["down_capture"] is None or reg["down_capture"] <= 1e-12:
        assert reg["capture_ratio"] is None
    if reg["observations"] < 4:
        assert reg["alpha_t_stat"] is None

    omega = compute_omega_ratio(rp, periods_per_year=12.0, risk_free_rate=rf)
    if omega is not None:
        assert math.isfinite(omega) and omega >= 0.0

    wealth = [10000.0]
    for r in rp:
        wealth.append(max(1.0, wealth[-1] * (1.0 + r)))
    ui, upi = compute_ulcer_metrics(wealth, cagr=0.08, risk_free_rate=rf)
    assert ui is not None and math.isfinite(ui) and ui >= 0.0
    if upi is not None:
        assert math.isfinite(upi)

    dist = compute_return_distribution(rp)
    if dist["var_eligible"]:
        assert dist["var_95_pct"] is not None and dist["cvar_95_pct"] is not None
        assert dist["cvar_95_pct"] <= dist["var_95_pct"] + 1e-9
    else:
        assert dist["var_95_pct"] is None and dist["cvar_95_pct"] is None


@BASE_SETTINGS
@given(
    weights=st.lists(
        st.floats(min_value=0.01, max_value=1e6, allow_nan=False, allow_infinity=False),
        min_size=1,
        max_size=30,
    ),
    scale=st.floats(min_value=0.01, max_value=1000.0, allow_nan=False, allow_infinity=False),
)
def test_analyst_concentration_metrics_bounds(weights: list[float], scale: float) -> None:
    """HHI/N_eff satisfy bounds, scale invariance, and permutation invariance."""
    from financial_planner.engines._analyst_metrics import compute_concentration_metrics

    c = compute_concentration_metrics(weights)
    n = len(weights)
    assert 0.0 < c["herfindahl_index"] <= 1.0
    assert 1.0 <= c["effective_holdings_count"] <= n + 0.1
    assert 0.0 <= c["top_5_weight_pct"] <= c["top_10_weight_pct"] + 1e-9 <= 100.1

    # Scale invariance: multiplying every holding by positive `scale` leaves concentration identical
    c_scaled = compute_concentration_metrics([w * scale for w in weights])
    assert c_scaled["herfindahl_index"] == c["herfindahl_index"]
    assert c_scaled["effective_holdings_count"] == c["effective_holdings_count"]
    assert c_scaled["top_5_weight_pct"] == c["top_5_weight_pct"]

    # Permutation invariance: reversing order leaves concentration identical
    c_rev = compute_concentration_metrics(list(reversed(weights)))
    assert c_rev == c


