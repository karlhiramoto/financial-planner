"""Unit, parity and property tests for `financial_planner.util.numbers` shared numeric helpers."""

from __future__ import annotations

import math
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from financial_planner.connectors import enable_banking, ibkr, plaid, robinhood, schwab, simplefin, teller
from financial_planner.engines.accounts import _round2 as accounts_round2
from financial_planner.engines.accumulation import _validate_finite as accumulation_validate_finite
from financial_planner.engines.accumulation import _validate_int as accumulation_validate_int
from financial_planner.engines.drawdown import _validate_finite as drawdown_validate_finite
from financial_planner.engines.drawdown import _validate_int as drawdown_validate_int
from financial_planner.engines.net_worth import _round2 as net_worth_round2
from financial_planner.engines.real_estate import _validate_finite as real_estate_validate_finite
from financial_planner.engines.tax_planner import _validate_finite_number as tax_validate_finite
from financial_planner.engines.tax_planner import _validate_int_range as tax_validate_int_range
from financial_planner.util.numbers import (
    round2,
    safe_float,
    safe_optional_float,
    validate_finite,
    validate_int_range,
)

PROP_SETTINGS = settings(max_examples=150, deadline=None)

CONNECTOR_SAFE_FLOATS: dict[str, Callable[..., float]] = {
    "enable_banking": enable_banking._safe_float,
    "ibkr": ibkr._safe_float,
    "plaid": plaid._safe_float,
    "robinhood": robinhood._safe_float,
    "schwab": schwab._safe_float,
    "simplefin": simplefin._safe_float,
    "teller": teller._safe_float,
}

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
    float("-inf"),
    "1e400",
    "-1e400",
    pytest.param(10**400, id="10**400"),
    pytest.param(10**5000, id="10**5000"),
    Decimal("3.25"),
    pytest.param(Decimal("NaN"), id="Decimal-NaN"),
    pytest.param(Decimal("Infinity"), id="Decimal-Infinity"),
    pytest.param(Decimal("-Infinity"), id="Decimal-NegInfinity"),
    "1e3",
]


@pytest.mark.parametrize("raw", RAW_VALUES)
def test_safe_float_matches_all_connector_copies(raw: Any) -> None:
    """`safe_float` matches every connector's `_safe_float` copy across valid, bool and overflow inputs."""
    actual_default = safe_float(raw)
    actual_custom = safe_float(raw, default=-1.0)
    for name, fn in CONNECTOR_SAFE_FLOATS.items():
        assert actual_default == fn(raw), name
        assert actual_custom == fn(raw, -1.0), name


@pytest.mark.parametrize("raw", RAW_VALUES)
def test_safe_optional_float_matches_plaid_copy(raw: Any) -> None:
    """`safe_optional_float` returns exactly what the Plaid source copy returns."""
    assert safe_optional_float(raw) == plaid._safe_optional_float(raw)


def test_safe_float_rejects_bool_non_finite_and_preserves_nan_sentinel() -> None:
    """Booleans, NaN and infinities fall back to default, preserving enable_banking's NaN sentinel."""
    assert safe_float(True, default=5.0) == 5.0
    assert safe_float(float("nan"), default=5.0) == 5.0
    assert safe_float("-inf", default=5.0) == 5.0
    assert safe_float("1,234.50") == 1234.5
    assert math.isnan(safe_float("nan", default=float("nan")))
    assert math.isnan(safe_float(None, default=float("nan")))
    assert safe_float("12.5", default=float("nan")) == 12.5
    assert safe_optional_float("nan") is None
    assert safe_optional_float(False) is None
    assert safe_optional_float("0") == 0.0


@pytest.mark.parametrize("value", [0.0, -0.0, -0.004, -0.001, 0.005, 1.005, 2.675, -12.345, 1e9 + 0.129])
def test_round2_matches_engine_copies_and_clamps_negative_zero(value: float) -> None:
    """`round2` matches both net-worth and accounts copies and never returns `-0.0`."""
    out = round2(value)
    assert out == net_worth_round2(value)
    assert out == accounts_round2(value)
    if out == 0.0:
        assert math.copysign(1.0, out) == 1.0


VALIDATE_CASES: list[tuple[Any, dict[str, Any]]] = [
    (5, {}),
    (0.0, {"min_val": 0.0, "max_val": 10.0}),
    (10.0, {"min_val": 0.0, "max_val": 10.0}),
    (5.5, {"min_val": 0.0, "max_val": 10.0}),
    (-1, {"min_val": 0.0}),
    (11, {"max_val": 10.0}),
    (True, {}),
    (False, {}),
    ("5", {}),
    (None, {}),
    (float("nan"), {}),
    (float("inf"), {}),
    (float("-inf"), {}),
]


def _outcome(fn: Any, *args: Any, **kwargs: Any) -> tuple[str, Any, type | None]:
    try:
        res = fn(*args, **kwargs)
        return ("ok", res, type(res))
    except ValueError as exc:
        return ("err", str(exc), None)


@pytest.mark.parametrize(("value", "bounds"), VALIDATE_CASES)
def test_validate_finite_matches_all_engine_copies(value: Any, bounds: dict[str, Any]) -> None:
    """`validate_finite` returns (with exact type) or raises identically to all four engine copies."""
    expected = _outcome(accumulation_validate_finite, "rate", value, **bounds)
    actual = _outcome(validate_finite, "rate", value, **bounds)
    assert actual == expected
    assert _outcome(drawdown_validate_finite, "rate", value, **bounds) == expected
    assert _outcome(real_estate_validate_finite, "rate", value, **bounds) == expected
    assert _outcome(tax_validate_finite, "rate", value, **bounds) == expected


@pytest.mark.parametrize("value", [0, 30, 100, -1, 101, True, False, 5.0, "5", None])
def test_validate_int_range_matches_all_engine_copies(value: Any) -> None:
    """`validate_int_range` returns or raises with the same message as all three engine copies."""
    expected = _outcome(accumulation_validate_int, "years", value, min_val=0, max_val=100)
    actual = _outcome(validate_int_range, "years", value, min_val=0, max_val=100)
    assert actual == expected
    assert _outcome(drawdown_validate_int, "years", value, min_val=0, max_val=100) == expected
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
    assert isinstance(validate_finite("x", 5), float)


@PROP_SETTINGS
@given(value=st.floats(min_value=-1e12, max_value=1e12, allow_nan=False, allow_infinity=False))
def test_prop_round2_never_returns_negative_zero(value: float) -> None:
    """`round2` is always finite and never returns `-0.0`."""
    out = round2(value)
    assert math.isfinite(out)
    if out == 0.0:
        assert math.copysign(1.0, out) == 1.0


@PROP_SETTINGS
@given(
    raw=st.one_of(
        st.none(),
        st.booleans(),
        st.integers(),
        st.floats(),
        st.text(max_size=30),
    )
)
def test_prop_safe_float_always_finite_with_finite_default(raw: Any) -> None:
    """`safe_float` always returns a finite float when given a finite default, and `safe_optional_float` matches."""
    opt = safe_optional_float(raw)
    assert opt is None or (isinstance(opt, float) and math.isfinite(opt))
    out = safe_float(raw, default=-9.5)
    assert isinstance(out, float) and math.isfinite(out)
    assert out == (-9.5 if opt is None else opt)
