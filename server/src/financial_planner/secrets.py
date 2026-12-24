"""Cross-platform OS Keyring secret management.

Supports:
- Non-blocking lock pre-checks so locked or uninitialized OS keyrings never hang
  waiting for invisible GUI password prompts (Linux SecretService / GNOME Keyring,
  KDE KWallet, ChainerBackend unwrapping, and fail-open macOS Keychain checks).
- Process-local read caching and a lock/denial cooldown circuit breaker so a single
  denied/locked OS Keyring prompt never cascades into dozens of repeated modal
  dialogs across dashboard or connection-status refreshes.
- On macOS (`darwin`), a single-entry JSON vault (`__fp_vault_v1__`) with seamless
  lazy migration of legacy per-key items so the entire plugin shares one Keychain
  ACL instead of prompting separately for every credential and chunk.
- Transparent, checksum-verified chunking for secrets whose UTF-16LE encoding
  exceeds Windows Credential Manager's 2,560-byte `CredWrite` blob cap (such as
  2048/4096-bit RSA `.pem` private keys or certificate chains).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import importlib
import json
import math
import re
import secrets as py_secrets
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Literal, Protocol, TypedDict

import keyring
from keyring.errors import (
    InitError,
    KeyringError,
    KeyringLocked,
    NoKeyringError,
    PasswordDeleteError,
    PasswordSetError,
)

SERVICE_NAME = "antigravity-financial-planner"
VAULT_KEY = "__fp_vault_v1__"
VAULT_VERSION = 1
MAX_VAULT_UTF8_BYTES = 524_288
DEFAULT_LOCK_COOLDOWN_SECONDS = 300.0
CHUNK_MANIFEST_FLAG = "__fp_chunked_v1__"
CHUNK_MANIFEST_PREFILTER = '"__fp_chunked_'
CHUNK_KEY_PREFIX = "::chunk:"
CHUNK_GEN_RE = re.compile(r"^[0-9a-f]{8}\Z")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")
# Stay safely below Windows Credential Manager's 2,560-byte UTF-16LE blob cap,
# while remaining large enough to hold the ~260-byte UTF-16LE chunk manifest.
MIN_CHUNK_UTF16_BYTES = 512
MAX_SINGLE_ENTRY_UTF16_BYTES = 2048
MAX_SECRET_UTF8_BYTES = 262_144
MAX_CHUNK_COUNT = 512

_LOCK_ERROR_MARKERS = (
    "keychain access denied",
    "keychaindenied",
    "secauthfailure",
    "security auth failure",
    "interaction not allowed",
    "keyring locked",
    "user canceled",
    "user cancelled",
)
_LOCK_OSSTATUS_RE = re.compile(r"(?<!\d)-(?:128|25293|25308)(?!\d)")
_AUTH_FAILURE_OSSTATUS_RE = re.compile(r"(?<!\d)-25293(?!\d)")
_DENIED_OSSTATUS_RE = re.compile(r"(?<!\d)-128(?!\d)")


def _is_keyring_lock_or_denied_error(exc: BaseException) -> bool:
    """Return True if `exc` indicates a locked/denied/unavailable OS Keyring."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (KeyringLocked, InitError, NoKeyringError)):
            return True
        if isinstance(cur, KeyringError):
            msg = str(cur).lower()
            if any(marker in msg for marker in _LOCK_ERROR_MARKERS) or _LOCK_OSSTATUS_RE.search(msg):
                return True
        cur = cur.__cause__ or cur.__context__
    return False


def _safe_lock_error_summary(exc: BaseException) -> str:
    """Return a concise, secret-free user-facing message explaining a keyring lock/denial."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    has_denied = False
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        msg = str(cur).lower()
        if "auth failure" in msg or "codesign" in msg or _AUTH_FAILURE_OSSTATUS_RE.search(msg):
            return (
                "macOS Keychain rejected the Python binary signature. "
                "Grant 'Always Allow' in Keychain Access or re-save credentials, then retry."
            )
        if isinstance(cur, KeyringLocked) or "denied" in msg or "cancel" in msg or _DENIED_OSSTATUS_RE.search(msg):
            has_denied = True
        cur = cur.__cause__ or cur.__context__
    if has_denied:
        return (
            "OS Keyring access was denied or locked; credential reads are paused temporarily "
            "to prevent repeated prompts. Click 'Always Allow' in Keychain Access (or unlock "
            "your keyring) and retry."
        )
    return (
        "OS Keyring is currently unavailable or locked; credential reads are paused temporarily "
        "to prevent repeated prompts."
    )


def _parse_vault_blob(raw: str) -> dict[str, str] | None:
    """Parse a `__fp_vault_v1__` JSON blob, returning `{base_key: secret}` or None if invalid."""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict) or type(parsed.get("v")) is not int or parsed.get("v") != VAULT_VERSION:
        return None
    entries = parsed.get("entries")
    if not isinstance(entries, dict):
        return None
    validated: dict[str, str] = {}
    for k, v in entries.items():
        if not isinstance(k, str) or not k or not isinstance(v, str) or not v:
            return None
        validated[k] = v
    return validated

KeyringState = Literal["unlocked", "locked", "unavailable", "in_memory"]

_LINUX_SECRETSERVICE_BACKEND_LABEL = "Linux Secret Service (GNOME Keyring)"
_LINUX_SECRETSERVICE_UNLOCK_HINT = (
    "Unlock your desktop keyring (for example via Chrome Remote Desktop or Passwords and Keys / seahorse, "
    "or run `gnome-keyring-daemon --unlock` in your desktop session), then retry."
)
_LINUX_KWALLET_BACKEND_LABEL = "KDE KWallet"
_LINUX_KWALLET_UNLOCK_HINT = (
    "Unlock your KDE KWallet (for example via KWalletManager in your desktop session), then retry."
)
_MACOS_KEYCHAIN_BACKEND_LABEL = "macOS Keychain"
_MACOS_KEYCHAIN_UNLOCK_HINT = (
    "Unlock your macOS login keychain via Keychain Access or run "
    "`security unlock-keychain login.keychain-db` in Terminal, then retry."
)
_UNAVAILABLE_KEYRING_HINT = (
    "Start or unlock your OS keyring service (GNOME Keyring / Secret Service, KDE KWallet, "
    "macOS Keychain, or Windows Credential Manager), then retry."
)

_SECRETSERVICE_DBUS_TIMEOUT_SECONDS = 3.0
_SECRETSERVICE_TIMEOUT_SEM = threading.BoundedSemaphore(2)
_KWALLET_DBUS_TIMEOUT_SECONDS = 3.0
_KWALLET_LOCK = threading.Lock()

_MACOS_KSEC_UNLOCK_STATE_STATUS = 0x1
_MACOS_ERR_SEC_USER_CANCELED = -128
_MACOS_ERR_SEC_NO_DEFAULT_KEYCHAIN = -25307
_MACOS_ERR_SEC_INTERACTION_NOT_ALLOWED = -25308
_MACOS_SECURITY_LIB_LOCK = threading.Lock()
_MACOS_SECURITY_LIB: Any = None
_MACOS_SECURITY_LIB_LOADED = False


class KeyringStatus(TypedDict):
    """Secret-free operational readiness summary for an OS Keyring or in-memory store."""

    available: bool
    state: KeyringState
    backend: str
    reason: str | None
    unlock_hint: str | None


class _KeyringBackend(Protocol):
    """Minimal protocol satisfied by `keyring` and mock backends in tests."""

    def get_password(self, service_name: str, username: str) -> str | None: ...
    def set_password(self, service_name: str, username: str, password: str) -> None: ...
    def delete_password(self, service_name: str, username: str) -> None: ...


class SecretStore(Protocol):
    """Protocol for secret storage backends."""

    def set_secret(self, connector_id: str, field: str, value: str) -> None: ...
    def get_secret(self, connector_id: str, field: str) -> str | None: ...
    def delete_secret(self, connector_id: str, field: str) -> None: ...
    def has_secret(self, connector_id: str, field: str) -> bool: ...


def get_secret_store_status(store: SecretStore) -> KeyringStatus:
    """Return a secret-free status snapshot for any `SecretStore` (including minimal test doubles)."""
    getter = getattr(store, "get_status", None)
    if callable(getter):
        status = getter()
        if isinstance(status, dict) and "available" in status and "state" in status:
            return KeyringStatus(
                available=bool(status["available"]),
                state=status["state"],
                backend=str(status.get("backend") or type(store).__name__),
                reason=str(status["reason"]) if status.get("reason") else None,
                unlock_hint=str(status["unlock_hint"]) if status.get("unlock_hint") else None,
            )
    return KeyringStatus(
        available=True,
        state="unlocked",
        backend=type(store).__name__,
        reason=None,
        unlock_hint=None,
    )


def format_keyring_unavailable_message(
    status: KeyringStatus,
    *,
    action: str = "access OS Keyring credentials",
) -> str:
    """Build a consistent, secret-free error message when the OS Keyring is locked or unavailable."""
    state_label = "locked" if status["state"] == "locked" else "unavailable"
    parts = [f"Cannot {action}: OS Keyring ({status['backend']}) is {state_label}."]
    if status.get("reason"):
        parts.append(str(status["reason"]))
    if status.get("unlock_hint"):
        parts.append(str(status["unlock_hint"]))
    return " ".join(parts)


class _UnavailableSecretReadView:
    """Zero-I/O read-only view used within a single request once OS Keyring is known locked/unavailable."""

    def __init__(self, status: KeyringStatus) -> None:
        self._status = status

    def get_status(self) -> KeyringStatus:
        return KeyringStatus(**self._status)

    def get_secret(self, connector_id: str, field: str) -> str | None:
        _secret_key(connector_id, field)
        return None

    def has_secret(self, connector_id: str, field: str) -> bool:
        _secret_key(connector_id, field)
        return False

    def set_secret(self, connector_id: str, field: str, value: str) -> None:
        _raise_for_unavailable_status(self._status)

    def delete_secret(self, connector_id: str, field: str) -> None:
        _raise_for_unavailable_status(self._status)


def non_blocking_read_view(store: SecretStore) -> tuple[SecretStore, KeyringStatus]:
    """Probe `store` once and return `(effective_read_store, status)` to avoid repeated probes in batch reads."""
    status = get_secret_store_status(store)
    if status["available"]:
        return store, status
    return _UnavailableSecretReadView(status), status


def get_secret_strict(store: SecretStore, connector_id: str, field: str) -> str | None:
    """Read a secret while propagating `KeyringLocked`/`InitError`/`NoKeyringError` instead of failing closed.

    Used by encrypted backup export so a per-item or transient keyring lock aborts cleanly instead of
    silently omitting secrets from `credentials.enc`.
    """
    if isinstance(store, KeyringSecretStore):
        return store.get_secret(connector_id, field, raise_on_locked=True)
    return store.get_secret(connector_id, field)


def _is_backend_subclass(obj: Any, module_name: str, class_name: str) -> bool:
    """Match a keyring backend class by MRO without importing platform-specific backend modules."""
    return any(cls.__module__ == module_name and cls.__name__ == class_name for cls in type(obj).__mro__)


def _resolve_active_backend(backend: Any) -> Any:
    get_kr = getattr(backend, "get_keyring", None)
    if callable(get_kr):
        return get_kr()
    return backend


def _unwrap_chainer_backends(backend: Any) -> list[Any]:
    """Flatten `ChainerBackend` recursively into priority-ordered concrete backends (cycle-safe)."""
    out: list[Any] = []
    seen: set[int] = set()

    def _walk(item: Any) -> None:
        item_id = id(item)
        if item_id in seen:
            return
        seen.add(item_id)
        if _is_backend_subclass(item, "keyring.backends.chainer", "ChainerBackend"):
            for child in getattr(item, "backends", ()) or ():
                _walk(child)
        else:
            out.append(item)

    _walk(backend)
    return out


def _is_non_persistent_backend(backend: Any) -> bool:
    return _is_backend_subclass(backend, "keyring.backends.fail", "Keyring") or _is_backend_subclass(
        backend, "keyring.backends.null", "Keyring"
    )


def _import_secretstorage() -> Any:
    return importlib.import_module("secretstorage")


def _import_dbus() -> Any:
    return importlib.import_module("dbus")


def _load_macos_security_framework() -> Any:
    global _MACOS_SECURITY_LIB, _MACOS_SECURITY_LIB_LOADED
    with _MACOS_SECURITY_LIB_LOCK:
        if _MACOS_SECURITY_LIB_LOADED:
            return _MACOS_SECURITY_LIB
        lib: Any = None
        try:
            if sys.platform == "darwin":
                lib_path = ctypes.util.find_library("Security")
                if lib_path:
                    loaded = ctypes.CDLL(lib_path)
                    fn = loaded.SecKeychainGetStatus
                    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
                    fn.restype = ctypes.c_int32
                    lib = loaded
        except (AttributeError, OSError):
            lib = None
        _MACOS_SECURITY_LIB = lib
        _MACOS_SECURITY_LIB_LOADED = True
        return _MACOS_SECURITY_LIB


def _macos_keychain_get_status() -> tuple[int, int] | None:
    """Query default macOS login keychain status non-interactively; returns None (fail-open) if unavailable."""
    if sys.platform != "darwin":
        return None
    lib = _load_macos_security_framework()
    if lib is None:
        return None
    try:
        status = ctypes.c_uint32(0)
        rc = int(lib.SecKeychainGetStatus(None, ctypes.byref(status)))
        return rc, int(status.value)
    except (AttributeError, OSError):
        return None


def _close_quietly(resource: Any) -> None:
    close_fn = getattr(resource, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:  # noqa: BLE001, S110
            pass


def _secretservice_query(backend: Any, service: str, username: str, **extra: Any) -> dict[str, Any]:
    query_fn = getattr(backend, "_query", None)
    if callable(query_fn):
        return dict(query_fn(service, username, **extra))
    query: dict[str, Any] = {"service": service, "username": username}
    query.update(extra)
    return query


class _UncertainWriteTimeoutError(InitError):
    """Raised when a keyring operation timed out after dispatch so its write outcome is unknown."""


def _is_uncertain_write_timeout(exc: BaseException) -> bool:
    """Return True when a write timed out after dispatch and may still commit asynchronously."""
    stack: list[BaseException] = [exc]
    seen: set[int] = set()
    dbus_timeout_names = (
        "org.freedesktop.DBus.Error.NoReply",
        "org.freedesktop.DBus.Error.Timeout",
        "org.freedesktop.DBus.Error.TimedOut",
    )
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, (_UncertainWriteTimeoutError, TimeoutError)):
            return True
        get_dbus_name = getattr(cur, "get_dbus_name", None)
        if callable(get_dbus_name):
            try:
                dbus_name = str(get_dbus_name() or "")
            except Exception:  # noqa: BLE001
                dbus_name = ""
            if dbus_name in dbus_timeout_names:
                return True
        # jeepney.wrappers.DBusErrorResponse (used by Linux secretstorage) exposes `.name`.
        raw_name = getattr(cur, "name", None)
        if isinstance(raw_name, str) and raw_name in dbus_timeout_names:
            return True
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
    return False


def _run_secretservice_with_timeout(fn: Any) -> Any:
    """Execute a SecretService D-Bus operation with a hard timeout and bounded worker slots."""
    acquire_timeout = min(0.5, max(0.0, float(_SECRETSERVICE_DBUS_TIMEOUT_SECONDS)))
    if not _SECRETSERVICE_TIMEOUT_SEM.acquire(timeout=acquire_timeout):
        raise InitError("Linux Secret Service timed out (D-Bus daemon unresponsive).")
    done = threading.Event()
    cancelled = threading.Event()
    outcome: dict[str, Any] = {}

    def _worker() -> None:
        try:
            outcome["value"] = fn(cancelled)
        except BaseException as exc:  # noqa: BLE001
            outcome["exc"] = exc
        finally:
            _SECRETSERVICE_TIMEOUT_SEM.release()
            done.set()

    thread = threading.Thread(target=_worker, name="fp-secretservice-dbus", daemon=True)
    try:
        thread.start()
    except BaseException:
        _SECRETSERVICE_TIMEOUT_SEM.release()
        raise
    if not done.wait(timeout=_SECRETSERVICE_DBUS_TIMEOUT_SECONDS):
        cancelled.set()
        raise _UncertainWriteTimeoutError("Linux Secret Service timed out (D-Bus daemon unresponsive).")
    if "exc" in outcome:
        raise outcome["exc"]
    return outcome.get("value")


def _open_secretservice_collection_nonblocking(
    backend: Any,
    *,
    cancelled: threading.Event | None = None,
) -> tuple[Any, Any, Any]:
    """Open D-Bus session and locate the SecretService collection without ever calling unlock() or create_collection().

    Returns `(bus, collection, ss_exc_module)`. Caller MUST close `bus` in `finally`.
    Raises `KeyringLocked` if the default collection is missing or locked, or `InitError` if D-Bus/SecretService fails.
    """
    try:
        ss = _import_secretstorage()
        ss_exc = getattr(ss, "exceptions", None)
        if ss_exc is None:
            ss_exc = importlib.import_module("secretstorage.exceptions")
    except Exception as exc:  # noqa: BLE001
        raise InitError(f"Linux Secret Service library unavailable ({type(exc).__name__}).") from exc

    item_not_found_cls = getattr(ss_exc, "ItemNotFoundException", ())
    locked_exc_cls = getattr(ss_exc, "LockedException", ())

    bus: Any = None
    preferred = getattr(backend, "preferred_collection", None)
    try:
        bus = ss.dbus_init()
        if cancelled is not None and cancelled.is_set():
            raise InitError("Linux Secret Service timed out (D-Bus daemon unresponsive).")
        if preferred:
            collection = ss.Collection(bus, preferred)
        else:
            collection = ss.get_collection_by_alias(bus, "default")
        if collection is None:
            raise KeyringLocked(
                "Default Linux Secret Service keyring has not been created or unlocked yet. "
                + _LINUX_SECRETSERVICE_UNLOCK_HINT
            )
        if collection.is_locked():
            raise KeyringLocked(
                "Default Linux keyring is locked; skipped interactive unlock prompt to prevent hanging. "
                + _LINUX_SECRETSERVICE_UNLOCK_HINT
            )
        if cancelled is not None and cancelled.is_set():
            raise InitError("Linux Secret Service timed out (D-Bus daemon unresponsive).")
        return bus, collection, ss_exc
    except KeyringLocked:
        _close_quietly(bus)
        raise
    except InitError:
        _close_quietly(bus)
        raise
    except Exception as exc:  # noqa: BLE001
        _close_quietly(bus)
        if item_not_found_cls and isinstance(exc, item_not_found_cls):
            if preferred:
                raise InitError("Configured Linux Secret Service preferred_collection was not found.") from exc
            raise KeyringLocked(
                "Default Linux Secret Service keyring has not been created or unlocked yet. "
                + _LINUX_SECRETSERVICE_UNLOCK_HINT
            ) from exc
        if locked_exc_cls and isinstance(exc, locked_exc_cls):
            raise KeyringLocked(
                "Default Linux keyring is locked; skipped interactive unlock prompt to prevent hanging. "
                + _LINUX_SECRETSERVICE_UNLOCK_HINT
            ) from exc
        raise InitError(f"Linux Secret Service unavailable ({type(exc).__name__}).") from exc
    except BaseException:
        _close_quietly(bus)
        raise


def _probe_secretservice_backend(backend: Any) -> KeyringStatus:
    def _run(cancelled: threading.Event) -> None:
        bus, _, _ = _open_secretservice_collection_nonblocking(backend, cancelled=cancelled)
        _close_quietly(bus)

    try:
        _run_secretservice_with_timeout(_run)
    except KeyringLocked as exc:
        msg = str(exc)
        reason = msg.replace(_LINUX_SECRETSERVICE_UNLOCK_HINT, "").strip() or (
            "Default Linux keyring is locked; skipped interactive unlock prompt to prevent hanging."
        )
        return KeyringStatus(
            available=False,
            state="locked",
            backend=_LINUX_SECRETSERVICE_BACKEND_LABEL,
            reason=reason,
            unlock_hint=_LINUX_SECRETSERVICE_UNLOCK_HINT,
        )
    except InitError as exc:
        return KeyringStatus(
            available=False,
            state="unavailable",
            backend=_LINUX_SECRETSERVICE_BACKEND_LABEL,
            reason=str(exc) or f"Linux Secret Service unavailable ({type(exc).__name__}).",
            unlock_hint=_LINUX_SECRETSERVICE_UNLOCK_HINT,
        )
    except Exception as exc:  # noqa: BLE001
        return KeyringStatus(
            available=False,
            state="unavailable",
            backend=_LINUX_SECRETSERVICE_BACKEND_LABEL,
            reason=f"Linux Secret Service unavailable ({type(exc).__name__}).",
            unlock_hint=_LINUX_SECRETSERVICE_UNLOCK_HINT,
        )
    return KeyringStatus(
        available=True,
        state="unlocked",
        backend=_LINUX_SECRETSERVICE_BACKEND_LABEL,
        reason=None,
        unlock_hint=None,
    )


def _secretservice_get_password(backend: Any, service: str, username: str) -> str | None:
    def _run(cancelled: threading.Event) -> str | None:
        bus, collection, ss_exc = _open_secretservice_collection_nonblocking(backend, cancelled=cancelled)
        locked_exc_cls = getattr(ss_exc, "LockedException", ())
        try:
            items = collection.search_items(_secretservice_query(backend, service, username))
            for item in items:
                if item.is_locked():
                    raise KeyringLocked(
                        "Linux Secret Service entry is locked; skipped interactive unlock prompt to prevent hanging. "
                        + _LINUX_SECRETSERVICE_UNLOCK_HINT
                    )
                raw_secret = item.get_secret()
                if isinstance(raw_secret, bytes):
                    return raw_secret.decode("utf-8")
                return str(raw_secret)
            return None
        except KeyringLocked:
            raise
        except Exception as exc:  # noqa: BLE001
            if locked_exc_cls and isinstance(exc, locked_exc_cls):
                raise KeyringLocked(
                    "Linux Secret Service entry is locked; skipped interactive unlock prompt to prevent hanging. "
                    + _LINUX_SECRETSERVICE_UNLOCK_HINT
                ) from exc
            raise
        finally:
            _close_quietly(bus)

    return _run_secretservice_with_timeout(_run)


def _secretservice_set_password(backend: Any, service: str, username: str, password: str) -> None:
    def _run(cancelled: threading.Event) -> None:
        bus, collection, ss_exc = _open_secretservice_collection_nonblocking(backend, cancelled=cancelled)
        locked_exc_cls = getattr(ss_exc, "LockedException", ())
        try:
            for item in collection.search_items(_secretservice_query(backend, service, username)):
                if item.is_locked():
                    raise KeyringLocked(
                        "Linux Secret Service entry is locked; skipped interactive unlock prompt to prevent hanging. "
                        + _LINUX_SECRETSERVICE_UNLOCK_HINT
                    )
            if cancelled.is_set():
                raise InitError("Linux Secret Service timed out (D-Bus daemon unresponsive).")
            appid = getattr(backend, "appid", "Python keyring library")
            attributes = _secretservice_query(backend, service, username, application=appid)
            label = f"Password for '{username}' on '{service}'"
            collection.create_item(label, attributes, password, replace=True)
        except (KeyringLocked, InitError):
            raise
        except Exception as exc:  # noqa: BLE001
            if locked_exc_cls and isinstance(exc, locked_exc_cls):
                raise KeyringLocked(
                    "Default Linux keyring locked while saving credential. " + _LINUX_SECRETSERVICE_UNLOCK_HINT
                ) from exc
            raise
        finally:
            _close_quietly(bus)

    _run_secretservice_with_timeout(_run)


def _secretservice_delete_password(backend: Any, service: str, username: str) -> None:
    def _run(cancelled: threading.Event) -> None:
        bus, collection, ss_exc = _open_secretservice_collection_nonblocking(backend, cancelled=cancelled)
        locked_exc_cls = getattr(ss_exc, "LockedException", ())
        try:
            items = collection.search_items(_secretservice_query(backend, service, username))
            for item in items:
                if item.is_locked():
                    raise KeyringLocked(
                        "Linux Secret Service entry is locked; skipped interactive unlock prompt to prevent hanging. "
                        + _LINUX_SECRETSERVICE_UNLOCK_HINT
                    )
                if cancelled.is_set():
                    raise InitError("Linux Secret Service timed out (D-Bus daemon unresponsive).")
                item.delete()
                return
            raise PasswordDeleteError("No such password!")
        except (KeyringLocked, PasswordDeleteError, InitError):
            raise
        except Exception as exc:  # noqa: BLE001
            if locked_exc_cls and isinstance(exc, locked_exc_cls):
                raise KeyringLocked(
                    "Default Linux keyring locked while deleting credential. " + _LINUX_SECRETSERVICE_UNLOCK_HINT
                ) from exc
            raise
        finally:
            _close_quietly(bus)

    _run_secretservice_with_timeout(_run)


def _dbus_call_with_timeout(fn: Any, *args: Any) -> Any:
    """Invoke a D-Bus proxy method with an explicit timeout, falling back for minimal test doubles."""
    try:
        return fn(*args, timeout=_KWALLET_DBUS_TIMEOUT_SECONDS)
    except TypeError as exc:
        if "timeout" in str(exc):
            return fn(*args)
        raise


def _probe_kwallet_backend_unlocked(backend: Any) -> KeyringStatus:
    """Probe KDE KWallet status over D-Bus without calling `open()` or auto-activating an inactive daemon."""
    try:
        handle = getattr(backend, "handle", -1)
        existing_iface = getattr(backend, "iface", None)
        if isinstance(handle, int) and not isinstance(handle, bool) and handle >= 0 and existing_iface is not None:
            if bool(_dbus_call_with_timeout(existing_iface.isOpen, handle)):
                return KeyringStatus(
                    available=True,
                    state="unlocked",
                    backend=_LINUX_KWALLET_BACKEND_LABEL,
                    reason=None,
                    unlock_hint=None,
                )

        dbus = _import_dbus()
        bus = dbus.SessionBus()
        bus_name = getattr(backend, "bus_name", "org.kde.kwalletd5")
        call_blocking = getattr(bus, "call_blocking", None)
        name_has_owner = getattr(bus, "name_has_owner", None)
        has_owner: bool | None = None
        if callable(call_blocking):
            has_owner = bool(
                call_blocking(
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "NameHasOwner",
                    "s",
                    (bus_name,),
                    timeout=_KWALLET_DBUS_TIMEOUT_SECONDS,
                )
            )
        elif callable(name_has_owner):
            has_owner = bool(name_has_owner(bus_name))
        if has_owner is False:
            return KeyringStatus(
                available=False,
                state="unavailable",
                backend=_LINUX_KWALLET_BACKEND_LABEL,
                reason="KDE KWallet D-Bus service is not running in this session.",
                unlock_hint=_LINUX_KWALLET_UNLOCK_HINT,
            )
        object_path = getattr(backend, "object_path", "/modules/kwalletd5")
        try:
            remote_obj = bus.get_object(bus_name, object_path, introspect=False)
        except TypeError as exc:
            if "introspect" in str(exc):
                remote_obj = bus.get_object(bus_name, object_path)
            else:
                raise
        iface = dbus.Interface(remote_obj, "org.kde.KWallet")
        wallet_name = _dbus_call_with_timeout(iface.networkWallet)
        if not wallet_name:
            return KeyringStatus(
                available=False,
                state="unavailable",
                backend=_LINUX_KWALLET_BACKEND_LABEL,
                reason="KDE KWallet is disabled or has no configured network wallet.",
                unlock_hint=_LINUX_KWALLET_UNLOCK_HINT,
            )
        if not bool(_dbus_call_with_timeout(iface.isOpen, wallet_name)):
            return KeyringStatus(
                available=False,
                state="locked",
                backend=_LINUX_KWALLET_BACKEND_LABEL,
                reason="KDE KWallet is locked; skipped interactive unlock prompt to prevent hanging.",
                unlock_hint=_LINUX_KWALLET_UNLOCK_HINT,
            )
        return KeyringStatus(
            available=True,
            state="unlocked",
            backend=_LINUX_KWALLET_BACKEND_LABEL,
            reason=None,
            unlock_hint=None,
        )
    except Exception as exc:  # noqa: BLE001
        return KeyringStatus(
            available=False,
            state="unavailable",
            backend=_LINUX_KWALLET_BACKEND_LABEL,
            reason=f"KDE KWallet unavailable ({type(exc).__name__}).",
            unlock_hint=_LINUX_KWALLET_UNLOCK_HINT,
        )


def _probe_kwallet_backend(backend: Any) -> KeyringStatus:
    with _KWALLET_LOCK:
        return _probe_kwallet_backend_unlocked(backend)


def _kwallet_open_handle_if_ready(backend: Any) -> tuple[Any, int, str] | None:
    """Return `(iface, handle, appid)` when `backend` already holds an open KWallet handle."""
    handle = getattr(backend, "handle", -1)
    iface = getattr(backend, "iface", None)
    if isinstance(handle, int) and not isinstance(handle, bool) and handle >= 0 and iface is not None:
        if all(
            callable(getattr(iface, m, None))
            for m in ("isOpen", "hasEntry", "readPassword", "writePassword", "removeEntry")
        ):
            try:
                is_open = bool(_dbus_call_with_timeout(iface.isOpen, handle))
            except Exception as exc:  # noqa: BLE001
                raise InitError(f"KDE KWallet unavailable ({type(exc).__name__}).") from exc
            if is_open:
                appid = str(getattr(backend, "appid", "Python keyring library"))
                return iface, handle, appid
    return None


def _check_kwallet_rc(iface: Any, handle: int, rc: Any, action: str) -> None:
    """Reject non-zero KWallet D-Bus return codes instead of treating failed writes/deletes as success."""
    if isinstance(rc, int) and not isinstance(rc, bool) and rc != 0:
        try:
            still_open = bool(_dbus_call_with_timeout(iface.isOpen, handle))
        except Exception:  # noqa: BLE001
            still_open = True
        if not still_open:
            raise KeyringLocked(
                f"KDE KWallet locked while {action} credential. " + _LINUX_KWALLET_UNLOCK_HINT
            )
        msg = f"KDE KWallet failed while {action} credential (code {rc})."
        if action == "saving":
            raise PasswordSetError(msg)
        raise KeyringError(msg)


def _kwallet_get_password(backend: Any, service: str, username: str) -> str | None:
    with _KWALLET_LOCK:
        direct = _kwallet_open_handle_if_ready(backend)
        if direct is not None:
            iface, handle, appid = direct
            if not bool(_dbus_call_with_timeout(iface.hasEntry, handle, service, username, appid)):
                return None
            return str(_dbus_call_with_timeout(iface.readPassword, handle, service, username, appid))
        # Always verify open state atomically under _KWALLET_LOCK when handle < 0 so a cross-process
        # close cannot slip between a prior probe and backend.connected() -> open().
        status = _probe_kwallet_backend_unlocked(backend)
        if not status["available"]:
            _raise_for_unavailable_status(status)
        return backend.get_password(service, username)


def _kwallet_set_password(backend: Any, service: str, username: str, password: str) -> None:
    with _KWALLET_LOCK:
        direct = _kwallet_open_handle_if_ready(backend)
        if direct is not None:
            iface, handle, appid = direct
            rc = _dbus_call_with_timeout(iface.writePassword, handle, service, username, password, appid)
            _check_kwallet_rc(iface, handle, rc, "saving")
            return
        status = _probe_kwallet_backend_unlocked(backend)
        if not status["available"]:
            _raise_for_unavailable_status(status)
        try:
            backend.set_password(service, username, password)
        except PasswordSetError as exc:
            if "cancelled by user" in str(exc).lower():
                raise KeyringLocked(
                    "KDE KWallet access was cancelled or locked. " + _LINUX_KWALLET_UNLOCK_HINT
                ) from exc
            raise


def _kwallet_delete_password(backend: Any, service: str, username: str) -> None:
    with _KWALLET_LOCK:
        direct = _kwallet_open_handle_if_ready(backend)
        if direct is not None:
            iface, handle, appid = direct
            if not bool(_dbus_call_with_timeout(iface.hasEntry, handle, service, username, appid)):
                raise PasswordDeleteError("Password not found")
            rc = _dbus_call_with_timeout(iface.removeEntry, handle, service, username, appid)
            _check_kwallet_rc(iface, handle, rc, "deleting")
            return
        status = _probe_kwallet_backend_unlocked(backend)
        if not status["available"]:
            _raise_for_unavailable_status(status)
        try:
            backend.delete_password(service, username)
        except PasswordDeleteError as exc:
            if "cancelled by user" in str(exc).lower():
                raise KeyringLocked(
                    "KDE KWallet access was cancelled or locked. " + _LINUX_KWALLET_UNLOCK_HINT
                ) from exc
            raise


def _probe_macos_backend(backend: Any = None) -> KeyringStatus:
    # When a custom KEYCHAIN_PATH is configured on macOS.Keyring, fail open rather than falsely
    # blocking based on the default login keychain's lock state.
    custom_keychain = getattr(backend, "keychain", None) if backend is not None else None
    if isinstance(custom_keychain, str) and custom_keychain.strip():
        return KeyringStatus(
            available=True,
            state="unlocked",
            backend=_MACOS_KEYCHAIN_BACKEND_LABEL,
            reason=None,
            unlock_hint=None,
        )
    res = _macos_keychain_get_status()
    if res is not None:
        rc, status_bits = res
        if rc == 0 and (status_bits & _MACOS_KSEC_UNLOCK_STATE_STATUS) == 0:
            return KeyringStatus(
                available=False,
                state="locked",
                backend=_MACOS_KEYCHAIN_BACKEND_LABEL,
                reason="macOS default login keychain is locked; skipped interactive unlock prompt to prevent hanging.",
                unlock_hint=_MACOS_KEYCHAIN_UNLOCK_HINT,
            )
        if rc == _MACOS_ERR_SEC_NO_DEFAULT_KEYCHAIN:
            return KeyringStatus(
                available=False,
                state="unavailable",
                backend=_MACOS_KEYCHAIN_BACKEND_LABEL,
                reason="No default macOS keychain is configured.",
                unlock_hint=_MACOS_KEYCHAIN_UNLOCK_HINT,
            )
    return KeyringStatus(
        available=True,
        state="unlocked",
        backend=_MACOS_KEYCHAIN_BACKEND_LABEL,
        reason=None,
        unlock_hint=None,
    )


def _is_macos_interaction_not_allowed(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        for arg in getattr(cur, "args", ()):
            if arg == _MACOS_ERR_SEC_INTERACTION_NOT_ALLOWED:
                return True
        if re.search(rf"(?<!\d){_MACOS_ERR_SEC_INTERACTION_NOT_ALLOWED}(?!\d)", str(cur)):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _is_macos_keychain_denied(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if type(cur).__name__ == "KeychainDenied":
            return True
        for arg in getattr(cur, "args", ()):
            if arg == _MACOS_ERR_SEC_USER_CANCELED:
                return True
        if f"({_MACOS_ERR_SEC_USER_CANCELED}," in str(cur):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _probe_single_backend(backend: Any) -> KeyringStatus:
    if _is_backend_subclass(backend, "keyring.backends.SecretService", "Keyring"):
        return _probe_secretservice_backend(backend)
    if _is_backend_subclass(backend, "keyring.backends.kwallet", "DBusKeyring"):
        return _probe_kwallet_backend(backend)
    if _is_backend_subclass(backend, "keyring.backends.macOS", "Keyring"):
        return _probe_macos_backend(backend)
    if _is_backend_subclass(backend, "keyring.backends.Windows", "WinVaultKeyring"):
        return KeyringStatus(
            available=True,
            state="unlocked",
            backend="Windows Credential Manager",
            reason=None,
            unlock_hint=None,
        )
    if _is_backend_subclass(backend, "keyring.backends.fail", "Keyring"):
        return KeyringStatus(
            available=False,
            state="unavailable",
            backend="No OS Keyring",
            reason="No supported OS Keyring backend is available in this session.",
            unlock_hint=_UNAVAILABLE_KEYRING_HINT,
        )
    if _is_backend_subclass(backend, "keyring.backends.null", "Keyring"):
        return KeyringStatus(
            available=False,
            state="unavailable",
            backend="Null Keyring (Disabled)",
            reason="PYTHON_KEYRING_BACKEND is set to the null backend; credentials cannot be persisted.",
            unlock_hint="Unset PYTHON_KEYRING_BACKEND or select an active OS keyring backend, then restart the MCP server.",
        )
    return KeyringStatus(
        available=True,
        state="unlocked",
        backend=type(backend).__name__,
        reason=None,
        unlock_hint=None,
    )


def _raise_for_unavailable_status(status: KeyringStatus) -> None:
    if status["state"] == "locked":
        raise KeyringLocked(format_keyring_unavailable_message(status))
    if status["backend"] == "No OS Keyring":
        raise NoKeyringError(format_keyring_unavailable_message(status))
    raise InitError(format_keyring_unavailable_message(status))


def _single_backend_get_password(
    backend: Any, service: str, username: str, *, skip_probe: bool = False
) -> str | None:
    if _is_non_persistent_backend(backend):
        _raise_for_unavailable_status(_probe_single_backend(backend))
    if _is_backend_subclass(backend, "keyring.backends.SecretService", "Keyring"):
        return _secretservice_get_password(backend, service, username)
    if _is_backend_subclass(backend, "keyring.backends.kwallet", "DBusKeyring"):
        return _kwallet_get_password(backend, service, username)
    if _is_backend_subclass(backend, "keyring.backends.macOS", "Keyring"):
        if not skip_probe:
            status = _probe_macos_backend(backend)
            if not status["available"]:
                _raise_for_unavailable_status(status)
        try:
            return backend.get_password(service, username)
        except KeyringLocked as exc:
            raise KeyringLocked(
                "macOS Keychain access was denied or locked. " + _MACOS_KEYCHAIN_UNLOCK_HINT
            ) from exc
        except Exception as exc:  # noqa: BLE001
            if _is_macos_interaction_not_allowed(exc):
                raise KeyringLocked(
                    "macOS Keychain requires interactive authorization in a non-interactive session (-25308). "
                    + _MACOS_KEYCHAIN_UNLOCK_HINT
                ) from exc
            raise
    return backend.get_password(service, username)


def _single_backend_set_password(
    backend: Any, service: str, username: str, password: str, *, skip_probe: bool = False
) -> None:
    if _is_non_persistent_backend(backend):
        _raise_for_unavailable_status(_probe_single_backend(backend))
    if _is_backend_subclass(backend, "keyring.backends.SecretService", "Keyring"):
        _secretservice_set_password(backend, service, username, password)
        return
    if _is_backend_subclass(backend, "keyring.backends.kwallet", "DBusKeyring"):
        _kwallet_set_password(backend, service, username, password)
        return
    if _is_backend_subclass(backend, "keyring.backends.macOS", "Keyring"):
        if not skip_probe:
            status = _probe_macos_backend(backend)
            if not status["available"]:
                _raise_for_unavailable_status(status)
        try:
            backend.set_password(service, username, password)
            return
        except KeyringLocked as exc:
            raise KeyringLocked(
                "macOS Keychain access was denied or locked. " + _MACOS_KEYCHAIN_UNLOCK_HINT
            ) from exc
        except Exception as exc:  # noqa: BLE001
            if _is_macos_interaction_not_allowed(exc):
                raise KeyringLocked(
                    "macOS Keychain requires interactive authorization in a non-interactive session (-25308). "
                    + _MACOS_KEYCHAIN_UNLOCK_HINT
                ) from exc
            raise
    backend.set_password(service, username, password)


def _single_backend_delete_password(
    backend: Any, service: str, username: str, *, skip_probe: bool = False
) -> None:
    if _is_non_persistent_backend(backend):
        _raise_for_unavailable_status(_probe_single_backend(backend))
    if _is_backend_subclass(backend, "keyring.backends.SecretService", "Keyring"):
        _secretservice_delete_password(backend, service, username)
        return
    if _is_backend_subclass(backend, "keyring.backends.kwallet", "DBusKeyring"):
        _kwallet_delete_password(backend, service, username)
        return
    if _is_backend_subclass(backend, "keyring.backends.macOS", "Keyring"):
        if not skip_probe:
            status = _probe_macos_backend(backend)
            if not status["available"]:
                _raise_for_unavailable_status(status)
        try:
            backend.delete_password(service, username)
            return
        except KeyringLocked as exc:
            raise KeyringLocked(
                "macOS Keychain access was denied or locked. " + _MACOS_KEYCHAIN_UNLOCK_HINT
            ) from exc
        except Exception as exc:  # noqa: BLE001
            if _is_macos_interaction_not_allowed(exc):
                raise KeyringLocked(
                    "macOS Keychain requires interactive authorization in a non-interactive session (-25308). "
                    + _MACOS_KEYCHAIN_UNLOCK_HINT
                ) from exc
            if _is_macos_keychain_denied(exc):
                raise KeyringLocked(
                    "macOS Keychain access was denied or locked (-128). " + _MACOS_KEYCHAIN_UNLOCK_HINT
                ) from exc
            raise
    backend.delete_password(service, username)


def _secret_key(connector_id: str, field: str) -> str:
    clean_conn = connector_id.strip()
    clean_field = field.strip()
    if not clean_conn or not clean_field:
        raise ValueError("connector_id and field must be non-empty")
    if ":" in clean_conn:
        raise ValueError("connector_id cannot contain ':'")
    joined = f"{clean_conn}:{clean_field}"
    if CHUNK_KEY_PREFIX in joined:
        raise ValueError(f"Secret key cannot contain reserved marker '{CHUNK_KEY_PREFIX}'")
    return joined


def _chunk_key(base_key: str, gen: str, index: int) -> str:
    return f"{base_key}{CHUNK_KEY_PREFIX}{gen}:{index}"


def _split_utf16_chunks(value: str, max_utf16_bytes: int) -> list[str]:
    """Split a string on code-point boundaries so each chunk fits max_utf16_bytes."""
    if max_utf16_bytes < 4:
        raise ValueError("max_utf16_bytes must be at least 4")
    chunks: list[str] = []
    buf: list[str] = []
    buf_bytes = 0
    for ch in value:
        ch_bytes = len(ch.encode("utf-16-le"))
        if buf and buf_bytes + ch_bytes > max_utf16_bytes:
            chunks.append("".join(buf))
            buf = [ch]
            buf_bytes = ch_bytes
        else:
            buf.append(ch)
            buf_bytes += ch_bytes
    if buf:
        chunks.append("".join(buf))
    return chunks


def _looks_like_chunk_manifest(raw: str) -> bool:
    """Cheap prefilter matching current and future `__fp_chunked_*` JSON manifests."""
    return raw.startswith("{") and CHUNK_MANIFEST_PREFILTER in raw


def _parse_chunk_manifest(raw: str) -> tuple[str, int, str] | None:
    """Parse a chunked-secret manifest, returning (gen, count, sha256) or None."""
    if not _looks_like_chunk_manifest(raw):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict) or parsed.get(CHUNK_MANIFEST_FLAG) is not True:
        return None
    gen = parsed.get("gen")
    count = parsed.get("count")
    digest = parsed.get("sha256")
    if (
        not isinstance(gen, str)
        or CHUNK_GEN_RE.fullmatch(gen) is None
        or isinstance(count, bool)
        or not isinstance(count, int)
        or count < 1
        or count > MAX_CHUNK_COUNT
        or not isinstance(digest, str)
        or SHA256_HEX_RE.fullmatch(digest) is None
    ):
        return None
    return gen, count, digest


class KeyringSecretStore:
    """Stores credentials in Windows Credential Manager / macOS Keychain / Linux Secret Service."""

    def __init__(
        self,
        service_name: str = SERVICE_NAME,
        *,
        backend: _KeyringBackend | None = None,
        max_chunk_utf16_bytes: int = MAX_SINGLE_ENTRY_UTF16_BYTES,
        cache_enabled: bool | None = None,
        use_single_vault: bool | None = None,
        lock_cooldown_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if isinstance(max_chunk_utf16_bytes, bool) or not isinstance(max_chunk_utf16_bytes, int):
            raise ValueError("max_chunk_utf16_bytes must be an integer")
        if max_chunk_utf16_bytes < MIN_CHUNK_UTF16_BYTES:
            raise ValueError(f"max_chunk_utf16_bytes must be at least {MIN_CHUNK_UTF16_BYTES}")
        resolved_cooldown = (
            (DEFAULT_LOCK_COOLDOWN_SECONDS if backend is None else 0.0)
            if lock_cooldown_seconds is None
            else lock_cooldown_seconds
        )
        if (
            isinstance(resolved_cooldown, bool)
            or not isinstance(resolved_cooldown, (int, float))
            or not math.isfinite(resolved_cooldown)
            or resolved_cooldown < 0
        ):
            raise ValueError("lock_cooldown_seconds must be a finite non-negative number")
        self.service_name = service_name
        self._backend: _KeyringBackend = backend if backend is not None else keyring
        self._max_chunk_utf16_bytes = max_chunk_utf16_bytes
        self._cache_enabled: bool = (backend is None) if cache_enabled is None else bool(cache_enabled)
        self._use_single_vault: bool = (
            (sys.platform == "darwin" and backend is None)
            if use_single_vault is None
            else bool(use_single_vault)
        )
        self._lock_cooldown_seconds = float(resolved_cooldown)
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._lock = threading.RLock()
        self._cache: dict[str, str | None] = {}
        self._vault_loaded = False
        self._vault_entries: dict[str, str] = {}
        self._legacy_checked: set[str] = set()
        self._locked_until: float = 0.0
        self._lock_state: Literal["locked", "unavailable"] = "locked"
        self._lock_error: str | None = None

    @property
    def is_locked(self) -> bool:
        """True while the OS Keyring lock/denial cooldown circuit breaker is active."""
        with self._lock:
            return self._is_locked_now()

    @property
    def lock_error(self) -> str | None:
        """Secret-free summary of the active OS Keyring lock/denial error, or None."""
        with self._lock:
            if not self._is_locked_now():
                return None
            return self._lock_error

    def _is_locked_now(self) -> bool:
        if self._locked_until <= 0.0:
            return False
        if self._clock() < self._locked_until:
            return True
        self._locked_until = 0.0
        self._lock_state = "locked"
        self._lock_error = None
        return False

    def _trip_lock_locked(self, exc: BaseException) -> None:
        if self._lock_cooldown_seconds > 0.0:
            self._locked_until = self._clock() + self._lock_cooldown_seconds
            self._lock_state = "unavailable" if isinstance(exc, (InitError, NoKeyringError)) else "locked"
            self._lock_error = _safe_lock_error_summary(exc)

    def _reset_lock_locked(self) -> None:
        self._locked_until = 0.0
        self._lock_state = "locked"
        self._lock_error = None

    def reset_lock_state(self) -> None:
        """Clear any active OS Keyring lock/denial circuit breaker so the next read retries."""
        with self._lock:
            self._reset_lock_locked()

    def clear_cache(self) -> None:
        """Clear in-process secret cache, vault snapshot, and lock circuit breaker."""
        with self._lock:
            self._cache.clear()
            self._vault_loaded = False
            self._vault_entries.clear()
            self._legacy_checked.clear()
            self._reset_lock_locked()

    def _resolve_active_and_children(self) -> tuple[Any, list[Any] | None]:
        """Resolve the active backend (and flattened ChainerBackend children), translating init errors to InitError."""
        try:
            active = _resolve_active_backend(self._backend)
            if _is_backend_subclass(active, "keyring.backends.chainer", "ChainerBackend"):
                return active, _unwrap_chainer_backends(active)
            return active, None
        except (KeyringLocked, InitError, NoKeyringError):
            raise
        except Exception as exc:  # noqa: BLE001
            raise InitError(
                format_keyring_unavailable_message(
                    KeyringStatus(
                        available=False,
                        state="unavailable",
                        backend="OS Keyring",
                        reason=f"Could not initialize OS Keyring ({type(exc).__name__}).",
                        unlock_hint=_UNAVAILABLE_KEYRING_HINT,
                    )
                )
            ) from exc

    def _probe_non_interactive_status(self) -> KeyringStatus:
        try:
            active = _resolve_active_backend(self._backend)
            is_chainer = _is_backend_subclass(active, "keyring.backends.chainer", "ChainerBackend")
            children = _unwrap_chainer_backends(active) if is_chainer else None
        except Exception as exc:  # noqa: BLE001
            return KeyringStatus(
                available=False,
                state="unavailable",
                backend="OS Keyring",
                reason=f"Could not initialize OS Keyring ({type(exc).__name__}).",
                unlock_hint=_UNAVAILABLE_KEYRING_HINT,
            )

        if children is None:
            return _probe_single_backend(active)

        usable = [c for c in children if not _is_non_persistent_backend(c)]
        if not usable:
            return KeyringStatus(
                available=False,
                state="unavailable",
                backend="No OS Keyring",
                reason="No supported OS Keyring backend is available in this session.",
                unlock_hint=_UNAVAILABLE_KEYRING_HINT,
            )

        # Highest-priority usable backend governs availability/lock state consistently across
        # get_status(), reads, writes, and deletes (never promoting a lower-priority unlocked store
        # or prompting to unlock a secondary store behind an unavailable primary).
        return _probe_single_backend(usable[0])

    def get_status(self) -> KeyringStatus:
        """Probe active OS Keyring availability/lock state without triggering interactive password prompts."""
        probe_status = self._probe_non_interactive_status()
        if not probe_status["available"]:
            return probe_status
        with self._lock:
            if self._is_locked_now():
                unlock_hint = (
                    _MACOS_KEYCHAIN_UNLOCK_HINT
                    if probe_status["backend"] == "macOS Keychain"
                    else _UNAVAILABLE_KEYRING_HINT
                )
                return KeyringStatus(
                    available=False,
                    state=self._lock_state,
                    backend=probe_status["backend"],
                    reason=self._lock_error,
                    unlock_hint=unlock_hint,
                )
        return probe_status

    def _dispatch_get_password(self, service: str, username: str) -> str | None:
        active, children = self._resolve_active_and_children()
        if children is None:
            return _single_backend_get_password(active, service, username)

        usable = [c for c in children if not _is_non_persistent_backend(c)]
        if not usable:
            raise NoKeyringError(
                format_keyring_unavailable_message(
                    KeyringStatus(
                        available=False,
                        state="unavailable",
                        backend="No OS Keyring",
                        reason="No supported OS Keyring backend is available in this session.",
                        unlock_hint=_UNAVAILABLE_KEYRING_HINT,
                    )
                )
            )

        any_usable_checked = False
        for child in usable:
            if _is_backend_subclass(child, "keyring.backends.SecretService", "Keyring"):
                try:
                    val = _secretservice_get_password(child, service, username)
                except (KeyringLocked, InitError):
                    if not any_usable_checked:
                        raise
                    # Stop searching lower-priority backends past a locked/unavailable secondary
                    # so cache misses never hang and shadowed stale secrets are never returned.
                    break
                any_usable_checked = True
                if val is not None:
                    return val
                continue

            status = _probe_single_backend(child)
            if not status["available"]:
                if not any_usable_checked:
                    _raise_for_unavailable_status(status)
                break
            try:
                val = _single_backend_get_password(child, service, username, skip_probe=True)
            except (KeyringLocked, InitError):
                if not any_usable_checked:
                    raise
                break
            any_usable_checked = True
            if val is not None:
                return val

        return None

    def _dispatch_set_password(self, service: str, username: str, password: str) -> None:
        active, children = self._resolve_active_and_children()
        if children is None:
            _single_backend_set_password(active, service, username, password)
            return

        usable = [c for c in children if not _is_non_persistent_backend(c)]
        if not usable:
            raise NoKeyringError(
                format_keyring_unavailable_message(
                    KeyringStatus(
                        available=False,
                        state="unavailable",
                        backend="No OS Keyring",
                        reason="No supported OS Keyring backend is available in this session.",
                        unlock_hint=_UNAVAILABLE_KEYRING_HINT,
                    )
                )
            )

        for child in usable:
            if _is_backend_subclass(child, "keyring.backends.SecretService", "Keyring"):
                try:
                    _secretservice_set_password(child, service, username, password)
                    return
                except NotImplementedError:
                    continue
                # Never silently split-brain writes onto a lower-priority keyring on KeyringLocked,
                # InitError (timeout/D-Bus hiccup), or any other failure (matches upstream ChainerBackend).

            status = _probe_single_backend(child)
            if not status["available"]:
                # Never silently split-brain writes onto a lower-priority keyring when a higher-priority
                # usable backend is locked or unavailable.
                _raise_for_unavailable_status(status)
            try:
                _single_backend_set_password(child, service, username, password, skip_probe=True)
                return
            except NotImplementedError:
                continue
        raise NoKeyringError("No writable OS Keyring backend is available.")

    def _dispatch_delete_password(self, service: str, username: str) -> None:
        active, children = self._resolve_active_and_children()
        if children is None:
            _single_backend_delete_password(active, service, username)
            return

        usable = [c for c in children if not _is_non_persistent_backend(c)]
        if not usable:
            raise NoKeyringError(
                format_keyring_unavailable_message(
                    KeyringStatus(
                        available=False,
                        state="unavailable",
                        backend="No OS Keyring",
                        reason="No supported OS Keyring backend is available in this session.",
                        unlock_hint=_UNAVAILABLE_KEYRING_HINT,
                    )
                )
            )

        saw_not_found = False
        for child in usable:
            if _is_backend_subclass(child, "keyring.backends.SecretService", "Keyring"):
                try:
                    _secretservice_delete_password(child, service, username)
                    return
                except NotImplementedError:
                    continue
                except PasswordDeleteError:
                    saw_not_found = True
                    continue
                except InitError:
                    # If no higher-priority writable backend was checked, propagate InitError;
                    # if an unlocked primary was already checked and a secondary is unavailable/disabled,
                    # stop cleanly (matching _dispatch_get_password) so disabled secondaries never brick deletes.
                    if not saw_not_found:
                        raise
                    break
                # Propagate KeyringLocked immediately so we never touch lower-priority backends
                # or mask a locked backend as PasswordDeleteError ("already deleted").

            status = _probe_single_backend(child)
            if status["state"] == "locked":
                _raise_for_unavailable_status(status)
            if not status["available"]:
                if not saw_not_found:
                    _raise_for_unavailable_status(status)
                break
            try:
                _single_backend_delete_password(child, service, username, skip_probe=True)
                return
            except NotImplementedError:
                continue
            except PasswordDeleteError:
                saw_not_found = True
                continue
            except InitError:
                if not saw_not_found:
                    raise
                break

        if saw_not_found:
            raise PasswordDeleteError("No such password!")
        raise NoKeyringError("No writable OS Keyring backend is available.")

    def _best_effort_delete_raw(self, key: str) -> None:
        """Swallow backend errors ONLY for rollback or post-commit old-generation cleanup."""
        try:
            self._dispatch_delete_password(self.service_name, key)
        except Exception:  # noqa: BLE001, S110
            # Windows WinVaultKeyring may raise pywintypes.error (not a KeyringError subclass);
            # rollback / post-commit cleanup must never abort mid-loop or mask committed saves.
            pass

    def _best_effort_delete_generation(self, base_key: str, gen: str, count: int) -> None:
        for idx in range(count):
            self._best_effort_delete_raw(_chunk_key(base_key, gen, idx))

    def _best_effort_delete_legacy_entry_locked(self, base_key: str) -> None:
        """Best-effort cleanup of a legacy per-key entry (and its chunks, if any)."""
        try:
            raw = self._read_raw(base_key)
        except Exception:  # noqa: BLE001
            return
        if raw is None:
            return
        manifest = _parse_chunk_manifest(raw)
        if manifest is not None:
            self._best_effort_delete_generation(base_key, manifest[0], manifest[1])
        self._best_effort_delete_raw(base_key)

    def _read_raw(self, key: str) -> str | None:
        return self._dispatch_get_password(self.service_name, key)

    def _read_per_key_entry_locked(
        self, base_key: str, *, raise_on_locked: bool = False
    ) -> tuple[bool, str | None]:
        """Read a single per-key (possibly chunked) entry.

        Returns `(ok, value)`:
        - `(True, value)` when the backend read succeeded (`value` may be `None` if absent).
        - `(False, None)` when a backend read error or manifest/checksum corruption occurred.
        """
        try:
            raw = self._read_raw(base_key)
        except (KeyringLocked, InitError, NoKeyringError) as exc:
            self._trip_lock_locked(exc)
            if raise_on_locked:
                raise
            return False, None
        except Exception as exc:  # noqa: BLE001
            if _is_keyring_lock_or_denied_error(exc):
                self._trip_lock_locked(exc)
                if raise_on_locked:
                    raise KeyringLocked(str(exc)) from exc
            # Fail closed on backend read errors (including KeyringLocked and Windows pywintypes.error)
            # so read-only status checks (has_secret / get_connections_status) never crash or hang.
            return False, None
        if raw is None:
            return True, None
        if not _looks_like_chunk_manifest(raw):
            return True, raw

        manifest = _parse_chunk_manifest(raw)
        if manifest is None:
            # Malformed, truncated, or unknown future manifest: never return manifest JSON as a secret.
            return False, None

        gen, count, expected_sha256 = manifest
        parts: list[str] = []
        for idx in range(count):
            try:
                part = self._read_raw(_chunk_key(base_key, gen, idx))
            except (KeyringLocked, InitError, NoKeyringError) as exc:
                self._trip_lock_locked(exc)
                if raise_on_locked:
                    raise
                return False, None
            except Exception as exc:  # noqa: BLE001
                if _is_keyring_lock_or_denied_error(exc):
                    self._trip_lock_locked(exc)
                    if raise_on_locked:
                        raise KeyringLocked(str(exc)) from exc
                return False, None
            if part is None:
                return False, None
            parts.append(part)
        assembled = "".join(parts)
        actual_sha256 = hashlib.sha256(assembled.encode("utf-8")).hexdigest()
        if actual_sha256 != expected_sha256:
            return False, None
        return True, assembled

    def _load_vault_locked(self, *, propagate_errors: bool, force_reload: bool = False) -> bool:
        """Load the macOS single-entry vault into memory (or reload before mutations)."""
        if self._vault_loaded and not force_reload:
            return True
        if not propagate_errors and self._is_locked_now():
            return False
        try:
            raw = self._read_raw(VAULT_KEY)
        except Exception as exc:  # noqa: BLE001
            is_lock_err = _is_keyring_lock_or_denied_error(exc)
            if is_lock_err:
                self._trip_lock_locked(exc)
            if propagate_errors:
                if is_lock_err and not isinstance(exc, (KeyringLocked, InitError, NoKeyringError)):
                    raise KeyringLocked(str(exc)) from exc
                raise
            return False
        if raw is None:
            self._vault_entries = {}
            self._vault_loaded = True
            if force_reload and self._cache_enabled:
                self._cache.clear()
            return True
        parsed = _parse_vault_blob(raw)
        if parsed is None:
            if propagate_errors:
                raise ValueError("Corrupt OS Keyring vault entry; refusing to overwrite.")
            return False
        self._vault_entries = parsed
        self._vault_loaded = True
        if force_reload and self._cache_enabled:
            self._cache.clear()
            for k, v in parsed.items():
                self._cache[k] = v
        return True

    def _save_vault_locked(self, entries: dict[str, str]) -> None:
        blob = json.dumps(
            {"v": VAULT_VERSION, "entries": entries},
            separators=(",", ":"),
            sort_keys=True,
        )
        if len(blob.encode("utf-8")) > MAX_VAULT_UTF8_BYTES:
            raise ValueError(
                f"Keyring vault exceeds maximum supported size ({MAX_VAULT_UTF8_BYTES // 1024} KB)."
            )
        self._dispatch_set_password(self.service_name, VAULT_KEY, blob)
        self._vault_entries = dict(entries)
        self._vault_loaded = True
        self._reset_lock_locked()

    def _delete_per_key_entry_locked(self, base_key: str) -> None:
        # Propagate read errors so we never delete the base manifest while leaving chunks orphaned.
        raw = self._read_raw(base_key)
        manifest = _parse_chunk_manifest(raw) if raw is not None else None
        first_error: Exception | None = None

        # Delete chunks BEFORE deleting the manifest; collect non-not-found errors so every
        # chunk is attempted and the manifest stays intact for retry if any chunk delete fails.
        if manifest is not None:
            gen, count, _ = manifest
            for idx in range(count):
                try:
                    self._dispatch_delete_password(self.service_name, _chunk_key(base_key, gen, idx))
                except PasswordDeleteError:
                    pass
                except Exception as exc:  # noqa: BLE001
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error

        # Deliberately propagate non-not-found base-key delete errors so callers know deletion failed.
        if raw is not None or not self._use_single_vault:
            try:
                self._dispatch_delete_password(self.service_name, base_key)
            except PasswordDeleteError:
                pass

    def set_secret(self, connector_id: str, field: str, value: str) -> None:
        if not value:
            raise ValueError("Secret value cannot be empty")
        utf8_bytes = value.encode("utf-8")
        if len(utf8_bytes) > MAX_SECRET_UTF8_BYTES:
            raise ValueError(
                f"Secret exceeds maximum supported size ({MAX_SECRET_UTF8_BYTES // 1024} KB)."
            )

        base_key = _secret_key(connector_id, field)
        with self._lock:
            if self._use_single_vault:
                self._load_vault_locked(propagate_errors=True, force_reload=True)
                updated = dict(self._vault_entries)
                updated[base_key] = value
                self._save_vault_locked(updated)
                if base_key not in self._legacy_checked:
                    self._best_effort_delete_legacy_entry_locked(base_key)
                    self._legacy_checked.add(base_key)
                if self._cache_enabled:
                    self._cache[base_key] = value
                return

            # Note: On Windows, WinVaultKeyring re-saves existing service entries into a compound
            # `user@service` target on each write (~2 CredWrite calls per chunk). PEM keys (~2-4 KB)
            # require only 2-4 chunks, while the 256 KB ceiling keeps worst-case writes bounded.
            # Propagate read errors so rotation never writes over an unreadable previous manifest.
            previous_raw = self._read_raw(base_key)
            previous_manifest = _parse_chunk_manifest(previous_raw) if previous_raw is not None else None

            needs_chunking = (
                len(value.encode("utf-16-le")) > self._max_chunk_utf16_bytes
                or _looks_like_chunk_manifest(value)
            )

            if not needs_chunking:
                self._dispatch_set_password(self.service_name, base_key, value)
                if previous_manifest is not None:
                    self._best_effort_delete_generation(base_key, previous_manifest[0], previous_manifest[1])
                self._reset_lock_locked()
                if self._cache_enabled:
                    self._cache[base_key] = value
                return

            chunks = _split_utf16_chunks(value, self._max_chunk_utf16_bytes)
            if len(chunks) > MAX_CHUNK_COUNT:
                raise ValueError("Secret requires too many keyring chunks.")

            new_gen = py_secrets.token_hex(4)
            while previous_manifest is not None and new_gen == previous_manifest[0]:
                new_gen = py_secrets.token_hex(4)

            manifest = json.dumps(
                {
                    CHUNK_MANIFEST_FLAG: True,
                    "gen": new_gen,
                    "count": len(chunks),
                    "sha256": hashlib.sha256(utf8_bytes).hexdigest(),
                },
                separators=(",", ":"),
            )

            written = 0
            manifest_started = False
            try:
                for idx, chunk in enumerate(chunks):
                    self._dispatch_set_password(self.service_name, _chunk_key(base_key, new_gen, idx), chunk)
                    written = idx + 1
                manifest_started = True
                self._dispatch_set_password(self.service_name, base_key, manifest)
            except Exception as exc:
                # If the manifest write timed out after dispatch, a background/D-Bus worker may still
                # commit `base_key = manifest` afterwards. Skip rolling back `new_gen` chunks so both
                # old and new generations remain valid regardless of whether the late manifest lands.
                if not (manifest_started and _is_uncertain_write_timeout(exc)):
                    self._best_effort_delete_generation(base_key, new_gen, written)
                raise

            if previous_manifest is not None:
                self._best_effort_delete_generation(base_key, previous_manifest[0], previous_manifest[1])
            self._reset_lock_locked()
            if self._cache_enabled:
                self._cache[base_key] = value

    def get_secret(self, connector_id: str, field: str, *, raise_on_locked: bool = False) -> str | None:
        base_key = _secret_key(connector_id, field)
        with self._lock:
            if self._cache_enabled and base_key in self._cache:
                return self._cache[base_key]
            # Serve already-loaded single-vault entries even if an unrelated legacy key
            # tripped the lock circuit breaker, so migrated connections never black out.
            if self._use_single_vault and self._vault_loaded and base_key in self._vault_entries:
                val = self._vault_entries[base_key]
                if self._cache_enabled:
                    self._cache[base_key] = val
                return val
            if self._is_locked_now():
                if raise_on_locked:
                    raise KeyringLocked(self._lock_error or "OS Keyring is locked.")
                return None

            if self._use_single_vault:
                if not self._load_vault_locked(propagate_errors=raise_on_locked):
                    return None
                if base_key in self._vault_entries:
                    val = self._vault_entries[base_key]
                    if self._cache_enabled:
                        self._cache[base_key] = val
                    return val
                if base_key in self._legacy_checked:
                    return None
                ok, legacy_val = self._read_per_key_entry_locked(base_key, raise_on_locked=raise_on_locked)
                if not ok:
                    return None
                if legacy_val is None:
                    self._legacy_checked.add(base_key)
                    if self._cache_enabled:
                        self._cache[base_key] = None
                    return None
                # Lazily migrate legacy per-key item into the single macOS Keychain vault so
                # future sessions only need a single Keychain ACL prompt for the entire plugin.
                # Reload vault first so we never clobber concurrent writes from another process.
                try:
                    self._load_vault_locked(propagate_errors=True, force_reload=True)
                    updated = dict(self._vault_entries)
                    updated.setdefault(base_key, legacy_val)
                    self._save_vault_locked(updated)
                except Exception as exc:  # noqa: BLE001
                    if _is_keyring_lock_or_denied_error(exc):
                        self._trip_lock_locked(exc)
                    # Keep legacy item intact and leave `_legacy_checked` unset so future reads
                    # can retry migration once the error clears; still serve the read value.
                else:
                    self._legacy_checked.add(base_key)
                    self._best_effort_delete_legacy_entry_locked(base_key)
                resolved_val = self._vault_entries.get(base_key, legacy_val)
                if self._cache_enabled:
                    self._cache[base_key] = resolved_val
                return resolved_val

            ok, per_key_val = self._read_per_key_entry_locked(base_key, raise_on_locked=raise_on_locked)
            if ok and self._cache_enabled:
                self._cache[base_key] = per_key_val
            return per_key_val

    def delete_secret(self, connector_id: str, field: str) -> None:
        base_key = _secret_key(connector_id, field)
        with self._lock:
            if self._use_single_vault:
                self._load_vault_locked(propagate_errors=True, force_reload=True)
                if base_key in self._vault_entries:
                    updated = dict(self._vault_entries)
                    updated.pop(base_key, None)
                    self._save_vault_locked(updated)
                try:
                    self._delete_per_key_entry_locked(base_key)
                except Exception:
                    self._cache.pop(base_key, None)
                    raise
                self._legacy_checked.add(base_key)
                if self._cache_enabled:
                    self._cache[base_key] = None
                return

            try:
                self._delete_per_key_entry_locked(base_key)
            except Exception:
                self._cache.pop(base_key, None)
                raise
            if self._cache_enabled:
                self._cache[base_key] = None

    def has_secret(self, connector_id: str, field: str) -> bool:
        val = self.get_secret(connector_id, field)
        return bool(val)


class MemorySecretStore:
    """Ephemeral in-memory store for automated tests and Demo Mode isolation (never persisted)."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def get_status(self) -> KeyringStatus:
        return KeyringStatus(
            available=True,
            state="in_memory",
            backend="MemorySecretStore",
            reason=None,
            unlock_hint=None,
        )

    def set_secret(self, connector_id: str, field: str, value: str) -> None:
        if not value:
            raise ValueError("Secret value cannot be empty")
        if len(value.encode("utf-8")) > MAX_SECRET_UTF8_BYTES:
            raise ValueError(
                f"Secret exceeds maximum supported size ({MAX_SECRET_UTF8_BYTES // 1024} KB)."
            )
        self._data[_secret_key(connector_id, field)] = value

    def get_secret(self, connector_id: str, field: str) -> str | None:
        return self._data.get(_secret_key(connector_id, field))

    def delete_secret(self, connector_id: str, field: str) -> None:
        self._data.pop(_secret_key(connector_id, field), None)

    def has_secret(self, connector_id: str, field: str) -> bool:
        return bool(self._data.get(_secret_key(connector_id, field)))
