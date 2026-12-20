"""Shared historical FX series lookup helpers for financial engines."""

from __future__ import annotations

from bisect import bisect_right

from ..util.currency import DEFAULT_FX_USD_PER_EUR


def lookup_prior(sorted_dates: list[str], values: list[float], target_date: str) -> float | None:
    """Return value at the latest date ``<= target_date`` (carry-forward), or ``None`` if before series."""
    if not sorted_dates:
        return None
    idx = bisect_right(sorted_dates, target_date) - 1
    if idx < 0:
        return None
    return values[idx]


def lookup_nearest_fx(
    fx_dates: list[str],
    fx_vals: list[float],
    target_date: str,
    fallback: float,
    *,
    default_fallback: float = DEFAULT_FX_USD_PER_EUR,
) -> float:
    """Return FX rate on or most recently before ``target_date``, falling back to earliest or ``fallback``."""
    val = lookup_prior(fx_dates, fx_vals, target_date)
    if val is not None and val > 0.0:
        return val
    if fx_vals and fx_vals[0] > 0.0:
        return fx_vals[0]
    return fallback if fallback > 0.0 else default_fallback
