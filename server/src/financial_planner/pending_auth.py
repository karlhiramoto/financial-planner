"""Bounded, TTL-limited store for short-lived pending authorization sessions.

`AppRuntime` keeps one `PendingAuthStore` per interactive authorization flow (Enable Banking PSD2
redirect, Robinhood OAuth PKCE, Plaid Hosted Link). Each entry is keyed by
`(demo_mode, institution_id)` and lives at most `ttl_seconds` (monotonic clock). Completion is a
lease: `acquire` validates the callback and marks the entry in flight (blocking a concurrent
replay), then the caller either `commit`s (entry removed) or `release`s (entry retryable again).

Stdlib-only leaf module: it must never import third-party packages or other `financial_planner`
modules (`main`, `runtime`, `tools`, `harness`, etc.).
"""

from __future__ import annotations

import hmac
import math
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

PendingAuthKey = tuple[bool, str]
_P = TypeVar("_P")


@dataclass
class _PendingEntry(Generic[_P]):
    payload: _P
    expires_at: float
    lease_token: str | None = None


class PendingAuthStore(Generic[_P]):
    """Thread-safe `(demo_mode, institution_id) -> payload` map with TTL purge, size cap and leases."""

    def __init__(self, *, ttl_seconds: float, max_entries: int) -> None:
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
            or not math.isfinite(ttl_seconds)
            or ttl_seconds <= 0
        ):
            raise ValueError("ttl_seconds must be a finite number > 0.")
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("max_entries must be an integer >= 1.")
        self._ttl_seconds = float(ttl_seconds)
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: dict[PendingAuthKey, _PendingEntry[_P]] = {}

    def _purge_expired(self, now: float) -> None:
        expired = [k for k, entry in self._entries.items() if entry.expires_at <= now]
        for k in expired:
            self._entries.pop(k, None)

    def put(self, key: PendingAuthKey, payload: _P) -> None:
        """Store (or replace) `key`, evicting the entry closest to expiry when the store is full."""
        with self._lock:
            now = time.monotonic()
            self._purge_expired(now)
            if len(self._entries) >= self._max_entries and key not in self._entries:
                oldest = min(self._entries.items(), key=lambda kv: kv[1].expires_at)[0]
                self._entries.pop(oldest, None)
            self._entries[key] = _PendingEntry(payload=payload, expires_at=now + self._ttl_seconds)

    def acquire(
        self,
        key: PendingAuthKey,
        *,
        missing_message: str,
        busy_message: str,
        validate: Callable[[_P], None] | None = None,
    ) -> tuple[_P, str]:
        """Validate and lease `key`'s entry; returns `(payload, lease_token)`.

        Raises `ValueError(missing_message)` if absent or expired, whatever `validate(payload)` raises
        (checked before the in-flight test, so a wrong callback never learns a completion is running),
        and `ValueError(busy_message)` if another completion already holds the lease. `validate` runs
        while the store's non-reentrant lock is held and must not call back into this store.
        """
        with self._lock:
            now = time.monotonic()
            self._purge_expired(now)
            entry = self._entries.get(key)
            if entry is None:
                raise ValueError(missing_message)
            if validate is not None:
                validate(entry.payload)
            if entry.lease_token is not None:
                raise ValueError(busy_message)
            lease_token = secrets.token_hex(8)
            entry.lease_token = lease_token
            return entry.payload, lease_token

    def commit(self, key: PendingAuthKey, lease_token: str) -> None:
        """Remove `key` if `lease_token` still holds its lease (successful completion)."""
        with self._lock:
            entry = self._entries.get(key)
            if (
                entry is not None
                and entry.lease_token is not None
                and isinstance(lease_token, str)
                and hmac.compare_digest(entry.lease_token.encode("utf-8"), lease_token.encode("utf-8"))
            ):
                self._entries.pop(key, None)

    def release(self, key: PendingAuthKey, lease_token: str) -> None:
        """Drop the lease (keeping the entry retryable) if `lease_token` still holds it."""
        with self._lock:
            entry = self._entries.get(key)
            if (
                entry is not None
                and entry.lease_token is not None
                and isinstance(lease_token, str)
                and hmac.compare_digest(entry.lease_token.encode("utf-8"), lease_token.encode("utf-8"))
            ):
                entry.lease_token = None

    def discard(self, key: PendingAuthKey) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear_mode(self, demo: bool) -> None:
        """Remove every entry of one mode (live `False` or demo `True`)."""
        with self._lock:
            for k in [k for k in self._entries if k[0] == demo]:
                self._entries.pop(k, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._entries
