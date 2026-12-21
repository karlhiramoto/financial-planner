"""Tests for non-blocking OS Keyring lock pre-checks and locked-keyring MCP/sync/backup flows."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import keyring.backends.chainer as keyring_chainer
import keyring.backends.fail as keyring_fail
import keyring.backends.kwallet as keyring_kwallet
import keyring.backends.macOS as keyring_macos
import keyring.backends.null as keyring_null
import keyring.backends.SecretService as keyring_ss
import keyring.backends.Windows as keyring_win
import pytest
from keyring.errors import InitError, KeyringError, KeyringLocked, NoKeyringError, PasswordDeleteError, PasswordSetError

import financial_planner.secrets as secrets_mod
from financial_planner.backup import (
    build_credential_setup_checklist,
    create_backup_archive,
    import_backup_source,
)
from financial_planner.connectors.base import SyncResult
from financial_planner.main import create_server
from financial_planner.runtime import AppRuntime
from financial_planner.secrets import (
    KeyringSecretStore,
    KeyringStatus,
    MemorySecretStore,
    _UnavailableSecretReadView,
    get_secret_store_status,
    non_blocking_read_view,
)


# ── Fake SecretStorage / D-Bus / Keyring Backends ────────────────────────────


class _FakeItemNotFoundException(Exception):
    pass


class _FakeLockedException(Exception):
    pass


class _FakeSecretStorageException(Exception):
    pass


class _FakeBus:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeSSItem:
    def __init__(
        self,
        label: str,
        attributes: dict[str, Any],
        secret: bytes,
        *,
        locked: bool = False,
        collection: _FakeSSCollection,
        raise_locked_on_read: bool = False,
    ) -> None:
        self.label = label
        self.attributes = dict(attributes)
        self._secret = secret
        self._locked = locked
        self._collection = collection
        self._raise_locked_on_read = raise_locked_on_read
        self.unlock_calls = 0

    def is_locked(self) -> bool:
        return self._locked

    def unlock(self) -> bool:
        self.unlock_calls += 1
        raise AssertionError("item.unlock() MUST NOT be called (would hang on invisible GUI prompt)")

    def get_secret(self) -> bytes:
        if self._raise_locked_on_read:
            raise _FakeLockedException("Item locked mid-call")
        return self._secret

    def delete(self) -> None:
        if self._collection.raise_locked_on_write:
            raise _FakeLockedException("Collection locked mid-delete")
        self._collection.items = [i for i in self._collection.items if i is not self]


class _FakeSSCollection:
    def __init__(
        self,
        *,
        locked: bool = False,
        raise_locked_on_write: bool = False,
    ) -> None:
        self.locked = locked
        self.raise_locked_on_write = raise_locked_on_write
        self.items: list[_FakeSSItem] = []
        self.unlock_calls = 0

    def is_locked(self) -> bool:
        return self.locked

    def unlock(self) -> bool:
        self.unlock_calls += 1
        raise AssertionError("collection.unlock() MUST NOT be called (would hang on invisible GUI prompt)")

    def search_items(self, attrs: dict[str, Any]) -> list[_FakeSSItem]:
        matched: list[_FakeSSItem] = []
        for item in self.items:
            if all(item.attributes.get(k) == v for k, v in attrs.items()):
                matched.append(item)
        return matched

    def create_item(self, label: str, attributes: dict[str, Any], secret: str | bytes, replace: bool = True) -> _FakeSSItem:
        if self.raise_locked_on_write:
            raise _FakeLockedException("Collection locked mid-write")
        raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        if replace:
            self.items = [
                item
                for item in self.items
                if not all(item.attributes.get(k) == v for k, v in attributes.items() if k != "application")
            ]
        new_item = _FakeSSItem(label, attributes, raw, collection=self)
        self.items.append(new_item)
        return new_item


class _FakeSecretStorageModule:
    def __init__(
        self,
        default_collection: _FakeSSCollection | None = None,
        *,
        missing_raises: bool = False,
        dbus_error: Exception | None = None,
        named_collections: dict[str, _FakeSSCollection] | None = None,
    ) -> None:
        self.default_collection = default_collection
        self.missing_raises = missing_raises
        self.dbus_error = dbus_error
        self.named_collections = named_collections or {}
        self.buses: list[_FakeBus] = []
        self.exceptions = SimpleNamespace(
            ItemNotFoundException=_FakeItemNotFoundException,
            LockedException=_FakeLockedException,
            SecretStorageException=_FakeSecretStorageException,
        )

    def dbus_init(self) -> _FakeBus:
        if self.dbus_error is not None:
            raise self.dbus_error
        bus = _FakeBus()
        self.buses.append(bus)
        return bus

    def get_default_collection(self, _bus: Any) -> Any:
        raise AssertionError("get_default_collection() MUST NOT be called (can trigger create_collection GUI prompt)")

    def create_collection(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("create_collection() MUST NOT be called (triggers GUI prompt)")

    def get_collection_by_alias(self, _bus: Any, alias: str) -> _FakeSSCollection | None:
        assert alias == "default"
        if self.default_collection is None:
            if self.missing_raises:
                raise _FakeItemNotFoundException("No default collection")
            return None
        return self.default_collection

    def Collection(self, _bus: Any, path: str) -> _FakeSSCollection:  # noqa: N802
        if path not in self.named_collections:
            raise _FakeItemNotFoundException(f"Collection not found: {path}")
        return self.named_collections[path]


class _FakeSecretServiceKeyring(keyring_ss.Keyring):
    """Subclass of keyring's SecretService.Keyring whose stock methods assert they are never invoked directly."""

    def get_password(self, service: str, username: str) -> str | None:
        raise AssertionError("Stock SecretService.get_password() should be bypassed by non-blocking path")

    def set_password(self, service: str, username: str, password: str) -> None:
        raise AssertionError("Stock SecretService.set_password() should be bypassed by non-blocking path")

    def delete_password(self, service: str, username: str) -> None:
        raise AssertionError("Stock SecretService.delete_password() should be bypassed by non-blocking path")


class _FakeKWalletKeyring(keyring_kwallet.DBusKeyring):
    def __init__(self) -> None:
        super().__init__()
        self.entries: dict[tuple[str, str], str] = {}
        self.open_called = 0

    def get_password(self, service: str, username: str) -> str | None:
        self.open_called += 1
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.open_called += 1
        self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.open_called += 1
        if (service, username) not in self.entries:
            raise PasswordDeleteError("not found")
        del self.entries[(service, username)]


class _FakeMacOSKeyring(keyring_macos.Keyring):
    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.calls = 0
        self.raise_on_call: Exception | None = None

    def get_password(self, service: str, username: str) -> str | None:
        self.calls += 1
        if self.raise_on_call is not None:
            raise self.raise_on_call
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.calls += 1
        if self.raise_on_call is not None:
            raise self.raise_on_call
        self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.calls += 1
        if self.raise_on_call is not None:
            raise self.raise_on_call
        if (service, username) not in self.entries:
            raise PasswordDeleteError("not found")
        del self.entries[(service, username)]


class _FakeWinVaultKeyring(keyring_win.WinVaultKeyring):
    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.entries:
            raise PasswordDeleteError("not found")
        del self.entries[(service, username)]


class _FakeChainerBackend(keyring_chainer.ChainerBackend):
    def __init__(self, sub_backends: list[Any]) -> None:
        self._sub_backends = list(sub_backends)

    @property
    def backends(self) -> list[Any]:  # type: ignore[override]
        return list(self._sub_backends)


class _KeyringModuleWrapper:
    """Mimics the `keyring` top-level module exposing `get_keyring()`."""

    def __init__(self, active_backend: Any) -> None:
        self._active = active_backend

    def get_keyring(self) -> Any:
        return self._active

    def get_password(self, service_name: str, username: str) -> str | None:
        raise AssertionError("Should dispatch via get_keyring() instead of raw module call")

    def set_password(self, service_name: str, username: str, password: str) -> None:
        raise AssertionError("Should dispatch via get_keyring() instead of raw module call")

    def delete_password(self, service_name: str, username: str) -> None:
        raise AssertionError("Should dispatch via get_keyring() instead of raw module call")


# ── 1. Linux SecretService Tests ─────────────────────────────────────────────


def test_secretservice_locked_collection_fails_fast_without_unlock_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    coll = _FakeSSCollection(locked=True)
    fake_ss = _FakeSecretStorageModule(default_collection=coll)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    store = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(_FakeSecretServiceKeyring()))

    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "locked"
    assert "Secret Service" in status["backend"]
    assert status["unlock_hint"] and "seahorse" in status["unlock_hint"]

    # Reads fail closed cleanly with zero unlock calls
    assert store.get_secret("ibkr_us", "token") is None
    assert store.has_secret("ibkr_us", "token") is False

    # Writes and deletes fail fast with KeyringLocked and actionable unlock instructions
    with pytest.raises(KeyringLocked, match="gnome-keyring-daemon --unlock"):
        store.set_secret("ibkr_us", "token", "synthetic-tok")
    with pytest.raises(KeyringLocked, match="seahorse"):
        store.delete_secret("ibkr_us", "token")

    assert coll.unlock_calls == 0
    assert len(fake_ss.buses) >= 4
    assert all(b.closed for b in fake_ss.buses)


@pytest.mark.parametrize("missing_raises", [False, True])
def test_secretservice_missing_default_collection_never_creates_collection(
    monkeypatch: pytest.MonkeyPatch,
    missing_raises: bool,
) -> None:
    fake_ss = _FakeSecretStorageModule(default_collection=None, missing_raises=missing_raises)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    store = KeyringSecretStore(service_name="fp-test", backend=_FakeSecretServiceKeyring())
    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "locked"
    assert "not been created" in (status["reason"] or "")

    assert store.get_secret("ibkr_us", "token") is None
    with pytest.raises(KeyringLocked, match="not been created"):
        store.set_secret("ibkr_us", "token", "synthetic-tok")
    assert all(b.closed for b in fake_ss.buses)


def test_secretservice_locked_item_and_toctou_locked_exception_never_hang(monkeypatch: pytest.MonkeyPatch) -> None:
    coll = _FakeSSCollection(locked=False)
    locked_item = _FakeSSItem(
        "locked",
        {"service": "fp-test", "username": "ibkr_us:token"},
        b"synthetic-val",
        locked=True,
        collection=coll,
    )
    coll.items.append(locked_item)
    fake_ss = _FakeSecretStorageModule(default_collection=coll)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    store = KeyringSecretStore(service_name="fp-test", backend=_FakeSecretServiceKeyring())
    assert store.get_status()["state"] == "unlocked"

    # Locked individual item fails closed on read and raises KeyringLocked on write/delete without unlock()
    assert store.get_secret("ibkr_us", "token") is None
    # Directly verify _secretservice_set_password and _secretservice_delete_password check item.is_locked()
    # without relying on KeyringSecretStore._read_raw() shadowing them.
    with pytest.raises(KeyringLocked, match="entry is locked"):
        secrets_mod._secretservice_set_password(store._backend, "fp-test", "ibkr_us:token", "new-val")
    with pytest.raises(KeyringLocked, match="entry is locked"):
        secrets_mod._secretservice_delete_password(store._backend, "fp-test", "ibkr_us:token")
    with pytest.raises(KeyringLocked, match="entry is locked"):
        store.set_secret("ibkr_us", "token", "new-val")
    with pytest.raises(KeyringLocked, match="entry is locked"):
        store.delete_secret("ibkr_us", "token")
    assert locked_item.unlock_calls == 0

    # TOCTOU LockedException mid-read / mid-write / mid-delete is translated to KeyringLocked and closes bus
    coll.items.clear()
    coll.items.append(
        _FakeSSItem(
            "toctou",
            {"service": "fp-test", "username": "ibkr_us:toctou"},
            b"synthetic-val",
            locked=False,
            collection=coll,
            raise_locked_on_read=True,
        )
    )
    with pytest.raises(KeyringLocked, match="entry is locked"):
        secrets_mod._secretservice_get_password(store._backend, "fp-test", "ibkr_us:toctou")
    assert store.get_secret("ibkr_us", "toctou") is None
    coll.raise_locked_on_write = True
    with pytest.raises(KeyringLocked):
        secrets_mod._secretservice_delete_password(store._backend, "fp-test", "ibkr_us:toctou")
    with pytest.raises(KeyringLocked):
        store.set_secret("ibkr_us", "fresh", "val")
    assert all(b.closed for b in fake_ss.buses)


def test_secretservice_missing_custom_preferred_collection_and_dbus_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Missing explicit preferred_collection -> unavailable (InitError), not locked default keyring
    fake_ss_missing = _FakeSecretStorageModule(default_collection=None, named_collections={})
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss_missing)
    backend = _FakeSecretServiceKeyring()
    backend.preferred_collection = "/org/freedesktop/secrets/collection/missing"  # type: ignore[attr-defined]
    store = KeyringSecretStore(service_name="fp-test", backend=backend)
    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "unavailable"
    assert "preferred_collection" in (status["reason"] or "")
    with pytest.raises(InitError, match="preferred_collection"):
        store.set_secret("ibkr_us", "token", "synthetic-tok")

    # Hung D-Bus daemon times out cleanly without hanging MCP calls, and late-unblocked bus closes cleanly
    unblock = threading.Event()
    late_bus = _FakeBus()

    class _HungSecretStorage(_FakeSecretStorageModule):
        def dbus_init(self) -> _FakeBus:
            unblock.wait(timeout=2.0)
            self.buses.append(late_bus)
            return late_bus

    hung_ss = _HungSecretStorage(default_collection=_FakeSSCollection(locked=False))
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: hung_ss)
    monkeypatch.setattr(secrets_mod, "_SECRETSERVICE_DBUS_TIMEOUT_SECONDS", 0.05)

    hung_store = KeyringSecretStore(service_name="fp-test", backend=_FakeSecretServiceKeyring())
    try:
        st_timeout = hung_store.get_status()
        assert st_timeout["available"] is False
        assert st_timeout["state"] == "unavailable"
        assert "timed out" in (st_timeout["reason"] or "").lower()
    finally:
        unblock.set()
    # Wait briefly for worker thread to finish cleanup
    for _ in range(40):
        if late_bus.closed:
            break
        threading.Event().wait(0.02)
    assert late_bus.closed is True

    # thread.start() failure MUST release semaphore so subsequent calls do not permanently time out
    orig_start = threading.Thread.start

    def _boom_start(self_t: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", _boom_start)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        secrets_mod._run_secretservice_with_timeout(lambda _c: "ok")
    monkeypatch.setattr(threading.Thread, "start", orig_start)
    assert secrets_mod._run_secretservice_with_timeout(lambda _c: "recovered") == "recovered"

    # Semaphore exhaustion fails fast without spawning a thread
    dummy_sem = threading.BoundedSemaphore(1)
    dummy_sem.acquire()
    monkeypatch.setattr(secrets_mod, "_SECRETSERVICE_TIMEOUT_SEM", dummy_sem)
    with pytest.raises(InitError, match="timed out"):
        secrets_mod._run_secretservice_with_timeout(lambda _c: "unreachable")
    dummy_sem.release()


def test_secretservice_unlocked_roundtrip_dynamic_unlock_and_preferred_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coll = _FakeSSCollection(locked=True)
    fake_ss = _FakeSecretStorageModule(
        default_collection=coll,
        named_collections={"/org/freedesktop/secrets/collection/custom": coll},
    )
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    backend = _FakeSecretServiceKeyring()
    backend.preferred_collection = "/org/freedesktop/secrets/collection/custom"  # type: ignore[attr-defined]
    backend.scheme = "KeePassXC"
    store = KeyringSecretStore(service_name="fp-test", backend=backend)

    # Starts locked
    assert store.get_status()["state"] == "locked"
    assert store.get_secret("eb_es", "private_key_pem") is None

    # User unlocks desktop keyring -> immediately works with zero restart
    coll.locked = False
    assert store.get_status()["state"] == "unlocked"

    large_synthetic = "SYNTHETIC_PEM_LINE_" * 200  # forces chunking across multiple entries
    store.set_secret("eb_es", "private_key_pem", large_synthetic)
    assert store.has_secret("eb_es", "private_key_pem") is True
    assert store.get_secret("eb_es", "private_key_pem") == large_synthetic
    # Verify KeePassXC scheme attributes were used
    assert any("UserName" in item.attributes and "Title" in item.attributes for item in coll.items)

    store.delete_secret("eb_es", "private_key_pem")
    assert store.has_secret("eb_es", "private_key_pem") is False
    assert coll.items == []
    # Deleting non-existent secret succeeds cleanly (PasswordDeleteError ignored)
    store.delete_secret("eb_es", "never_existed")
    assert all(b.closed for b in fake_ss.buses)


def test_secretservice_dbus_unavailable_reports_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ss = _FakeSecretStorageModule(dbus_error=_FakeSecretStorageException("No D-Bus session"))
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    store = KeyringSecretStore(service_name="fp-test", backend=_FakeSecretServiceKeyring())
    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "unavailable"
    assert store.get_secret("ibkr_us", "token") is None
    with pytest.raises(InitError):
        store.set_secret("ibkr_us", "token", "synthetic-tok")


def test_secretservice_chunked_manifest_timeout_preserves_chunks_across_late_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coll = _FakeSSCollection(locked=False)
    fake_ss = _FakeSecretStorageModule(default_collection=coll)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)
    monkeypatch.setattr(secrets_mod, "_SECRETSERVICE_DBUS_TIMEOUT_SECONDS", 0.05)

    store = KeyringSecretStore(
        service_name="fp-test",
        backend=_FakeSecretServiceKeyring(),
        max_chunk_utf16_bytes=512,
    )
    old_val = "OLD-" + ("A" * 700)
    new_val = "NEW-" + ("B" * 700)
    store.set_secret("eb_es", "private_key_pem", old_val)
    assert store.get_secret("eb_es", "private_key_pem") == old_val

    release_late_write = threading.Event()
    late_write_started = threading.Event()
    late_write_finished = threading.Event()
    orig_create_item = coll.create_item

    def _delayed_manifest_create(
        label: str, attributes: dict[str, Any], secret: str | bytes, replace: bool = True
    ) -> _FakeSSItem:
        username = str(attributes.get("username") or "")
        if username == "eb_es:private_key_pem":
            late_write_started.set()
            release_late_write.wait(timeout=2.0)
            try:
                return orig_create_item(label, attributes, secret, replace=replace)
            finally:
                late_write_finished.set()
        return orig_create_item(label, attributes, secret, replace=replace)

    monkeypatch.setattr(coll, "create_item", _delayed_manifest_create)
    try:
        with pytest.raises(InitError, match="timed out"):
            store.set_secret("eb_es", "private_key_pem", new_val)
        assert late_write_started.is_set()
        # Before the late manifest commits, the old secret is still completely readable.
        monkeypatch.setattr(secrets_mod, "_SECRETSERVICE_DBUS_TIMEOUT_SECONDS", 3.0)
        assert store.get_secret("eb_es", "private_key_pem") == old_val
        # Release the stalled daemon worker so the late manifest overwrites base_key.
        release_late_write.set()
        assert late_write_finished.wait(timeout=2.0)
        # Because new_gen chunks were preserved on timeout, the late manifest resolves cleanly!
        assert store.get_secret("eb_es", "private_key_pem") == new_val
    finally:
        release_late_write.set()

    # Non-timeout manifest errors (e.g. KeyringLocked) MUST still roll back new_gen chunks.
    items_before = len(coll.items)

    def _locked_manifest_create(
        label: str, attributes: dict[str, Any], secret: str | bytes, replace: bool = True
    ) -> _FakeSSItem:
        if str(attributes.get("username") or "") == "eb_es:private_key_pem":
            raise _FakeLockedException("locked right before manifest write")
        return orig_create_item(label, attributes, secret, replace=replace)

    monkeypatch.setattr(coll, "create_item", _locked_manifest_create)
    with pytest.raises(KeyringLocked):
        store.set_secret("eb_es", "private_key_pem", "THIRD-" + ("C" * 700))
    assert len(coll.items) == items_before
    assert store.get_secret("eb_es", "private_key_pem") == new_val

    # D-Bus NoReply timeout on manifest write (e.g. KWallet) also preserves new_gen chunks.
    class _FakeDBusNoReplyError(Exception):
        def get_dbus_name(self) -> str:
            return "org.freedesktop.DBus.Error.NoReply"

    def _dbus_noreply_manifest_create(
        label: str, attributes: dict[str, Any], secret: str | bytes, replace: bool = True
    ) -> _FakeSSItem:
        if str(attributes.get("username") or "") == "eb_es:private_key_pem":
            orig_create_item(label, attributes, secret, replace=replace)
            raise _FakeDBusNoReplyError("Did not receive a reply")
        return orig_create_item(label, attributes, secret, replace=replace)

    monkeypatch.setattr(coll, "create_item", _dbus_noreply_manifest_create)
    fourth_val = "FOURTH-" + ("D" * 700)
    with pytest.raises(_FakeDBusNoReplyError):
        store.set_secret("eb_es", "private_key_pem", fourth_val)
    assert store.get_secret("eb_es", "private_key_pem") == fourth_val

    # jeepney DBusErrorResponse-style `.name` and `__cause__`-wrapped timeouts also preserve new_gen chunks.
    class _FakeJeepneyNoReplyError(Exception):
        name = "org.freedesktop.DBus.Error.NoReply"

    def _jeepney_wrapped_manifest_create(
        label: str, attributes: dict[str, Any], secret: str | bytes, replace: bool = True
    ) -> _FakeSSItem:
        if str(attributes.get("username") or "") == "eb_es:private_key_pem":
            orig_create_item(label, attributes, secret, replace=replace)
            raise InitError("wrapped secretstorage error") from _FakeJeepneyNoReplyError("NoReply")
        return orig_create_item(label, attributes, secret, replace=replace)

    monkeypatch.setattr(coll, "create_item", _jeepney_wrapped_manifest_create)
    fifth_val = "FIFTH-" + ("E" * 700)
    with pytest.raises(InitError, match="wrapped secretstorage error"):
        store.set_secret("eb_es", "private_key_pem", fifth_val)
    assert store.get_secret("eb_es", "private_key_pem") == fifth_val

    # Anti-tautology: timeout during a CHUNK write (manifest_started=False) MUST still roll back written chunks!
    items_before_chunk_to = len(coll.items)

    def _chunk_timeout_create(
        label: str, attributes: dict[str, Any], secret: str | bytes, replace: bool = True
    ) -> _FakeSSItem:
        username = str(attributes.get("username") or "")
        if "::chunk:" in username and username.endswith(":1"):
            raise TimeoutError("chunk 1 timed out")
        return orig_create_item(label, attributes, secret, replace=replace)

    monkeypatch.setattr(coll, "create_item", _chunk_timeout_create)
    with pytest.raises(TimeoutError, match="chunk 1 timed out"):
        store.set_secret("eb_es", "private_key_pem", "SIXTH-" + ("F" * 700))
    assert len(coll.items) == items_before_chunk_to
    assert store.get_secret("eb_es", "private_key_pem") == fifth_val


# ── 2. Linux KDE KWallet Tests ───────────────────────────────────────────────


def test_kwallet_closed_fails_fast_without_open_prompt_and_open_works(monkeypatch: pytest.MonkeyPatch) -> None:
    wallet_state: dict[str, Any] = {"open": False, "wallet_name": "kdewallet", "owned": True, "get_object_calls": 0}
    timeouts_seen: list[Any] = []

    class _FakeKWalletIface:
        def networkWallet(self, *, timeout: float | None = None) -> str:  # noqa: N802
            timeouts_seen.append(timeout)
            return str(wallet_state["wallet_name"])

        def isOpen(self, wallet_or_handle: Any, *, timeout: float | None = None) -> bool:  # noqa: N802
            timeouts_seen.append(timeout)
            return bool(wallet_state["open"])

        def open(self, *_args: Any, **_kwargs: Any) -> int:
            raise AssertionError("KWallet.open() MUST NOT be called when wallet is closed")

    introspect_flags: list[Any] = []

    def _get_object(bus_name: str, path: str, *, introspect: bool = True) -> tuple[str, str]:
        wallet_state["get_object_calls"] += 1
        introspect_flags.append(introspect)
        return (bus_name, path)

    fake_dbus = SimpleNamespace(
        SessionBus=lambda: SimpleNamespace(
            # Match real dbus-python BusConnection.name_has_owner (takes NO timeout kwarg)
            name_has_owner=lambda _name: bool(wallet_state["owned"]),
            get_object=_get_object,
        ),
        Interface=lambda obj, iface_name: _FakeKWalletIface(),
    )
    monkeypatch.setattr(secrets_mod, "_import_dbus", lambda: fake_dbus)

    kw_backend = _FakeKWalletKeyring()
    store = KeyringSecretStore(service_name="fp-test", backend=kw_backend)

    # Inactive daemon (name_has_owner=False) -> unavailable without activating via get_object()
    wallet_state["owned"] = False
    st_unowned = store.get_status()
    assert st_unowned["available"] is False
    assert st_unowned["state"] == "unavailable"
    assert wallet_state["get_object_calls"] == 0
    wallet_state["owned"] = True

    # Disabled KWallet (empty networkWallet) -> unavailable (not locked)
    wallet_state["wallet_name"] = ""
    st_disabled = store.get_status()
    assert st_disabled["available"] is False
    assert st_disabled["state"] == "unavailable"
    assert any(t is not None for t in timeouts_seen)
    wallet_state["wallet_name"] = "kdewallet"

    # Closed wallet -> locked, never invokes backend get/set/delete (including direct _single_backend calls)
    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "locked"
    assert status["backend"] == "KDE KWallet"
    assert introspect_flags and all(f is False for f in introspect_flags)
    assert store.get_secret("ibkr_us", "token") is None
    with pytest.raises(KeyringLocked, match="KWalletManager"):
        secrets_mod._single_backend_set_password(kw_backend, "fp-test", "ibkr_us:token", "synthetic-tok")
    with pytest.raises(KeyringLocked, match="KWalletManager"):
        secrets_mod._single_backend_delete_password(kw_backend, "fp-test", "ibkr_us:token")
    with pytest.raises(KeyringLocked, match="KWalletManager"):
        store.set_secret("ibkr_us", "token", "synthetic-tok")
    with pytest.raises(KeyringLocked, match="KWalletManager"):
        store.delete_secret("ibkr_us", "token")
    assert kw_backend.open_called == 0

    # Open wallet -> succeeds normally
    wallet_state["open"] = True
    assert store.get_status()["state"] == "unlocked"
    store.set_secret("ibkr_us", "token", "synthetic-tok")
    assert store.get_secret("ibkr_us", "token") == "synthetic-tok"
    store.delete_secret("ibkr_us", "token")
    assert store.get_secret("ibkr_us", "token") is None
    assert kw_backend.open_called > 0

    # Open handle >= 0 (including dbus.Int32 subclass) uses direct D-Bus entry calls without backend.open()
    class _FakeDbusInt32(int):
        pass

    open_calls_before = kw_backend.open_called
    direct_entries: dict[tuple[str, str], str] = {}

    class _DirectHandleIface:
        def __init__(self, is_open: bool = True) -> None:
            self.is_open = is_open

        def isOpen(self, _h: int, *, timeout: float | None = None) -> bool:  # noqa: N802
            return self.is_open

        def hasEntry(self, _h: int, svc: str, user: str, _app: str, *, timeout: float | None = None) -> bool:  # noqa: N802
            return (svc, user) in direct_entries

        def readPassword(self, _h: int, svc: str, user: str, _app: str, *, timeout: float | None = None) -> str:  # noqa: N802
            return direct_entries[(svc, user)]

        def writePassword(  # noqa: N802
            self, _h: int, svc: str, user: str, pw: str, _app: str, *, timeout: float | None = None
        ) -> int:
            direct_entries[(svc, user)] = pw
            return _FakeDbusInt32(0)

        def removeEntry(self, _h: int, svc: str, user: str, _app: str, *, timeout: float | None = None) -> int:  # noqa: N802
            direct_entries.pop((svc, user), None)
            return _FakeDbusInt32(0)

    direct_iface = _DirectHandleIface(is_open=True)
    kw_backend.handle = _FakeDbusInt32(42)
    kw_backend.iface = direct_iface  # type: ignore[attr-defined]
    assert store.get_status()["state"] == "unlocked"
    store.set_secret("ibkr_us", "direct", "direct-val")
    assert store.get_secret("ibkr_us", "direct") == "direct-val"
    store.delete_secret("ibkr_us", "direct")
    assert store.get_secret("ibkr_us", "direct") is None
    assert kw_backend.open_called == open_calls_before

    # Direct KWallet non-zero dbus.Int32 writePassword / removeEntry rc fails cleanly (never silently succeeds)
    class _FailingRcIface(_DirectHandleIface):
        def writePassword(  # noqa: N802
            self, _h: int, _svc: str, _user: str, _pw: str, _app: str, *, timeout: float | None = None
        ) -> int:
            return _FakeDbusInt32(-1)

        def removeEntry(self, _h: int, _svc: str, _user: str, _app: str, *, timeout: float | None = None) -> int:  # noqa: N802
            return _FakeDbusInt32(-1)

    direct_entries[("fp-test", "ibkr_us:fail_rc")] = "val"
    kw_backend.iface = _FailingRcIface(is_open=True)  # type: ignore[attr-defined]
    with pytest.raises(PasswordSetError, match="code -1"):
        secrets_mod._kwallet_set_password(kw_backend, "fp-test", "ibkr_us:fail_rc", "new")
    with pytest.raises(KeyringError, match="code -1"):
        secrets_mod._kwallet_delete_password(kw_backend, "fp-test", "ibkr_us:fail_rc")

    # Non-zero open-handle KWallet rc in ChainerBackend MUST NOT fall through to split-brain secondary
    secondary_win = _FakeWinVaultKeyring()
    chainer_kw = _FakeChainerBackend([kw_backend, secondary_win])
    chainer_kw_store = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer_kw))
    with pytest.raises(PasswordSetError, match="code -1"):
        chainer_kw_store._dispatch_set_password("fp-test", "ibkr_us:fail_rc", "new")
    assert secondary_win.entries == {}
    with pytest.raises(KeyringError, match="code -1"):
        chainer_kw_store._dispatch_delete_password("fp-test", "ibkr_us:fail_rc")

    # Non-zero rc when handle closed mid-call -> KeyringLocked
    class _LockingMidCallIface(_FailingRcIface):
        def writePassword(  # noqa: N802
            self, _h: int, _svc: str, _user: str, _pw: str, _app: str, *, timeout: float | None = None
        ) -> int:
            self.is_open = False
            return _FakeDbusInt32(-1)

    kw_backend.iface = _LockingMidCallIface(is_open=True)  # type: ignore[attr-defined]
    with pytest.raises(KeyringLocked, match="KWalletManager"):
        secrets_mod._kwallet_set_password(kw_backend, "fp-test", "ibkr_us:fail_rc", "new")

    # PasswordSetError / PasswordDeleteError("Cancelled by user") on KWallet delegation translate to KeyringLocked
    kw_backend.handle = -1
    kw_backend.iface = None  # type: ignore[attr-defined]
    orig_kw_set = kw_backend.set_password
    orig_kw_del = kw_backend.delete_password

    def _cancelled_set(_svc: str, _user: str, _pw: str) -> None:
        raise PasswordSetError("Cancelled by user")

    def _cancelled_del(_svc: str, _user: str) -> None:
        raise PasswordDeleteError("Cancelled by user")

    kw_backend.set_password = _cancelled_set  # type: ignore[method-assign]
    kw_backend.delete_password = _cancelled_del  # type: ignore[method-assign]
    with pytest.raises(KeyringLocked, match="KWalletManager"):
        secrets_mod._kwallet_set_password(kw_backend, "fp-test", "ibkr_us:tok", "v")
    with pytest.raises(KeyringLocked, match="KWalletManager"):
        secrets_mod._kwallet_delete_password(kw_backend, "fp-test", "ibkr_us:tok")
    kw_backend.set_password = orig_kw_set  # type: ignore[method-assign]
    kw_backend.delete_password = orig_kw_del  # type: ignore[method-assign]

    # Timed bus.call_blocking(..., "NameHasOwner", ..., timeout=...) path works without activating daemon
    call_blocking_args: list[tuple[Any, ...]] = []

    def _fake_call_blocking(*args: Any, **kwargs: Any) -> bool:
        call_blocking_args.append((args, kwargs))
        return False

    fake_dbus_cb = SimpleNamespace(
        SessionBus=lambda: SimpleNamespace(
            call_blocking=_fake_call_blocking,
            get_object=_get_object,
        ),
        Interface=lambda obj, iface_name: _FakeKWalletIface(),
    )
    monkeypatch.setattr(secrets_mod, "_import_dbus", lambda: fake_dbus_cb)
    get_obj_before = wallet_state["get_object_calls"]
    assert store.get_status()["state"] == "unavailable"
    assert wallet_state["get_object_calls"] == get_obj_before
    assert len(call_blocking_args) == 1
    assert call_blocking_args[0][0][3] == "NameHasOwner"
    assert call_blocking_args[0][1].get("timeout") is not None

    # D-Bus exception -> unavailable and InitError on write
    kw_backend.handle = -1
    kw_backend.iface = None  # type: ignore[attr-defined]

    def _boom_dbus() -> Any:
        raise RuntimeError("D-Bus socket error")

    monkeypatch.setattr(secrets_mod, "_import_dbus", _boom_dbus)
    assert store.get_status()["state"] == "unavailable"
    with pytest.raises(InitError):
        store.set_secret("ibkr_us", "token", "synthetic-tok")


# ── 3. ChainerBackend Tests ──────────────────────────────────────────────────


def test_chainer_primary_unlocked_skips_locked_secondary_without_hanging(monkeypatch: pytest.MonkeyPatch) -> None:
    locked_ss_coll = _FakeSSCollection(locked=True)
    fake_ss = _FakeSecretStorageModule(default_collection=locked_ss_coll)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    primary = _FakeWinVaultKeyring()
    secondary_locked = _FakeSecretServiceKeyring()
    chainer = _FakeChainerBackend([primary, secondary_locked])
    store = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer))

    assert store.get_status()["available"] is True
    assert store.get_status()["state"] == "unlocked"

    # Cache miss on primary probes secondary once (no double-probe) and MUST NOT hang
    fake_ss.buses.clear()
    assert store.get_secret("ibkr_us", "missing") is None
    assert locked_ss_coll.unlock_calls == 0
    assert len(fake_ss.buses) == 1

    # Write/read/delete operate cleanly on primary without double-probing secondary
    fake_ss.buses.clear()
    store.set_secret("ibkr_us", "token", "primary-tok")  # initial _read_raw misses primary -> 1 secondary check
    assert len(fake_ss.buses) == 1
    assert store.get_secret("ibkr_us", "token") == "primary-tok"  # hit on primary -> 0 secondary checks
    assert len(fake_ss.buses) == 1
    store.delete_secret("ibkr_us", "token")  # _read_raw & delete hit primary -> 0 secondary checks
    assert len(fake_ss.buses) == 1
    assert store.get_secret("ibkr_us", "token") is None  # miss on primary -> 1 secondary check
    assert len(fake_ss.buses) == 2

    # Deleting key NOT in primary while secondary is locked MUST raise KeyringLocked
    # (never falsely report success when the secret may still exist in the locked secondary!)
    with pytest.raises(KeyringLocked):
        store.delete_secret("ibkr_us", "only_in_secondary")

    # Item-level KeyringLocked on an unlocked secondary collection also raises KeyringLocked on delete
    unlocked_ss_coll = _FakeSSCollection(locked=False)
    unlocked_ss_coll.items.append(
        _FakeSSItem(
            "sec-item",
            {"service": "fp-test", "username": "ibkr_us:item_locked"},
            b"secret-in-secondary",
            locked=True,
            collection=unlocked_ss_coll,
        )
    )
    monkeypatch.setattr(
        secrets_mod, "_import_secretstorage", lambda: _FakeSecretStorageModule(default_collection=unlocked_ss_coll)
    )
    with pytest.raises(KeyringLocked, match="entry is locked"):
        store.delete_secret("ibkr_us", "item_locked")


def test_chainer_primary_locked_blocks_split_brain_writes_to_secondary(monkeypatch: pytest.MonkeyPatch) -> None:
    locked_ss_coll = _FakeSSCollection(locked=True)
    fake_ss = _FakeSecretStorageModule(default_collection=locked_ss_coll)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    primary_locked = _FakeSecretServiceKeyring()
    secondary_unlocked = _FakeWinVaultKeyring()
    chainer = _FakeChainerBackend([primary_locked, secondary_unlocked])
    store = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer))

    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "locked"

    # Direct _dispatch_set_password (not shadowed by _read_raw) blocks split-brain write
    fake_ss.buses.clear()
    with pytest.raises(KeyringLocked):
        store._dispatch_set_password("fp-test", "ibkr_us:token", "should-not-split-brain")
    assert len(fake_ss.buses) == 1  # single-probe dispatch (not 2)
    assert secondary_unlocked.entries == {}

    with pytest.raises(KeyringLocked):
        store.set_secret("ibkr_us", "token", "should-not-split-brain")
    assert secondary_unlocked.entries == {}
    assert store.get_secret("ibkr_us", "token") is None


def test_chainer_nested_cyclic_and_unavailable_primary_locked_secondary(monkeypatch: pytest.MonkeyPatch) -> None:
    # Nested + cyclic ChainerBackend flattening
    leaf = _FakeWinVaultKeyring()
    inner = _FakeChainerBackend([leaf])
    outer = _FakeChainerBackend([inner])
    inner.backends.append(outer)  # cycle!
    assert secrets_mod._unwrap_chainer_backends(outer) == [leaf]

    # [unavailable primary (KWallet D-Bus error), locked secondary (SecretService)] -> consistent unavailable
    # across all 4 ops without wasting a secondary D-Bus probe or prompting a dead-end secondary unlock.
    monkeypatch.setattr(secrets_mod, "_import_dbus", lambda: (_ for _ in ()).throw(RuntimeError("No dbus")))
    fake_ss = _FakeSecretStorageModule(default_collection=_FakeSSCollection(locked=True))
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)
    chainer = _FakeChainerBackend([_FakeKWalletKeyring(), _FakeSecretServiceKeyring()])
    store = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer))
    assert store.get_status()["state"] == "unavailable"
    assert len(fake_ss.buses) == 0
    with pytest.raises(InitError):
        store._dispatch_get_password("fp-test", "ibkr_us:token")
    with pytest.raises(InitError):
        store._dispatch_set_password("fp-test", "ibkr_us:token", "val")
    with pytest.raises(InitError):
        store._dispatch_delete_password("fp-test", "ibkr_us:token")
    assert len(fake_ss.buses) == 0

    # 3-backend chain [unavailable, locked, unlocked] MUST fail fast consistently across all 4 ops
    # and never write to or mutate unlocked_tail
    unlocked_tail = _FakeWinVaultKeyring()
    unlocked_tail.set_password("fp-test", "ibkr_us:token", "tail-val")
    chainer3 = _FakeChainerBackend([_FakeKWalletKeyring(), _FakeSecretServiceKeyring(), unlocked_tail])
    store3 = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer3))
    assert store3.get_status()["state"] == "unavailable"
    with pytest.raises(InitError):
        store3._dispatch_get_password("fp-test", "ibkr_us:token")
    with pytest.raises(InitError):
        store3._dispatch_set_password("fp-test", "ibkr_us:token", "new-val")
    with pytest.raises(InitError):
        store3._dispatch_delete_password("fp-test", "ibkr_us:token")
    assert unlocked_tail.get_password("fp-test", "ibkr_us:token") == "tail-val"

    # Primary SecretService transient InitError (e.g., D-Bus timeout/hiccup) ahead of unlocked secondary
    # MUST NOT split-brain writes, promote secondary in get_status/reads, or mask deletes!
    fake_ss_unavail = _FakeSecretStorageModule(dbus_error=_FakeSecretStorageException("D-Bus timeout"))
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss_unavail)
    secondary_writable = _FakeWinVaultKeyring()
    chainer_ss_unavail = _FakeChainerBackend([_FakeSecretServiceKeyring(), secondary_writable])
    store_ss_unavail = KeyringSecretStore(
        service_name="fp-test", backend=_KeyringModuleWrapper(chainer_ss_unavail)
    )
    st_ss_unavail = store_ss_unavail.get_status()
    assert st_ss_unavail["available"] is False
    assert st_ss_unavail["state"] == "unavailable"
    with pytest.raises(InitError):
        store_ss_unavail._dispatch_get_password("fp-test", "schwab_us:oauth_token_json")
    with pytest.raises(InitError):
        store_ss_unavail._dispatch_set_password("fp-test", "schwab_us:oauth_token_json", "rotated-token")
    assert secondary_writable.entries == {}
    # Empty unlocked secondary must NOT mask unavailable primary as PasswordDeleteError ("already deleted")
    with pytest.raises(InitError):
        store_ss_unavail.delete_secret("schwab_us", "oauth_token_json")
    # Stale copy in unlocked secondary must NOT return early as deleted while primary is unavailable
    secondary_writable.set_password("fp-test", "schwab_us:oauth_token_json", "stale-copy")
    with pytest.raises(InitError):
        store_ss_unavail._dispatch_delete_password("fp-test", "schwab_us:oauth_token_json")
    assert secondary_writable.get_password("fp-test", "schwab_us:oauth_token_json") == "stale-copy"
    secondary_writable.entries.clear()

    # [UnlockedPrimary(empty), UnavailableSecondary] stops cleanly on the disabled/unavailable secondary
    # (matching _dispatch_get_password so disabled secondaries like KWallet with empty networkWallet never
    # brick app_delete_institution), while never touching a lower-priority tertiary backend past it.
    unlocked_empty_primary = _FakeWinVaultKeyring()
    tertiary_after_unavail = _FakeWinVaultKeyring()
    tertiary_after_unavail.set_password("fp-test", "schwab_us:oauth_token_json", "keep-tertiary")
    chainer_empty_then_unavail = _FakeChainerBackend(
        [unlocked_empty_primary, _FakeSecretServiceKeyring(), tertiary_after_unavail]
    )
    store_empty_then_unavail = KeyringSecretStore(
        service_name="fp-test", backend=_KeyringModuleWrapper(chainer_empty_then_unavail)
    )
    with pytest.raises(PasswordDeleteError):
        store_empty_then_unavail._dispatch_delete_password("fp-test", "schwab_us:oauth_token_json")
    assert tertiary_after_unavail.get_password("fp-test", "schwab_us:oauth_token_json") == "keep-tertiary"

    # Primary unavailable KWallet probe ahead of unlocked secondary MUST NOT split-brain writes or promote status!
    chainer_kw_unavail = _FakeChainerBackend([_FakeKWalletKeyring(), secondary_writable])
    store_kw_unavail = KeyringSecretStore(
        service_name="fp-test", backend=_KeyringModuleWrapper(chainer_kw_unavail)
    )
    assert store_kw_unavail.get_status()["available"] is False
    with pytest.raises(InitError):
        store_kw_unavail._dispatch_get_password("fp-test", "schwab_us:oauth_token_json")
    with pytest.raises(InitError):
        store_kw_unavail._dispatch_set_password("fp-test", "schwab_us:oauth_token_json", "rotated-token")
    assert secondary_writable.entries == {}
    with pytest.raises(InitError):
        store_kw_unavail.delete_secret("schwab_us", "oauth_token_json")

    # Restore locked SecretService mock for remaining assertions in this test
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    # ChainerBackend.backends raising RuntimeError (upstream classproperty when D-Bus exits mid-session)
    class _ExplodingChainer(keyring_chainer.ChainerBackend):
        @property
        def backends(self) -> list[Any]:  # type: ignore[override]
            raise RuntimeError("D-Bus session disconnected")

    exploding_store = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(_ExplodingChainer()))
    st_exp = exploding_store.get_status()
    assert st_exp["available"] is False
    assert st_exp["state"] == "unavailable"
    assert exploding_store.get_secret("ibkr_us", "token") is None
    with pytest.raises(InitError, match="OS Keyring"):
        exploding_store.get_secret("ibkr_us", "token", raise_on_locked=True)
    with pytest.raises(InitError, match="OS Keyring"):
        exploding_store.set_secret("ibkr_us", "token", "val")
    with pytest.raises(InitError, match="OS Keyring"):
        exploding_store.delete_secret("ibkr_us", "token")

    # ChainerBackend delete with [ReadOnlyBackend(NotImplementedError), UnavailableBackend] MUST raise InitError
    # (never mask unavailable writable backend as PasswordDeleteError)
    class _ReadOnlyBackend:
        def get_password(self, _s: str, _u: str) -> str | None:
            return None

        def set_password(self, _s: str, _u: str, _p: str) -> None:
            raise NotImplementedError

        def delete_password(self, _s: str, _u: str) -> None:
            raise NotImplementedError

    chainer_ro_unavail = _FakeChainerBackend([_ReadOnlyBackend(), _FakeKWalletKeyring()])
    store_ro_unavail = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer_ro_unavail))
    with pytest.raises(InitError):
        store_ro_unavail._dispatch_delete_password("fp-test", "ibkr_us:token")

    # Read-only-only ChainerBackend MUST raise NoKeyringError on both set and delete (never mask as PasswordDeleteError)
    chainer_ro_only = _FakeChainerBackend([_ReadOnlyBackend(), keyring_fail.Keyring()])
    store_ro_only = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer_ro_only))
    with pytest.raises(NoKeyringError, match="writable"):
        store_ro_only._dispatch_set_password("fp-test", "ibkr_us:token", "val")
    with pytest.raises(NoKeyringError, match="writable"):
        store_ro_only._dispatch_delete_password("fp-test", "ibkr_us:token")
    with pytest.raises(NoKeyringError, match="writable"):
        store_ro_only.delete_secret("ibkr_us", "token")

    # ChainerBackend set with [ReadOnlyBackend(NotImplementedError), UnlockedBackend] STILL falls through
    ro_set_target = _FakeWinVaultKeyring()
    chainer_ro_set = _FakeChainerBackend([_ReadOnlyBackend(), ro_set_target])
    store_ro_set = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer_ro_set))
    store_ro_set._dispatch_set_password("fp-test", "ibkr_us:token", "from-fallback")
    assert ro_set_target.get_password("fp-test", "ibkr_us:token") == "from-fallback"

    # ChainerBackend delete with [ReadOnlyBackend(NotImplementedError), LockedBackend, UnlockedBackend] MUST fail fast
    unlocked_after_locked = _FakeWinVaultKeyring()
    unlocked_after_locked.set_password("fp-test", "ibkr_us:token", "should-stay")
    chainer_ro_locked = _FakeChainerBackend([_ReadOnlyBackend(), _FakeSecretServiceKeyring(), unlocked_after_locked])
    store_ro_locked = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer_ro_locked))
    with pytest.raises(KeyringLocked):
        store_ro_locked._dispatch_delete_password("fp-test", "ibkr_us:token")
    assert unlocked_after_locked.get_password("fp-test", "ibkr_us:token") == "should-stay"

    # ChainerBackend delete with [UnlockedPrimary(empty), LockedSecondary, UnlockedTertiary(stale-copy)] MUST
    # raise KeyringLocked immediately instead of deleting the tertiary copy and masking the locked secondary!
    empty_primary = _FakeWinVaultKeyring()
    tertiary_stale = _FakeWinVaultKeyring()
    tertiary_stale.set_password("fp-test", "ibkr_us:token", "stale-tertiary")
    chainer_empty_locked_stale = _FakeChainerBackend(
        [empty_primary, _FakeSecretServiceKeyring(), tertiary_stale]
    )
    store_empty_locked_stale = KeyringSecretStore(
        service_name="fp-test", backend=_KeyringModuleWrapper(chainer_empty_locked_stale)
    )
    with pytest.raises(KeyringLocked):
        store_empty_locked_stale.delete_secret("ibkr_us", "token")
    assert tertiary_stale.get_password("fp-test", "ibkr_us:token") == "stale-tertiary"
    # Reads past a locked or unavailable secondary MUST also stop instead of returning a shadowed tertiary value!
    assert store_empty_locked_stale._dispatch_get_password("fp-test", "ibkr_us:token") is None
    chainer_empty_unavail_stale = _FakeChainerBackend([empty_primary, _FakeKWalletKeyring(), tertiary_stale])
    store_empty_unavail_stale = KeyringSecretStore(
        service_name="fp-test", backend=_KeyringModuleWrapper(chainer_empty_unavail_stale)
    )
    assert store_empty_unavail_stale._dispatch_get_password("fp-test", "ibkr_us:token") is None


def test_chainer_with_only_fail_or_null_backends_reports_unavailable() -> None:
    chainer = _FakeChainerBackend([keyring_fail.Keyring(), keyring_null.Keyring()])
    store = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer))
    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "unavailable"
    assert store.get_secret("ibkr_us", "token") is None
    with pytest.raises(NoKeyringError, match="OS Keyring"):
        store.set_secret("ibkr_us", "token", "synthetic-tok")
    with pytest.raises(NoKeyringError, match="OS Keyring"):
        store._dispatch_delete_password("fp-test", "ibkr_us:token")


# ── 4. macOS Keychain Tests ──────────────────────────────────────────────────


def test_macos_ctypes_loader_platform_guard_and_concurrent_cold_start(monkeypatch: pytest.MonkeyPatch) -> None:
    # Reset cached loader state cleanly via monkeypatch
    monkeypatch.setattr(secrets_mod, "_MACOS_SECURITY_LIB", None)
    monkeypatch.setattr(secrets_mod, "_MACOS_SECURITY_LIB_LOADED", False)

    # Non-darwin short-circuits without touching ctypes
    monkeypatch.setattr(sys, "platform", "linux")
    assert secrets_mod._macos_keychain_get_status() is None

    # Darwin cold-start concurrency: second thread MUST NEVER observe LOADED=True while LIB=None
    monkeypatch.setattr(secrets_mod, "_MACOS_SECURITY_LIB", None)
    monkeypatch.setattr(secrets_mod, "_MACOS_SECURITY_LIB_LOADED", False)
    monkeypatch.setattr(sys, "platform", "darwin")
    entered_find = threading.Event()
    release_find = threading.Event()

    class _FakeSecFn:
        argtypes: Any = None
        restype: Any = None

        def __call__(self, _keychain: Any, out_ptr: Any) -> int:
            out_ptr._obj.value = 0x0  # locked
            return 0

    fake_lib = SimpleNamespace(SecKeychainGetStatus=_FakeSecFn())

    def _slow_find_library(_name: str) -> str:
        entered_find.set()
        release_find.wait(timeout=2.0)
        return "/System/Library/Frameworks/Security.framework/Security"

    monkeypatch.setattr(ctypes.util, "find_library", _slow_find_library)
    monkeypatch.setattr(ctypes, "CDLL", lambda _p: fake_lib)

    results: list[tuple[int, int] | None] = []

    def _call() -> None:
        results.append(secrets_mod._macos_keychain_get_status())

    t1 = threading.Thread(target=_call)
    t1.start()
    assert entered_find.wait(timeout=2.0)
    t2 = threading.Thread(target=_call)
    t2.start()
    threading.Event().wait(0.05)
    release_find.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert results == [(0, 0x0), (0, 0x0)]

    # OSError during CDLL fails open cleanly to None
    monkeypatch.setattr(secrets_mod, "_MACOS_SECURITY_LIB", None)
    monkeypatch.setattr(secrets_mod, "_MACOS_SECURITY_LIB_LOADED", False)
    monkeypatch.setattr(ctypes.util, "find_library", lambda _n: "/bad/path")
    monkeypatch.setattr(ctypes, "CDLL", lambda _p: (_ for _ in ()).throw(OSError("dlopen failed")))
    assert secrets_mod._macos_keychain_get_status() is None


def test_macos_keychain_locked_unlocked_fail_open_and_error_translation(monkeypatch: pytest.MonkeyPatch) -> None:
    mac_backend = _FakeMacOSKeyring()
    store = KeyringSecretStore(service_name="fp-test", backend=mac_backend)

    # Locked default keychain (rc=0, kSecUnlockStateStatus bit=0) -> fails fast without touching macOS.Keyring
    monkeypatch.setattr(secrets_mod, "_macos_keychain_get_status", lambda: (0, 0x0))
    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "locked"
    assert status["backend"] == "macOS Keychain"
    assert "security unlock-keychain" in (status["unlock_hint"] or "")
    assert store.get_secret("ibkr_us", "token") is None
    with pytest.raises(KeyringLocked, match="security unlock-keychain"):
        secrets_mod._single_backend_set_password(mac_backend, "fp-test", "ibkr_us:token", "synthetic-tok")
    with pytest.raises(KeyringLocked, match="security unlock-keychain"):
        secrets_mod._single_backend_delete_password(mac_backend, "fp-test", "ibkr_us:token")
    with pytest.raises(KeyringLocked, match="security unlock-keychain"):
        store.set_secret("ibkr_us", "token", "synthetic-tok")
    assert mac_backend.calls == 0

    # Custom KEYCHAIN_PATH on macOS.Keyring fails open even when default login keychain is locked
    mac_backend.keychain = "/custom/unlocked.keychain-db"  # type: ignore[attr-defined]
    assert store.get_status()["available"] is True
    assert store.get_status()["state"] == "unlocked"
    mac_backend.keychain = None  # type: ignore[attr-defined]

    # No default keychain (-25307) -> unavailable
    monkeypatch.setattr(secrets_mod, "_macos_keychain_get_status", lambda: (-25307, 0))
    status_no_kc = store.get_status()
    assert status_no_kc["available"] is False
    assert status_no_kc["state"] == "unavailable"

    # Fail-open on unknown OSStatus or missing symbol (None) -> never breaks macOS
    for probe_result in [(0, 0x7), (-50, 0), None]:
        monkeypatch.setattr(secrets_mod, "_macos_keychain_get_status", lambda r=probe_result: r)
        assert store.get_status()["available"] is True
        assert store.get_status()["state"] == "unlocked"

    store.set_secret("ibkr_us", "token", "mac-tok")
    assert store.get_secret("ibkr_us", "token") == "mac-tok"
    assert mac_backend.calls > 0

    # Direct _single_backend_set_password / _delete_password translation for -25308 (__cause__ & __context__ only)
    cause_only = RuntimeError(-25308, "interaction not allowed")
    wrapped_cause = KeyringError("opaque wrapper message")
    wrapped_cause.__cause__ = cause_only
    mac_backend.raise_on_call = wrapped_cause
    with pytest.raises(KeyringLocked, match="-25308"):
        secrets_mod._single_backend_set_password(mac_backend, "fp-test", "ibkr_us:token", "mac-tok-2")
    with pytest.raises(KeyringLocked, match="-25308"):
        secrets_mod._single_backend_delete_password(mac_backend, "fp-test", "ibkr_us:token")

    ctx_only = KeyringError("outer")
    ctx_only.__context__ = RuntimeError(-25308)
    assert secrets_mod._is_macos_interaction_not_allowed(ctx_only) is True
    # Anchored regex must NOT misclassify -253080 as -25308
    assert secrets_mod._is_macos_interaction_not_allowed(KeyringError("unrelated code -253080")) is False
    # Cycle-safe check
    cyc_a = RuntimeError("a")
    cyc_b = RuntimeError("b")
    cyc_a.__cause__ = cyc_b
    cyc_b.__cause__ = cyc_a
    assert secrets_mod._is_macos_interaction_not_allowed(cyc_a) is False

    # macOS KeychainDenied (-128) wrapped inside PasswordDeleteError MUST raise KeyringLocked (not swallowed!)
    class KeychainDenied(Exception):
        pass

    denied_del = PasswordDeleteError("Can't delete password from keychain: (-128, 'User canceled')")
    denied_del.__cause__ = KeychainDenied(-128, "User canceled")
    mac_backend.raise_on_call = denied_del
    with pytest.raises(KeyringLocked, match="-128"):
        secrets_mod._single_backend_delete_password(mac_backend, "fp-test", "ibkr_us:token")
    # Also verify through KeyringSecretStore.delete_secret() (must NOT be swallowed by PasswordDeleteError handler!)
    mac_backend.raise_on_call = None
    orig_mac_del = mac_backend.delete_password
    mac_backend.delete_password = lambda _s, _u: (_ for _ in ()).throw(denied_del)  # type: ignore[method-assign]
    with pytest.raises(KeyringLocked, match="-128"):
        store.delete_secret("ibkr_us", "token")
    mac_backend.delete_password = orig_mac_del  # type: ignore[method-assign]
    store.delete_secret("ibkr_us", "token")
    assert store.get_secret("ibkr_us", "token") is None


# ── 5. Windows, Fail, Null, Memory & Minimal Test Double Parity ──────────────


def test_windows_fail_null_memory_and_minimal_secret_store_status() -> None:
    win_store = KeyringSecretStore(service_name="fp-test", backend=_FakeWinVaultKeyring())
    win_status = win_store.get_status()
    assert win_status["available"] is True
    assert win_status["state"] == "unlocked"
    assert win_status["backend"] == "Windows Credential Manager"
    win_store.set_secret("ibkr_us", "token", "win-tok")
    assert win_store.get_secret("ibkr_us", "token") == "win-tok"
    # Chunked >2,048-byte UTF-16LE PEM round-trip through non_blocking_read_view()
    large_pem = "SYNTHETIC_WIN_PEM_BLOCK_" * 150
    win_store.set_secret("enable_banking", "private_key_pem", large_pem)
    read_view, view_status = non_blocking_read_view(win_store)
    assert view_status["available"] is True
    assert read_view.get_secret("enable_banking", "private_key_pem") == large_pem

    fail_store = KeyringSecretStore(service_name="fp-test", backend=keyring_fail.Keyring())
    assert fail_store.get_status()["state"] == "unavailable"
    assert fail_store.get_secret("ibkr_us", "token") is None
    with pytest.raises(NoKeyringError, match="OS Keyring"):
        fail_store.set_secret("ibkr_us", "token", "win-tok")
    with pytest.raises(NoKeyringError, match="OS Keyring"):
        fail_store.delete_secret("ibkr_us", "token")

    # Direct null.Keyring MUST fail fast (never silently discard credentials)
    null_store = KeyringSecretStore(service_name="fp-test", backend=keyring_null.Keyring())
    assert null_store.get_status()["state"] == "unavailable"
    assert null_store.get_secret("ibkr_us", "token") is None
    with pytest.raises(InitError, match="PYTHON_KEYRING_BACKEND"):
        null_store.set_secret("ibkr_us", "token", "win-tok")
    with pytest.raises(InitError, match="PYTHON_KEYRING_BACKEND"):
        null_store.delete_secret("ibkr_us", "token")

    # _UnavailableSecretReadView contract & malformed get_status fallback
    locked_status = KeyringStatus(
        available=False,
        state="locked",
        backend="Test Keyring",
        reason="Locked",
        unlock_hint="Unlock then retry.",
    )
    unavail_view = _UnavailableSecretReadView(locked_status)
    copy_status = unavail_view.get_status()
    assert copy_status == locked_status
    copy_status["backend"] = "Mutated"
    assert unavail_view.get_status()["backend"] == "Test Keyring"
    with pytest.raises(ValueError):
        unavail_view.get_secret("bad:id", "field")
    with pytest.raises(KeyringLocked):
        unavail_view.set_secret("ibkr_us", "token", "val")
    with pytest.raises(KeyringLocked):
        unavail_view.delete_secret("ibkr_us", "token")

    class _MalformedStatusStore:
        def get_status(self) -> Any:
            return {"bad": True}

        def set_secret(self, connector_id: str, field: str, value: str) -> None:
            pass

        def get_secret(self, connector_id: str, field: str) -> str | None:
            return None

        def delete_secret(self, connector_id: str, field: str) -> None:
            pass

        def has_secret(self, connector_id: str, field: str) -> bool:
            return False

    assert get_secret_store_status(_MalformedStatusStore())["available"] is True

    mem = MemorySecretStore()
    mem_status = mem.get_status()
    assert mem_status == KeyringStatus(
        available=True,
        state="in_memory",
        backend="MemorySecretStore",
        reason=None,
        unlock_hint=None,
    )

    class _MinimalStore:
        def set_secret(self, connector_id: str, field: str, value: str) -> None:
            pass

        def get_secret(self, connector_id: str, field: str) -> str | None:
            return None

        def delete_secret(self, connector_id: str, field: str) -> None:
            pass

        def has_secret(self, connector_id: str, field: str) -> bool:
            return False

    minimal_status = get_secret_store_status(_MinimalStore())
    assert minimal_status["available"] is True
    assert minimal_status["state"] == "unlocked"


# ── 6. End-to-End MCP Tools, Sync, Auth, Backup & Runtime Tests ──────────────


class _FakeOkMarketDataConnector:
    connector_type = "market_data"
    uses_live_network = False

    async def check_health(self, institution: dict[str, Any]) -> Any:
        raise NotImplementedError

    async def sync(self, institution: dict[str, Any], repo: Any, force: bool = False, **_kwargs: Any) -> SyncResult:
        return SyncResult(institution_id=institution["id"], status="ok")


def _tool_fn(mcp: Any, name: str) -> Any:
    tool = asyncio.run(mcp.get_tool(name))
    assert tool is not None, f"Tool '{name}' not registered"
    return tool.fn


def test_locked_keyring_dashboard_connections_sync_auth_and_backup_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coll = _FakeSSCollection(locked=True)
    fake_ss = _FakeSecretStorageModule(default_collection=coll)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    locked_store = KeyringSecretStore(
        service_name="fp-test",
        backend=_KeyringModuleWrapper(_FakeSecretServiceKeyring()),
    )
    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=locked_store,
        connector_overrides=[_FakeOkMarketDataConnector()],
    )

    # Seed several credential-backed institutions in SQLite
    runtime.repo.upsert_institution(
        {
            "id": "ibkr_us",
            "name": "IBKR US",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({"query_id": "123456"}),
        }
    )
    runtime.repo.upsert_institution(
        {
            "id": "openbank_es",
            "name": "Openbank ES",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({"aspsp_name": "Openbank", "aspsp_country": "ES"}),
        }
    )
    runtime.repo.upsert_institution(
        {
            "id": "chase_us",
            "name": "Chase US",
            "connector_type": "plaid",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({"environment": "production"}),
        }
    )
    runtime.repo.upsert_institution(
        {
            "id": "robinhood_us",
            "name": "Robinhood US",
            "connector_type": "robinhood_mcp",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({}),
        }
    )
    runtime.repo.upsert_institution(
        {
            "id": "manual_cash",
            "name": "Manual Cash",
            "connector_type": "manual",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({}),
        }
    )
    runtime.repo.upsert_institution(
        {
            "id": "portal_us",
            "name": "Browser Portal",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({}),
        }
    )

    # 1. open_financial_dashboard returns immediately, probes SecretService EXACTLY ONCE, and notes locked state
    fake_ss.buses.clear()
    open_dash = _tool_fn(mcp, "open_financial_dashboard")
    dash_res = open_dash()
    assert len(fake_ss.buses) == 1, f"Expected 1 non-blocking probe per payload, got {len(fake_ss.buses)}"
    assert dash_res.structured_content is not None
    conns = dash_res.structured_content["connections"]
    assert conns["keyring_status"]["available"] is False
    assert conns["keyring_status"]["state"] == "locked"
    assert "Re-check Keyring" not in (conns["keyring_status"]["unlock_hint"] or "")
    assert conns["shared_enable_banking"]["ready"] is False
    assert conns["shared_plaid"]["ready"] is False
    by_id = {i["id"]: i for i in conns["institutions"]}
    assert by_id["market_data_global"]["has_credentials"] is True
    assert by_id["manual_cash"]["has_credentials"] is True
    assert by_id["portal_us"]["has_credentials"] is True
    assert by_id["ibkr_us"]["has_credentials"] is False
    assert by_id["openbank_es"]["has_credentials"] is False
    assert by_id["chase_us"]["has_credentials"] is False
    summary_text = dash_res.content[0].text
    assert "OS Keyring" in summary_text
    assert "locked" in summary_text
    assert "Demo Mode" in summary_text
    assert "seahorse" in summary_text
    assert "Re-check Keyring" not in summary_text

    # 2. app_get_dashboard_state(tab="connections") probes SecretService EXACTLY ONCE (including checklist)
    fake_ss.buses.clear()
    app_state = _tool_fn(mcp, "app_get_dashboard_state")
    conn_state = app_state(tab="connections")
    assert len(fake_ss.buses) == 1
    assert conn_state["connections"]["keyring_status"]["state"] == "locked"
    assert len(conn_state["connections"]["credential_setup_checklist"]) >= 1

    # Direct build_credential_setup_checklist with raw locked store also probes EXACTLY ONCE
    fake_ss.buses.clear()
    direct_checklist = build_credential_setup_checklist(runtime.repo.list_institutions(), [], locked_store)
    assert len(fake_ss.buses) == 1
    assert len(direct_checklist) >= 1

    # 3. app_store_credential fails fast with KeyringLocked + unlock hint
    store_cred = _tool_fn(mcp, "app_store_credential")
    with pytest.raises(KeyringLocked, match="seahorse"):
        store_cred(connector_id="ibkr_us", field="token", value="synthetic-token")

    # 4. sync_sources: caches keyring probe across 3 secret-backed institutions while market_data_global succeeds
    fake_ss.buses.clear()
    sync_fn = _tool_fn(mcp, "sync_sources")
    sync_res = asyncio.run(
        sync_fn(
            institution_ids=["ibkr_us", "openbank_es", "chase_us", "market_data_global"],
            force=True,
            skip_vpn_check=True,
        )
    )
    assert len(fake_ss.buses) == 1
    assert sync_res["overall_status"] == "partial"
    res_by_id = {r["institution_id"]: r for r in sync_res["results"]}
    assert res_by_id["market_data_global"]["status"] == "ok"
    for locked_inst_id in ("ibkr_us", "openbank_es", "chase_us"):
        assert res_by_id[locked_inst_id]["status"] == "error"
        assert "OS Keyring" in (res_by_id[locked_inst_id]["error"] or "")
        assert "locked" in (res_by_id[locked_inst_id]["error"] or "")
    assert "requires 'token'" not in (res_by_id["ibkr_us"]["error"] or "")
    persisted_ibkr = runtime.repo.get_institution("ibkr_us")
    assert persisted_ibkr is not None
    assert persisted_ibkr["last_sync_status"] == "error"
    assert "OS Keyring" in (persisted_ibkr["last_sync_error"] or "")

    # 4b. rebuild_net_worth_history(backfill_ibkr_flex=True) fails fast with locked-keyring guidance
    rebuild_nw = _tool_fn(mcp, "rebuild_net_worth_history")
    nw_res = asyncio.run(rebuild_nw(backfill_ibkr_flex=True, skip_vpn_check=True))
    assert any("OS Keyring" in w and "locked" in w for w in nw_res.get("warnings", []))
    assert all(r["status"] == "error" for r in nw_res.get("ibkr_backfill", []))

    # 5. ALL auth flow entrypoints surface locked-keyring error instead of "missing credentials" or burning codes
    runtime.store_pending_plaid_auth(
        "chase_us",
        link_token="link-production-synthetic",
        environment="production",
        api_base="https://production.plaid.com",
        update_mode=False,
        country_codes=["US"],
        demo=False,
    )
    for tool_name, kwargs in [
        ("app_enable_banking_list_aspsps", {"country": "ES", "institution_id": "openbank_es"}),
        (
            "app_enable_banking_start_auth",
            {"institution_id": "openbank_es", "aspsp_name": "Openbank", "aspsp_country": "ES"},
        ),
        ("app_enable_banking_complete_auth", {"institution_id": "openbank_es", "callback_url_or_code": "code123"}),
        ("app_robinhood_start_auth", {"institution_id": "robinhood_us"}),
        (
            "app_robinhood_complete_auth",
            {"institution_id": "robinhood_us", "callback_url": "http://localhost:8766/callback?code=x&state=y"},
        ),
        ("app_plaid_start_link", {"institution_id": "chase_us"}),
        (
            "app_plaid_complete_link",
            {"institution_id": "chase_us", "public_token": "public-production-1234567890abcdef"},
        ),
        ("app_plaid_complete_link", {"institution_id": "chase_us"}),
    ]:
        fake_ss.buses.clear()
        fn = _tool_fn(mcp, tool_name)
        with pytest.raises(ValueError, match="OS Keyring.*locked"):
            asyncio.run(fn(**kwargs))
        assert len(fake_ss.buses) == 1, f"{tool_name} should probe keyring once, got {len(fake_ss.buses)}"

    # 5b. app_delete_institution refuses deleting credential-bearing institutions while keyring is locked
    # (preventing orphaned session_id/credentials from being silently inherited on slug re-creation)
    runtime.repo.upsert_institution(
        {
            "id": "temp_del_us",
            "name": "Temp Delete",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({}),
        }
    )
    del_inst = _tool_fn(mcp, "app_delete_institution")
    for del_creds in (True, False):
        fake_ss.buses.clear()
        with pytest.raises(ValueError, match="OS Keyring.*locked"):
            del_inst(institution_id="temp_del_us", delete_credentials=del_creds)
        assert len(fake_ss.buses) == 1
        assert runtime.repo.get_institution("temp_del_us") is not None

    # Credential-free institutions (e.g. manual) CAN still be deleted while locked when delete_credentials=False
    # (with 0 keyring probes), but refuse when delete_credentials=True.
    runtime.repo.upsert_institution(
        {
            "id": "temp_manual_us",
            "name": "Temp Manual",
            "connector_type": "manual",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({}),
        }
    )
    fake_ss.buses.clear()
    with pytest.raises(ValueError, match="OS Keyring.*locked"):
        del_inst(institution_id="temp_manual_us", delete_credentials=True)
    assert len(fake_ss.buses) == 1
    assert runtime.repo.get_institution("temp_manual_us") is not None

    fake_ss.buses.clear()
    del_manual = del_inst(institution_id="temp_manual_us", delete_credentials=False)
    assert del_manual["status"] == "deleted"
    assert del_manual["session_cleared"] is False
    assert del_manual["credentials_deleted"] is False
    assert del_manual["warnings"] == []
    assert len(fake_ss.buses) == 0
    assert runtime.repo.get_institution("temp_manual_us") is None

    # Anti-tautology: credential-free connector using a RESERVED_SHARED_CREDENTIAL_SLUGS id MUST still refuse
    # deletion while locked even with delete_credentials=False!
    runtime.repo.upsert_institution(
        {
            "id": "gdrive_oauth",
            "name": "Reserved Drive OAuth Row",
            "connector_type": "manual",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({}),
        }
    )
    fake_ss.buses.clear()
    with pytest.raises(ValueError, match="OS Keyring.*locked"):
        del_inst(institution_id="gdrive_oauth", delete_credentials=False)
    assert len(fake_ss.buses) == 1
    assert runtime.repo.get_institution("gdrive_oauth") is not None

    # Deleting a non-existent institution while locked emits 0 warnings and performs 0 keyring probes
    fake_ss.buses.clear()
    del_missing = del_inst(institution_id="does_not_exist_us", delete_credentials=True)
    assert del_missing["status"] == "not_found"
    assert del_missing["warnings"] == []
    assert len(fake_ss.buses) == 0

    # Mid-delete InitError on session_id or subsequent credential field refuses DB deletion & short-circuits
    runtime.repo.upsert_institution(
        {
            "id": "temp_initerr_us",
            "name": "Temp InitErr",
            "connector_type": "plaid",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({}),
        }
    )
    coll.locked = False
    orig_del_sec = locked_store.delete_secret
    del_calls: list[str] = []

    def _init_err_on_del(cid: str, fld: str) -> None:
        del_calls.append(fld)
        raise InitError("D-Bus daemon exited mid-delete")

    monkeypatch.setattr(locked_store, "delete_secret", _init_err_on_del)
    with pytest.raises(ValueError, match="D-Bus daemon exited mid-delete"):
        del_inst(institution_id="temp_initerr_us", delete_credentials=True)
    assert del_calls == ["session_id"]
    assert runtime.repo.get_institution("temp_initerr_us") is not None

    # Also verify mid-delete lock AFTER session_id succeeds (on a later credential field) still aborts DB delete
    del_calls.clear()

    def _locked_on_second_field(cid: str, fld: str) -> None:
        del_calls.append(fld)
        if fld != "session_id":
            raise KeyringLocked("Keyring re-locked mid-delete")

    monkeypatch.setattr(locked_store, "delete_secret", _locked_on_second_field)
    with pytest.raises(ValueError, match="Keyring re-locked mid-delete"):
        del_inst(institution_id="temp_initerr_us", delete_credentials=True)
    assert len(del_calls) == 2
    assert del_calls[0] == "session_id"
    assert runtime.repo.get_institution("temp_initerr_us") is not None

    # Generic non-keyring Exception mid-delete aborts DB deletion and logs only exception class (never raw message)
    def _generic_err_on_session(cid: str, fld: str) -> None:
        raise RuntimeError("sensitive-token-should-not-leak")

    monkeypatch.setattr(locked_store, "delete_secret", _generic_err_on_session)
    with pytest.raises(ValueError) as exc_sess:
        del_inst(institution_id="temp_initerr_us", delete_credentials=False)
    assert "RuntimeError" in str(exc_sess.value)
    assert "sensitive-token-should-not-leak" not in str(exc_sess.value)
    assert runtime.repo.get_institution("temp_initerr_us") is not None

    def _generic_err_on_second_field(cid: str, fld: str) -> None:
        if fld != "session_id":
            raise RuntimeError("sensitive-second-field-token")

    monkeypatch.setattr(locked_store, "delete_secret", _generic_err_on_second_field)
    with pytest.raises(ValueError) as exc_field:
        del_inst(institution_id="temp_initerr_us", delete_credentials=True)
    assert "RuntimeError" in str(exc_field.value)
    assert "sensitive-second-field-token" not in str(exc_field.value)
    assert runtime.repo.get_institution("temp_initerr_us") is not None

    # Clean up temporary institutions while unlocked
    monkeypatch.setattr(locked_store, "delete_secret", orig_del_sec)
    assert del_inst(institution_id="temp_del_us", delete_credentials=True)["status"] == "deleted"
    assert del_inst(institution_id="temp_initerr_us", delete_credentials=True)["status"] == "deleted"
    assert del_inst(institution_id="gdrive_oauth", delete_credentials=False)["status"] == "deleted"
    coll.locked = True

    # 6. Encrypted backup export fails fast with locked-keyring guidance (single probe, not "No stored credentials")
    fake_ss.buses.clear()
    with pytest.raises(ValueError, match="OS Keyring.*locked"):
        create_backup_archive(
            repo=runtime.repo,
            profile=runtime.profile,
            source_secrets=locked_store,
            backups_dir=runtime.backups_dir,
            data_mode="live",
            scope="connections_config",
            include_encrypted_credentials=True,
            passphrase="synthetic-passphrase-1234",
        )
    assert len(fake_ss.buses) == 1

    # 7. Unlock keyring -> open_financial_dashboard omits locked notice; create full encrypted backup -> re-lock
    coll.locked = False
    unlocked_dash = open_dash()
    assert "Notice: OS Keyring" not in unlocked_dash.content[0].text
    locked_store.set_secret("ibkr_us", "token", "synthetic-ibkr-token")
    exported_full = create_backup_archive(
        repo=runtime.repo,
        profile=runtime.profile,
        source_secrets=locked_store,
        backups_dir=runtime.backups_dir,
        data_mode="live",
        scope="full",
        include_encrypted_credentials=True,
        passphrase="synthetic-passphrase-1234",
    )
    assert exported_full["has_encrypted_credentials"] is True

    coll.locked = True
    with pytest.raises(RuntimeError, match="OS Keyring.*locked"):
        import_backup_source(
            target_repo=runtime.repo,
            current_profile=runtime.profile,
            replace_profile_fn=runtime.replace_active_profile,
            target_secrets=locked_store,
            backups_dir=runtime.backups_dir,
            imports_dir=runtime.imports_dir,
            active_data_mode="live",
            ensure_default_global_fn=runtime.ensure_default_global_sources,
            backup_path=exported_full["backup_path"],
            import_mode="connections_only",
            passphrase="synthetic-passphrase-1234",
            credentials_only=True,
        )

    # Full import with locked keyring still succeeds on DB/config, imports 0 credentials, and emits clear warning
    imp_res = import_backup_source(
        target_repo=runtime.repo,
        current_profile=runtime.profile,
        replace_profile_fn=runtime.replace_active_profile,
        target_secrets=locked_store,
        backups_dir=runtime.backups_dir,
        imports_dir=runtime.imports_dir,
        active_data_mode="live",
        ensure_default_global_fn=runtime.ensure_default_global_sources,
        backup_path=exported_full["backup_path"],
        import_mode="full",
        passphrase="synthetic-passphrase-1234",
        credentials_only=False,
    )
    assert imp_res["status"] == "imported"
    assert imp_res["credentials_imported"] == 0
    assert any("OS Keyring" in w and "locked" in w for w in imp_res["warnings"])
    assert coll.unlock_calls == 0


def test_runtime_init_defers_legacy_eb_session_migration_when_keyring_locked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 0 legacy candidates -> 0 keyring probes at startup
    coll = _FakeSSCollection(locked=True)
    fake_ss = _FakeSecretStorageModule(default_collection=coll)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    empty_dir = tmp_path / "no_legacy"
    locked_store_empty = KeyringSecretStore(
        service_name="fp-test",
        backend=_KeyringModuleWrapper(_FakeSecretServiceKeyring()),
    )
    rt_empty = AppRuntime(data_dir=empty_dir, demo=False, secret_store=locked_store_empty)
    assert rt_empty._live_sessions_migrated is True
    assert len(fake_ss.buses) == 0

    # Pre-seed SQLite with TWO legacy Enable Banking config.session_id rows before booting AppRuntime
    live_dir = tmp_path / "with_legacy"
    seed_rt = AppRuntime(data_dir=live_dir, demo=False, secret_store=MemorySecretStore())
    for slug, sess_val in [("legacy_eb_1", "legacy-session-1"), ("legacy_eb_2", "legacy-session-2")]:
        seed_rt.live_repo.upsert_institution(
            {
                "id": slug,
                "name": f"Legacy {slug}",
                "connector_type": "enable_banking",
                "country_group": "ES",
                "require_vpn_match": False,
                "enabled": True,
                "sync_cadence_hours": 24,
                "config_json": json.dumps({"session_id": sess_val}),
            }
        )

    fake_ss.buses.clear()
    locked_store = KeyringSecretStore(
        service_name="fp-test",
        backend=_KeyringModuleWrapper(_FakeSecretServiceKeyring()),
    )

    # Boots cleanly with EXACTLY 1 keyring probe and preserves both legacy session_ids in config_json
    rt = AppRuntime(data_dir=live_dir, demo=False, secret_store=locked_store)
    assert len(fake_ss.buses) == 1
    assert rt._live_sessions_migrated is False
    for slug, sess_val in [("legacy_eb_1", "legacy-session-1"), ("legacy_eb_2", "legacy-session-2")]:
        inst = rt.live_repo.get_institution(slug)
        assert inst is not None
        assert (inst.get("config") or {}).get("session_id") == sess_val

    # activate_live_mode() while still locked keeps migration deferred
    rt.activate_live_mode()
    assert rt._live_sessions_migrated is False

    # Unlocking and calling get_connections_status on the SAME runtime completes migration automatically
    # without requiring a Demo -> Live toggle or server restart
    live_dir_2 = tmp_path / "with_legacy_same_server"
    seed_rt2 = AppRuntime(data_dir=live_dir_2, demo=False, secret_store=MemorySecretStore())
    seed_rt2.live_repo.upsert_institution(
        {
            "id": "legacy_eb_conn",
            "name": "Legacy Conn",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({"session_id": "legacy-session-conn"}),
        }
    )
    mcp_locked, rt_locked = create_server(data_dir=live_dir_2, demo=False, secret_store=locked_store)
    assert rt_locked._live_sessions_migrated is False
    coll.locked = False
    get_conns = _tool_fn(mcp_locked, "get_connections_status")
    conns_after = get_conns()
    assert conns_after["keyring_status"]["state"] == "unlocked"
    assert rt_locked._live_sessions_migrated is True
    assert locked_store.get_secret("legacy_eb_conn", "session_id") == "legacy-session-conn"
    inst_conn_after = rt_locked.live_repo.get_institution("legacy_eb_conn")
    assert inst_conn_after is not None
    assert "session_id" not in (inst_conn_after.get("config") or {})

    # Also verify sync_sources on a locked-booted runtime triggers deferred migration cleanly once unlocked
    coll.locked = True
    live_dir_3 = tmp_path / "with_legacy_sync"
    seed_rt3 = AppRuntime(data_dir=live_dir_3, demo=False, secret_store=MemorySecretStore())
    seed_rt3.live_repo.upsert_institution(
        {
            "id": "legacy_eb_sync",
            "name": "Legacy Sync",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({"session_id": "legacy-session-sync"}),
        }
    )
    mcp_sync, rt_sync = create_server(
        data_dir=live_dir_3,
        demo=False,
        secret_store=locked_store,
        connector_overrides=[_FakeOkMarketDataConnector()],
    )
    assert rt_sync._live_sessions_migrated is False
    coll.locked = False
    sync_fn = _tool_fn(mcp_sync, "sync_sources")
    asyncio.run(sync_fn(institution_ids=["market_data_global"], force=True, skip_vpn_check=True))
    assert rt_sync._live_sessions_migrated is True
    assert locked_store.get_secret("legacy_eb_sync", "session_id") == "legacy-session-sync"
    inst_sync_after = rt_sync.live_repo.get_institution("legacy_eb_sync")
    assert inst_sync_after is not None
    assert "session_id" not in (inst_sync_after.get("config") or {})

    # Verify original rt completes migration for legacy_eb_1 & legacy_eb_2 as well
    assert rt.retry_pending_live_session_migration(keyring_available=True) is True
    assert rt._live_sessions_migrated is True
    assert rt.retry_pending_live_session_migration(keyring_available=True) is False  # idempotent fast-path
    for slug, sess_val in [
        ("legacy_eb_1", "legacy-session-1"),
        ("legacy_eb_2", "legacy-session-2"),
    ]:
        assert locked_store.get_secret(slug, "session_id") == sess_val
        inst_after = rt.live_repo.get_institution(slug)
        assert inst_after is not None
        assert "session_id" not in (inst_after.get("config") or {})
    assert coll.unlock_calls == 0


def test_mid_operation_keyring_lock_in_backup_export_import_and_plaid_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from financial_planner.connectors.plaid import PlaidConnector

    coll = _FakeSSCollection(locked=False)
    fake_ss = _FakeSecretStorageModule(default_collection=coll)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)
    store = KeyringSecretStore(
        service_name="fp-test",
        backend=_KeyringModuleWrapper(_FakeSecretServiceKeyring()),
    )
    rt = AppRuntime(data_dir=tmp_path, demo=False, secret_store=store)
    rt.live_repo.upsert_institution(
        {
            "id": "ibkr_us",
            "name": "IBKR US",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({"query_id": "123456"}),
        }
    )
    rt.live_repo.upsert_institution(
        {
            "id": "simplefin_us",
            "name": "SimpleFIN US",
            "connector_type": "simplefin",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({}),
        }
    )
    store.set_secret("ibkr_us", "token", "synthetic-ibkr-token")
    store.set_secret("simplefin_us", "access_url", "https://u:p@bridge.example.invalid/simplefin")

    # 1. Export valid encrypted backup while unlocked
    exported = create_backup_archive(
        repo=rt.live_repo,
        profile=rt.live_profile,
        source_secrets=store,
        backups_dir=rt.backups_dir,
        data_mode="live",
        scope="connections_config",
        include_encrypted_credentials=True,
        passphrase="synthetic-passphrase-1234",
    )

    # 2. Mid-export lock AFTER credential #1 succeeds MUST abort (never silently write partial credentials.enc)
    orig_get = store.get_secret
    seen_export_reads: list[str] = []

    def _lock_after_first_export_read(cid: str, fld: str, *, raise_on_locked: bool = False) -> str | None:
        if raise_on_locked:
            seen_export_reads.append(f"{cid}:{fld}")
            if len(seen_export_reads) >= 2:
                coll.locked = True
        return orig_get(cid, fld, raise_on_locked=raise_on_locked)

    monkeypatch.setattr(store, "get_secret", _lock_after_first_export_read)
    coll.locked = False
    with pytest.raises(ValueError, match="OS Keyring.*locked|locked"):
        create_backup_archive(
            repo=rt.live_repo,
            profile=rt.live_profile,
            source_secrets=store,
            backups_dir=rt.backups_dir,
            data_mode="live",
            scope="connections_config",
            include_encrypted_credentials=True,
            passphrase="synthetic-passphrase-1234",
        )
    monkeypatch.setattr(store, "get_secret", orig_get)

    # 2b. Per-item locked SecretService entry inside an UNLOCKED collection MUST also abort encrypted export
    coll.locked = False
    for item in coll.items:
        if item.attributes.get("username") == "simplefin_us:access_url":
            item._locked = True
    with pytest.raises(ValueError, match="entry is locked"):
        create_backup_archive(
            repo=rt.live_repo,
            profile=rt.live_profile,
            source_secrets=store,
            backups_dir=rt.backups_dir,
            data_mode="live",
            scope="connections_config",
            include_encrypted_credentials=True,
            passphrase="synthetic-passphrase-1234",
        )
    for item in coll.items:
        item._locked = False

    # 3. Mid-loop KeyringLocked during full/connections_only import refreshes post-import keyring_status to locked
    coll.locked = False
    orig_set = store.set_secret

    def _lock_on_set(cid: str, fld: str, val: str) -> None:
        coll.locked = True
        orig_set(cid, fld, val)

    monkeypatch.setattr(store, "set_secret", _lock_on_set)
    imp_res = import_backup_source(
        target_repo=rt.live_repo,
        current_profile=rt.live_profile,
        replace_profile_fn=rt.replace_active_profile,
        target_secrets=store,
        backups_dir=rt.backups_dir,
        imports_dir=rt.imports_dir,
        active_data_mode="live",
        ensure_default_global_fn=rt.ensure_default_global_sources,
        backup_path=exported["backup_path"],
        import_mode="connections_only",
        passphrase="synthetic-passphrase-1234",
        overwrite_existing_credentials=True,
        credentials_only=False,
    )
    assert imp_res["status"] == "imported"
    assert imp_res["keyring_status"]["state"] == "locked"
    assert any("seahorse" in w for w in imp_res["warnings"])

    # 4. Mid-loop KeyringLocked during credentials_only import preserves unlock hint in RuntimeError
    coll.locked = False
    with pytest.raises(RuntimeError, match="seahorse"):
        import_backup_source(
            target_repo=rt.live_repo,
            current_profile=rt.live_profile,
            replace_profile_fn=rt.replace_active_profile,
            target_secrets=store,
            backups_dir=rt.backups_dir,
            imports_dir=rt.imports_dir,
            active_data_mode="live",
            ensure_default_global_fn=rt.ensure_default_global_sources,
            backup_path=exported["backup_path"],
            import_mode="connections_only",
            passphrase="synthetic-passphrase-1234",
            overwrite_existing_credentials=True,
            credentials_only=True,
        )
    monkeypatch.setattr(store, "set_secret", orig_set)

    # 5. PlaidConnector mid-sync keyring lock surfaces actionable OS Keyring error instead of generic relink error
    coll.locked = False
    rt.live_repo.upsert_institution(
        {
            "id": "plaid_midlock",
            "name": "Plaid Midlock",
            "connector_type": "plaid",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({"environment": "sandbox", "plaid_item_id": "item_1"}),
        }
    )
    store.set_secret("plaid", "client_id", "0123456789abcdef01234567")
    store.set_secret("plaid", "sandbox_secret", "0123456789abcdef0123456789abcd")
    store.set_secret("plaid_midlock", "access_token", "access-sandbox-11111111-2222-3333-4444-555555555555")

    def _plaid_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/accounts/get"):
            return httpx.Response(
                200,
                json={
                    "accounts": [
                        {
                            "account_id": "acc_1",
                            "name": "Checking",
                            "type": "depository",
                            "subtype": "checking",
                            "balances": {"current": 100.0, "iso_currency_code": "USD"},
                        }
                    ],
                    "item": {"item_id": "item_1"},
                },
            )
        if request.url.path.endswith("/transactions/sync"):
            # Lock the keyring right before commit!
            coll.locked = True
            return httpx.Response(
                200,
                json={"added": [], "modified": [], "removed": [], "next_cursor": "cur_1", "has_more": False},
            )
        return httpx.Response(400, json={"error_code": "PRODUCTS_NOT_SUPPORTED"})

    conn = PlaidConnector(store, http_transport=httpx.MockTransport(_plaid_handler))
    plaid_inst = rt.live_repo.get_institution("plaid_midlock")
    assert plaid_inst is not None
    sync_res = asyncio.run(conn.sync(plaid_inst, rt.live_repo, force=True))
    assert sync_res.status == "error"
    assert "OS Keyring" in (sync_res.error or "")
    assert "locked" in (sync_res.error or "")
    assert "re-linked" not in (sync_res.error or "")
