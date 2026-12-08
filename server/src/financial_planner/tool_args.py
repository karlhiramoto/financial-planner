"""Strict MCP tool-argument parsers shared by tool modules.

Each parser rejects booleans, non-finite numbers and out-of-range values with a `ValueError` that
names the field. Leaf module: imports only the Python standard library and `.constants`, never
third-party packages or other `financial_planner` modules. `main.py` keeps the old `_parse_*` /
`_resolve_spending_window` names as aliases.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

from .constants import SPENDING_WINDOW_DAYS


def parse_non_negative_float(
    raw: Any,
    *,
    field: str,
    default: float,
    max_value: float | None = None,
) -> float:
    if raw is None:
        val = default
    else:
        if isinstance(raw, bool):
            raise ValueError(f"{field} must be a finite number, not a boolean.")
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be a valid number.") from exc
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"{field} must be a finite number >= 0.")
    if max_value is not None and val > max_value:
        raise ValueError(f"{field} must be <= {max_value}.")
    return val


def parse_signed_float(
    raw: Any,
    *,
    field: str,
    min_value: float = -1e12,
    max_value: float = 1e12,
) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"{field} must be a finite number, not a boolean.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid number.") from exc
    if not math.isfinite(val) or val < min_value or val > max_value:
        raise ValueError(f"{field} must be a finite number between {min_value} and {max_value}.")
    return val


def parse_optional_tax_year(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("tax_year must be an integer between 1900 and 2100.")
    if isinstance(raw, str) and not raw.strip():
        return None
    if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
        raise ValueError("tax_year must be an integer between 1900 and 2100.")
    try:
        year = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("tax_year must be an integer between 1900 and 2100.") from exc
    if year < 1900 or year > 2100:
        raise ValueError("tax_year must be between 1900 and 2100.")
    return year


def parse_finite_float(
    raw: Any,
    *,
    field: str,
    default: float,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    if raw is None:
        val = default
    else:
        if isinstance(raw, bool):
            raise ValueError(f"{field} must be a finite number, not a boolean.")
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be a valid number.") from exc
    if not math.isfinite(val):
        raise ValueError(f"{field} must be a finite number.")
    if min_val is not None and val < min_val:
        raise ValueError(f"{field} must be >= {min_val}.")
    if max_val is not None and val > max_val:
        raise ValueError(f"{field} must be <= {max_val}.")
    return val


def parse_int_range(
    raw: Any,
    *,
    field: str,
    default: int,
    min_val: int,
    max_val: int,
) -> int:
    if raw is None:
        val = default
    else:
        if isinstance(raw, bool):
            raise ValueError(f"{field} must be an integer between {min_val} and {max_val}.")
        if isinstance(raw, str) and not raw.strip():
            val = default
        else:
            if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
                raise ValueError(f"{field} must be an integer between {min_val} and {max_val}.")
            try:
                val = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{field} must be an integer between {min_val} and {max_val}.") from exc
    if val < min_val or val > max_val:
        raise ValueError(f"{field} must be between {min_val} and {max_val}.")
    return val


def parse_strict_bool(raw: Any, *, field: str) -> bool:
    if isinstance(raw, bool):
        return raw
    raise ValueError(f"{field} must be a boolean (true or false).")


def resolve_spending_window(
    window: str | None = None,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[str | None, str | None]:
    """Translate UI spending window ('30D','90D','6M','12M','ALL') or explicit ISO dates."""
    s_clean = str(start_date).strip() if isinstance(start_date, str) and start_date.strip() else None
    e_clean = str(end_date).strip() if isinstance(end_date, str) and end_date.strip() else None
    if s_clean is not None or e_clean is not None:
        return s_clean, e_clean
    win = ((str(window).strip() if window is not None else "") or "90D").upper()
    if win not in SPENDING_WINDOW_DAYS:
        raise ValueError(
            f"Unsupported spending window '{win}'. Expected one of {list(SPENDING_WINDOW_DAYS.keys())}."
        )
    days = SPENDING_WINDOW_DAYS[win]
    if days is None:
        return None, None
    today = date.today()
    return (today - timedelta(days=days)).isoformat(), today.isoformat()
