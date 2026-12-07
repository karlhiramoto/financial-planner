"""Cross-connector parity for the per-connector ``_safe_float`` helpers.

Every connector coerces upstream JSON/XML numbers through a local ``_safe_float``
(plus ``plaid._safe_optional_float``). NaN/inf must never reach
``upsert_account``/``upsert_holding``/``upsert_transaction`` (they have no
finite guard), and JSON booleans must not be coerced to 1.0/0.0.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest

from financial_planner.connectors import enable_banking, ibkr, plaid, robinhood, schwab, simplefin, teller

SAFE_FLOATS: dict[str, Callable[..., float]] = {
    "enable_banking": enable_banking._safe_float,
    "ibkr": ibkr._safe_float,
    "plaid": plaid._safe_float,
    "robinhood": robinhood._safe_float,
    "schwab": schwab._safe_float,
    "simplefin": simplefin._safe_float,
    "teller": teller._safe_float,
}

NON_FINITE_INPUTS: tuple[Any, ...] = (
    "NaN",
    "nan",
    "inf",
    "-Infinity",
    float("nan"),
    float("inf"),
    float("-inf"),
    "1e400",
    "-1e400",
    pytest.param(10**400, id="10**400"),
    pytest.param(10**5000, id="10**5000"),
    pytest.param(Decimal("NaN"), id="Decimal-NaN"),
    pytest.param(Decimal("Infinity"), id="Decimal-Infinity"),
    pytest.param(Decimal("-Infinity"), id="Decimal-NegInfinity"),
)


@pytest.mark.parametrize("name", sorted(SAFE_FLOATS))
@pytest.mark.parametrize("raw", NON_FINITE_INPUTS)
def test_safe_float_rejects_non_finite(name: str, raw: Any) -> None:
    out = SAFE_FLOATS[name](raw, -7.0)
    assert math.isfinite(out)
    assert out == -7.0


@pytest.mark.parametrize("name", sorted(SAFE_FLOATS))
@pytest.mark.parametrize("raw", [True, False])
def test_safe_float_rejects_bool(name: str, raw: bool) -> None:
    assert SAFE_FLOATS[name](raw, -7.0) == -7.0


@pytest.mark.parametrize("name", sorted(SAFE_FLOATS))
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1,234.50", 1234.5),
        (" -12.5 ", -12.5),
        (3, 3.0),
        (Decimal("12.5"), 12.5),
        (None, -7.0),
        ("", -7.0),
        ("abc", -7.0),
    ],
)
def test_safe_float_accepts_finite_values(name: str, raw: Any, expected: float) -> None:
    assert SAFE_FLOATS[name](raw, -7.0) == expected


@pytest.mark.parametrize("name", sorted(SAFE_FLOATS))
@pytest.mark.parametrize("bad_raw", ["NaN", float("inf"), None, True, "", "abc"])
def test_safe_float_preserves_nan_sentinel_default(name: str, bad_raw: Any) -> None:
    """Protect enable_banking's ``default=float('nan')`` sentinel contract."""
    out = SAFE_FLOATS[name](bad_raw, float("nan"))
    assert math.isnan(out)
    assert SAFE_FLOATS[name]("12.5", float("nan")) == 12.5


@pytest.mark.parametrize("raw", NON_FINITE_INPUTS)
def test_plaid_safe_optional_float_rejects_non_finite(raw: Any) -> None:
    assert plaid._safe_optional_float(raw) is None


@pytest.mark.parametrize("raw", [True, False])
def test_plaid_safe_optional_float_rejects_bool(raw: bool) -> None:
    assert plaid._safe_optional_float(raw) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1,234.50", 1234.5),
        (" -12.5 ", -12.5),
        (3, 3.0),
        (Decimal("12.5"), 12.5),
        (None, None),
        ("", None),
        ("abc", None),
    ],
)
def test_plaid_safe_optional_float_accepts_finite_values(raw: Any, expected: float | None) -> None:
    out = plaid._safe_optional_float(raw)
    assert out == expected
    if expected is not None:
        assert isinstance(out, float)
