"""`PendingAuthStore` contract and the `AppRuntime` Enable Banking / Robinhood / Plaid wrappers over it.

The store keys entries by `(demo_mode, institution_id)`, purges them after `ttl_seconds`
(monotonic clock), evicts the entry closest to expiry when full, and leases an entry during
completion: `validate` runs before the in-flight check, `commit` removes, `release` makes it retryable,
and a stale lease token can neither commit nor release.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import financial_planner.pending_auth as pending_auth_mod
from financial_planner.pending_auth import PendingAuthStore
from financial_planner.runtime import AppRuntime
from financial_planner.secrets import MemorySecretStore

MISSING = "no pending session"
BUSY = "completion already in progress"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    now = {"t": 1000.0}
    monkeypatch.setattr(pending_auth_mod.time, "monotonic", lambda: now["t"])
    return now


def _acquire(store: PendingAuthStore[str], key: tuple[bool, str], **kwargs: Any) -> tuple[str, str]:
    return store.acquire(key, missing_message=MISSING, busy_message=BUSY, **kwargs)


def test_put_and_acquire_returns_payload_and_unique_lease(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "payload")
    payload, lease = _acquire(store, (False, "bank"))
    assert payload == "payload"
    assert len(lease) == 16 and int(lease, 16) >= 0


def test_missing_and_expired_entries_raise_missing_message(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    with pytest.raises(ValueError, match=MISSING):
        _acquire(store, (False, "bank"))
    store.put((False, "bank"), "payload")
    clock["t"] += 59.9
    _acquire(store, (False, "bank"))  # still alive just before the TTL
    store.put((False, "other"), "payload")
    clock["t"] += 60.0
    with pytest.raises(ValueError, match=MISSING):
        _acquire(store, (False, "other"))
    assert len(store) == 0  # acquire purged every expired entry


def test_keys_are_mode_scoped(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "live")
    with pytest.raises(ValueError, match=MISSING):
        _acquire(store, (True, "bank"))
    assert _acquire(store, (False, "bank"))[0] == "live"


def test_full_store_evicts_entry_closest_to_expiry(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=3)
    for idx in range(5):
        clock["t"] += 0.1
        store.put((False, f"bank_{idx}"), str(idx))
    assert len(store) == 3
    assert (False, "bank_0") not in store and (False, "bank_1") not in store
    assert all((False, f"bank_{idx}") in store for idx in (2, 3, 4))
    # Replacing an existing key never evicts another entry.
    store.put((False, "bank_2"), "again")
    assert len(store) == 3 and (False, "bank_3") in store


def test_validate_runs_before_busy_check(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "expected")

    def _reject(payload: str) -> None:
        raise ValueError("state mismatch")

    _acquire(store, (False, "bank"))
    with pytest.raises(ValueError, match="state mismatch"):
        _acquire(store, (False, "bank"), validate=_reject)
    with pytest.raises(ValueError, match=BUSY):
        _acquire(store, (False, "bank"), validate=lambda payload: None)


def test_failed_validation_does_not_take_the_lease(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "expected")

    def _reject(payload: str) -> None:
        raise ValueError("state mismatch")

    with pytest.raises(ValueError, match="state mismatch"):
        _acquire(store, (False, "bank"), validate=_reject)
    _acquire(store, (False, "bank"))


def test_commit_removes_only_with_current_lease(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "payload")
    _, lease = _acquire(store, (False, "bank"))
    store.commit((False, "bank"), "0" * 16)
    assert (False, "bank") in store
    store.commit((False, "bank"), lease)
    assert (False, "bank") not in store


def test_release_makes_entry_retryable_only_with_current_lease(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "payload")
    _, lease = _acquire(store, (False, "bank"))
    store.release((False, "bank"), "0" * 16)
    with pytest.raises(ValueError, match=BUSY):
        _acquire(store, (False, "bank"))
    store.release((False, "bank"), lease)
    _, second = _acquire(store, (False, "bank"))
    assert second != lease
    store.commit((False, "bank"), lease)  # the first, released lease can no longer commit
    assert (False, "bank") in store


def test_put_resets_lease_and_ttl(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "old")
    _acquire(store, (False, "bank"))
    clock["t"] += 50
    store.put((False, "bank"), "new")
    clock["t"] += 50
    assert _acquire(store, (False, "bank"))[0] == "new"


def test_discard_and_clear_mode(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=8)
    for demo in (False, True):
        for inst in ("a", "b"):
            store.put((demo, inst), inst)
    store.discard((False, "a"))
    store.discard((False, "missing"))
    assert len(store) == 3
    store.clear_mode(True)
    assert len(store) == 1 and (False, "b") in store


# --- AppRuntime wrappers (messages and payload shapes are part of the MCP tool contract) ---


@pytest.fixture
def runtime(tmp_path: Path) -> AppRuntime:
    return AppRuntime(data_dir=tmp_path / "rt", demo=False, secret_store=MemorySecretStore())


def test_enable_banking_wrapper_checks_state_then_lease(runtime: AppRuntime, clock: dict[str, float]) -> None:
    runtime.store_pending_eb_auth("eb", "st-1", "2027-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="Callback 'state' mismatch"):
        runtime.acquire_pending_eb_auth("eb", "wrong")
    with pytest.raises(ValueError, match="Callback 'state' mismatch"):
        runtime.acquire_pending_eb_auth("eb", "")
    valid_until, lease = runtime.acquire_pending_eb_auth("eb", "st-1")
    assert valid_until == "2027-01-01T00:00:00Z"
    with pytest.raises(ValueError, match="^Authorization completion is already in progress"):
        runtime.acquire_pending_eb_auth("eb", "st-1")
    runtime.release_pending_eb_auth("eb", lease)
    assert runtime.consume_pending_eb_auth("eb", "st-1") == "2027-01-01T00:00:00Z"
    with pytest.raises(ValueError, match="No active Enable Banking authorization session"):
        runtime.acquire_pending_eb_auth("eb", "st-1")


def _store_rh(runtime: AppRuntime, *, iss_supported: bool, demo: bool | None = None) -> None:
    runtime.store_pending_rh_auth(
        "rh",
        state="st-rh",
        code_verifier="verifier",
        client_id="client",
        redirect_uri="https://callback.example/",
        token_endpoint="https://auth.example/token",
        issuer="https://auth.example/",
        resource="https://api.example/",
        iss_supported=iss_supported,
        demo=demo,
    )


def test_robinhood_wrapper_checks_state_and_issuer(runtime: AppRuntime, clock: dict[str, float]) -> None:
    _store_rh(runtime, iss_supported=True)
    with pytest.raises(ValueError, match="Callback 'state' mismatch"):
        runtime.acquire_pending_rh_auth("rh", "wrong", "https://auth.example")
    with pytest.raises(ValueError, match="missing required 'iss'"):
        runtime.acquire_pending_rh_auth("rh", "st-rh", None)
    with pytest.raises(ValueError, match="'iss' \\(issuer\\) mismatch"):
        runtime.acquire_pending_rh_auth("rh", "st-rh", "https://evil.example")
    entry, lease = runtime.acquire_pending_rh_auth("rh", "st-rh", "https://auth.example")
    assert entry == {
        "state": "st-rh",
        "code_verifier": "verifier",
        "client_id": "client",
        "redirect_uri": "https://callback.example/",
        "token_endpoint": "https://auth.example/token",
        "issuer": "https://auth.example/",
        "resource": "https://api.example/",
        "iss_supported": True,
    }
    entry["code_verifier"] = "mutated by caller"  # the returned dict is a copy
    with pytest.raises(ValueError, match="^Robinhood authorization completion is already in progress"):
        runtime.acquire_pending_rh_auth("rh", "st-rh", "https://auth.example")
    runtime.release_pending_rh_auth("rh", lease)
    again, lease = runtime.acquire_pending_rh_auth("rh", "st-rh", "https://auth.example/")
    assert again["code_verifier"] == "verifier"
    runtime.commit_pending_rh_auth("rh", lease)
    assert (False, "rh") not in runtime._pending_rh_auth


def test_robinhood_wrapper_without_iss_support_accepts_missing_iss(runtime: AppRuntime, clock: dict[str, float]) -> None:
    _store_rh(runtime, iss_supported=False, demo=True)
    assert (True, "rh") in runtime._pending_rh_auth
    entry, _ = runtime.acquire_pending_rh_auth("rh", "st-rh", None, demo=True)
    assert entry["iss_supported"] is False


def test_plaid_wrapper_leases_and_copies_country_codes(runtime: AppRuntime, clock: dict[str, float]) -> None:
    codes = ["US", "CA"]
    runtime.store_pending_plaid_auth(
        "plaid",
        link_token="link-sandbox-token",
        environment="sandbox",
        api_base="https://sandbox.plaid.example",
        country_codes=codes,
        update_mode=False,
    )
    codes.append("GB")
    entry, lease = runtime.acquire_pending_plaid_auth("plaid")
    assert entry == {
        "link_token": "link-sandbox-token",
        "environment": "sandbox",
        "api_base": "https://sandbox.plaid.example",
        "country_codes": ["US", "CA"],
        "update_mode": False,
    }
    with pytest.raises(ValueError, match="^Plaid Link completion is already in progress"):
        runtime.acquire_pending_plaid_auth("plaid")
    runtime.clear_pending_plaid_auth("plaid")
    with pytest.raises(ValueError, match="No active Plaid Hosted Link session"):
        runtime.acquire_pending_plaid_auth("plaid")


def test_clear_all_pending_auth_is_mode_scoped(runtime: AppRuntime, clock: dict[str, float]) -> None:
    runtime.store_pending_eb_auth("eb", "st")
    _store_rh(runtime, iss_supported=False, demo=True)
    runtime.clear_all_pending_auth(demo=True)
    assert (False, "eb") in runtime._pending_eb_auth
    assert (True, "rh") not in runtime._pending_rh_auth
    runtime.clear_all_pending_auth()
    assert len(runtime._pending_eb_auth) == 0
