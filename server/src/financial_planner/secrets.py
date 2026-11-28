"""Cross-platform OS Keyring secret management (zero plaintext secrets on disk).

Supports transparent, checksum-verified chunking for secrets whose UTF-16LE
encoding exceeds Windows Credential Manager's 2,560-byte `CredWrite` blob cap
(such as 2048/4096-bit RSA `.pem` private keys or certificate chains).
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets as py_secrets
from typing import Any, Protocol

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

SERVICE_NAME = "antigravity-financial-planner"
CHUNK_MANIFEST_FLAG = "__fp_chunked_v1__"
CHUNK_KEY_PREFIX = "::chunk:"
CHUNK_GEN_RE = re.compile(r"^[0-9a-f]{8}\Z")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")
# Stay safely below Windows Credential Manager's 2,560-byte UTF-16LE blob cap,
# while remaining large enough to hold the ~260-byte UTF-16LE chunk manifest.
MIN_CHUNK_UTF16_BYTES = 512
MAX_SINGLE_ENTRY_UTF16_BYTES = 2048
MAX_SECRET_UTF8_BYTES = 262_144
MAX_CHUNK_COUNT = 512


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
    if CHUNK_KEY_PREFIX in clean_conn or CHUNK_KEY_PREFIX in clean_field:
        raise ValueError(f"connector_id and field cannot contain reserved marker '{CHUNK_KEY_PREFIX}'")
    return f"{clean_conn}:{clean_field}"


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


def _parse_chunk_manifest(raw: str) -> tuple[str, int, str] | None:
    """Parse a chunked-secret manifest, returning (gen, count, sha256) or None."""
    if not raw.startswith("{") or CHUNK_MANIFEST_FLAG not in raw:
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
        backend: Any | None = None,
        max_chunk_utf16_bytes: int = MAX_SINGLE_ENTRY_UTF16_BYTES,
    ) -> None:
        if isinstance(max_chunk_utf16_bytes, bool) or not isinstance(max_chunk_utf16_bytes, int):
            raise ValueError("max_chunk_utf16_bytes must be an integer")
        if max_chunk_utf16_bytes < MIN_CHUNK_UTF16_BYTES:
            raise ValueError(f"max_chunk_utf16_bytes must be at least {MIN_CHUNK_UTF16_BYTES}")
        self.service_name = service_name
        self._backend = backend if backend is not None else keyring
        self._max_chunk_utf16_bytes = max_chunk_utf16_bytes

    def _safe_delete_raw(self, key: str) -> None:
        try:
            self._backend.delete_password(self.service_name, key)
        except (PasswordDeleteError, KeyringError, Exception):
            # Best-effort cleanup: Windows WinVaultKeyring can raise pywintypes.error
            # (not a KeyringError subclass); never abort rollback or mask committed saves.
            pass

    def _delete_generation(self, base_key: str, gen: str, count: int) -> None:
        for idx in range(count):
            self._safe_delete_raw(_chunk_key(base_key, gen, idx))

    def _read_raw(self, key: str) -> str | None:
        try:
            return self._backend.get_password(self.service_name, key)
        except (KeyringError, Exception):
            return None

    def set_secret(self, connector_id: str, field: str, value: str) -> None:
        if not value:
            raise ValueError("Secret value cannot be empty")
        utf8_bytes = value.encode("utf-8")
        if len(utf8_bytes) > MAX_SECRET_UTF8_BYTES:
            raise ValueError(
                f"Secret exceeds maximum supported size ({MAX_SECRET_UTF8_BYTES // 1024} KB)."
            )

        base_key = _secret_key(connector_id, field)
        previous_raw = self._read_raw(base_key)
        previous_manifest = _parse_chunk_manifest(previous_raw) if previous_raw is not None else None

        needs_chunking = (
            len(value.encode("utf-16-le")) > self._max_chunk_utf16_bytes
            or _parse_chunk_manifest(value) is not None
        )

        if not needs_chunking:
            self._backend.set_password(self.service_name, base_key, value)
            if previous_manifest is not None:
                self._delete_generation(base_key, previous_manifest[0], previous_manifest[1])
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
            self._delete_generation(base_key, new_gen, written)
            raise

        if previous_manifest is not None:
            self._delete_generation(base_key, previous_manifest[0], previous_manifest[1])

    def get_secret(self, connector_id: str, field: str) -> str | None:
        base_key = _secret_key(connector_id, field)
        raw = self._read_raw(base_key)
        if raw is None:
            return None
        manifest = _parse_chunk_manifest(raw)
        if manifest is None:
            return raw

        gen, count, expected_sha256 = manifest
        parts: list[str] = []
        for idx in range(count):
            part = self._read_raw(_chunk_key(base_key, gen, idx))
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
        raw = self._read_raw(base_key)
        manifest = _parse_chunk_manifest(raw) if raw is not None else None
        # Delete chunks before deleting the manifest so retries can resume cleanup if interrupted.
        if manifest is not None:
            self._delete_generation(base_key, manifest[0], manifest[1])
        self._safe_delete_raw(base_key)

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
