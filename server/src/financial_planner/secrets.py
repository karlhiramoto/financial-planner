"""Cross-platform OS Keyring secret management.

Supports:
- Non-blocking lock pre-checks so locked or uninitialized OS keyrings never hang
  waiting for invisible GUI password prompts (Linux SecretService / GNOME Keyring,
  KDE KWallet, ChainerBackend unwrapping, and fail-open macOS Keychain checks).
- Process-local read caching and a lock/denial cooldown circuit breaker so a single
  denied/locked OS Keyring prompt never cascades into dozens of repeated modal
  dialogs across dashboard or connection-status refreshes.
- On macOS (`darwin`), an alternating dual-slot JSON vault
  (`__fp_vault_v1__a` / `__fp_vault_v1__b`) with monotonic sequence numbers,
  read-back verification, cross-process advisory file locking, and seamless lazy
  migration of legacy per-key items so the entire plugin shares a single Keychain
  ACL instead of prompting separately for every credential and chunk.
- Transparent, checksum-verified chunking for secrets whose UTF-16LE encoding
  exceeds Windows Credential Manager's 2,560-byte `CredWrite` blob cap (such as
  2048/4096-bit RSA `.pem` private keys or certificate chains).
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import ctypes.util
import hashlib
import importlib
import json
import math
import os
import re
import secrets as py_secrets
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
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
VAULT_SLOT_A = "__fp_vault_v1__a"
VAULT_SLOT_B = "__fp_vault_v1__b"
VAULT_SLOTS = (VAULT_SLOT_A, VAULT_SLOT_B)
VAULT_VERSION = 1
VAULT_ENCODED_PREFIX = "fpv1:"
VAULT_CHUNK_PREFIX = "::vchunk:"
VAULT_MAX_SLOT_ASCII_CHARS = 3400
VAULT_MAX_CHUNKS = 256
MAX_VAULT_UTF8_BYTES = 524_288
_MACOS_SECURITY_BIN = "/usr/bin/security"
_MACOS_SECURITY_CLI_TIMEOUT_SECONDS = 60.0
_MACOS_SECURITY_INTERACTIVE_MAX_LINE_BYTES = 3800
_MACOS_SECURITY_MAX_CHUNK_UTF8_BYTES = 1700
_MACOS_SECURITY_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/=:._-]+\Z")
_MACOS_SECURITY_EXIT_NOT_FOUND = 44
_MACOS_SECURITY_EXIT_LOCKED_CODES = frozenset({36, 51, 128})
_MACOS_SECURITY_RETURNED_RC_RE = re.compile(r"returned (-?\d+)")
DEFAULT_CACHE_TTL_SECONDS = 30.0
DEFAULT_LOCK_COOLDOWN_SECONDS = 300.0
TRANSIENT_INIT_COOLDOWN_SECONDS = 10.0
DEFAULT_VAULT_LOCK_TIMEOUT_SECONDS = 5.0
DEFAULT_MIGRATION_LOCK_TIMEOUT_SECONDS = 0.25
_LOCK_POLL_INTERVAL_SECONDS = 0.025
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
    "user interaction is not allowed",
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
                "macOS Keychain authentication failed (-25293; legacy binary signature mismatch). "
                "Credentials saved by legacy Python binaries may need one-time authorization or "
                "re-saving so `/usr/bin/security` can manage them cleanly, then retry."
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


_CORRUPT_VAULT_HINT = (
    "Back up or export any remaining credentials, then remove the damaged "
    "`__fp_vault_v1__*` entry under 'antigravity-financial-planner' in Keychain Access "
    "(or upgrade to the newer plugin version that created it) and click Re-check Keyring."
)


def _validate_vault_entries(parsed: Any) -> tuple[int, dict[str, str]] | None:
    if not isinstance(parsed, dict) or type(parsed.get("v")) is not int or parsed.get("v") != VAULT_VERSION:
        return None
    raw_seq = parsed.get("seq", 0)
    if type(raw_seq) is not int or raw_seq < 0:
        return None
    entries = parsed.get("entries")
    if not isinstance(entries, dict):
        return None
    validated: dict[str, str] = {}
    for k, v in entries.items():
        if not isinstance(k, str) or not k or not isinstance(v, str) or not v:
            return None
        validated[k] = v
    return raw_seq, validated


def _encode_vault_blob(seq: int, entries: dict[str, str]) -> str:
    """Serialize, enforce size cap, compress, and base64-encode a vault slot payload."""
    raw_bytes = json.dumps(
        {"v": VAULT_VERSION, "seq": seq, "entries": entries},
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    if len(raw_bytes) > MAX_VAULT_UTF8_BYTES:
        raise ValueError(
            f"Keyring vault exceeds maximum supported size ({MAX_VAULT_UTF8_BYTES // 1024} KB)."
        )
    compressed = zlib.compress(raw_bytes, level=6)
    return VAULT_ENCODED_PREFIX + base64.b64encode(compressed).decode("ascii")


def _parse_vault_blob(raw: str) -> tuple[int, dict[str, str]] | None:
    """Parse an `fpv1:` compressed or legacy plain-JSON `__fp_vault_v1__*` blob."""
    if raw.startswith(VAULT_ENCODED_PREFIX):
        b64_part = raw[len(VAULT_ENCODED_PREFIX) :]
        try:
            compressed = base64.b64decode(b64_part.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            return None
        if base64.b64encode(compressed).decode("ascii") != b64_part:
            return None
        try:
            decomp = zlib.decompressobj()
            raw_bytes = decomp.decompress(compressed, MAX_VAULT_UTF8_BYTES + 1)
            if len(raw_bytes) > MAX_VAULT_UTF8_BYTES or decomp.unconsumed_tail:
                return None
            raw_bytes += decomp.flush(MAX_VAULT_UTF8_BYTES + 1 - len(raw_bytes))
            if len(raw_bytes) > MAX_VAULT_UTF8_BYTES or not decomp.eof or decomp.unused_data:
                return None
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (zlib.error, UnicodeDecodeError, TypeError, ValueError):
            return None
        return _validate_vault_entries(parsed)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return _validate_vault_entries(parsed)


_VAULT_CHUNK_MANIFEST_KEYS = frozenset({"v", "seq", "chunked", "count", "sha256"})


def _parse_vault_chunk_manifest(raw: str) -> tuple[int, int, str] | None:
    """Parse a chunked vault-slot manifest, returning `(seq, count, sha256)` or None."""
    if not raw.startswith("{") or '"chunked"' not in raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if (
        not isinstance(parsed, dict)
        or set(parsed.keys()) != _VAULT_CHUNK_MANIFEST_KEYS
        or type(parsed.get("v")) is not int
        or parsed.get("v") != VAULT_VERSION
        or parsed.get("chunked") is not True
    ):
        return None
    seq = parsed.get("seq")
    count = parsed.get("count")
    digest = parsed.get("sha256")
    if (
        type(seq) is not int
        or seq < 0
        or type(count) is not int
        or count < 1
        or count > VAULT_MAX_CHUNKS
        or not isinstance(digest, str)
        or SHA256_HEX_RE.fullmatch(digest) is None
    ):
        return None
    return seq, count, digest


def _vault_chunk_key(slot: str, seq: int, idx: int) -> str:
    return f"{slot}{VAULT_CHUNK_PREFIX}{seq}:{idx}"


def _split_ascii_chunks(value: str, max_chars: int) -> list[str]:
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    return [value[i : i + max_chars] for i in range(0, len(value), max_chars)]


def _split_utf8_chunks(value: str, max_utf8_bytes: int) -> list[str]:
    """Split a string on code-point boundaries so each chunk fits max_utf8_bytes."""
    if max_utf8_bytes < 4:
        raise ValueError("max_utf8_bytes must be at least 4")
    chunks: list[str] = []
    buf: list[str] = []
    buf_bytes = 0
    for ch in value:
        ch_bytes = len(ch.encode("utf-8"))
        if buf and buf_bytes + ch_bytes > max_utf8_bytes:
            chunks.append("".join(buf))
            buf = [ch]
            buf_bytes = ch_bytes
        else:
            buf.append(ch)
            buf_bytes += ch_bytes
    if buf:
        chunks.append("".join(buf))
    return chunks


@dataclass(frozen=True)
class _VaultSnapshot:
    """Immutable snapshot returned by `_load_vault()` so mutations never read shared mutable state."""

    entries: dict[str, str]
    active_slot: str | None
    seq: int
    secondary_keys: frozenset[str] = frozenset()
    mutation_gen: int = 0
    slot_manifests: tuple[tuple[str, int, int], ...] = ()


class _VaultLockTimeoutError(TimeoutError):
    """Raised when waiting for the cross-process vault file lock exceeds its deadline."""


def _default_keyring_state_dir() -> Path:
    """Fixed per-user directory for vault lock & non-secret generation files (independent of `TMPDIR`)."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "antigravity-financial-planner"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "antigravity-financial-planner"
    return Path.home() / ".cache" / "antigravity-financial-planner"


def _ensure_private_state_dir(path: Path) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing to use symlinked state directory: {path.name}")
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            dfd = os.open(str(path), dir_flags)
        except OSError:
            if path.is_symlink():
                raise
            return
        try:
            with contextlib.suppress(OSError):
                os.fchmod(dfd, 0o700)
        finally:
            os.close(dfd)


def _read_gen_file(gen_path: Path | None) -> str | None:
    if gen_path is None:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(gen_path), flags)
    except OSError:
        return None
    try:
        raw = os.read(fd, 128).decode("utf-8", errors="ignore").strip()
    except OSError:
        return None
    finally:
        os.close(fd)
    return raw or None


def _write_gen_file(gen_path: Path | None) -> str | None:
    if gen_path is None:
        return None
    token = py_secrets.token_hex(12)
    tmp_path: Path | None = None
    try:
        _ensure_private_state_dir(gen_path.parent)
        candidate = gen_path.with_name(f".{gen_path.name}.{os.getpid()}.{py_secrets.token_hex(4)}.tmp")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(candidate), flags, 0o600)
        tmp_path = candidate
        try:
            os.write(fd, f"{token}\n".encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        # Retry briefly on Windows sharing violations (e.g., concurrent _read_gen_file handle).
        for attempt in range(4):
            try:
                os.replace(str(tmp_path), str(gen_path))
                break
            except PermissionError:
                if sys.platform != "win32" or attempt == 3:
                    raise
                time.sleep(0.01 * (attempt + 1))
    except OSError:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        return None
    return token


@contextlib.contextmanager
def _cross_process_file_lock(
    lock_path: Path,
    *,
    timeout_seconds: float = DEFAULT_VAULT_LOCK_TIMEOUT_SECONDS,
) -> Iterator[None]:
    """Acquire an advisory cross-process lock with non-blocking polling and a bounded deadline."""
    _ensure_private_state_dir(lock_path.parent)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    acquired = False
    try:
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (BlockingIOError, OSError) as exc:
                if sys.platform != "win32":
                    import errno

                    if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                        raise
                elif not isinstance(exc, (BlockingIOError, PermissionError)) and getattr(
                    exc, "errno", None
                ) not in (13, 36):
                    raise
                if time.monotonic() >= deadline:
                    raise _VaultLockTimeoutError(
                        "Timed out waiting for cross-process OS Keyring vault lock."
                    ) from exc
                time.sleep(min(_LOCK_POLL_INTERVAL_SECONDS, max(0.005, deadline - time.monotonic())))
        yield
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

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
        if isinstance(cur, (_UncertainWriteTimeoutError, TimeoutError, subprocess.TimeoutExpired)):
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


def _has_ascii_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _quote_security_arg(value: str) -> str:
    if _has_ascii_control_chars(value):
        raise ValueError("macOS security CLI argument cannot contain ASCII control characters.")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


_SECURITY_ECHO_SECRET_ARG_RE = re.compile(r"(?:^|\s)(-[wX])\s+(?:\"[^\"]*\"?|\S+)")


def _scrub_secret_from_error(text: str, secret: str | None) -> str:
    if not text:
        return ""
    scrubbed = text
    if secret:
        scrubbed = scrubbed.replace(secret, "[REDACTED]")
        escaped_secret = secret.replace("\\", "\\\\").replace('"', '\\"')
        if escaped_secret != secret:
            scrubbed = scrubbed.replace(escaped_secret, "[REDACTED]")
        hex_form = secret.encode("utf-8").hex()
        if len(hex_form) >= 8:
            scrubbed = re.sub(re.escape(hex_form), "[REDACTED]", scrubbed, flags=re.IGNORECASE)
    redacted_lines: list[str] = []
    for line in scrubbed.split("\n"):
        stripped = line.lstrip().lower()
        if stripped.startswith("password: "):
            redacted_lines.append("[REDACTED password line]")
        elif "add-generic-password" in stripped or _SECURITY_ECHO_SECRET_ARG_RE.search(line):
            redacted_lines.append(_SECURITY_ECHO_SECRET_ARG_RE.sub(r" \1 [REDACTED]", line))
        else:
            redacted_lines.append(line)
    return "\n".join(redacted_lines).strip()[:300]


def _security_error_indicates_lock(rc: int, stderr_text: str) -> bool:
    if rc in _MACOS_SECURITY_EXIT_LOCKED_CODES:
        return True
    for m in _MACOS_SECURITY_RETURNED_RC_RE.finditer(stderr_text):
        code = int(m.group(1))
        if code in (-128, -25293, -25308, 36, 51, 128):
            return True
    lowered = stderr_text.lower()
    return any(marker in lowered for marker in _LOCK_ERROR_MARKERS) or bool(
        _LOCK_OSSTATUS_RE.search(lowered)
    )


_SECURITY_HEX_VALUE_BYTES_RE = re.compile(rb"^0x([0-9A-Fa-f]+)(?:\s|$)")


def _parse_security_find_g_output(stderr_bytes: bytes) -> str:
    """Parse exact secret bytes from `security find-generic-password -g` stderr output."""
    body_bytes: bytes | None = None
    for raw_line in stderr_bytes.split(b"\n"):
        line = raw_line.rstrip(b"\r")
        if line.startswith(b"password: "):
            body_bytes = line[len(b"password: ") :]
            break
    if body_bytes is None:
        raise KeyringError("Unexpected output format from macOS security tool.")
    if body_bytes.startswith(b"0x"):
        m = _SECURITY_HEX_VALUE_BYTES_RE.match(body_bytes)
        if m is None:
            raise KeyringError("Failed to decode hex secret from macOS security tool.")
        try:
            return bytes.fromhex(m.group(1).decode("ascii")).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise KeyringError("Failed to decode hex secret from macOS security tool.") from exc
    try:
        body = body_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KeyringError("Invalid UTF-8 secret output from macOS security tool.") from exc
    if body.startswith('"') and body.endswith('"') and len(body) >= 2:
        return body[1:-1]
    raise KeyringError("Unexpected password encoding from macOS security tool.")


def _macos_cli_chunk_budget(
    service: str,
    account: str,
    keychain: str | None,
    *,
    hex_mode: bool,
    replace_acl: bool = False,
) -> int:
    """Compute the maximum raw ASCII/UTF-8 secret byte budget fitting `security -i`'s line limit."""
    q_svc = _quote_security_arg(service)
    q_acct = _quote_security_arg(account)
    update_flag = "" if replace_acl else "-U "
    kc_suffix = f" {_quote_security_arg(keychain)}" if keychain is not None else ""
    flag_part = "-X " if hex_mode else '-w ""'
    template = f"add-generic-password -s {q_svc} -a {q_acct} {update_flag}{flag_part}{kc_suffix}\n"
    remaining = _MACOS_SECURITY_INTERACTIVE_MAX_LINE_BYTES - len(template.encode("utf-8"))
    if hex_mode:
        if remaining < 8:
            raise PasswordSetError(
                "macOS security command metadata exceeds interactive line limit; "
                "shorten service, account, or KEYCHAIN_PATH."
            )
        return remaining // 2
    if remaining < 4:
        raise PasswordSetError(
            "macOS security command metadata exceeds interactive line limit; "
            "shorten service, account, or KEYCHAIN_PATH."
        )
    return remaining


def _macos_cli_build_add_line(
    service: str,
    account: str,
    password: str,
    keychain: str | None,
    *,
    replace_acl: bool = False,
) -> str:
    q_svc = _quote_security_arg(service)
    q_acct = _quote_security_arg(account)
    if _MACOS_SECURITY_SAFE_TOKEN_RE.fullmatch(password):
        secret_arg = f"-w {_quote_security_arg(password)}"
    else:
        secret_arg = f"-X {password.encode('utf-8').hex()}"
    update_flag = "" if replace_acl else "-U "
    kc_suffix = f" {_quote_security_arg(keychain)}" if keychain is not None else ""
    return f"add-generic-password -s {q_svc} -a {q_acct} {update_flag}{secret_arg}{kc_suffix}\n"


class _MacOSSecurityCliBackend:
    """Apple platform-signed `/usr/bin/security` CLI backend for macOS Keychain.

    Unlike ad-hoc or linker-signed Python binaries (whose `SecItem*` ACL entries break
    on every uv/Homebrew patch upgrade or fail `CSSMERR_CSP_VERIFY_FAILED`),
    `/usr/bin/security` carries Apple's stable `com.apple.security` platform signature.
    Secrets are passed strictly via stdin (`security -i`), never in `argv` or `env`.
    """

    def __init__(
        self,
        binary: str = _MACOS_SECURITY_BIN,
        *,
        timeout_seconds: float = _MACOS_SECURITY_CLI_TIMEOUT_SECONDS,
    ) -> None:
        self._binary = binary
        self._timeout_seconds = timeout_seconds

    @staticmethod
    def _clean_keychain(keychain: str | None) -> str | None:
        if isinstance(keychain, str) and keychain.strip():
            cleaned = keychain.strip()
            if _has_ascii_control_chars(cleaned):
                raise ValueError("macOS keychain path cannot contain ASCII control characters.")
            if cleaned.startswith("-"):
                cleaned = "./" + cleaned
            return cleaned
        return None

    def get_password(self, service: str, account: str, *, keychain: str | None = None) -> str | None:
        if _has_ascii_control_chars(service) or _has_ascii_control_chars(account):
            raise ValueError("macOS security CLI argument cannot contain ASCII control characters.")
        kc = self._clean_keychain(keychain)
        cmd = [self._binary, "find-generic-password", "-s", service, "-a", account, "-g"]
        if kc is not None:
            cmd.append(kc)
        try:
            proc = subprocess.run(  # noqa: S603
                cmd,
                capture_output=True,
                timeout=self._timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise KeyringLocked(
                "macOS Keychain prompt timed out; credential reads are paused temporarily. "
                + _MACOS_KEYCHAIN_UNLOCK_HINT
            ) from _UncertainWriteTimeoutError("macOS security CLI timed out.")
        except OSError as exc:
            raise InitError(f"Could not invoke macOS security tool ({type(exc).__name__}).") from exc

        if proc.returncode == 0:
            return _parse_security_find_g_output(proc.stderr)
        if proc.returncode == _MACOS_SECURITY_EXIT_NOT_FOUND:
            return None
        raw_stderr = proc.stderr.decode("utf-8", errors="replace")
        if _security_error_indicates_lock(proc.returncode, raw_stderr):
            raise KeyringLocked(
                "macOS Keychain access was denied or locked. " + _MACOS_KEYCHAIN_UNLOCK_HINT
            )
        err_text = _scrub_secret_from_error(raw_stderr, None)
        raise KeyringError(
            f"macOS security find-generic-password failed (exit {proc.returncode}): {err_text}"
        )

    def delete_password(
        self,
        service: str,
        account: str,
        *,
        keychain: str | None = None,
        allow_missing: bool = False,
    ) -> None:
        if _has_ascii_control_chars(service) or _has_ascii_control_chars(account):
            raise ValueError("macOS security CLI argument cannot contain ASCII control characters.")
        kc = self._clean_keychain(keychain)
        cmd = [self._binary, "delete-generic-password", "-s", service, "-a", account]
        if kc is not None:
            cmd.append(kc)
        try:
            proc = subprocess.run(  # noqa: S603
                cmd,
                capture_output=True,
                timeout=self._timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise KeyringLocked(
                "macOS Keychain prompt timed out while deleting credential. "
                + _MACOS_KEYCHAIN_UNLOCK_HINT
            ) from _UncertainWriteTimeoutError("macOS security CLI timed out.")
        except OSError as exc:
            raise InitError(f"Could not invoke macOS security tool ({type(exc).__name__}).") from exc

        if proc.returncode == 0:
            return
        if proc.returncode == _MACOS_SECURITY_EXIT_NOT_FOUND:
            if allow_missing:
                return
            raise PasswordDeleteError("Item not found")
        raw_stderr = proc.stderr.decode("utf-8", errors="replace")
        if _security_error_indicates_lock(proc.returncode, raw_stderr):
            raise KeyringLocked(
                "macOS Keychain access was denied or locked. " + _MACOS_KEYCHAIN_UNLOCK_HINT
            )
        err_text = _scrub_secret_from_error(raw_stderr, None)
        raise PasswordDeleteError(
            f"macOS security delete-generic-password failed (exit {proc.returncode}): {err_text}"
        )

    def set_password(
        self,
        service: str,
        account: str,
        password: str,
        *,
        keychain: str | None = None,
        replace_acl: bool = False,
    ) -> None:
        """Save a password via `security -i` stdin (never argv/env).

        Note: `replace_acl=True` deletes the existing item before re-adding so the item is
        recreated under Apple's `com.apple.security` ACL; it is non-atomic and intended strictly
        for inactive dual-slot vault targets and versioned chunk keys.
        """
        if not password:
            raise ValueError("Secret value cannot be empty")
        kc = self._clean_keychain(keychain)
        cmd_line = _macos_cli_build_add_line(
            service, account, password, kc, replace_acl=replace_acl
        )
        if len(cmd_line.encode("utf-8")) > _MACOS_SECURITY_INTERACTIVE_MAX_LINE_BYTES:
            raise PasswordSetError(
                "Secret exceeds macOS security interactive line limit; must be chunked."
            )

        if replace_acl:
            self.delete_password(service, account, keychain=kc, allow_missing=True)

        try:
            proc = subprocess.run(  # noqa: S603
                [self._binary, "-i"],
                input=cmd_line.encode("utf-8"),
                capture_output=True,
                timeout=self._timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise KeyringLocked(
                "macOS Keychain prompt timed out while saving credential. "
                + _MACOS_KEYCHAIN_UNLOCK_HINT
            ) from _UncertainWriteTimeoutError("macOS security CLI timed out.")
        except OSError as exc:
            raise InitError(f"Could not invoke macOS security tool ({type(exc).__name__}).") from exc

        raw_stderr = proc.stderr.decode("utf-8", errors="replace")
        has_returned_error = any(
            int(m.group(1)) != 0 for m in _MACOS_SECURITY_RETURNED_RC_RE.finditer(raw_stderr)
        )
        has_stderr_error = (
            has_returned_error
            or _security_error_indicates_lock(proc.returncode, raw_stderr)
            or any(
                ln.lstrip().lower().startswith(("security:", "usage:"))
                for ln in raw_stderr.splitlines()
            )
        )
        if proc.returncode == 0 and not has_stderr_error:
            return
        err_text = _scrub_secret_from_error(raw_stderr, password)
        if _security_error_indicates_lock(proc.returncode, raw_stderr):
            raise KeyringLocked(
                "macOS Keychain access was denied or locked. " + _MACOS_KEYCHAIN_UNLOCK_HINT
            )
        raise PasswordSetError(
            f"macOS security add-generic-password failed (exit {proc.returncode}): {err_text}"
        )


_MACOS_SECURITY_CLI = _MacOSSecurityCliBackend()


def _should_use_macos_security_cli(backend: Any) -> bool:
    # Match the concrete `keyring.backends.macOS.Keyring` class (including `.with_properties(...)`)
    # so test fakes subclassing it still exercise the direct-backend fallback paths.
    return (
        sys.platform == "darwin"
        and type(backend).__module__ == "keyring.backends.macOS"
        and type(backend).__name__ == "Keyring"
        and os.path.isfile(_MACOS_SECURITY_BIN)
    )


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
        if _should_use_macos_security_cli(backend):
            return _MACOS_SECURITY_CLI.get_password(
                service, username, keychain=getattr(backend, "keychain", None)
            )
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
    backend: Any,
    service: str,
    username: str,
    password: str,
    *,
    skip_probe: bool = False,
    replace_acl: bool = False,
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
        if _should_use_macos_security_cli(backend):
            _MACOS_SECURITY_CLI.set_password(
                service,
                username,
                password,
                keychain=getattr(backend, "keychain", None),
                replace_acl=replace_acl,
            )
            return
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
        if _should_use_macos_security_cli(backend):
            _MACOS_SECURITY_CLI.delete_password(
                service, username, keychain=getattr(backend, "keychain", None)
            )
            return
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
        cache_ttl_seconds: float | None = None,
        use_single_vault: bool | None = None,
        lock_cooldown_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
        vault_lock_path: Path | None = None,
        vault_gen_path: Path | None = None,
        vault_lock_timeout_seconds: float = DEFAULT_VAULT_LOCK_TIMEOUT_SECONDS,
        migration_lock_timeout_seconds: float = DEFAULT_MIGRATION_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        if isinstance(max_chunk_utf16_bytes, bool) or not isinstance(max_chunk_utf16_bytes, int):
            raise ValueError("max_chunk_utf16_bytes must be an integer")
        if max_chunk_utf16_bytes < MIN_CHUNK_UTF16_BYTES:
            raise ValueError(f"max_chunk_utf16_bytes must be at least {MIN_CHUNK_UTF16_BYTES}")
        if cache_ttl_seconds is not None and (
            isinstance(cache_ttl_seconds, bool)
            or not isinstance(cache_ttl_seconds, (int, float))
            or not math.isfinite(cache_ttl_seconds)
            or cache_ttl_seconds < 0
        ):
            raise ValueError("cache_ttl_seconds must be a finite non-negative number")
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
        for label, timeout_val in (
            ("vault_lock_timeout_seconds", vault_lock_timeout_seconds),
            ("migration_lock_timeout_seconds", migration_lock_timeout_seconds),
        ):
            if (
                isinstance(timeout_val, bool)
                or not isinstance(timeout_val, (int, float))
                or not math.isfinite(timeout_val)
                or timeout_val <= 0
            ):
                raise ValueError(f"{label} must be a finite positive number")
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
        self._vault_lock_timeout_seconds = float(vault_lock_timeout_seconds)
        self._migration_lock_timeout_seconds = float(migration_lock_timeout_seconds)
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        digest = hashlib.sha256(service_name.encode("utf-8")).hexdigest()[:16]
        if vault_lock_path is not None:
            self._vault_lock_path: Path | None = Path(vault_lock_path)
        elif backend is None:
            self._vault_lock_path = _default_keyring_state_dir() / f"vault-{digest}.lock"
        else:
            self._vault_lock_path = None
        if vault_gen_path is not None:
            self._vault_gen_path: Path | None = Path(vault_gen_path)
        elif backend is None:
            self._vault_gen_path = _default_keyring_state_dir() / f"vault-{digest}.gen"
        else:
            self._vault_gen_path = None
        # When a non-secret generation stamp file is configured and no explicit TTL was
        # requested, rely on generation-change invalidation instead of a periodic timer so
        # users who grant one-time Allow are NOT re-prompted every 30 seconds.
        if cache_ttl_seconds is not None:
            self._cache_ttl_seconds: float | None = float(cache_ttl_seconds)
        elif self._vault_gen_path is not None:
            self._cache_ttl_seconds = None
        else:
            self._cache_ttl_seconds = DEFAULT_CACHE_TTL_SECONDS
        # `_state_lock` guards ONLY in-memory cache/vault/breaker state and is NEVER held
        # across OS Keyring I/O so an open modal Keychain prompt never blocks `get_status()`
        # or cached reads. `_io_lock` serializes mutating backend writes/deletes in-process.
        self._state_lock = threading.RLock()
        self._io_lock = threading.RLock()
        self._legacy_read_lock = threading.Lock()
        self._mutation_gen: int = 0
        self._cache: dict[str, tuple[str | None, float | None]] = {}
        self._cached_gen_token: str | None = None
        self._vault_loaded = False
        self._vault_loaded_at: float = 0.0
        self._vault_entries: dict[str, str] = {}
        self._active_vault_slot: str | None = None
        self._active_vault_seq: int = 0
        self._had_non_empty_vault: bool = False
        self._legacy_vault_scrub_pending: bool = False
        self._gen_file_unreliable: bool = False
        self._corrupt_vault_error: str | None = None
        self._legacy_reads_paused_until: float = 0.0
        self._legacy_denial_error: str | None = None
        self._locked_until: float = 0.0
        self._lock_state: Literal["locked", "unavailable"] = "locked"
        self._lock_error: str | None = None

    @contextlib.contextmanager
    def _vault_mutation_guard(self, *, timeout_seconds: float | None = None) -> Iterator[None]:
        timeout = self._vault_lock_timeout_seconds if timeout_seconds is None else timeout_seconds
        deadline = time.monotonic() + max(0.0, timeout)
        if not self._io_lock.acquire(timeout=max(0.0, timeout)):
            raise _VaultLockTimeoutError(
                "Timed out waiting for in-process OS Keyring vault lock."
            )
        try:
            remaining = max(0.0, deadline - time.monotonic())
            if self._vault_lock_path is not None:
                with _cross_process_file_lock(self._vault_lock_path, timeout_seconds=remaining):
                    yield
            else:
                yield
        finally:
            self._io_lock.release()

    def _sync_external_gen_if_changed(self) -> None:
        """Invalidate in-process cache/vault snapshot if another process bumped the non-secret gen file."""
        if self._vault_gen_path is None:
            return
        with self._state_lock:
            start_gen = self._mutation_gen
        disk_token = _read_gen_file(self._vault_gen_path)
        with self._state_lock:
            # Never rewind `_cached_gen_token` if a local mutation committed while reading the file.
            if self._mutation_gen != start_gen:
                return
            if not self._vault_loaded and not self._cache:
                self._cached_gen_token = disk_token
                return
            if disk_token != self._cached_gen_token:
                self._mutation_gen += 1
                self._cache.clear()
                self._vault_loaded = False
                self._vault_loaded_at = 0.0
                self._cached_gen_token = disk_token

    def _bump_external_gen(self) -> None:
        if self._vault_gen_path is None:
            return
        new_token = _write_gen_file(self._vault_gen_path)
        with self._state_lock:
            self._mutation_gen += 1
            if new_token is not None:
                self._cached_gen_token = new_token
                self._gen_file_unreliable = False
            else:
                self._gen_file_unreliable = True
                if self._cache_ttl_seconds is None:
                    # Fall back to a bounded TTL if the gen file could not be updated and clear any
                    # existing `expires_at=None` entries so they cannot stay pinned indefinitely.
                    self._cache_ttl_seconds = DEFAULT_CACHE_TTL_SECONDS
                    self._cache.clear()
                    self._vault_loaded = False
                    self._vault_loaded_at = 0.0

    @property
    def is_locked(self) -> bool:
        """True while the store-wide OS Keyring lock/denial cooldown circuit breaker is active."""
        with self._state_lock:
            return self._is_locked_now()

    @property
    def is_legacy_paused(self) -> bool:
        """True while unmigrated legacy per-key reads are paused after a denial error."""
        with self._state_lock:
            return self._is_legacy_paused_now()

    @property
    def has_corrupt_vault(self) -> bool:
        """True when all OS Keyring vault slots failed schema/JSON validation."""
        with self._state_lock:
            return self._corrupt_vault_error is not None

    @property
    def lock_error(self) -> str | None:
        """Secret-free summary of the active OS Keyring lock/denial error, or None."""
        with self._state_lock:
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

    def _is_legacy_paused_now(self) -> bool:
        if self._legacy_reads_paused_until <= 0.0:
            return False
        if self._clock() < self._legacy_reads_paused_until:
            return True
        self._legacy_reads_paused_until = 0.0
        self._legacy_denial_error = None
        return False

    def _trip_lock(self, exc: BaseException) -> None:
        with self._state_lock:
            if self._lock_cooldown_seconds <= 0.0:
                return
            is_transient_init = isinstance(exc, (InitError, NoKeyringError))
            cooldown = (
                min(self._lock_cooldown_seconds, TRANSIENT_INIT_COOLDOWN_SECONDS)
                if is_transient_init
                else self._lock_cooldown_seconds
            )
            self._locked_until = self._clock() + cooldown
            self._lock_state = "unavailable" if is_transient_init else "locked"
            self._lock_error = _safe_lock_error_summary(exc)

    def _reset_lock(self) -> None:
        with self._state_lock:
            self._locked_until = 0.0
            self._lock_state = "locked"
            self._lock_error = None

    def _pause_legacy_reads(self, exc: BaseException) -> None:
        with self._state_lock:
            if self._lock_cooldown_seconds > 0.0:
                self._legacy_reads_paused_until = self._clock() + self._lock_cooldown_seconds
                self._legacy_denial_error = _safe_lock_error_summary(exc)

    def _cache_enabled_now(self) -> bool:
        return self._cache_enabled and (self._cache_ttl_seconds is None or self._cache_ttl_seconds > 0.0)

    def _cache_get(self, base_key: str) -> tuple[bool, str | None]:
        if not self._cache_enabled_now():
            return False, None
        with self._state_lock:
            entry = self._cache.get(base_key)
            if entry is None:
                return False, None
            val, expires_at = entry
            if expires_at is None or self._clock() < expires_at:
                return True, val
            self._cache.pop(base_key, None)
            return False, None

    def _cache_set(self, base_key: str, val: str | None, *, expected_gen: int | None = None) -> None:
        if not self._cache_enabled_now():
            return
        with self._state_lock:
            if expected_gen is not None and self._mutation_gen != expected_gen:
                return
            expires_at = None if self._cache_ttl_seconds is None else (self._clock() + self._cache_ttl_seconds)
            self._cache[base_key] = (val, expires_at)

    def _cache_pop(self, base_key: str) -> None:
        with self._state_lock:
            self._cache.pop(base_key, None)

    def _vault_fresh_locked(self, now: float) -> bool:
        if not self._vault_loaded or not self._cache_enabled_now():
            return False
        if self._cache_ttl_seconds is None:
            return True
        return (now - self._vault_loaded_at) < self._cache_ttl_seconds

    def reset_lock_state(self) -> None:
        """Clear any active OS Keyring lock/denial circuit breaker and legacy pause so the next read retries."""
        with self._state_lock:
            self._locked_until = 0.0
            self._lock_state = "locked"
            self._lock_error = None
            self._legacy_reads_paused_until = 0.0
            self._legacy_denial_error = None
            self._corrupt_vault_error = None

    def clear_cache(self) -> None:
        """Clear in-process cache, vault snapshot, vanished-vault latch, legacy pause, and lock breaker."""
        with self._state_lock:
            self._mutation_gen += 1
            self._cache.clear()
            self._cached_gen_token = None
            self._vault_loaded = False
            self._vault_loaded_at = 0.0
            self._vault_entries.clear()
            self._active_vault_slot = None
            self._active_vault_seq = 0
            self._had_non_empty_vault = False
            self._legacy_reads_paused_until = 0.0
            self._legacy_denial_error = None
            self._corrupt_vault_error = None
            self._locked_until = 0.0
            self._lock_state = "locked"
            self._lock_error = None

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
        with self._state_lock:
            if self._corrupt_vault_error is not None:
                return KeyringStatus(
                    available=False,
                    state="unavailable",
                    backend=probe_status["backend"],
                    reason=self._corrupt_vault_error,
                    unlock_hint=_CORRUPT_VAULT_HINT,
                )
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
            if self._is_legacy_paused_now() and not self._vault_entries:
                unlock_hint = (
                    _MACOS_KEYCHAIN_UNLOCK_HINT
                    if probe_status["backend"] == "macOS Keychain"
                    else _UNAVAILABLE_KEYRING_HINT
                )
                return KeyringStatus(
                    available=False,
                    state="locked",
                    backend=probe_status["backend"],
                    reason=self._legacy_denial_error,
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

    def _dispatch_set_password(
        self,
        service: str,
        username: str,
        password: str,
        *,
        replace_acl: bool = False,
    ) -> None:
        active, children = self._resolve_active_and_children()
        if children is None:
            _single_backend_set_password(active, service, username, password, replace_acl=replace_acl)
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
                _single_backend_set_password(
                    child, service, username, password, skip_probe=True, replace_acl=replace_acl
                )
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
            try:
                self._dispatch_delete_password(self.service_name, _chunk_key(base_key, gen, idx))
            except Exception as exc:  # noqa: BLE001
                if _is_keyring_lock_or_denied_error(exc):
                    break

    def _best_effort_delete_vault_chunks(
        self,
        slot: str,
        seq: int,
        count: int,
        *,
        propagate_lock: bool = False,
    ) -> None:
        for idx in range(count):
            try:
                self._dispatch_delete_password(self.service_name, _vault_chunk_key(slot, seq, idx))
            except Exception as exc:  # noqa: BLE001
                if _is_keyring_lock_or_denied_error(exc):
                    if propagate_lock:
                        raise
                    break

    def _active_macos_security_cli_keychain(self) -> tuple[bool, str | None]:
        """Return `(uses_cli, cleaned_keychain_or_None)` for the primary usable backend.

        Stops at the first non-macOS usable child (standard macOS chains do not place a
        read-only backend ahead of `macOS.Keyring`).
        """
        try:
            active, children = self._resolve_active_and_children()
        except Exception:  # noqa: BLE001
            return False, None
        candidates = [active] if children is None else [c for c in children if not _is_non_persistent_backend(c)]
        for child in candidates:
            if _is_backend_subclass(child, "keyring.backends.SecretService", "Keyring"):
                return False, None
            if _is_backend_subclass(child, "keyring.backends.kwallet", "DBusKeyring"):
                return False, None
            if _should_use_macos_security_cli(child):
                return True, _MacOSSecurityCliBackend._clean_keychain(getattr(child, "keychain", None))
            return False, None
        return False, None

    def _read_vault_slot(self, slot: str) -> tuple[str | None, tuple[int, int] | None, bool]:
        """Read a vault slot (single blob or chunked manifest), returning `(payload, manifest_meta, is_corrupt)`."""
        raw = self._read_raw(slot)
        if raw is None:
            return None, None, False
        if not (raw.startswith("{") and '"chunked"' in raw):
            return raw, None, False
        try:
            probe_json = json.loads(raw)
        except (TypeError, ValueError):
            return raw, None, False
        # Only treat as a chunked manifest when `"chunked"` is present WITHOUT `"entries"` so
        # legacy plain-JSON vaults containing a key or value equal to `"chunked"` load cleanly.
        if not isinstance(probe_json, dict) or "entries" in probe_json:
            return raw, None, False
        manifest = _parse_vault_chunk_manifest(raw)
        if manifest is None:
            return None, None, True
        seq, count, expected_sha256 = manifest
        parts: list[str] = []
        for idx in range(count):
            part = self._read_raw(_vault_chunk_key(slot, seq, idx))
            if part is None:
                return None, (seq, count), True
            parts.append(part)
        assembled = "".join(parts)
        if hashlib.sha256(assembled.encode("utf-8")).hexdigest() != expected_sha256:
            return None, (seq, count), True
        return assembled, (seq, count), False

    def _read_raw(self, key: str) -> str | None:
        return self._dispatch_get_password(self.service_name, key)

    def _read_per_key_entry(
        self,
        base_key: str,
        *,
        raise_on_locked: bool = False,
        per_key_denial_only: bool = False,
    ) -> tuple[bool, str | None]:
        """Read a single per-key (possibly chunked) entry without holding `_state_lock`.

        Returns `(ok, value)`:
        - `(True, value)` when the backend read succeeded (`value` may be `None` if absent).
        - `(False, None)` when a backend read error or manifest/checksum corruption occurred.
        """
        try:
            raw = self._read_raw(base_key)
        except (KeyringLocked, InitError, NoKeyringError) as exc:
            if per_key_denial_only and isinstance(exc, KeyringLocked):
                self._pause_legacy_reads(exc)
            else:
                self._trip_lock(exc)
            if raise_on_locked:
                raise
            return False, None
        except Exception as exc:  # noqa: BLE001
            if _is_keyring_lock_or_denied_error(exc):
                if per_key_denial_only:
                    self._pause_legacy_reads(exc)
                else:
                    self._trip_lock(exc)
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
                if per_key_denial_only and isinstance(exc, KeyringLocked):
                    self._pause_legacy_reads(exc)
                else:
                    self._trip_lock(exc)
                if raise_on_locked:
                    raise
                return False, None
            except Exception as exc:  # noqa: BLE001
                if _is_keyring_lock_or_denied_error(exc):
                    if per_key_denial_only:
                        self._pause_legacy_reads(exc)
                    else:
                        self._trip_lock(exc)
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

    def _load_vault(
        self,
        *,
        propagate_errors: bool,
        force_reload: bool = False,
        for_mutation: bool = False,
        skip_gen_sync: bool = False,
    ) -> _VaultSnapshot | None:
        """Load the macOS dual-slot vault into an immutable snapshot (or reload before mutations)."""
        if not for_mutation and not skip_gen_sync:
            self._sync_external_gen_if_changed()
        with self._state_lock:
            now = self._clock()
            start_gen = self._mutation_gen
            if not force_reload and self._vault_fresh_locked(now):
                return _VaultSnapshot(
                    entries=dict(self._vault_entries),
                    active_slot=self._active_vault_slot,
                    seq=self._active_vault_seq,
                    mutation_gen=start_gen,
                )
            if not propagate_errors and (self._is_locked_now() or self._corrupt_vault_error is not None):
                return None
            had_non_empty = self._had_non_empty_vault

        # Read both alternating slots (plus legacy single-slot `__fp_vault_v1__` if neither exists)
        # outside `_state_lock` so an open Keychain dialog never blocks `get_status()` or cached reads.
        best_slot: str | None = None
        best_seq = -1
        best_entries: dict[str, str] | None = None
        all_slot_keys: set[str] = set()
        slot_manifests: dict[str, tuple[int, int]] = {}
        saw_corrupt = False
        first_lock_exc: Exception | None = None
        first_read_exc: Exception | None = None

        for slot in VAULT_SLOTS:
            try:
                raw, manifest_meta, slot_corrupt = self._read_vault_slot(slot)
            except Exception as exc:  # noqa: BLE001
                if _is_keyring_lock_or_denied_error(exc):
                    first_lock_exc = exc
                else:
                    first_read_exc = exc
                # Stop immediately on the first slot error to avoid a wasted second Keychain prompt;
                # we fail closed whenever any slot cannot be read cleanly.
                break
            if manifest_meta is not None:
                slot_manifests[slot] = manifest_meta
            if slot_corrupt:
                saw_corrupt = True
                continue
            if raw is None:
                continue
            parsed = _parse_vault_blob(raw)
            if parsed is None:
                saw_corrupt = True
                continue
            seq, entries = parsed
            all_slot_keys.update(entries.keys())
            if seq > best_seq:
                best_seq = seq
                best_entries = entries
                best_slot = slot

        # Fail closed if ANY vault slot raised a lock or read error (for BOTH reads and mutations)
        # so a denied/unreadable newest slot never silently falls back to serving or overwriting stale data.
        # Fallback to the other slot is reserved for absent (`None`) or corrupt/unparseable slots.
        if first_lock_exc is not None:
            self._trip_lock(first_lock_exc)
            if propagate_errors:
                if not isinstance(first_lock_exc, (KeyringLocked, InitError, NoKeyringError)):
                    raise KeyringLocked(str(first_lock_exc)) from first_lock_exc
                raise first_lock_exc
            return None
        if first_read_exc is not None:
            if propagate_errors:
                raise first_read_exc
            return None

        if best_entries is None:
            # Backward-compatible read of legacy single-slot `__fp_vault_v1__`
            try:
                legacy_raw, legacy_meta, legacy_corrupt = self._read_vault_slot(VAULT_KEY)
            except Exception as exc:  # noqa: BLE001
                if _is_keyring_lock_or_denied_error(exc):
                    first_lock_exc = exc
                else:
                    first_read_exc = exc
                legacy_raw = None
                legacy_meta = None
                legacy_corrupt = False
            if first_lock_exc is not None:
                self._trip_lock(first_lock_exc)
                if propagate_errors:
                    if not isinstance(first_lock_exc, (KeyringLocked, InitError, NoKeyringError)):
                        raise KeyringLocked(str(first_lock_exc)) from first_lock_exc
                    raise first_lock_exc
                return None
            if first_read_exc is not None:
                if propagate_errors:
                    raise first_read_exc
                return None
            if legacy_meta is not None:
                slot_manifests[VAULT_KEY] = legacy_meta
            if legacy_corrupt:
                saw_corrupt = True
            elif legacy_raw is not None:
                parsed_legacy = _parse_vault_blob(legacy_raw)
                if parsed_legacy is None:
                    saw_corrupt = True
                else:
                    best_seq, best_entries = parsed_legacy
                    best_slot = VAULT_KEY
                    all_slot_keys.update(best_entries.keys())

        manifests_tuple = tuple((s, meta[0], meta[1]) for s, meta in sorted(slot_manifests.items()))

        if best_entries is not None:
            secondary_only = frozenset(all_slot_keys - set(best_entries.keys()))
            now = self._clock()
            with self._state_lock:
                if for_mutation or self._mutation_gen == start_gen:
                    self._vault_entries = dict(best_entries)
                    self._active_vault_slot = best_slot
                    self._active_vault_seq = best_seq
                    self._vault_loaded = True
                    self._vault_loaded_at = now
                    self._corrupt_vault_error = None
                    if best_entries:
                        self._had_non_empty_vault = True
                    if force_reload and self._cache_enabled_now():
                        self._cache.clear()
                        exp = None if self._cache_ttl_seconds is None else (now + self._cache_ttl_seconds)
                        for k, v in best_entries.items():
                            self._cache[k] = (v, exp)
                snap_gen = self._mutation_gen
            return _VaultSnapshot(
                entries=dict(best_entries),
                active_slot=best_slot,
                seq=best_seq,
                secondary_keys=secondary_only,
                mutation_gen=snap_gen,
                slot_manifests=manifests_tuple,
            )

        if saw_corrupt:
            msg = "Corrupt or unsupported OS Keyring vault entry; refusing to overwrite."
            with self._state_lock:
                if for_mutation or self._mutation_gen == start_gen:
                    self._corrupt_vault_error = msg
            if propagate_errors:
                raise ValueError(msg)
            return None

        if had_non_empty and for_mutation:
            raise RuntimeError(
                "Previously loaded OS Keyring vault unexpectedly vanished; refusing to overwrite."
            )

        now = self._clock()
        with self._state_lock:
            if not had_non_empty:
                if for_mutation or self._mutation_gen == start_gen:
                    self._vault_entries = {}
                    self._active_vault_slot = None
                    self._active_vault_seq = 0
                    self._vault_loaded = True
                    self._vault_loaded_at = now
                    self._corrupt_vault_error = None
                    if force_reload and self._cache_enabled_now():
                        self._cache.clear()
                return _VaultSnapshot(
                    entries={},
                    active_slot=None,
                    seq=0,
                    mutation_gen=self._mutation_gen,
                    slot_manifests=manifests_tuple,
                )
        return None

    def _write_and_verify_vault_slot(
        self,
        target_slot: str,
        seq: int,
        entries: dict[str, str],
        *,
        old_manifest: tuple[int, int] | None = None,
    ) -> tuple[int, int] | None:
        encoded = _encode_vault_blob(seq, entries)
        use_cli, cli_kc = self._active_macos_security_cli_keychain()
        slot_chunk_limit = VAULT_MAX_SLOT_ASCII_CHARS
        if use_cli:
            max_acct = _vault_chunk_key(target_slot, seq, VAULT_MAX_CHUNKS - 1)
            dynamic_limit = _macos_cli_chunk_budget(
                self.service_name, max_acct, cli_kc, hex_mode=False, replace_acl=True
            )
            slot_chunk_limit = min(slot_chunk_limit, dynamic_limit)
        if len(encoded) <= slot_chunk_limit:
            self._dispatch_set_password(self.service_name, target_slot, encoded, replace_acl=True)
            verify_payload, _, verify_corrupt = self._read_vault_slot(target_slot)
            verified = _parse_vault_blob(verify_payload) if (verify_payload is not None and not verify_corrupt) else None
            if verified is None or verified[0] != seq or verified[1] != entries:
                raise KeyringError("OS Keyring vault write verification failed; previous vault slot remains intact.")
            if old_manifest is not None:
                self._best_effort_delete_vault_chunks(target_slot, old_manifest[0], old_manifest[1])
            return None

        chunks = _split_ascii_chunks(encoded, slot_chunk_limit)
        if len(chunks) > VAULT_MAX_CHUNKS:
            raise ValueError(
                f"Keyring vault requires too many chunks ({len(chunks)} > {VAULT_MAX_CHUNKS})."
            )
        manifest_json = json.dumps(
            {
                "v": VAULT_VERSION,
                "seq": seq,
                "chunked": True,
                "count": len(chunks),
                "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
        if use_cli:
            manifest_line = _macos_cli_build_add_line(
                self.service_name, target_slot, manifest_json, cli_kc, replace_acl=True
            )
            if len(manifest_line.encode("utf-8")) > _MACOS_SECURITY_INTERACTIVE_MAX_LINE_BYTES:
                raise PasswordSetError(
                    "macOS security vault manifest exceeds interactive line limit; "
                    "shorten service or KEYCHAIN_PATH."
                )
        written = 0
        manifest_started = False
        try:
            for idx, chunk in enumerate(chunks):
                self._dispatch_set_password(
                    self.service_name,
                    _vault_chunk_key(target_slot, seq, idx),
                    chunk,
                    replace_acl=True,
                )
                written = idx + 1
            manifest_started = True
            self._dispatch_set_password(self.service_name, target_slot, manifest_json, replace_acl=True)
        except Exception as exc:
            skip_rollback = (manifest_started and _is_uncertain_write_timeout(exc)) or (
                use_cli and _is_keyring_lock_or_denied_error(exc)
            )
            if not skip_rollback:
                self._best_effort_delete_vault_chunks(target_slot, seq, written)
            raise

        verify_payload, _, verify_corrupt = self._read_vault_slot(target_slot)
        verified = _parse_vault_blob(verify_payload) if (verify_payload is not None and not verify_corrupt) else None
        if verified is None or verified[0] != seq or verified[1] != entries:
            raise KeyringError("OS Keyring vault write verification failed; previous vault slot remains intact.")
        if old_manifest is not None and old_manifest[0] != seq:
            self._best_effort_delete_vault_chunks(target_slot, old_manifest[0], old_manifest[1])
        return seq, len(chunks)

    def _save_vault_under_mutation_guard(
        self,
        entries: dict[str, str],
        *,
        prev_slot: str | None,
        prev_seq: int,
        scrub_both_slots: bool = False,
        cache_key: str | None = None,
        cache_value: str | None = None,
        slot_manifests: tuple[tuple[str, int, int], ...] = (),
    ) -> _VaultSnapshot:
        """Write to the inactive alternating vault slot, verify read-back, and optionally scrub the old slot."""
        manifests_map: dict[str, tuple[int, int]] = {s: (mseq, cnt) for s, mseq, cnt in slot_manifests}
        target_slot = VAULT_SLOT_B if prev_slot == VAULT_SLOT_A else VAULT_SLOT_A
        # Advance past any known corrupt slot manifest sequence too so old chunks never collide.
        max_known_seq = max((prev_seq, *(mseq for mseq, _ in manifests_map.values())))
        next_seq = max_known_seq + 1
        new_meta = self._write_and_verify_vault_slot(
            target_slot, next_seq, entries, old_manifest=manifests_map.get(target_slot)
        )
        if new_meta is not None:
            manifests_map[target_slot] = new_meta
        else:
            manifests_map.pop(target_slot, None)
        final_slot = target_slot
        final_seq = next_seq
        try:
            if scrub_both_slots and prev_slot in VAULT_SLOTS:
                second_slot = prev_slot
                second_seq = next_seq + 1
                second_meta = self._write_and_verify_vault_slot(
                    second_slot, second_seq, entries, old_manifest=manifests_map.get(second_slot)
                )
                if second_meta is not None:
                    manifests_map[second_slot] = second_meta
                else:
                    manifests_map.pop(second_slot, None)
                final_slot = second_slot
                final_seq = second_seq
            elif scrub_both_slots and prev_slot == VAULT_KEY:
                other_slot = VAULT_SLOT_B if target_slot == VAULT_SLOT_A else VAULT_SLOT_A
                second_seq = next_seq + 1
                other_meta = self._write_and_verify_vault_slot(
                    other_slot, second_seq, entries, old_manifest=manifests_map.get(other_slot)
                )
                if other_meta is not None:
                    manifests_map[other_slot] = other_meta
                else:
                    manifests_map.pop(other_slot, None)
                final_slot = other_slot
                final_seq = second_seq
            if scrub_both_slots:
                try:
                    legacy_meta = manifests_map.get(VAULT_KEY)
                    if legacy_meta is None:
                        with self._state_lock:
                            need_legacy_manifest_read = self._legacy_vault_scrub_pending
                        if need_legacy_manifest_read:
                            raw_legacy_key = self._read_raw(VAULT_KEY)
                            if raw_legacy_key is not None:
                                parsed_lmeta = _parse_vault_chunk_manifest(raw_legacy_key)
                                if parsed_lmeta is not None:
                                    legacy_meta = (parsed_lmeta[0], parsed_lmeta[1])
                    self._verified_delete_raw(VAULT_KEY)
                    if legacy_meta is not None:
                        self._best_effort_delete_vault_chunks(VAULT_KEY, legacy_meta[0], legacy_meta[1])
                        manifests_map.pop(VAULT_KEY, None)
                except Exception:
                    with self._state_lock:
                        self._legacy_vault_scrub_pending = True
                    raise
                with self._state_lock:
                    self._legacy_vault_scrub_pending = False
        except Exception:
            # `target_slot` already committed without the deleted entries; invalidate caches and
            # bump the external gen so other processes reload the reduced vault immediately even
            # though the caller must retry to finish scrubbing the secondary/legacy slot.
            self._bump_external_gen()
            with self._state_lock:
                if scrub_both_slots and prev_slot == VAULT_KEY:
                    self._legacy_vault_scrub_pending = True
                self._mutation_gen += 1
                self._cache.clear()
                self._vault_loaded = False
                self._vault_loaded_at = 0.0
            raise
        now = self._clock()
        self._bump_external_gen()
        with self._state_lock:
            self._mutation_gen += 1
            self._vault_entries = dict(entries)
            self._active_vault_slot = final_slot
            self._active_vault_seq = final_seq
            self._vault_loaded = True
            self._vault_loaded_at = now
            self._corrupt_vault_error = None
            if entries:
                self._had_non_empty_vault = True
            self._locked_until = 0.0
            self._lock_state = "locked"
            self._lock_error = None
            if cache_key is not None and self._cache_enabled_now():
                exp = None if self._cache_ttl_seconds is None else (now + self._cache_ttl_seconds)
                self._cache[cache_key] = (cache_value, exp)
            snap_gen = self._mutation_gen
        return _VaultSnapshot(
            entries=dict(entries),
            active_slot=final_slot,
            seq=final_seq,
            mutation_gen=snap_gen,
            slot_manifests=tuple((s, meta[0], meta[1]) for s, meta in sorted(manifests_map.items())),
        )

    def _handle_password_delete_error(self, key: str, exc: PasswordDeleteError) -> None:
        """Ignore `PasswordDeleteError` ONLY when the item is confirmed absent (macOS raises it for all statuses)."""
        if _is_keyring_lock_or_denied_error(exc):
            raise KeyringLocked(str(exc)) from exc
        try:
            still_there = self._read_raw(key)
        except Exception as read_exc:  # noqa: BLE001
            if _is_keyring_lock_or_denied_error(read_exc):
                raise KeyringLocked(str(read_exc)) from read_exc
            raise exc from read_exc
        if still_there is not None:
            raise exc

    def _verified_delete_raw(self, key: str) -> None:
        try:
            self._dispatch_delete_password(self.service_name, key)
        except PasswordDeleteError as exc:
            self._handle_password_delete_error(key, exc)

    def reset_corrupt_vault(self) -> None:
        """Explicit recovery helper: delete corrupt vault slots (and any chunks) so credentials can be re-saved."""
        try:
            with self._vault_mutation_guard():
                for slot in (*VAULT_SLOTS, VAULT_KEY):
                    raw_slot = self._read_raw(slot)
                    manifest = _parse_vault_chunk_manifest(raw_slot) if raw_slot is not None else None
                    if manifest is not None:
                        self._best_effort_delete_vault_chunks(
                            slot, manifest[0], manifest[1], propagate_lock=True
                        )
                    self._verified_delete_raw(slot)
                self._bump_external_gen()
                with self._state_lock:
                    self._mutation_gen += 1
                    self._cache.clear()
                    self._vault_entries.clear()
                    self._active_vault_slot = None
                    self._active_vault_seq = 0
                    self._vault_loaded = False
                    self._vault_loaded_at = 0.0
                    self._had_non_empty_vault = False
                    self._legacy_vault_scrub_pending = False
                    self._legacy_reads_paused_until = 0.0
                    self._legacy_denial_error = None
                    self._corrupt_vault_error = None
        except _VaultLockTimeoutError as exc:
            raise KeyringError(
                "Timed out waiting for another process to finish accessing the OS Keyring vault; "
                "dismiss any open Keychain dialog and retry."
            ) from exc

    def _delete_per_key_entry_under_io_lock(self, base_key: str) -> None:
        # Propagate read errors so we never delete the base manifest while leaving chunks orphaned.
        raw = self._read_raw(base_key)
        manifest = _parse_chunk_manifest(raw) if raw is not None else None
        first_error: Exception | None = None

        # Delete chunks BEFORE deleting the manifest; stop immediately on lock/denial errors
        # to avoid N repeated Keychain prompts, while still attempting remaining chunks on
        # transient non-lock errors so the manifest stays intact for retry.
        if manifest is not None:
            gen, count, _ = manifest
            for idx in range(count):
                chunk_k = _chunk_key(base_key, gen, idx)
                try:
                    self._dispatch_delete_password(self.service_name, chunk_k)
                except PasswordDeleteError as exc:
                    try:
                        self._handle_password_delete_error(chunk_k, exc)
                    except Exception as verify_exc:  # noqa: BLE001
                        if _is_keyring_lock_or_denied_error(verify_exc):
                            self._pause_legacy_reads(verify_exc)
                            raise
                        if first_error is None:
                            first_error = verify_exc
                except Exception as exc:  # noqa: BLE001
                    if _is_keyring_lock_or_denied_error(exc):
                        self._pause_legacy_reads(exc)
                        raise
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error

        # Deliberately propagate non-not-found base-key delete errors so callers know deletion failed.
        if raw is not None or not self._use_single_vault:
            self._verified_delete_raw(base_key)

    def set_secret(self, connector_id: str, field: str, value: str) -> None:
        if not value:
            raise ValueError("Secret value cannot be empty")
        utf8_bytes = value.encode("utf-8")
        if len(utf8_bytes) > MAX_SECRET_UTF8_BYTES:
            raise ValueError(
                f"Secret exceeds maximum supported size ({MAX_SECRET_UTF8_BYTES // 1024} KB)."
            )

        base_key = _secret_key(connector_id, field)
        if self._use_single_vault:
            try:
                with self._vault_mutation_guard():
                    snapshot = self._load_vault(propagate_errors=True, force_reload=True, for_mutation=True)
                    if snapshot is None:
                        raise KeyringError("OS Keyring vault could not be loaded.")
                    if base_key not in snapshot.entries:
                        # Probe legacy per-key item before writing so an unreadable/denied legacy
                        # credential is never silently shadowed by a new write.
                        try:
                            self._read_raw(base_key)
                        except (KeyringLocked, InitError, NoKeyringError):
                            raise
                        except Exception as exc:  # noqa: BLE001
                            if _is_keyring_lock_or_denied_error(exc):
                                raise KeyringLocked(str(exc)) from exc
                            raise
                    updated = dict(snapshot.entries)
                    updated[base_key] = value
                    self._save_vault_under_mutation_guard(
                        updated,
                        prev_slot=snapshot.active_slot,
                        prev_seq=snapshot.seq,
                        cache_key=base_key,
                        cache_value=value,
                        slot_manifests=snapshot.slot_manifests,
                    )
                    return
            except _VaultLockTimeoutError as exc:
                raise KeyringError(
                    "Timed out waiting for another process to finish accessing the OS Keyring vault; "
                    "dismiss any open Keychain dialog and retry."
                ) from exc

        with self._io_lock:
            # Ensure `_cached_gen_token` reflects any unseen external write before bumping so
            # unrelated cached entries are never pinned across a missed generation change.
            self._sync_external_gen_if_changed()
            # Note: On Windows, WinVaultKeyring re-saves existing service entries into a compound
            # `user@service` target on each write (~2 CredWrite calls per chunk). PEM keys (~2-4 KB)
            # require only 2-4 chunks, while the 256 KB ceiling keeps worst-case writes bounded.
            # Propagate read errors so rotation never writes over an unreadable previous manifest.
            previous_raw = self._read_raw(base_key)
            previous_manifest = _parse_chunk_manifest(previous_raw) if previous_raw is not None else None

            use_cli, cli_kc = self._active_macos_security_cli_keychain()
            cli_hex_budget = _MACOS_SECURITY_MAX_CHUNK_UTF8_BYTES
            cli_safe_budget = _MACOS_SECURITY_INTERACTIVE_MAX_LINE_BYTES
            if use_cli:
                sample_chunk_acct = _chunk_key(base_key, "ffffffff", MAX_CHUNK_COUNT - 1)
                cli_hex_budget = min(
                    cli_hex_budget,
                    _macos_cli_chunk_budget(self.service_name, sample_chunk_acct, cli_kc, hex_mode=True),
                )
                cli_safe_budget = _macos_cli_chunk_budget(
                    self.service_name, sample_chunk_acct, cli_kc, hex_mode=False
                )
                value_safe = _MACOS_SECURITY_SAFE_TOKEN_RE.fullmatch(value) is not None
                needs_macos_cli_chunking = len(utf8_bytes) > (
                    cli_safe_budget if value_safe else cli_hex_budget
                )
            else:
                needs_macos_cli_chunking = False
            needs_chunking = (
                len(value.encode("utf-16-le")) > self._max_chunk_utf16_bytes
                or _looks_like_chunk_manifest(value)
                or needs_macos_cli_chunking
            )

            if not needs_chunking:
                self._dispatch_set_password(self.service_name, base_key, value)
                if previous_manifest is not None:
                    self._best_effort_delete_generation(base_key, previous_manifest[0], previous_manifest[1])
                self._bump_external_gen()
                with self._state_lock:
                    self._mutation_gen += 1
                    self._cache.clear()
                    self._locked_until = 0.0
                    self._lock_state = "locked"
                    self._lock_error = None
                    if self._cache_enabled_now():
                        exp = None if self._cache_ttl_seconds is None else (self._clock() + self._cache_ttl_seconds)
                        self._cache[base_key] = (value, exp)
                return

            chunks = _split_utf16_chunks(value, self._max_chunk_utf16_bytes)
            if use_cli:
                cli_chunks: list[str] = []
                for chunk in chunks:
                    is_safe = _MACOS_SECURITY_SAFE_TOKEN_RE.fullmatch(chunk) is not None
                    limit = cli_safe_budget if is_safe else cli_hex_budget
                    if len(chunk.encode("utf-8")) > limit:
                        cli_chunks.extend(_split_utf8_chunks(chunk, limit))
                    else:
                        cli_chunks.append(chunk)
                chunks = cli_chunks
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
            if use_cli:
                manifest_line = _macos_cli_build_add_line(
                    self.service_name, base_key, manifest, cli_kc, replace_acl=False
                )
                if len(manifest_line.encode("utf-8")) > _MACOS_SECURITY_INTERACTIVE_MAX_LINE_BYTES:
                    raise PasswordSetError(
                        "macOS security secret manifest exceeds interactive line limit; "
                        "shorten service, account, or KEYCHAIN_PATH."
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
                if manifest_started and _is_uncertain_write_timeout(exc):
                    self._bump_external_gen()
                    with self._state_lock:
                        self._mutation_gen += 1
                        self._cache.clear()
                elif not (use_cli and _is_keyring_lock_or_denied_error(exc)):
                    self._best_effort_delete_generation(base_key, new_gen, written)
                raise

            if previous_manifest is not None:
                self._best_effort_delete_generation(base_key, previous_manifest[0], previous_manifest[1])
            self._bump_external_gen()
            with self._state_lock:
                self._mutation_gen += 1
                self._cache.clear()
                self._locked_until = 0.0
                self._lock_state = "locked"
                self._lock_error = None
                if self._cache_enabled_now():
                    exp = None if self._cache_ttl_seconds is None else (self._clock() + self._cache_ttl_seconds)
                    self._cache[base_key] = (value, exp)

    def get_secret(self, connector_id: str, field: str, *, raise_on_locked: bool = False) -> str | None:
        base_key = _secret_key(connector_id, field)
        self._sync_external_gen_if_changed()
        hit, cached_val = self._cache_get(base_key)
        if hit:
            return cached_val

        with self._state_lock:
            now = self._clock()
            start_gen = self._mutation_gen
            if self._use_single_vault and self._vault_fresh_locked(now) and base_key in self._vault_entries:
                val = self._vault_entries[base_key]
                self._cache_set(base_key, val, expected_gen=start_gen)
                return val
            if self._is_locked_now():
                if raise_on_locked:
                    raise KeyringLocked(self._lock_error or "OS Keyring is locked.")
                return None

        if self._use_single_vault:
            snapshot = self._load_vault(propagate_errors=raise_on_locked, skip_gen_sync=True)
            if snapshot is None:
                return None
            if base_key in snapshot.entries:
                val = snapshot.entries[base_key]
                with self._state_lock:
                    if self._mutation_gen != start_gen:
                        hit_now, cur_val = self._cache_get(base_key)
                        if hit_now:
                            return cur_val
                        # Only skip caching when `_mutation_gen` moved; return the freshly read `val`
                        # rather than a spurious `None` after an unrelated `clear_cache()` / write.
                        return val
                self._cache_set(base_key, val, expected_gen=start_gen)
                return val
            with self._legacy_read_lock:
                # Re-check cache, vault, lock breaker, and legacy pause after acquiring the
                # serialization lock so concurrent callers queued behind a denied or freshly
                # migrated read return immediately without triggering duplicate Keychain prompts.
                self._sync_external_gen_if_changed()
                hit_after, cached_after = self._cache_get(base_key)
                if hit_after:
                    return cached_after
                with self._state_lock:
                    now_after = self._clock()
                    start_gen = self._mutation_gen
                    if self._vault_fresh_locked(now_after) and base_key in self._vault_entries:
                        val = self._vault_entries[base_key]
                        self._cache_set(base_key, val, expected_gen=start_gen)
                        return val
                    if self._is_locked_now():
                        if raise_on_locked:
                            raise KeyringLocked(self._lock_error or "OS Keyring is locked.")
                        return None
                    if self._is_legacy_paused_now():
                        if raise_on_locked:
                            raise KeyringLocked(
                                self._legacy_denial_error
                                or "OS Keyring access to legacy credentials is paused."
                            )
                        return None
                    pre_seq = self._active_vault_seq if self._vault_loaded else snapshot.seq
                pre_gen_token = _read_gen_file(self._vault_gen_path)
                # Vault itself is loaded and accessible: any denial on an unmigrated legacy key
                # pauses further legacy reads (preventing prompt storms) while keeping vault entries active.
                ok, legacy_val = self._read_per_key_entry(
                    base_key,
                    raise_on_locked=raise_on_locked,
                    per_key_denial_only=True,
                )
                if not ok:
                    return None
                if legacy_val is None:
                    with self._state_lock:
                        if self._mutation_gen != start_gen:
                            hit_now, cur_val = self._cache_get(base_key)
                            if hit_now:
                                return cur_val
                            return None
                    self._cache_set(base_key, None, expected_gen=start_gen)
                    return None
                # Lazily copy legacy per-key item into the dual-slot macOS Keychain vault under
                # a short-timeout cross-process lock. Re-read the legacy item ONLY if another
                # process/thread changed the vault seq or generation file during our read so
                # uncontended migrations never trigger a second Keychain prompt.
                resolved_val: str | None = legacy_val
                should_cache = True
                cache_expected_gen: int | None = start_gen
                try:
                    with self._vault_mutation_guard(timeout_seconds=self._migration_lock_timeout_seconds):
                        fresh_snap = self._load_vault(propagate_errors=True, force_reload=True, for_mutation=True)
                        if fresh_snap is not None:
                            if base_key in fresh_snap.entries:
                                resolved_val = fresh_snap.entries[base_key]
                                cache_expected_gen = fresh_snap.mutation_gen
                            else:
                                post_gen_token = _read_gen_file(self._vault_gen_path)
                                with self._state_lock:
                                    gen_unreliable = self._gen_file_unreliable
                                vault_changed = (
                                    self._vault_gen_path is None
                                    or gen_unreliable
                                    or (pre_seq > 0 and pre_gen_token is None and post_gen_token is None)
                                    or fresh_snap.mutation_gen != start_gen
                                    or fresh_snap.seq != pre_seq
                                    or post_gen_token != pre_gen_token
                                )
                                if vault_changed:
                                    ok_re, re_val = self._read_per_key_entry(
                                        base_key,
                                        raise_on_locked=raise_on_locked,
                                        per_key_denial_only=True,
                                    )
                                else:
                                    ok_re, re_val = True, legacy_val
                                if not ok_re:
                                    # Do not cache unverified `legacy_val` if the re-read failed.
                                    should_cache = False
                                    resolved_val = None
                                elif re_val is None:
                                    resolved_val = None
                                    cache_expected_gen = fresh_snap.mutation_gen
                                else:
                                    updated = dict(fresh_snap.entries)
                                    updated[base_key] = re_val
                                    saved_snap = self._save_vault_under_mutation_guard(
                                        updated,
                                        prev_slot=fresh_snap.active_slot,
                                        prev_seq=fresh_snap.seq,
                                        cache_key=base_key,
                                        cache_value=re_val,
                                        slot_manifests=fresh_snap.slot_manifests,
                                    )
                                    resolved_val = re_val
                                    should_cache = False
                                    cache_expected_gen = saved_snap.mutation_gen
                except _VaultLockTimeoutError:
                    # Another process holds the vault lock (possibly showing a Keychain dialog):
                    # skip migration cleanly instead of freezing this server.
                    return legacy_val
                except (KeyringLocked, InitError, NoKeyringError):
                    if raise_on_locked:
                        raise
                    should_cache = False
                except Exception as exc:  # noqa: BLE001
                    if _is_keyring_lock_or_denied_error(exc):
                        self._trip_lock(exc)
                        if raise_on_locked:
                            raise KeyringLocked(str(exc)) from exc
                    should_cache = False
                if should_cache:
                    self._cache_set(base_key, resolved_val, expected_gen=cache_expected_gen)
                return resolved_val

        ok, per_key_val = self._read_per_key_entry(base_key, raise_on_locked=raise_on_locked)
        if ok:
            with self._state_lock:
                if self._mutation_gen != start_gen:
                    hit_now, cur_val = self._cache_get(base_key)
                    if hit_now:
                        return cur_val
            self._cache_set(base_key, per_key_val, expected_gen=start_gen)
        return per_key_val

    def delete_secret(self, connector_id: str, field: str) -> None:
        base_key = _secret_key(connector_id, field)
        if self._use_single_vault:
            try:
                with self._vault_mutation_guard():
                    with self._state_lock:
                        self._mutation_gen += 1
                    # Delete legacy per-key item FIRST so a failed delete never removes the
                    # newer vault copy while resurrecting an outdated legacy credential.
                    try:
                        self._delete_per_key_entry_under_io_lock(base_key)
                    except Exception:
                        self._cache_pop(base_key)
                        raise
                    snapshot = self._load_vault(propagate_errors=True, force_reload=True, for_mutation=True)
                    if snapshot is None:
                        raise KeyringError("OS Keyring vault could not be loaded.")
                    with self._state_lock:
                        legacy_scrub_pending = self._legacy_vault_scrub_pending
                    if base_key in snapshot.entries:
                        updated = dict(snapshot.entries)
                        updated.pop(base_key, None)
                        # Scrub deleted credential from BOTH vault slots (and legacy VAULT_KEY).
                        self._save_vault_under_mutation_guard(
                            updated,
                            prev_slot=snapshot.active_slot,
                            prev_seq=snapshot.seq,
                            scrub_both_slots=True,
                            cache_key=base_key,
                            cache_value=None,
                            slot_manifests=snapshot.slot_manifests,
                        )
                    elif base_key in snapshot.secondary_keys or legacy_scrub_pending:
                        # Retry safety: a prior delete committed the winning slot and failed before
                        # scrubbing the secondary slot or legacy VAULT_KEY; zero extra reads in common case.
                        self._save_vault_under_mutation_guard(
                            dict(snapshot.entries),
                            prev_slot=snapshot.active_slot,
                            prev_seq=snapshot.seq,
                            scrub_both_slots=True,
                            cache_key=base_key,
                            cache_value=None,
                            slot_manifests=snapshot.slot_manifests,
                        )
                    else:
                        self._bump_external_gen()
                        with self._state_lock:
                            self._mutation_gen += 1
                            if self._cache_enabled_now():
                                exp = None if self._cache_ttl_seconds is None else (self._clock() + self._cache_ttl_seconds)
                                self._cache[base_key] = (None, exp)
                    return
            except _VaultLockTimeoutError as exc:
                raise KeyringError(
                    "Timed out waiting for another process to finish accessing the OS Keyring vault; "
                    "dismiss any open Keychain dialog and retry."
                ) from exc

        with self._io_lock:
            self._sync_external_gen_if_changed()
            with self._state_lock:
                self._mutation_gen += 1
            try:
                self._delete_per_key_entry_under_io_lock(base_key)
            except Exception:
                self._cache_pop(base_key)
                raise
            self._bump_external_gen()
            with self._state_lock:
                self._mutation_gen += 1
                self._cache.clear()
                if self._cache_enabled_now():
                    exp = None if self._cache_ttl_seconds is None else (self._clock() + self._cache_ttl_seconds)
                    self._cache[base_key] = (None, exp)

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
