"""Shared OAuth access-token expiry helpers for read-only broker connectors (Schwab, Robinhood).

Stored bundles and token-endpoint responses are untrusted input: a malformed, non-positive or
non-finite `expires_at` / `expires_in` must never crash a sync or be persisted as a `NaN`,
already-expired or never-expiring token. Leaf module (stdlib only).
"""

from __future__ import annotations

import math
import time
from typing import Any

# Refresh this many seconds before the recorded expiry to absorb clock skew and request latency.
TOKEN_REFRESH_SKEW_S = 60.0


def parse_expires_at(raw: Any) -> float:
    """Return a stored absolute `expires_at` epoch, or `0.0` ("unknown") unless it is a finite positive number.

    Booleans and strings are rejected; connectors always store a float.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0.0
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return value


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

    Accepts finite positive numbers and numeric strings; rejects booleans, `NaN`, infinities, zero and
    negatives.
    """
    if raw_expires_in is None or isinstance(raw_expires_in, bool):
        return None
    try:
        secs = float(raw_expires_in)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(secs) or secs <= 0:
        return None
    current = time.time() if now is None else now
    return round(current + secs, 3)
