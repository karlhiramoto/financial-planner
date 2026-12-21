"""Tests for non-blocking OS Keyring lock pre-checks and locked-keyring MCP/sync/backup flows."""

from __future__ import annotations

import asyncio
import json
import sys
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
from keyring.errors import InitError, KeyringError, KeyringLocked, NoKeyringError, PasswordDeleteError

import financial_planner.secrets as secrets_mod
from financial_planner.backup import create_backup_archive, import_backup_source
from financial_planner.connectors.base import SyncResult
from financial_planner.main import create_server
from financial_planner.runtime import AppRuntime
from financial_planner.secrets import (
    KeyringSecretStore,
    KeyringStatus,
    MemorySecretStore,
    get_secret_store_status,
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
    with pytest.raises(KeyringLocked, match="entry is locked"):
        store.set_secret("ibkr_us", "token", "new-val")
    with pytest.raises(KeyringLocked, match="entry is locked"):
        store.delete_secret("ibkr_us", "token")
    assert locked_item.unlock_calls == 0

    # TOCTOU LockedException mid-read / mid-write is translated to KeyringLocked and closes bus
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
    assert store.get_secret("ibkr_us", "toctou") is None
    coll.raise_locked_on_write = True
    with pytest.raises(KeyringLocked):
        store.set_secret("ibkr_us", "fresh", "val")
    assert all(b.closed for b in fake_ss.buses)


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


# ── 2. Linux KDE KWallet Tests ───────────────────────────────────────────────


def test_kwallet_closed_fails_fast_without_open_prompt_and_open_works(monkeypatch: pytest.MonkeyPatch) -> None:
    wallet_state = {"open": False, "wallet_name": "kdewallet"}

    class _FakeKWalletIface:
        def networkWallet(self) -> str:  # noqa: N802
            return wallet_state["wallet_name"]

        def isOpen(self, wallet_or_handle: Any) -> bool:  # noqa: N802
            return bool(wallet_state["open"])

        def open(self, *_args: Any, **_kwargs: Any) -> int:
            raise AssertionError("KWallet.open() MUST NOT be called when wallet is closed")

    fake_dbus = SimpleNamespace(
        SessionBus=lambda: SimpleNamespace(get_object=lambda bus_name, path: (bus_name, path)),
        Interface=lambda obj, iface_name: _FakeKWalletIface(),
    )
    monkeypatch.setattr(secrets_mod, "_import_dbus", lambda: fake_dbus)

    kw_backend = _FakeKWalletKeyring()
    store = KeyringSecretStore(service_name="fp-test", backend=kw_backend)

    # Closed wallet -> locked, never invokes backend get/set/delete
    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "locked"
    assert status["backend"] == "KDE KWallet"
    assert store.get_secret("ibkr_us", "token") is None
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

    # Cache miss on primary MUST NOT hang on locked secondary SecretService
    assert store.get_secret("ibkr_us", "missing") is None
    assert locked_ss_coll.unlock_calls == 0

    # Write/read/delete operate cleanly on primary
    store.set_secret("ibkr_us", "token", "primary-tok")
    assert store.get_secret("ibkr_us", "token") == "primary-tok"
    store.delete_secret("ibkr_us", "token")
    assert store.get_secret("ibkr_us", "token") is None
    # Deleting non-existent key with locked secondary succeeds quietly
    store.delete_secret("ibkr_us", "never_existed")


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

    # Never fall back to writing onto secondary when primary is locked
    with pytest.raises(KeyringLocked):
        store.set_secret("ibkr_us", "token", "should-not-split-brain")
    assert secondary_unlocked.entries == {}
    assert store.get_secret("ibkr_us", "token") is None


def test_chainer_with_only_fail_backends_reports_unavailable() -> None:
    chainer = _FakeChainerBackend([keyring_fail.Keyring()])
    store = KeyringSecretStore(service_name="fp-test", backend=_KeyringModuleWrapper(chainer))
    status = store.get_status()
    assert status["available"] is False
    assert status["state"] == "unavailable"
    assert store.get_secret("ibkr_us", "token") is None
    with pytest.raises(NoKeyringError):
        store.set_secret("ibkr_us", "token", "synthetic-tok")


# ── 4. macOS Keychain Tests ──────────────────────────────────────────────────


def test_macos_keychain_locked_unlocked_fail_open_and_25308_translation(monkeypatch: pytest.MonkeyPatch) -> None:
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
        store.set_secret("ibkr_us", "token", "synthetic-tok")
    assert mac_backend.calls == 0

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

    # errSecInteractionNotAllowed (-25308) raised by keyring is translated to KeyringLocked
    cause = RuntimeError(-25308, "Unknown Error")
    wrapped = KeyringError("Can't store password on keychain: (-25308, 'Unknown Error')")
    wrapped.__cause__ = cause
    mac_backend.raise_on_call = wrapped
    with pytest.raises(KeyringLocked, match="-25308"):
        store.set_secret("ibkr_us", "token", "mac-tok-2")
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

    fail_store = KeyringSecretStore(service_name="fp-test", backend=keyring_fail.Keyring())
    assert fail_store.get_status()["state"] == "unavailable"
    assert fail_store.get_secret("ibkr_us", "token") is None

    null_store = KeyringSecretStore(service_name="fp-test", backend=keyring_null.Keyring())
    assert null_store.get_status()["state"] == "unavailable"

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

    # 1. open_financial_dashboard returns immediately, probes SecretService EXACTLY ONCE, and notes locked state
    fake_ss.buses.clear()
    open_dash = _tool_fn(mcp, "open_financial_dashboard")
    dash_res = open_dash()
    assert len(fake_ss.buses) == 1, f"Expected 1 non-blocking probe per payload, got {len(fake_ss.buses)}"
    assert dash_res.structured_content is not None
    conns = dash_res.structured_content["connections"]
    assert conns["keyring_status"]["available"] is False
    assert conns["keyring_status"]["state"] == "locked"
    by_id = {i["id"]: i for i in conns["institutions"]}
    assert by_id["market_data_global"]["has_credentials"] is True
    assert by_id["ibkr_us"]["has_credentials"] is False
    summary_text = dash_res.content[0].text
    assert "OS Keyring" in summary_text
    assert "locked" in summary_text
    assert "Demo Mode" in summary_text

    # 2. app_get_dashboard_state(tab="connections") also probes SecretService EXACTLY ONCE (including checklist!)
    fake_ss.buses.clear()
    app_state = _tool_fn(mcp, "app_get_dashboard_state")
    conn_state = app_state(tab="connections")
    assert len(fake_ss.buses) == 1
    assert conn_state["connections"]["keyring_status"]["state"] == "locked"
    assert len(conn_state["connections"]["credential_setup_checklist"]) >= 1

    # 3. app_store_credential fails fast with KeyringLocked + unlock hint
    store_cred = _tool_fn(mcp, "app_store_credential")
    with pytest.raises(KeyringLocked, match="seahorse"):
        store_cred(connector_id="ibkr_us", field="token", value="synthetic-token")

    # 4. sync_sources: market_data_global succeeds while ibkr_us fails fast with locked-keyring message
    sync_fn = _tool_fn(mcp, "sync_sources")
    sync_res = asyncio.run(
        sync_fn(institution_ids=["ibkr_us", "market_data_global"], force=True, skip_vpn_check=True)
    )
    res_by_id = {r["institution_id"]: r for r in sync_res["results"]}
    assert res_by_id["market_data_global"]["status"] == "ok"
    assert res_by_id["ibkr_us"]["status"] == "error"
    assert "OS Keyring" in (res_by_id["ibkr_us"]["error"] or "")
    assert "locked" in (res_by_id["ibkr_us"]["error"] or "")
    assert "requires 'token'" not in (res_by_id["ibkr_us"]["error"] or "")

    # 5. Auth flow tools surface locked-keyring error instead of "missing credentials"
    eb_list = _tool_fn(mcp, "app_enable_banking_list_aspsps")
    with pytest.raises(ValueError, match="OS Keyring.*locked"):
        asyncio.run(eb_list(country="ES", institution_id="openbank_es"))
    plaid_start = _tool_fn(mcp, "app_plaid_start_link")
    with pytest.raises(ValueError, match="OS Keyring.*locked"):
        asyncio.run(plaid_start(institution_id="chase_us"))

    # 6. Encrypted backup export fails fast with locked-keyring guidance (not "No stored credentials were found")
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

    # 7. Unlock keyring -> create encrypted backup -> re-lock -> credentials_only import fails fast clearly
    coll.locked = False
    locked_store.set_secret("ibkr_us", "token", "synthetic-ibkr-token")
    exported = create_backup_archive(
        repo=runtime.repo,
        profile=runtime.profile,
        source_secrets=locked_store,
        backups_dir=runtime.backups_dir,
        data_mode="live",
        scope="connections_config",
        include_encrypted_credentials=True,
        passphrase="synthetic-passphrase-1234",
    )
    assert exported["has_encrypted_credentials"] is True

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
            backup_path=exported["backup_path"],
            import_mode="connections_only",
            passphrase="synthetic-passphrase-1234",
            credentials_only=True,
        )

    # Full/connections_only import with locked keyring still succeeds on DB/config and emits a clear warning
    imp_res = import_backup_source(
        target_repo=runtime.repo,
        current_profile=runtime.profile,
        replace_profile_fn=runtime.replace_active_profile,
        target_secrets=locked_store,
        backups_dir=runtime.backups_dir,
        imports_dir=runtime.imports_dir,
        active_data_mode="live",
        ensure_default_global_fn=runtime.ensure_default_global_sources,
        backup_path=exported["backup_path"],
        import_mode="connections_only",
        passphrase="synthetic-passphrase-1234",
        credentials_only=False,
    )
    assert imp_res["status"] == "imported"
    assert any("OS Keyring" in w and "locked" in w for w in imp_res["warnings"])
    assert coll.unlock_calls == 0


def test_runtime_init_defers_legacy_eb_session_migration_when_keyring_locked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pre-seed SQLite with a legacy Enable Banking config.session_id before booting AppRuntime
    seed_rt = AppRuntime(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    seed_rt.live_repo.upsert_institution(
        {
            "id": "legacy_eb_es",
            "name": "Legacy EB",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "enabled": True,
            "sync_cadence_hours": 24,
            "config_json": json.dumps({"session_id": "legacy-session-abc"}),
        }
    )

    coll = _FakeSSCollection(locked=True)
    fake_ss = _FakeSecretStorageModule(default_collection=coll)
    monkeypatch.setattr(secrets_mod, "_import_secretstorage", lambda: fake_ss)

    locked_store = KeyringSecretStore(
        service_name="fp-test",
        backend=_KeyringModuleWrapper(_FakeSecretServiceKeyring()),
    )

    # Boots cleanly with zero hang and preserves legacy session_id in config_json
    rt = AppRuntime(data_dir=tmp_path, demo=False, secret_store=locked_store)
    inst = rt.live_repo.get_institution("legacy_eb_es")
    assert inst is not None
    assert (inst.get("config") or {}).get("session_id") == "legacy-session-abc"
    assert rt._live_sessions_migrated is False

    # Once unlocked, switching to live mode completes the deferred migration cleanly
    coll.locked = False
    rt.activate_live_mode()
    assert rt._live_sessions_migrated is True
    assert locked_store.get_secret("legacy_eb_es", "session_id") == "legacy-session-abc"
    inst_after = rt.live_repo.get_institution("legacy_eb_es")
    assert inst_after is not None
    assert "session_id" not in (inst_after.get("config") or {})
    assert coll.unlock_calls == 0
    assert sys.version_info >= (3, 12)
