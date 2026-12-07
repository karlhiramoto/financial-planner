"""Unit and parity tests for `financial_planner.util.numbers` shared numeric helpers."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

import pytest

from financial_planner.connectors.plaid import _safe_float as plaid_safe_float
from financial_planner.connectors.plaid import _safe_optional_float as plaid_safe_optional_float
from financial_planner.engines.accumulation import _validate_finite as accumulation_validate_finite
from financial_planner.engines.accumulation import _validate_int as accumulation_validate_int
from financial_planner.engines.net_worth import _round2 as net_worth_round2
from financial_planner.engines.tax_planner import _validate_finite_number as tax_validate_finite
from financial_planner.engines.tax_planner import _validate_int_range as tax_validate_int_range
from financial_planner.util.numbers import (
    round2,
    safe_float,
    safe_optional_float,
    validate_finite,
    validate_int_range,
)

RAW_VALUES: list[Any] = [
    None,
    True,
    False,
    0,
    -0.0,
    12,
    "12.5",
    " 1,234.56 ",
    "-7",
    "",
    "abc",
    "nan",
    "inf",
    "-Infinity",
    float("nan"),
    float("inf"),
    Decimal("3.25"),
    "1e3",
]


@pytest.mark.parametrize("raw", RAW_VALUES)
def test_safe_float_matches_plaid_copy(raw: Any) -> None:
    """`safe_float` returns exactly what the Plaid source copy returns for every raw shape."""
    assert safe_float(raw) == plaid_safe_float(raw)
    assert safe_float(raw, default=-1.0) == plaid_safe_float(raw, -1.0)


@pytest.mark.parametrize("raw", RAW_VALUES)
def test_safe_optional_float_matches_plaid_copy(raw: Any) -> None:
    """`safe_optional_float` returns exactly what the Plaid source copy returns."""
    assert safe_optional_float(raw) == plaid_safe_optional_float(raw)


def test_safe_float_rejects_bool_and_non_finite() -> None:
    """Booleans, NaN and infinities fall back to the default instead of reaching the ledger."""
    assert safe_float(True, default=5.0) == 5.0
    assert safe_float(float("nan"), default=5.0) == 5.0
    assert safe_float("-inf", default=5.0) == 5.0
    assert safe_float("1,234.50") == 1234.5
    assert safe_optional_float("nan") is None
    assert safe_optional_float(False) is None
    assert safe_optional_float("0") == 0.0


@pytest.mark.parametrize("value", [0.0, -0.0, -0.004, 0.005, 1.005, 2.675, -12.345, 1e9 + 0.129])
def test_round2_matches_net_worth_copy(value: float) -> None:
    """`round2` matches the net-worth engine copy and never returns negative zero."""
    assert round2(value) == net_worth_round2(value)
    assert math.copysign(1.0, round2(-0.004)) == 1.0


VALIDATE_CASES: list[tuple[Any, dict[str, Any]]] = [
    (5, {}),
    (5.5, {"min_val": 0.0, "max_val": 10.0}),
    (-1, {"min_val": 0.0}),
    (11, {"max_val": 10.0}),
    (True, {}),
    ("5", {}),
    (None, {}),
    (float("nan"), {}),
    (float("inf"), {}),
]


def _outcome(fn: Any, *args: Any, **kwargs: Any) -> tuple[str, Any]:
    try:
        return ("ok", fn(*args, **kwargs))
    except ValueError as exc:
        return ("err", str(exc))


@pytest.mark.parametrize(("value", "bounds"), VALIDATE_CASES)
def test_validate_finite_matches_engine_copies(value: Any, bounds: dict[str, Any]) -> None:
    """`validate_finite` returns or raises with the same message as both engine copies."""
    expected = _outcome(accumulation_validate_finite, "rate", value, **bounds)
    assert _outcome(validate_finite, "rate", value, **bounds) == expected
    assert _outcome(tax_validate_finite, "rate", value, **bounds) == expected


@pytest.mark.parametrize("value", [0, 30, 100, -1, 101, True, 5.0, "5", None])
def test_validate_int_range_matches_engine_copies(value: Any) -> None:
    """`validate_int_range` returns or raises with the same message as both engine copies."""
    expected = _outcome(accumulation_validate_int, "years", value, min_val=0, max_val=100)
    assert _outcome(validate_int_range, "years", value, min_val=0, max_val=100) == expected
    assert _outcome(tax_validate_int_range, "years", value, min_val=0, max_val=100) == expected


def test_validators_reject_bool_and_bounds() -> None:
    """Spot-check the error paths callers rely on."""
    with pytest.raises(ValueError, match="must be a finite number"):
        validate_finite("x", True)
    with pytest.raises(ValueError, match=r"must be >= 0\.0"):
        validate_finite("x", -0.5, min_val=0.0)
    with pytest.raises(ValueError, match="must be an integer between 1 and 3"):
        validate_int_range("n", False, min_val=1, max_val=3)
    assert validate_int_range("n", 3, min_val=1, max_val=3) == 3
