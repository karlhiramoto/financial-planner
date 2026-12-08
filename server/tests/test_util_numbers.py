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
from financial_planner.engines import (
    accounts,
    accumulation,
    drawdown,
    net_worth,
    real_estate,
    rebalancer,
    spending,
    tax_planner,
)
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


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(0.0, 0.0, id="zero"),
        pytest.param(-0.0, 0.0, id="neg-zero"),
        pytest.param(-0.004, 0.0, id="neg-sub-cent-4"),
        pytest.param(-0.001, 0.0, id="neg-sub-cent-1"),
        pytest.param(0.005, 0.01, id="half-cent-up"),
        pytest.param(1.005, 1.0, id="binary-float-1.005"),
        pytest.param(2.675, 2.67, id="binary-float-2.675"),
        pytest.param(-12.345, -12.35, id="neg-half-cent"),
        pytest.param(1e9 + 0.129, 1_000_000_000.13, id="large-amount"),
        pytest.param(5, 5.0, id="int-coerced-to-float"),
    ],
)
def test_round2_rounds_to_cents_and_clamps_negative_zero(value: float, expected: float) -> None:
    """`round2` rounds to cents as a `float` and never returns `-0.0`."""
    out = round2(value)
    assert out == expected
    assert type(out) is float
    if out == 0.0:
        assert math.copysign(1.0, out) == 1.0


_NOT_NUMBER = ("err", "rate must be a finite number.", None)
VALIDATE_CASES: list[tuple[Any, dict[str, Any], tuple[str, Any, type | None]]] = [
    (5, {}, ("ok", 5.0, float)),
    (0.0, {"min_val": 0.0, "max_val": 10.0}, ("ok", 0.0, float)),
    (10.0, {"min_val": 0.0, "max_val": 10.0}, ("ok", 10.0, float)),
    (5.5, {"min_val": 0.0, "max_val": 10.0}, ("ok", 5.5, float)),
    (-1, {"min_val": 0.0}, ("err", "rate must be >= 0.0 (got -1.0).", None)),
    (11, {"max_val": 10.0}, ("err", "rate must be <= 10.0 (got 11.0).", None)),
    (True, {}, _NOT_NUMBER),
    (False, {}, _NOT_NUMBER),
    ("5", {}, _NOT_NUMBER),
    (None, {}, _NOT_NUMBER),
    (float("nan"), {}, ("err", "rate must be finite (got nan).", None)),
    (float("inf"), {}, ("err", "rate must be finite (got inf).", None)),
    (float("-inf"), {}, ("err", "rate must be finite (got -inf).", None)),
]


def _outcome(fn: Any, *args: Any, **kwargs: Any) -> tuple[str, Any, type | None]:
    try:
        res = fn(*args, **kwargs)
        return ("ok", res, type(res))
    except ValueError as exc:
        return ("err", str(exc), None)


@pytest.mark.parametrize(("value", "bounds", "expected"), VALIDATE_CASES)
def test_validate_finite_outcomes(value: Any, bounds: dict[str, Any], expected: tuple[str, Any, type | None]) -> None:
    """`validate_finite` returns a float or raises the exact messages the former engine copies raised."""
    assert _outcome(validate_finite, "rate", value, **bounds) == expected


_NOT_INT = ("err", "years must be an integer between 0 and 100.", None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, ("ok", 0, int)),
        (30, ("ok", 30, int)),
        (100, ("ok", 100, int)),
        (-1, ("err", "years must be between 0 and 100 (got -1).", None)),
        (101, ("err", "years must be between 0 and 100 (got 101).", None)),
        (True, _NOT_INT),
        (False, _NOT_INT),
        (5.0, _NOT_INT),
        ("5", _NOT_INT),
        (None, _NOT_INT),
    ],
)
def test_validate_int_range_outcomes(value: Any, expected: tuple[str, Any, type | None]) -> None:
    """`validate_int_range` returns the int or raises the exact messages the former engine copies raised."""
    assert _outcome(validate_int_range, "years", value, min_val=0, max_val=100) == expected


@pytest.mark.parametrize(
    ("module", "attr", "expected"),
    [
        pytest.param(net_worth, "_round2", round2, id="net_worth._round2"),
        pytest.param(accounts, "_round2", round2, id="accounts._round2"),
        pytest.param(rebalancer, "round2", round2, id="rebalancer.round2"),
        pytest.param(accumulation, "_validate_finite", validate_finite, id="accumulation._validate_finite"),
        pytest.param(drawdown, "_validate_finite", validate_finite, id="drawdown._validate_finite"),
        pytest.param(real_estate, "_validate_finite", validate_finite, id="real_estate._validate_finite"),
        pytest.param(tax_planner, "_validate_finite_number", validate_finite, id="tax_planner._validate_finite_number"),
        pytest.param(accumulation, "_validate_int", validate_int_range, id="accumulation._validate_int"),
        pytest.param(drawdown, "_validate_int", validate_int_range, id="drawdown._validate_int"),
        pytest.param(real_estate, "validate_int_range", validate_int_range, id="real_estate.validate_int_range"),
        pytest.param(spending, "validate_int_range", validate_int_range, id="spending.validate_int_range"),
        pytest.param(tax_planner, "_validate_int_range", validate_int_range, id="tax_planner._validate_int_range"),
    ],
)
def test_engines_use_shared_number_helpers(module: Any, attr: str, expected: Any) -> None:
    """Engine-private names are aliases of the shared helpers, not drifting copies."""
    assert getattr(module, attr) is expected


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
