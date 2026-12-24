"""Cross-platform OS Keyring secret management.

Supports:
- Transparent, checksum-verified chunking for secrets whose UTF-16LE encoding
  exceeds Windows Credential Manager's 2,560-byte `CredWrite` blob cap (such as
  2048/4096-bit RSA `.pem` private keys or certificate chains).
- Process-local read caching and a lock/denial circuit breaker so a single
  denied/locked OS Keyring prompt never cascades into dozens of repeated modal
  dialogs across dashboard or connection-status refreshes.
- On macOS (`darwin`), a single-entry JSON vault (`__fp_vault_v1__`) with
  seamless lazy migration of legacy per-key items so the entire plugin shares
  one Keychain ACL instead of prompting separately for every credential and chunk.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets as py_secrets
import sys
import threading
import time
from collections.abc import Callable
from typing import Protocol

import keyring
from keyring.errors import InitError, KeyringError, KeyringLocked, NoKeyringError, PasswordDeleteError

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
    "-128",
    "-25293",
    "-25308",
)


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
            if any(marker in msg for marker in _LOCK_ERROR_MARKERS):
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
        if "auth failure" in msg or "-25293" in msg or "codesign" in msg:
            return (
                "macOS Keychain rejected the Python binary signature. "
                "Grant 'Always Allow' in Keychain Access or re-save credentials, then retry."
            )
        if isinstance(cur, KeyringLocked) or "denied" in msg or "-128" in msg or "cancel" in msg:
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
        lock_cooldown_seconds: float = DEFAULT_LOCK_COOLDOWN_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if isinstance(max_chunk_utf16_bytes, bool) or not isinstance(max_chunk_utf16_bytes, int):
            raise ValueError("max_chunk_utf16_bytes must be an integer")
        if max_chunk_utf16_bytes < MIN_CHUNK_UTF16_BYTES:
            raise ValueError(f"max_chunk_utf16_bytes must be at least {MIN_CHUNK_UTF16_BYTES}")
        if (
            isinstance(lock_cooldown_seconds, bool)
            or not isinstance(lock_cooldown_seconds, (int, float))
            or not math.isfinite(lock_cooldown_seconds)
            or lock_cooldown_seconds < 0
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
        self._lock_cooldown_seconds = float(lock_cooldown_seconds)
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._lock = threading.RLock()
        self._cache: dict[str, str | None] = {}
        self._vault_loaded = False
        self._vault_entries: dict[str, str] = {}
        self._legacy_checked: set[str] = set()
        self._locked_until: float = 0.0
        self._lock_error: str | None = None

    @property
    def is_locked(self) -> bool:
        """True while the OS Keyring lock/denial circuit breaker is active."""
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
        self._lock_error = None
        return False

    def _trip_lock_locked(self, exc: BaseException) -> None:
        if self._lock_cooldown_seconds > 0.0:
            self._locked_until = self._clock() + self._lock_cooldown_seconds
            self._lock_error = _safe_lock_error_summary(exc)

    def _reset_lock_locked(self) -> None:
        self._locked_until = 0.0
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

    def _best_effort_delete_raw(self, key: str) -> None:
        """Swallow backend errors ONLY for rollback or post-commit old-generation cleanup."""
        try:
            self._backend.delete_password(self.service_name, key)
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
        return self._backend.get_password(self.service_name, key)

    def _read_per_key_entry_locked(self, base_key: str) -> tuple[bool, str | None]:
        """Read a single per-key (possibly chunked) entry.

        Returns `(ok, value)`:
        - `(True, value)` when the backend read succeeded (`value` may be `None` if absent).
        - `(False, None)` when a backend read error or manifest/checksum corruption occurred.
        """
        try:
            raw = self._read_raw(base_key)
        except Exception as exc:  # noqa: BLE001
            if _is_keyring_lock_or_denied_error(exc):
                self._trip_lock_locked(exc)
            # Fail closed on backend read errors (including Windows pywintypes.error) so
            # read-only status checks (has_secret / get_connections_status) never crash.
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
            except Exception as exc:  # noqa: BLE001
                if _is_keyring_lock_or_denied_error(exc):
                    self._trip_lock_locked(exc)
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
            if _is_keyring_lock_or_denied_error(exc):
                self._trip_lock_locked(exc)
            if propagate_errors:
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
        self._backend.set_password(self.service_name, VAULT_KEY, blob)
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
                    self._backend.delete_password(self.service_name, _chunk_key(base_key, gen, idx))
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
                self._backend.delete_password(self.service_name, base_key)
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
                self._backend.set_password(self.service_name, base_key, value)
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
            try:
                for idx, chunk in enumerate(chunks):
                    self._backend.set_password(self.service_name, _chunk_key(base_key, new_gen, idx), chunk)
                    written = idx + 1
                self._backend.set_password(self.service_name, base_key, manifest)
            except Exception:
                self._best_effort_delete_generation(base_key, new_gen, written)
                raise

            if previous_manifest is not None:
                self._best_effort_delete_generation(base_key, previous_manifest[0], previous_manifest[1])
            self._reset_lock_locked()
            if self._cache_enabled:
                self._cache[base_key] = value

    def get_secret(self, connector_id: str, field: str) -> str | None:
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
                return None

            if self._use_single_vault:
                if not self._load_vault_locked(propagate_errors=False):
                    return None
                if base_key in self._vault_entries:
                    val = self._vault_entries[base_key]
                    if self._cache_enabled:
                        self._cache[base_key] = val
                    return val
                if base_key in self._legacy_checked:
                    return None
                ok, legacy_val = self._read_per_key_entry_locked(base_key)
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

            ok, per_key_val = self._read_per_key_entry_locked(base_key)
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
    """Ephemeral in-memory store for automated tests (never persisted)."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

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
