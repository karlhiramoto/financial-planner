"""Shared OAuth access-token expiry helpers for read-only broker connectors (Schwab, Robinhood).

Stored bundles and token-endpoint responses are untrusted input: a malformed, non-positive or
non-finite `expires_at` / `expires_in` must never crash a sync or be persisted as a `NaN`,
already-expired or never-expiring token. Leaf module (stdlib only).
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, UTC
from typing import Any

# Refresh this many seconds before the recorded expiry to absorb clock skew and request latency.
TOKEN_REFRESH_SKEW_S = 60.0


def parse_expires_at(raw: Any) -> float:
    """Return a stored absolute `expires_at` epoch, or `0.0` ("unknown") unless it is a finite positive number.

    Booleans and strings are rejected; connectors always store a float.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0.0
    try:
        value = float(raw)
    except OverflowError:
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return value


def expires_at_to_iso(raw: Any) -> str | None:
    """Format a stored `expires_at` epoch as UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`), or `None` if invalid/out of range."""
    expires_at = parse_expires_at(raw)
    if expires_at <= 0:
        return None
    try:
        return datetime.fromtimestamp(expires_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def token_needs_refresh(
    token_data: dict[str, Any],
    *,
    force_refresh: bool = False,
    now: float | None = None,
    skew_s: float = TOKEN_REFRESH_SKEW_S,
) -> bool:
    """Whether an OAuth bundle's access token must be refreshed before use.

    True when forced, when `access_token` is missing or blank, or when a known `expires_at` is within
    `skew_s` seconds. An unknown expiry keeps the stored token; callers retry once with
    `force_refresh=True` on HTTP 401.
    """
    if force_refresh or not str(token_data.get("access_token") or "").strip():
        return True
    expires_at = parse_expires_at(token_data.get("expires_at"))
    current = time.time() if now is None else now
    return expires_at > 0 and current >= expires_at - skew_s


def compute_expires_at(raw_expires_in: Any, *, now: float | None = None) -> float | None:
    """Convert a token response's `expires_in` seconds to an absolute epoch, or `None` if it is invalid.

    Accepts finite positive numbers and numeric strings; rejects booleans, `NaN`, infinities, zero,
    negatives, and values that overflow to a non-finite epoch.
    """
    if raw_expires_in is None or isinstance(raw_expires_in, bool):
        return None
    try:
        secs = float(raw_expires_in)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(secs) or secs <= 0:
        return None
    raw_now: Any = time.time() if now is None else now
    if isinstance(raw_now, bool) or not isinstance(raw_now, (int, float)):
        return None
    try:
        current = float(raw_now)
    except OverflowError:
        return None
    if not math.isfinite(current):
        return None
    total = current + secs
    if not math.isfinite(total) or total <= 0:
        return None
    try:
        expires_at = round(total, 3)
    except OverflowError:
        return None
    if not math.isfinite(expires_at) or expires_at <= 0:
        return None
    return expires_at


def parse_oauth_token_json(raw: str | None) -> dict[str, Any]:
    """Safely parse a stored OAuth token JSON string into a dict, returning `{}` if missing/invalid."""
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
