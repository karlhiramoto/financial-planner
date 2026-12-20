"""Calendar-month arithmetic, UTC "today", and ISO-8601 date parsing helpers."""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, UTC

ISO_DATE_RE = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
"""Strict ASCII ``YYYY-MM-DD`` shape (no time component, no trailing newline)."""

_YEAR_MONTH_RE = re.compile(r"\A[0-9]{4}-(?:0[1-9]|1[0-2])\Z")
_LONG_FRACTIONAL_SEC_RE = re.compile(r"(\.\d{6})\d+")


def utc_now_iso() -> str:
    """Return current UTC timestamp in canonical ISO-8601 ``YYYY-MM-DDTHH:MM:SSZ`` format."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(value: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string safely (including >6-digit fractional seconds)."""
    if not value:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    normalized = _LONG_FRACTIONAL_SEC_RE.sub(r"\1", cleaned.replace("Z", "+00:00").replace("z", "+00:00"))
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def normalize_iso_utc(value: str | None) -> str | None:
    """Normalize any parseable ISO-8601 timestamp string to canonical UTC ``YYYY-MM-DDTHH:MM:SSZ``."""
    dt = parse_iso_utc(value)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt is not None else None


def utc_today() -> date:
    """Return today's UTC calendar date.

    Ledger snapshots (holdings, balances, FX) are dated on the UTC day: connectors and statement
    parsers default ``as_of_date`` to ``utc_now_iso()[:10]``. Use this instead of ``date.today()``
    (the local day) wherever a date is written to or compared with those snapshots.
    """
    return datetime.now(UTC).date()


def add_months(d: date, months: int) -> date:
    """Shift ``d`` by ``months`` calendar months, clamping the day to the target month's length.

    Source: ``engines/real_estate.py::_add_months`` (also copied in ``engines/tax_planner.py``).
    """
    if isinstance(months, bool) or not isinstance(months, int):
        raise ValueError("months must be an integer.")
    month_idx = (d.year * 12 + (d.month - 1)) + months
    year = month_idx // 12
    month = (month_idx % 12) + 1
    if year < 1 or year > 9999:
        raise ValueError(f"Shifted year {year} out of range 1..9999.")
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def month_shift(ym: str, delta_months: int) -> str:
    """Shift a ``YYYY-MM`` month key by ``delta_months``.

    Source: ``engines/real_estate.py::_month_shift``.
    """
    if not isinstance(ym, str) or not _YEAR_MONTH_RE.match(ym):
        raise ValueError(f"ym must be a valid YYYY-MM month key (got {ym!r}).")
    yr, mo = int(ym[:4]), int(ym[5:7])
    if yr < 1:
        raise ValueError(f"ym must be a valid YYYY-MM month key (got {ym!r}).")
    if isinstance(delta_months, bool) or not isinstance(delta_months, int):
        raise ValueError("delta_months must be an integer.")
    idx = (yr * 12 + (mo - 1)) + delta_months
    target_year = idx // 12
    if target_year < 1 or target_year > 9999:
        raise ValueError(f"Shifted year {target_year} out of range 1..9999.")
    return f"{target_year:04d}-{(idx % 12) + 1:02d}"


def parse_iso_date_lenient(raw: str | None) -> date | None:
    """Parse the leading ``YYYY-MM-DD`` of ``raw`` (timestamps allowed); ``None`` on blank/invalid.

    Sources (identical copies): ``engines/spending.py::_parse_row_date`` and
    ``engines/tax_planner.py::_parse_iso_date``.
    """
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def parse_iso_date_strict(name: str, raw: str | None) -> date | None:
    """Parse an exact ``YYYY-MM-DD`` argument; ``None`` passes through, anything else raises ``ValueError``.

    Source: ``engines/spending.py::_parse_strict_iso_date``.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not ISO_DATE_RE.match(s):
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date (got {raw!r}).")
    try:
        return date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date (got {raw!r}).") from exc
