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

from .constants import (
    MAX_ANALYST_BENCHMARKS,
    MAX_ANALYST_CUSTOM_COMPONENTS,
    MAX_ANALYST_SYMBOL_LEN,
    RESERVED_ANALYST_SERIES_KEYS,
    SPENDING_WINDOW_DAYS,
)


def _coerce_float_strict(raw: Any, *, field: str) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"{field} must be a finite number, not a boolean.")
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid number.") from exc


def parse_non_negative_float(
    raw: Any,
    *,
    field: str,
    default: float,
    max_value: float | None = None,
) -> float:
    val = default if raw is None else _coerce_float_strict(raw, field=field)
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
    val = _coerce_float_strict(raw, field=field)
    if not math.isfinite(val) or val < min_value or val > max_value:
        raise ValueError(f"{field} must be a finite number between {min_value} and {max_value}.")
    return val


def parse_optional_tax_year(raw: Any) -> int | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    return parse_int_range(raw, field="tax_year", default=1900, min_val=1900, max_val=2100)


def parse_finite_float(
    raw: Any,
    *,
    field: str,
    default: float,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    val = default if raw is None else _coerce_float_strict(raw, field=field)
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


def _has_control_chars(value: str) -> bool:
    for ch in value:
        code = ord(ch)
        if (
            code < 32
            or 0x7F <= code <= 0x9F
            or code in (0x2028, 0x2029)
            or 0x202A <= code <= 0x202E
            or 0x2066 <= code <= 0x2069
        ):
            return True
    return False


def _validate_analyst_symbol(raw: Any, *, field: str) -> str:
    if not isinstance(raw, str) or _has_control_chars(raw):
        raise ValueError(f"{field} entries must be plain strings without control characters.")
    sym = raw.strip().upper()
    if len(sym) > MAX_ANALYST_SYMBOL_LEN:
        raise ValueError(f"{field} symbol '{sym[:32]}' exceeds {MAX_ANALYST_SYMBOL_LEN} characters.")
    if sym and sym.lower() in RESERVED_ANALYST_SERIES_KEYS:
        raise ValueError(f"{field} symbol '{sym}' collides with a reserved series key.")
    return sym


def parse_analyst_benchmarks(
    raw: Any,
    *,
    default: tuple[str, ...] = ("^GSPC", "^NDX"),
) -> list[str]:
    """Strictly validate an Analyst `benchmarks` list at the MCP tool boundary."""
    if raw is None:
        return list(default)
    if not isinstance(raw, list):
        raise ValueError("benchmarks must be a list of symbols.")
    if len(raw) > MAX_ANALYST_BENCHMARKS:
        raise ValueError(f"benchmarks may include at most {MAX_ANALYST_BENCHMARKS} symbols.")
    cleaned: list[str] = []
    for item in raw:
        sym = _validate_analyst_symbol(item, field="benchmarks")
        if sym and sym not in cleaned:
            cleaned.append(sym)
    return cleaned or list(default)


def parse_analyst_primary_benchmark(raw: Any) -> str | None:
    """Strictly validate an Analyst `primary_benchmark` symbol at the MCP tool boundary."""
    if raw is None:
        return None
    sym = _validate_analyst_symbol(raw, field="primary_benchmark")
    return sym or None


def parse_analyst_custom_benchmark(raw: Any) -> dict[str, float] | None:
    """Strictly validate an Analyst `custom_benchmark` mapping at the MCP tool boundary."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("custom_benchmark must be a JSON object mapping symbol to positive weight.")
    if len(raw) > MAX_ANALYST_CUSTOM_COMPONENTS:
        raise ValueError(f"custom_benchmark may contain at most {MAX_ANALYST_CUSTOM_COMPONENTS} components.")
    parsed: dict[str, float] = {}
    for k, v in raw.items():
        clean_k = _validate_analyst_symbol(k, field="custom_benchmark")
        if not clean_k:
            raise ValueError(f"custom_benchmark symbol must be 1..{MAX_ANALYST_SYMBOL_LEN} characters.")
        if clean_k in parsed:
            raise ValueError(f"Duplicate custom_benchmark symbol '{clean_k}'. Combine weights into one entry.")
        w_val = parse_finite_float(
            v, field=f"custom_benchmark[{clean_k!r}]", default=0.0, min_val=1e-9, max_val=1e6
        )
        parsed[clean_k] = w_val
    return parsed or None
