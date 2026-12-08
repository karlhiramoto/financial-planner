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

EB_MISSING_MSG = (
    "No active Enable Banking authorization session found for this institution "
    "(or it expired after 30 minutes). Generate a fresh bank login link and try again."
)
EB_STATE_MSG = "Callback 'state' mismatch — make sure you pasted the redirect URL for this institution."
EB_BUSY_MSG = "Authorization completion is already in progress for this institution."

RH_MISSING_MSG = (
    "No active Robinhood OAuth session found for this institution "
    "(or it expired after 30 minutes). Generate a fresh Robinhood login link and try again."
)
RH_STATE_MSG = "Callback 'state' mismatch — make sure you pasted the redirect URL from this Robinhood login session."
RH_ISS_MISSING_MSG = (
    "Callback URL is missing required 'iss' parameter advertised by Robinhood OAuth metadata. "
    "Make sure you copied the full redirect URL without truncating query parameters."
)
RH_ISS_MISMATCH_MSG = "Callback 'iss' (issuer) mismatch — refusing authorization response from unexpected issuer."
RH_BUSY_MSG = "Robinhood authorization completion is already in progress for this institution."

PLAID_MISSING_MSG = (
    "No active Plaid Hosted Link session found for this institution "
    "(or it expired after 30 minutes). Click '1. Generate Plaid Link' and try again."
)
PLAID_BUSY_MSG = "Plaid Link completion is already in progress for this institution."


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    now = {"t": 1000.0}
    monkeypatch.setattr(pending_auth_mod.time, "monotonic", lambda: now["t"])
    return now


def _acquire(store: PendingAuthStore[str], key: tuple[bool, str], **kwargs: Any) -> tuple[str, str]:
    return store.acquire(key, missing_message=MISSING, busy_message=BUSY, **kwargs)


@pytest.mark.parametrize(
    ("ttl_seconds", "max_entries", "message"),
    [
        pytest.param(0, 4, "ttl_seconds must be a finite number > 0.", id="zero-ttl"),
        pytest.param(-1.0, 4, "ttl_seconds must be a finite number > 0.", id="negative-ttl"),
        pytest.param(float("nan"), 4, "ttl_seconds must be a finite number > 0.", id="nan-ttl"),
        pytest.param(float("inf"), 4, "ttl_seconds must be a finite number > 0.", id="inf-ttl"),
        pytest.param(True, 4, "ttl_seconds must be a finite number > 0.", id="bool-ttl"),
        pytest.param(60, 0, "max_entries must be an integer >= 1.", id="zero-max-entries"),
        pytest.param(60, -2, "max_entries must be an integer >= 1.", id="negative-max-entries"),
        pytest.param(60, True, "max_entries must be an integer >= 1.", id="bool-max-entries"),
        pytest.param(60, 1.5, "max_entries must be an integer >= 1.", id="float-max-entries"),
    ],
)
def test_constructor_rejects_invalid_bounds(ttl_seconds: Any, max_entries: Any, message: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        PendingAuthStore(ttl_seconds=ttl_seconds, max_entries=max_entries)
    assert str(excinfo.value) == message


def test_put_and_acquire_returns_payload_and_unique_lease(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "payload")
    payload, lease = _acquire(store, (False, "bank"))
    assert payload == "payload"
    assert len(lease) == 16 and int(lease, 16) >= 0


def test_missing_and_expired_entries_raise_missing_message(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    with pytest.raises(ValueError) as excinfo:
        _acquire(store, (False, "bank"))
    assert str(excinfo.value) == MISSING
    store.put((False, "bank"), "payload")
    clock["t"] += 59.9
    _acquire(store, (False, "bank"))  # still alive just before the TTL
    store.put((False, "other"), "payload")
    clock["t"] += 60.0
    with pytest.raises(ValueError) as excinfo:
        _acquire(store, (False, "other"))
    assert str(excinfo.value) == MISSING
    assert len(store) == 0  # acquire purged every expired entry


def test_keys_are_mode_scoped(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "live")
    with pytest.raises(ValueError) as excinfo:
        _acquire(store, (True, "bank"))
    assert str(excinfo.value) == MISSING
    assert _acquire(store, (False, "bank"))[0] == "live"


def test_full_store_evicts_entry_closest_to_expiry(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=3)
    for idx in range(5):
        clock["t"] += 0.1
        store.put((False, f"bank_{idx}"), str(idx))
    assert len(store) == 3
    assert (False, "bank_0") not in store and (False, "bank_1") not in store
    assert all((False, f"bank_{idx}") in store for idx in (2, 3, 4))
    # Replacing a non-oldest existing key never evicts the oldest entry (`bank_2`).
    clock["t"] += 0.1
    store.put((False, "bank_4"), "again")
    assert len(store) == 3
    assert all((False, f"bank_{idx}") in store for idx in (2, 3, 4))


def test_validate_runs_before_busy_check(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "expected")

    def _reject(payload: str) -> None:
        raise ValueError("state mismatch")

    _acquire(store, (False, "bank"))
    with pytest.raises(ValueError) as excinfo:
        _acquire(store, (False, "bank"), validate=_reject)
    assert str(excinfo.value) == "state mismatch"
    with pytest.raises(ValueError) as excinfo:
        _acquire(store, (False, "bank"), validate=lambda payload: None)
    assert str(excinfo.value) == BUSY


def test_failed_validation_does_not_take_the_lease(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "expected")

    def _reject(payload: str) -> None:
        raise ValueError("state mismatch")

    with pytest.raises(ValueError) as excinfo:
        _acquire(store, (False, "bank"), validate=_reject)
    assert str(excinfo.value) == "state mismatch"
    _acquire(store, (False, "bank"))


def test_commit_removes_only_with_current_lease(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "payload")
    store.commit((False, "bank"), None)  # type: ignore[arg-type]  # unleased entry must not match None
    assert (False, "bank") in store
    _, lease = _acquire(store, (False, "bank"))
    store.commit((False, "bank"), "0" * 16)
    store.commit((False, "bank"), "non-ascii-\u00e9")
    assert (False, "bank") in store
    store.commit((False, "bank"), lease)
    assert (False, "bank") not in store


def test_release_makes_entry_retryable_only_with_current_lease(clock: dict[str, float]) -> None:
    store: PendingAuthStore[str] = PendingAuthStore(ttl_seconds=60, max_entries=4)
    store.put((False, "bank"), "payload")
    _, lease = _acquire(store, (False, "bank"))
    store.release((False, "bank"), "0" * 16)
    store.release((False, "bank"), "non-ascii-\u00e9")
    with pytest.raises(ValueError) as excinfo:
        _acquire(store, (False, "bank"))
    assert str(excinfo.value) == BUSY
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
    for bad_state in ("wrong", ""):
        with pytest.raises(ValueError) as excinfo:
            runtime.acquire_pending_eb_auth("eb", bad_state)
        assert str(excinfo.value) == EB_STATE_MSG
    valid_until, lease = runtime.acquire_pending_eb_auth("eb", "st-1")
    assert valid_until == "2027-01-01T00:00:00Z"
    with pytest.raises(ValueError) as excinfo:
        runtime.acquire_pending_eb_auth("eb", "st-1")
    assert str(excinfo.value) == EB_BUSY_MSG
    runtime.release_pending_eb_auth("eb", lease)
    assert runtime.consume_pending_eb_auth("eb", "st-1") == "2027-01-01T00:00:00Z"
    with pytest.raises(ValueError) as excinfo:
        runtime.acquire_pending_eb_auth("eb", "st-1")
    assert str(excinfo.value) == EB_MISSING_MSG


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


def _store_plaid(
    runtime: AppRuntime,
    *,
    inst_id: str = "plaid",
    codes: list[str] | None = None,
    demo: bool | None = None,
) -> None:
    runtime.store_pending_plaid_auth(
        inst_id,
        link_token="link-sandbox-token",
        environment="sandbox",
        api_base="https://sandbox.plaid.example",
        country_codes=codes if codes is not None else ["US", "CA"],
        update_mode=False,
        demo=demo,
    )


def test_robinhood_wrapper_checks_state_and_issuer(runtime: AppRuntime, clock: dict[str, float]) -> None:
    _store_rh(runtime, iss_supported=True)
    with pytest.raises(ValueError) as excinfo:
        runtime.acquire_pending_rh_auth("rh", "wrong", "https://auth.example")
    assert str(excinfo.value) == RH_STATE_MSG
    with pytest.raises(ValueError) as excinfo:
        runtime.acquire_pending_rh_auth("rh", "st-rh", None)
    assert str(excinfo.value) == RH_ISS_MISSING_MSG
    with pytest.raises(ValueError) as excinfo:
        runtime.acquire_pending_rh_auth("rh", "st-rh", "https://evil.example")
    assert str(excinfo.value) == RH_ISS_MISMATCH_MSG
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
    with pytest.raises(ValueError) as excinfo:
        runtime.acquire_pending_rh_auth("rh", "st-rh", "https://auth.example")
    assert str(excinfo.value) == RH_BUSY_MSG
    runtime.release_pending_rh_auth("rh", lease)
    again, lease = runtime.acquire_pending_rh_auth("rh", "st-rh", "https://auth.example/")
    assert again["code_verifier"] == "verifier"
    runtime.commit_pending_rh_auth("rh", lease)
    assert (False, "rh") not in runtime._pending_rh_auth
    with pytest.raises(ValueError) as excinfo:
        runtime.acquire_pending_rh_auth("rh", "st-rh", "https://auth.example/")
    assert str(excinfo.value) == RH_MISSING_MSG


def test_robinhood_wrapper_without_iss_support_and_demo_clear(runtime: AppRuntime, clock: dict[str, float]) -> None:
    _store_rh(runtime, iss_supported=False, demo=False)
    _store_rh(runtime, iss_supported=False, demo=True)
    assert (True, "rh") in runtime._pending_rh_auth
    entry, _ = runtime.acquire_pending_rh_auth("rh", "st-rh", None, demo=True)
    assert entry["iss_supported"] is False
    runtime.demo = True
    runtime.clear_pending_rh_auth("rh")
    assert (True, "rh") not in runtime._pending_rh_auth
    assert (False, "rh") in runtime._pending_rh_auth


def test_plaid_wrapper_leases_copies_and_mode_scoping(runtime: AppRuntime, clock: dict[str, float]) -> None:
    codes = ["US", "CA"]
    _store_plaid(runtime, codes=codes)
    _store_plaid(runtime, demo=True)
    codes.append("GB")
    entry, lease = runtime.acquire_pending_plaid_auth("plaid")
    assert entry == {
        "link_token": "link-sandbox-token",
        "environment": "sandbox",
        "api_base": "https://sandbox.plaid.example",
        "country_codes": ["US", "CA"],
        "update_mode": False,
    }
    # Mutating the returned dict or its country_codes list must not corrupt the stored session.
    entry["link_token"] = "mutated"
    entry["country_codes"].append("XX")
    with pytest.raises(ValueError) as excinfo:
        runtime.acquire_pending_plaid_auth("plaid")
    assert str(excinfo.value) == PLAID_BUSY_MSG
    runtime.release_pending_plaid_auth("plaid", lease)
    again, lease = runtime.acquire_pending_plaid_auth("plaid")
    assert again["link_token"] == "link-sandbox-token"
    assert again["country_codes"] == ["US", "CA"]
    runtime.commit_pending_plaid_auth("plaid", lease)
    assert (False, "plaid") not in runtime._pending_plaid_auth
    assert (True, "plaid") in runtime._pending_plaid_auth
    # Explicit demo=True clear from live mode clears only the demo entry.
    _store_plaid(runtime, demo=False)
    runtime.clear_pending_plaid_auth("plaid", demo=True)
    assert (True, "plaid") not in runtime._pending_plaid_auth
    assert (False, "plaid") in runtime._pending_plaid_auth
    runtime.clear_pending_plaid_auth("plaid")
    with pytest.raises(ValueError) as excinfo:
        runtime.acquire_pending_plaid_auth("plaid")
    assert str(excinfo.value) == PLAID_MISSING_MSG


def test_clear_all_pending_auth_and_demo_reset_clear_all_three_stores_by_mode(
    runtime: AppRuntime,
    clock: dict[str, float],
) -> None:
    def _seed_all_modes() -> None:
        runtime.demo = False
        runtime.store_pending_eb_auth("eb", "st-live")
        _store_rh(runtime, iss_supported=False, demo=False)
        _store_plaid(runtime, demo=False)
        runtime.demo = True
        runtime.store_pending_eb_auth("eb", "st-demo")
        _store_rh(runtime, iss_supported=False, demo=True)
        _store_plaid(runtime, demo=True)
        runtime.demo = False

    _seed_all_modes()
    runtime.clear_all_pending_auth(demo=True)
    assert (False, "eb") in runtime._pending_eb_auth
    assert (False, "rh") in runtime._pending_rh_auth
    assert (False, "plaid") in runtime._pending_plaid_auth
    assert (True, "eb") not in runtime._pending_eb_auth
    assert (True, "rh") not in runtime._pending_rh_auth
    assert (True, "plaid") not in runtime._pending_plaid_auth

    runtime.clear_all_pending_auth()
    assert len(runtime._pending_eb_auth) == 0
    assert len(runtime._pending_rh_auth) == 0
    assert len(runtime._pending_plaid_auth) == 0

    _seed_all_modes()
    runtime.activate_demo_mode(reset=True)
    assert (False, "eb") in runtime._pending_eb_auth
    assert (False, "rh") in runtime._pending_rh_auth
    assert (False, "plaid") in runtime._pending_plaid_auth
    assert (True, "eb") not in runtime._pending_eb_auth
    assert (True, "rh") not in runtime._pending_rh_auth
    assert (True, "plaid") not in runtime._pending_plaid_auth
