"""Finite-number coercion, rounding and argument validation helpers."""

from __future__ import annotations

import math
from typing import Any


def safe_float(raw: Any, default: float = 0.0) -> float:
    """Coerce an upstream numeric value to a finite float, else return ``default``.

    Rejects ``None``, ``bool``, unparseable strings, ``NaN`` and ``±inf``. Thousands
    separators (``,``) are stripped first, so this is US-format only; use
    ``statement_parsers._common.parse_number`` for EU/US ambiguous text.

    Sources (identical copies): ``connectors/plaid.py::_safe_float`` (and
    ``enable_banking``, ``ibkr``, ``robinhood``, ``schwab``, ``simplefin``, ``teller``).
    """
    val = safe_optional_float(raw)
    return default if val is None else val


def safe_optional_float(raw: Any) -> float | None:
    """Like :func:`safe_float` but returns ``None`` instead of a default.

    Source: ``connectors/plaid.py::_safe_optional_float``.
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).replace(",", "").strip())
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val


def round2(value: float) -> float:
    """Round to cents, normalising ``-0.0`` to ``0.0``.

    Sources (identical copies): ``engines/net_worth.py::_round2`` and ``engines/accounts.py::_round2``.
    """
    rounded = round(float(value), 2)
    return 0.0 if rounded == 0.0 else rounded


def validate_finite(
    name: str,
    value: Any,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    """Return ``value`` as a finite float within optional inclusive bounds, else raise ``ValueError``.

    Booleans and non-numeric types are rejected. Sources (identical copies):
    ``engines/accumulation.py``, ``engines/drawdown.py``, ``engines/real_estate.py``
    (``_validate_finite``) and ``engines/tax_planner.py`` (``_validate_finite_number``).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite (got {value!r}).")
    if min_val is not None and num < min_val:
        raise ValueError(f"{name} must be >= {min_val} (got {num}).")
    if max_val is not None and num > max_val:
        raise ValueError(f"{name} must be <= {max_val} (got {num}).")
    return num


def validate_int_range(name: str, value: Any, *, min_val: int, max_val: int) -> int:
    """Return ``value`` if it is a (non-bool) ``int`` in ``[min_val, max_val]``, else raise ``ValueError``.

    Sources (identical copies): ``engines/accumulation.py`` and ``engines/drawdown.py``
    (``_validate_int``), ``engines/tax_planner.py`` (``_validate_int_range``).
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer between {min_val} and {max_val}.")
    if value < min_val or value > max_val:
        raise ValueError(f"{name} must be between {min_val} and {max_val} (got {value}).")
    return value
