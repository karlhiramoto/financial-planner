"""Cross-connector parity for the per-connector ``_safe_float`` helpers.

Every connector coerces upstream JSON/XML numbers through a local ``_safe_float``.
NaN/inf must never reach ``upsert_holding``/``upsert_transaction`` (they have no
finite guard), and JSON booleans must not be coerced to 1.0/0.0.
"""

from __future__ import annotations

import math
from collections.abc import Callable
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


@pytest.mark.parametrize("name", sorted(SAFE_FLOATS))
@pytest.mark.parametrize("raw", ["NaN", "nan", "inf", "-Infinity", float("nan"), float("inf"), "1e400"])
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
    [("1,234.50", 1234.5), (" -12.5 ", -12.5), (3, 3.0), (None, -7.0), ("", -7.0), ("abc", -7.0)],
)
def test_safe_float_accepts_finite_values(name: str, raw: Any, expected: float) -> None:
    assert SAFE_FLOATS[name](raw, -7.0) == expected
