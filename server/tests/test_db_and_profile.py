"""Tests for SQLite repository, private profile.yaml, and secret store."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from keyring.errors import KeyringError, PasswordDeleteError

from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.profile import load_profile, parse_gdrive_folder_id, save_profile
from financial_planner.secrets import (
    CHUNK_MANIFEST_FLAG,
    MAX_SECRET_UTF8_BYTES,
    KeyringSecretStore,
    MemorySecretStore,
)


class _BoundedWinLikeKeyringBackend:
    """Simulated Windows Credential Manager backend with strict 2,560-byte UTF-16LE blob cap."""

    MAX_UTF16_BYTES = 2560

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.fail_on_write_index: int | None = None
        self.delete_error: Exception | None = None
        self.delete_order: list[str] = []
        self._write_calls = 0

    def set_password(self, service: str, username: str, password: str) -> None:
        self._write_calls += 1
        if self.fail_on_write_index is not None and self._write_calls == self.fail_on_write_index:
            raise KeyringError("Simulated mid-write keyring failure")
        if len(password.encode("utf-16-le")) > self.MAX_UTF16_BYTES:
            raise KeyringError("CredWrite blob exceeds 2560 UTF-16LE bytes")
        self.entries[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self.delete_order.append(username)
        if self.delete_error is not None:
            raise self.delete_error
        if (service, username) not in self.entries:
            raise PasswordDeleteError("Not found")
        del self.entries[(service, username)]


def test_profile_roundtrip_and_drive_url_parsing(tmp_path: Path) -> None:
    profile = load_profile(tmp_path)
    assert profile.base_currency == "USD"
    assert (tmp_path / "profile.yaml").is_file()

    assert parse_gdrive_folder_id("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQr") == "1AbCdEfGhIjKlMnOpQr"
    assert parse_gdrive_folder_id("DEMO_FOLDER_RENTALS") == "DEMO_FOLDER_RENTALS"
    with pytest.raises(ValueError):
        parse_gdrive_folder_id("not a valid folder!")

    profile.base_currency = "EUR"
    save_profile(tmp_path, profile)
    reloaded = load_profile(tmp_path)
    assert reloaded.base_currency == "EUR"


def test_memory_secret_store_lifecycle() -> None:
    store = MemorySecretStore()
    assert not store.has_secret("ibkr", "token")
    store.set_secret("ibkr", "token", "secret-123")
    assert store.has_secret("ibkr", "token")
    assert store.get_secret("ibkr", "token") == "secret-123"
    store.delete_secret("ibkr", "token")
    assert not store.has_secret("ibkr", "token")


def test_keyring_secret_store_chunks_large_pem_and_rotates_atomically() -> None:
    backend = _BoundedWinLikeKeyringBackend()
    store = KeyringSecretStore(service_name="test-svc", backend=backend)

    # 1. Small secret stays in a single entry (backwards-compatible)
    store.set_secret("openbank_es", "app_id", "app-uuid-1234")
    assert store.get_secret("openbank_es", "app_id") == "app-uuid-1234"
    assert list(backend.entries.keys()) == [("test-svc", "openbank_es:app_id")]

    # 2. Large 4096-bit-sized synthetic PEM (~3,400 chars = 6,800 UTF-16LE bytes) chunks cleanly
    large_pem = (
        "-----BEGIN TEST KEY-----\n"
        + "\n".join(f"{'A' * 63}{idx % 10}" for idx in range(52))
        + "\n-----END TEST KEY-----"
    )
    assert len(large_pem.encode("utf-16-le")) > backend.MAX_UTF16_BYTES
    store.set_secret("openbank_es", "private_key_pem", large_pem)
    assert store.has_secret("openbank_es", "private_key_pem")
    assert store.get_secret("openbank_es", "private_key_pem") == large_pem
    assert len(backend.entries) > 2  # manifest + multiple chunks + app_id

    # 3. Mid-write failure during rotation preserves previous secret and leaves zero orphan chunks
    before_keys = set(backend.entries.keys())
    rotated_pem = (
        "-----BEGIN TEST KEY-----\n"
        + "\n".join(f"{'B' * 63}{idx % 10}" for idx in range(52))
        + "\n-----END TEST KEY-----"
    )
    backend._write_calls = 0
    backend.fail_on_write_index = 2
    with pytest.raises(KeyringError):
        store.set_secret("openbank_es", "private_key_pem", rotated_pem)
    backend.fail_on_write_index = None
    assert store.get_secret("openbank_es", "private_key_pem") == large_pem
    assert set(backend.entries.keys()) == before_keys

    # 5. Final manifest write failure rolls back all newly written chunks cleanly
    backend._write_calls = 0
    backend.fail_on_write_index = 5  # 4 chunks + 1 manifest write
    with pytest.raises(KeyringError):
        store.set_secret("openbank_es", "private_key_pem", rotated_pem)
    backend.fail_on_write_index = None
    assert store.get_secret("openbank_es", "private_key_pem") == large_pem
    assert set(backend.entries.keys()) == before_keys

    # 6. Successful rotation replaces secret and deletes old generation chunks
    store.set_secret("openbank_es", "private_key_pem", rotated_pem)
    assert store.get_secret("openbank_es", "private_key_pem") == rotated_pem
    chunk_entries = [k for _, k in backend.entries if "::chunk:" in k]
    assert len(chunk_entries) == 4  # only the active generation's chunks remain

    # 7. Tampered chunk fails SHA-256 verification cleanly (never returns corrupted key)
    tampered_key = chunk_entries[0]
    original_chunk = backend.entries[("test-svc", tampered_key)]
    backend.entries[("test-svc", tampered_key)] = "X" + original_chunk[1:]
    assert store.get_secret("openbank_es", "private_key_pem") is None
    assert not store.has_secret("openbank_es", "private_key_pem")
    backend.entries[("test-svc", tampered_key)] = original_chunk
    assert store.get_secret("openbank_es", "private_key_pem") == rotated_pem

    # 8. Missing (deleted) chunk also returns None / False
    del backend.entries[("test-svc", tampered_key)]
    assert store.get_secret("openbank_es", "private_key_pem") is None
    assert not store.has_secret("openbank_es", "private_key_pem")
    backend.entries[("test-svc", tampered_key)] = original_chunk
    assert store.get_secret("openbank_es", "private_key_pem") == rotated_pem

    # 9. Non-KeyringError (e.g. Windows pywintypes.error) during rollback/cleanup never masks errors or fails committed saves
    backend._write_calls = 0
    backend.fail_on_write_index = 2
    backend.delete_error = RuntimeError("Simulated WinVault pywintypes delete failure")
    with pytest.raises(KeyringError, match="Simulated mid-write keyring failure"):
        store.set_secret("openbank_es", "private_key_pem", large_pem)
    backend.fail_on_write_index = None
    # Post-commit old-generation cleanup raising non-KeyringError must not fail an already committed write
    store.set_secret("openbank_es", "private_key_pem", large_pem)
    assert store.get_secret("openbank_es", "private_key_pem") == large_pem
    backend.delete_error = None

    # 10. Deleting chunked secret deletes chunks BEFORE manifest (crash-resumable) and cleans up active entries
    backend.delete_order.clear()
    store.delete_secret("openbank_es", "private_key_pem")
    assert not store.has_secret("openbank_es", "private_key_pem")
    assert backend.delete_order[-1] == "openbank_es:private_key_pem"
    assert all("::chunk:" in key for key in backend.delete_order[:-1])


def test_keyring_secret_store_handles_boundaries_manifest_collision_unicode_and_size_cap() -> None:
    backend = _BoundedWinLikeKeyringBackend()
    store = KeyringSecretStore(service_name="test-svc", backend=backend)

    # Exact 2048 UTF-16LE bytes (1024 ASCII chars) stays single-entry; 2050 bytes (1025 chars) chunks
    exact_single = "S" * 1024
    store.set_secret("inst", "exact_single", exact_single)
    assert store.get_secret("inst", "exact_single") == exact_single
    assert not any("exact_single::chunk:" in k for _, k in backend.entries)

    just_chunked = "C" * 1025
    store.set_secret("inst", "just_chunked", just_chunked)
    assert store.get_secret("inst", "just_chunked") == just_chunked
    assert sum(1 for _, k in backend.entries if "just_chunked::chunk:" in k) == 2

    # Literal secret resembling a manifest round-trips identically without being misparsed
    fake_manifest = json.dumps(
        {CHUNK_MANIFEST_FLAG: True, "gen": "deadbeef", "count": 1, "sha256": "0" * 64},
        separators=(",", ":"),
    )
    store.set_secret("inst", "weird", fake_manifest)
    assert store.get_secret("inst", "weird") == fake_manifest

    # Non-BMP 4-byte UTF-16 code points split cleanly within blob limit
    emoji_secret = "\U0001F511" * 900  # 3,600 UTF-16LE bytes
    store.set_secret("inst", "unicode_blob", emoji_secret)
    assert store.get_secret("inst", "unicode_blob") == emoji_secret

    # Overwriting chunked secret with small plain secret removes stale chunks
    store.set_secret("inst", "unicode_blob", "small-token")
    assert store.get_secret("inst", "unicode_blob") == "small-token"
    assert not any("unicode_blob::chunk:" in k for _, k in backend.entries)

    # Exact MAX_SECRET_UTF8_BYTES succeeds; +1 byte raises ValueError in both Keyring & Memory stores
    exact_max = "M" * MAX_SECRET_UTF8_BYTES
    store.set_secret("inst", "exact_max", exact_max)
    assert store.get_secret("inst", "exact_max") == exact_max
    with pytest.raises(ValueError, match="maximum supported size"):
        store.set_secret("inst", "private_key_pem", "A" * (MAX_SECRET_UTF8_BYTES + 1))

    mem = MemorySecretStore()
    mem.set_secret("inst", "exact_max", exact_max)
    assert mem.get_secret("inst", "exact_max") == exact_max
    with pytest.raises(ValueError, match="maximum supported size"):
        mem.set_secret("inst", "private_key_pem", "A" * (MAX_SECRET_UTF8_BYTES + 1))

    # Reserved chunk key prefix rejected; invalid max_chunk_utf16_bytes and MAX_CHUNK_COUNT rejected
    with pytest.raises(ValueError, match="reserved marker"):
        store.set_secret("inst", "bad::chunk:field", "val")
    with pytest.raises(ValueError, match="at least 512"):
        KeyringSecretStore(service_name="test-svc", backend=backend, max_chunk_utf16_bytes=256)
    with pytest.raises(ValueError, match="integer"):
        KeyringSecretStore(service_name="test-svc", backend=backend, max_chunk_utf16_bytes=True)  # type: ignore[arg-type]

    tiny_chunk_store = KeyringSecretStore(service_name="test-svc", backend=backend, max_chunk_utf16_bytes=512)
    with pytest.raises(ValueError, match="too many keyring chunks"):
        tiny_chunk_store.set_secret("inst", "huge_chunks", "Z" * (256 * 513))


def test_demo_seed_populates_expected_entities(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "demo.db")
    profile = load_profile(tmp_path)
    counts = seed_demo_data(repo, profile)
    assert counts["institutions"] == 6
    assert counts["holdings"] == 14
    assert counts["properties"] == 3
    assert len(repo.list_latest_holdings(primary_only=True)) == 14
    assert len(repo.list_properties_with_mortgages()) == 3
