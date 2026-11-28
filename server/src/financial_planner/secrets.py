"""Cross-platform OS Keyring secret management.

Supports transparent, checksum-verified chunking for secrets whose UTF-16LE
encoding exceeds Windows Credential Manager's 2,560-byte `CredWrite` blob cap
(such as 2048/4096-bit RSA `.pem` private keys or certificate chains).
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets as py_secrets
import threading
from typing import Protocol

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

SERVICE_NAME = "antigravity-financial-planner"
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
    ) -> None:
        if isinstance(max_chunk_utf16_bytes, bool) or not isinstance(max_chunk_utf16_bytes, int):
            raise ValueError("max_chunk_utf16_bytes must be an integer")
        if max_chunk_utf16_bytes < MIN_CHUNK_UTF16_BYTES:
            raise ValueError(f"max_chunk_utf16_bytes must be at least {MIN_CHUNK_UTF16_BYTES}")
        self.service_name = service_name
        self._backend: _KeyringBackend = backend if backend is not None else keyring
        self._max_chunk_utf16_bytes = max_chunk_utf16_bytes
        self._lock = threading.Lock()

    def _best_effort_delete_raw(self, key: str) -> None:
        """Swallow backend errors ONLY for rollback or post-commit old-generation cleanup."""
        try:
            self._backend.delete_password(self.service_name, key)
        except Exception:  # noqa: BLE001
            # Windows WinVaultKeyring may raise pywintypes.error (not a KeyringError subclass);
            # rollback / post-commit cleanup must never abort mid-loop or mask committed saves.
            pass

    def _best_effort_delete_generation(self, base_key: str, gen: str, count: int) -> None:
        for idx in range(count):
            self._best_effort_delete_raw(_chunk_key(base_key, gen, idx))

    def _read_raw(self, key: str) -> str | None:
        return self._backend.get_password(self.service_name, key)

    def set_secret(self, connector_id: str, field: str, value: str) -> None:
        if not value:
            raise ValueError("Secret value cannot be empty")
        utf8_bytes = value.encode("utf-8")
        if len(utf8_bytes) > MAX_SECRET_UTF8_BYTES:
            raise ValueError(
                f"Secret exceeds maximum supported size ({MAX_SECRET_UTF8_BYTES // 1024} KB)."
            )

        base_key = _secret_key(connector_id, field)
        # Note: On Windows, WinVaultKeyring re-saves existing service entries into a compound
        # `user@service` target on each write (~2 CredWrite calls per chunk). PEM keys (~2-4 KB)
        # require only 2-4 chunks, while the 256 KB ceiling keeps worst-case writes bounded.
        with self._lock:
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

    def get_secret(self, connector_id: str, field: str) -> str | None:
        base_key = _secret_key(connector_id, field)
        try:
            raw = self._read_raw(base_key)
        except Exception:  # noqa: BLE001
            # Fail closed on backend read errors (including Windows pywintypes.error) so
            # read-only status checks (has_secret / get_connections_status) never crash.
            return None
        if raw is None:
            return None
        if not _looks_like_chunk_manifest(raw):
            return raw

        manifest = _parse_chunk_manifest(raw)
        if manifest is None:
            # Malformed, truncated, or unknown future manifest: never return manifest JSON as a secret.
            return None

        gen, count, expected_sha256 = manifest
        parts: list[str] = []
        for idx in range(count):
            try:
                part = self._read_raw(_chunk_key(base_key, gen, idx))
            except Exception:  # noqa: BLE001
                return None
            if part is None:
                return None
            parts.append(part)
        assembled = "".join(parts)
        actual_sha256 = hashlib.sha256(assembled.encode("utf-8")).hexdigest()
        if actual_sha256 != expected_sha256:
            return None
        return assembled

    def delete_secret(self, connector_id: str, field: str) -> None:
        base_key = _secret_key(connector_id, field)
        with self._lock:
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
            try:
                self._backend.delete_password(self.service_name, base_key)
            except PasswordDeleteError:
                pass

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
