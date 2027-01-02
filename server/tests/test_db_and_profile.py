"""Tests for SQLite repository, private profile.yaml, and secret store."""

from __future__ import annotations

import json
import threading
from datetime import date, UTC
from pathlib import Path

import pytest
from keyring.errors import InitError, KeyringError, KeyringLocked, PasswordDeleteError

from financial_planner.connectors.market_data import MarketDataConnector
from financial_planner.connectors.sheets_bootstrap import (
    _clean_number,
    import_rebalancing_targets_json,
    import_tmoap_holdings_json,
    import_tmoap_setup_json,
    parse_rebalancing_targets_json,
    parse_rebalancing_targets_with_warnings,
    parse_ticker_category_rows,
    parse_ticker_category_text,
)
from financial_planner.db.repository import CURRENT_SCHEMA_VERSION, LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.profile import load_profile, parse_gdrive_folder_id, save_profile
from financial_planner.secrets import (
    CHUNK_MANIFEST_FLAG,
    MAX_SECRET_UTF8_BYTES,
    MAX_VAULT_UTF8_BYTES,
    VAULT_SLOT_A,
    VAULT_SLOT_B,
    VAULT_SLOTS,
    KeyringSecretStore,
    MemorySecretStore,
    _parse_vault_blob,
)


class _BoundedWinLikeKeyringBackend:
    """Simulated Windows Credential Manager backend with strict 2,560-byte UTF-16LE blob cap."""

    MAX_UTF16_BYTES = 2560

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.fail_on_write_index: int | None = None
        self.read_error: Exception | None = None
        self.read_error_on_key: str | None = None
        self.delete_error: Exception | None = None
        self.delete_error_on_key: str | None = None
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
        if self.read_error is not None and (
            self.read_error_on_key is None or self.read_error_on_key == username
        ):
            raise self.read_error
        return self.entries.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self.delete_order.append(username)
        if self.delete_error is not None and (
            self.delete_error_on_key is None or self.delete_error_on_key == username
        ):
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

    # 4. Final manifest write failure rolls back all newly written chunks cleanly
    backend._write_calls = 0
    backend.fail_on_write_index = 5  # 4 chunks + 1 manifest write
    with pytest.raises(KeyringError):
        store.set_secret("openbank_es", "private_key_pem", rotated_pem)
    backend.fail_on_write_index = None
    assert store.get_secret("openbank_es", "private_key_pem") == large_pem
    assert set(backend.entries.keys()) == before_keys

    # 5. Successful rotation replaces secret and deletes old generation chunks
    store.set_secret("openbank_es", "private_key_pem", rotated_pem)
    assert store.get_secret("openbank_es", "private_key_pem") == rotated_pem
    chunk_entries = [k for _, k in backend.entries if "::chunk:" in k]
    assert len(chunk_entries) == 4  # only the active generation's chunks remain

    # 6. Tampered or missing chunk fails SHA-256 verification cleanly (never returns corrupted key)
    tampered_key = chunk_entries[0]
    original_chunk = backend.entries[("test-svc", tampered_key)]
    backend.entries[("test-svc", tampered_key)] = "X" + original_chunk[1:]
    assert store.get_secret("openbank_es", "private_key_pem") is None
    assert not store.has_secret("openbank_es", "private_key_pem")
    backend.entries[("test-svc", tampered_key)] = original_chunk
    assert store.get_secret("openbank_es", "private_key_pem") == rotated_pem

    del backend.entries[("test-svc", tampered_key)]
    assert store.get_secret("openbank_es", "private_key_pem") is None
    assert not store.has_secret("openbank_es", "private_key_pem")
    backend.entries[("test-svc", tampered_key)] = original_chunk
    assert store.get_secret("openbank_es", "private_key_pem") == rotated_pem

    # 7. Clean delete removes chunks BEFORE manifest and leaves zero chunk residue
    backend.delete_order.clear()
    store.delete_secret("openbank_es", "private_key_pem")
    assert not store.has_secret("openbank_es", "private_key_pem")
    assert backend.delete_order[-1] == "openbank_es:private_key_pem"
    assert all("::chunk:" in key for key in backend.delete_order[:-1])
    assert list(backend.entries.keys()) == [("test-svc", "openbank_es:app_id")]


def test_keyring_secret_store_propagates_read_and_delete_errors_and_serializes_threads() -> None:
    backend = _BoundedWinLikeKeyringBackend()
    store = KeyringSecretStore(service_name="test-svc", backend=backend)

    large_pem = (
        "-----BEGIN TEST KEY-----\n"
        + "\n".join(f"{'P' * 63}{idx % 10}" for idx in range(52))
        + "\n-----END TEST KEY-----"
    )
    rotated_pem = (
        "-----BEGIN TEST KEY-----\n"
        + "\n".join(f"{'Q' * 63}{idx % 10}" for idx in range(52))
        + "\n-----END TEST KEY-----"
    )
    store.set_secret("openbank_es", "private_key_pem", large_pem)
    snapshot = dict(backend.entries)

    # 1. Read failure (including non-KeyringError like Windows pywintypes.error) fails closed in get_secret/has_secret
    #    on both manifest reads and chunk reads
    chunk_keys = sorted(k for _, k in backend.entries if "::chunk:" in k)
    backend.read_error = RuntimeError("Keyring locked")
    assert store.get_secret("openbank_es", "private_key_pem") is None
    assert not store.has_secret("openbank_es", "private_key_pem")
    backend.read_error_on_key = chunk_keys[0]
    assert store.get_secret("openbank_es", "private_key_pem") is None
    assert not store.has_secret("openbank_es", "private_key_pem")
    backend.read_error_on_key = None

    # 2. Read failure during delete_secret propagates and leaves manifest + chunks untouched (no orphans)
    with pytest.raises(RuntimeError, match="Keyring locked"):
        store.delete_secret("openbank_es", "private_key_pem")
    assert backend.entries == snapshot

    # 3. Read failure during rotation propagates and leaves keyring untouched
    with pytest.raises(RuntimeError, match="Keyring locked"):
        store.set_secret("openbank_es", "private_key_pem", rotated_pem)
    assert backend.entries == snapshot
    backend.read_error = None

    # 4. Non-not-found delete error on a chunk preserves the manifest so retry can finish, and propagates
    backend.delete_error = RuntimeError("Access denied on chunk")
    backend.delete_error_on_key = chunk_keys[1]
    with pytest.raises(RuntimeError, match="Access denied on chunk"):
        store.delete_secret("openbank_es", "private_key_pem")
    assert ("test-svc", "openbank_es:private_key_pem") in backend.entries  # manifest preserved for retry
    # Retry once error clears deletes remaining chunk + manifest cleanly
    backend.delete_error = None
    backend.delete_error_on_key = None
    store.delete_secret("openbank_es", "private_key_pem")
    assert backend.entries == {}

    # 5. Non-not-found delete error on base key propagates (e.g. SimpleFIN setup_token burn)
    store.set_secret("sf_us", "setup_token", "one-time-tok")
    backend.delete_error = RuntimeError("Access denied on base key")
    with pytest.raises(RuntimeError, match="Access denied on base key"):
        store.delete_secret("sf_us", "setup_token")
    backend.delete_error = None
    store.delete_secret("sf_us", "setup_token")
    assert backend.entries == {}

    # 6. Best-effort rollback / post-commit cleanup still ignores non-KeyringError without masking write errors
    store.set_secret("openbank_es", "private_key_pem", large_pem)
    backend._write_calls = 0
    backend.fail_on_write_index = 2
    backend.delete_error = RuntimeError("Simulated WinVault pywintypes rollback delete failure")
    with pytest.raises(KeyringError, match="Simulated mid-write keyring failure"):
        store.set_secret("openbank_es", "private_key_pem", rotated_pem)
    backend.fail_on_write_index = None
    store.set_secret("openbank_es", "private_key_pem", rotated_pem)
    assert store.get_secret("openbank_es", "private_key_pem") == rotated_pem
    backend.delete_error = None

    # 7. Concurrent rotations in-process serialize cleanly under self._lock without orphaning chunks
    concurrent_backend = _BoundedWinLikeKeyringBackend()
    concurrent_store = KeyringSecretStore(service_name="test-svc", backend=concurrent_backend)
    errors: list[Exception] = []

    def _rotate(tag: str) -> None:
        try:
            for round_idx in range(6):
                payload = f"-----BEGIN TEST KEY-----\n{(tag + str(round_idx)) * 1600}\n-----END TEST KEY-----"
                concurrent_store.set_secret("openbank_es", "private_key_pem", payload)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_rotate, args=("A",))
    t2 = threading.Thread(target=_rotate, args=("B",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors
    assert concurrent_store.get_secret("openbank_es", "private_key_pem") is not None
    concurrent_store.delete_secret("openbank_es", "private_key_pem")
    assert concurrent_backend.entries == {}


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

    # Literal secrets matching the manifest prefilter (both valid and malformed JSON) round-trip cleanly
    fake_manifest = json.dumps(
        {CHUNK_MANIFEST_FLAG: True, "gen": "deadbeef", "count": 1, "sha256": "0" * 64},
        separators=(",", ":"),
    )
    store.set_secret("inst", "weird", fake_manifest)
    assert store.get_secret("inst", "weird") == fake_manifest

    malformed_literal = '{"__fp_chunked_v1__": "not-a-valid-manifest'
    store.set_secret("inst", "weird_malformed", malformed_literal)
    assert store.get_secret("inst", "weird_malformed") == malformed_literal

    # Corrupted, truncated, or future-version manifest directly in backend NEVER leaks raw JSON as a secret
    backend.entries[("test-svc", "inst:corrupt_manifest")] = '{"__fp_chunked_v1__":true,"count":9999}'
    assert store.get_secret("inst", "corrupt_manifest") is None
    assert not store.has_secret("inst", "corrupt_manifest")

    backend.entries[("test-svc", "inst:future_manifest")] = '{"__fp_chunked_v2__":true,"gen":"12345678"}'
    assert store.get_secret("inst", "future_manifest") is None
    assert not store.has_secret("inst", "future_manifest")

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

    # Reserved chunk key marker and ':' in connector_id rejected (prevents cross-secret chunk overwrite)
    with pytest.raises(ValueError, match="reserved marker"):
        store.set_secret("inst", "bad::chunk:field", "val")
    with pytest.raises(ValueError, match="cannot contain ':'"):
        store.set_secret("x:y:", "chunk:abcd1234:0", "overwrite-attempt")
    with pytest.raises(ValueError, match="at least 512"):
        KeyringSecretStore(service_name="test-svc", backend=backend, max_chunk_utf16_bytes=256)
    with pytest.raises(ValueError, match="integer"):
        KeyringSecretStore(service_name="test-svc", backend=backend, max_chunk_utf16_bytes=True)  # type: ignore[arg-type]

    tiny_chunk_store = KeyringSecretStore(service_name="test-svc", backend=backend, max_chunk_utf16_bytes=512)
    with pytest.raises(ValueError, match="too many keyring chunks"):
        tiny_chunk_store.set_secret("inst", "huge_chunks", "Z" * (256 * 513))


class _CountingKeyringBackend:
    """In-memory mock backend without Windows 2.5KB cap that counts get/set/delete calls."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.get_calls: list[str] = []
        self.set_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.read_error: Exception | None = None
        self.read_error_on_key: str | None = None

    def set_password(self, service: str, username: str, password: str) -> None:
        self.set_calls.append(username)
        self.entries[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        self.get_calls.append(username)
        if self.read_error is not None and (
            self.read_error_on_key is None or self.read_error_on_key == username
        ):
            raise self.read_error
        return self.entries.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self.delete_calls.append(username)
        if (service, username) not in self.entries:
            raise PasswordDeleteError("Not found")
        del self.entries[(service, username)]


def test_keyring_read_cache_and_lock_circuit_breaker() -> None:
    backend = _CountingKeyringBackend()
    backend.entries[("test-svc", "plaid:client_id")] = "cid-123"
    backend.entries[("test-svc", "plaid:secret")] = "sec-456"
    now = [100.0]
    store = KeyringSecretStore(
        service_name="test-svc",
        backend=backend,
        cache_enabled=True,
        use_single_vault=False,
        lock_cooldown_seconds=60.0,
        clock=lambda: now[0],
    )

    # 1. Repeated reads of present & absent keys hit backend only once each
    assert store.get_secret("plaid", "client_id") == "cid-123"
    assert store.has_secret("plaid", "client_id") is True
    assert store.get_secret("plaid", "client_id") == "cid-123"
    assert store.get_secret("plaid", "sandbox_secret") is None
    assert store.has_secret("plaid", "sandbox_secret") is False
    assert backend.get_calls == ["plaid:client_id", "plaid:sandbox_secret"]

    # 2. set_secret and delete_secret update cache without extra reads
    store.set_secret("plaid", "client_id", "cid-999")
    backend.get_calls.clear()
    assert store.get_secret("plaid", "client_id") == "cid-999"
    assert backend.get_calls == []

    store.delete_secret("plaid", "client_id")
    backend.get_calls.clear()
    assert store.get_secret("plaid", "client_id") is None
    assert backend.get_calls == []

    # 3. KeyringLocked trips circuit breaker: subsequent keys do NOT call backend
    store.clear_cache()
    backend.get_calls.clear()
    backend.read_error = KeyringLocked("Can't get password from keychain: (-128, 'Keychain Access Denied')")
    assert store.get_secret("plaid", "secret") is None
    assert store.is_locked is True
    assert store.lock_error is not None
    assert "denied or locked" in store.lock_error.lower()

    # Subsequent reads for other keys short-circuit with ZERO backend calls
    assert store.get_secret("enable_banking", "app_id") is None
    assert store.has_secret("enable_banking", "private_key_pem") is False
    assert backend.get_calls == ["plaid:secret"]

    # 4. Once cooldown expires and error clears, skipped keys were NOT cached as None
    backend.read_error = None
    now[0] += 61.0
    assert store.is_locked is False
    assert store.lock_error is None
    assert store.get_secret("plaid", "secret") == "sec-456"

    # 5. reset_lock_state() clears an active breaker immediately
    store.clear_cache()
    backend.read_error = KeyringError("Security Auth Failure (-25293)")
    assert store.get_secret("plaid", "secret") is None
    assert store.is_locked is True
    assert store.lock_error is not None
    assert "signature" in store.lock_error.lower()
    backend.read_error = None
    store.reset_lock_state()
    assert store.is_locked is False
    assert store.get_secret("plaid", "secret") == "sec-456"

    # 6. Invalid lock_cooldown_seconds / cache_ttl_seconds rejected
    with pytest.raises(ValueError, match="lock_cooldown_seconds"):
        KeyringSecretStore(service_name="test-svc", backend=backend, lock_cooldown_seconds=-1.0)
    with pytest.raises(ValueError, match="lock_cooldown_seconds"):
        KeyringSecretStore(service_name="test-svc", backend=backend, lock_cooldown_seconds=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cache_ttl_seconds"):
        KeyringSecretStore(service_name="test-svc", backend=backend, cache_ttl_seconds=-1.0)

    # 7. Cache TTL expiry picks up cross-process rotated tokens automatically
    ttl_backend = _CountingKeyringBackend()
    ttl_backend.entries[("test-svc", "schwab:oauth_token_json")] = '{"refresh_token":"v1"}'
    ttl_now = [500.0]
    ttl_store = KeyringSecretStore(
        service_name="test-svc",
        backend=ttl_backend,
        cache_enabled=True,
        cache_ttl_seconds=30.0,
        use_single_vault=False,
        clock=lambda: ttl_now[0],
    )
    assert ttl_store.get_secret("schwab", "oauth_token_json") == '{"refresh_token":"v1"}'
    # Another process rotates the token in the backend
    ttl_backend.entries[("test-svc", "schwab:oauth_token_json")] = '{"refresh_token":"v2"}'
    # Within TTL: serves cached value
    ttl_now[0] += 10.0
    assert ttl_store.get_secret("schwab", "oauth_token_json") == '{"refresh_token":"v1"}'
    # After TTL: reloads fresh rotated token
    ttl_now[0] += 25.0
    assert ttl_store.get_secret("schwab", "oauth_token_json") == '{"refresh_token":"v2"}'


def test_macos_single_vault_consolidates_secrets_and_migrates_legacy_entries(tmp_path: Path) -> None:
    backend = _CountingKeyringBackend()
    lock_file = tmp_path / "vault.lock"
    # Seed legacy per-key secrets (including a legacy chunked PEM key!)
    legacy_store = KeyringSecretStore(
        service_name="test-svc",
        backend=backend,
        cache_enabled=False,
        use_single_vault=False,
    )
    large_pem = (
        "-----BEGIN TEST KEY-----\n"
        + "\n".join(f"{'K' * 63}{idx % 10}" for idx in range(52))
        + "\n-----END TEST KEY-----"
    )
    legacy_store.set_secret("enable_banking", "app_id", "eb-uuid-1")
    legacy_store.set_secret("enable_banking", "private_key_pem", large_pem)
    assert any("::chunk:" in k for _, k in backend.entries)

    # Open dual-slot vault store (macOS mode) and read both legacy secrets -> copied into vault
    # WITHOUT deleting legacy entries (preserves older plugin versions & avoids delete prompt storms)
    vault_store = KeyringSecretStore(
        service_name="test-svc",
        backend=backend,
        cache_enabled=True,
        use_single_vault=True,
        vault_lock_path=lock_file,
    )
    assert vault_store.get_secret("enable_banking", "app_id") == "eb-uuid-1"
    assert vault_store.get_secret("enable_banking", "private_key_pem") == large_pem
    vault_store.set_secret("plaid", "client_id", "plaid-cid-1")
    assert ("test-svc", VAULT_SLOT_A) in backend.entries
    assert ("test-svc", VAULT_SLOT_B) in backend.entries
    # Older plugin version reading legacy per-key items still sees its credentials!
    assert legacy_store.get_secret("enable_banking", "app_id") == "eb-uuid-1"

    # A fresh server session loads ALL secrets from the dual-slot vault without touching legacy items!
    backend.get_calls.clear()
    reopened = KeyringSecretStore(
        service_name="test-svc",
        backend=backend,
        cache_enabled=True,
        use_single_vault=True,
        vault_lock_path=lock_file,
    )
    assert reopened.get_secret("enable_banking", "app_id") == "eb-uuid-1"
    assert reopened.get_secret("enable_banking", "private_key_pem") == large_pem
    assert reopened.get_secret("plaid", "client_id") == "plaid-cid-1"
    assert backend.get_calls == [VAULT_SLOT_A, VAULT_SLOT_B]

    # Interrupted vault write (macOS delete-then-add crashes mid-write) recovers 100% from the other slot!
    orig_set_pw = backend.set_password

    def _delete_then_fail(service: str, username: str, password: str) -> None:
        if username in VAULT_SLOTS:
            backend.entries.pop((service, username), None)
            raise KeyringError("Simulated mid-write crash after delete")
        orig_set_pw(service, username, password)

    backend.set_password = _delete_then_fail  # type: ignore[method-assign]
    with pytest.raises(KeyringError, match="Simulated mid-write crash"):
        reopened.set_secret("plaid", "secret", "sec-new")
    backend.set_password = orig_set_pw  # type: ignore[method-assign]
    recovered = KeyringSecretStore(
        service_name="test-svc",
        backend=backend,
        cache_enabled=True,
        use_single_vault=True,
        vault_lock_path=lock_file,
    )
    assert recovered.get_secret("enable_banking", "app_id") == "eb-uuid-1"
    assert recovered.get_secret("enable_banking", "private_key_pem") == large_pem
    assert recovered.get_secret("plaid", "client_id") == "plaid-cid-1"

    # Delete removes legacy item FIRST, then vault entry (failed legacy delete never resurrects old secret!)
    del_fail_backend = _CountingKeyringBackend()
    del_fail_backend.entries[("test-svc", "plaid:access_token")] = "old-legacy-tok"
    del_fail_store = KeyringSecretStore(
        service_name="test-svc", backend=del_fail_backend, cache_enabled=True, use_single_vault=True
    )
    assert del_fail_store.get_secret("plaid", "access_token") == "old-legacy-tok"
    del_fail_store.set_secret("plaid", "access_token", "rotated-vault-tok")
    orig_del = del_fail_backend.delete_password

    def _deny_legacy_del(service: str, username: str) -> None:
        if username == "plaid:access_token":
            raise KeyringLocked("Keychain Access Denied (-128)")
        orig_del(service, username)

    del_fail_backend.delete_password = _deny_legacy_del  # type: ignore[method-assign]
    with pytest.raises(KeyringLocked):
        del_fail_store.delete_secret("plaid", "access_token")
    # Vault STILL holds the rotated token (did NOT fall back to old-legacy-tok!)
    fresh_after_failed_del = KeyringSecretStore(
        service_name="test-svc", backend=del_fail_backend, cache_enabled=True, use_single_vault=True
    )
    assert fresh_after_failed_del.get_secret("plaid", "access_token") == "rotated-vault-tok"
    # Once legacy delete succeeds, both legacy and vault entries are removed cleanly
    del_fail_backend.delete_password = orig_del  # type: ignore[method-assign]
    del_fail_store.delete_secret("plaid", "access_token")
    assert del_fail_store.get_secret("plaid", "access_token") is None

    # set_secret refuses to shadow an unreadable/denied legacy credential
    shadow_backend = _CountingKeyringBackend()
    shadow_backend.entries[("test-svc", "plaid:access_token")] = "existing-legacy"
    shadow_backend.read_error = KeyringLocked("Keychain Access Denied (-128)")
    shadow_backend.read_error_on_key = "plaid:access_token"
    shadow_store = KeyringSecretStore(
        service_name="test-svc", backend=shadow_backend, cache_enabled=True, use_single_vault=True
    )
    with pytest.raises(KeyringLocked):
        shadow_store.set_secret("plaid", "access_token", "imported-tok")

    # Corrupt vault surfaces unavailable in get_status(), refuses overwrite, and reset_corrupt_vault() recovers
    for bad_blob in (
        "not-json",
        '{"v":true,"entries":{"plaid:client_id":"cid"}}',
        '{"v":1.0,"entries":{"plaid:client_id":"cid"}}',
    ):
        corrupt_backend = _CountingKeyringBackend()
        corrupt_backend.entries[("test-svc", VAULT_SLOT_A)] = bad_blob
        corrupt_store = KeyringSecretStore(
            service_name="test-svc",
            backend=corrupt_backend,
            cache_enabled=True,
            use_single_vault=True,
        )
        assert corrupt_store.get_secret("plaid", "client_id") is None
        corrupt_status = corrupt_store.get_status()
        assert corrupt_status["available"] is False
        assert corrupt_status["state"] == "unavailable"
        assert corrupt_status["reason"] and "corrupt" in corrupt_status["reason"].lower()
        with pytest.raises(ValueError, match="Corrupt or unsupported OS Keyring vault"):
            corrupt_store.set_secret("plaid", "client_id", "new-cid")
        with pytest.raises(ValueError, match="Corrupt or unsupported OS Keyring vault"):
            corrupt_store.delete_secret("plaid", "client_id")
        corrupt_store.reset_corrupt_vault()
        assert corrupt_store.get_status()["available"] is True
        corrupt_store.set_secret("plaid", "client_id", "new-cid")
        assert corrupt_store.get_secret("plaid", "client_id") == "new-cid"

    # Cross-process reload on set_secret / delete_secret preserves another process's writes
    shared_backend = _CountingKeyringBackend()
    proc_a = KeyringSecretStore(
        service_name="test-svc", backend=shared_backend, cache_enabled=True, use_single_vault=True, vault_lock_path=lock_file
    )
    proc_b = KeyringSecretStore(
        service_name="test-svc", backend=shared_backend, cache_enabled=True, use_single_vault=True, vault_lock_path=lock_file
    )
    proc_a.set_secret("plaid", "client_id", "cid-a")
    assert proc_b.get_secret("plaid", "client_id") == "cid-a"
    proc_b.set_secret("schwab", "oauth_token_json", '{"access_token":"tok-b"}')
    # Process A writes a new key without clobbering Process B's token
    proc_a.set_secret("enable_banking", "app_id", "eb-a")
    assert proc_a.get_secret("schwab", "oauth_token_json") == '{"access_token":"tok-b"}'
    # Process B deletes its own key without clobbering Process A's key (reloads vault before delete)
    proc_b.delete_secret("schwab", "oauth_token_json")
    assert proc_b.get_secret("enable_banking", "app_id") == "eb-a"
    proc_c = KeyringSecretStore(
        service_name="test-svc", backend=shared_backend, cache_enabled=True, use_single_vault=True, vault_lock_path=lock_file
    )
    assert proc_c.get_secret("plaid", "client_id") == "cid-a"
    assert proc_c.get_secret("enable_banking", "app_id") == "eb-a"
    assert proc_c.get_secret("schwab", "oauth_token_json") is None

    # One denied legacy item does NOT mark get_status() unavailable when vault is loaded!
    iso_backend = _CountingKeyringBackend()
    iso_writer = KeyringSecretStore(service_name="test-svc", backend=iso_backend, cache_enabled=True, use_single_vault=True)
    iso_writer.set_secret("plaid", "client_id", "cid-1")
    iso_writer.set_secret("plaid", "secret", "sec-1")
    iso_backend.entries[("test-svc", "legacy_bank:session_id")] = "old-sess"
    iso_backend.read_error = KeyringLocked("Keychain Access Denied (-128)")
    iso_backend.read_error_on_key = "legacy_bank:session_id"
    iso_reader = KeyringSecretStore(
        service_name="test-svc",
        backend=iso_backend,
        cache_enabled=True,
        use_single_vault=True,
        lock_cooldown_seconds=60.0,
    )
    assert iso_reader.get_secret("plaid", "client_id") == "cid-1"
    assert iso_reader.get_secret("legacy_bank", "session_id") is None
    # Store-wide status stays available=True and vault secrets keep working!
    assert iso_reader.is_locked is False
    assert iso_reader.get_status()["available"] is True
    assert iso_reader.get_secret("plaid", "secret") == "sec-1"
    # Second read of the denied legacy key is short-circuited without re-prompting
    iso_backend.get_calls.clear()
    assert iso_reader.get_secret("legacy_bank", "session_id") is None
    assert iso_backend.get_calls == []

    # Open Keychain prompt in one thread does NOT block get_status() or cached reads in another thread
    entered_io = threading.Event()
    release_io = threading.Event()

    class _SlowKeyringBackend(_CountingKeyringBackend):
        def get_password(self, service: str, username: str) -> str | None:
            if username == "slow_bank:token":
                entered_io.set()
                release_io.wait(timeout=5.0)
            return super().get_password(service, username)

    slow_backend = _SlowKeyringBackend()
    slow_backend.entries[("test-svc", "fast_bank:token")] = "fast-val"
    slow_store = KeyringSecretStore(
        service_name="test-svc", backend=slow_backend, cache_enabled=True, use_single_vault=False
    )
    assert slow_store.get_secret("fast_bank", "token") == "fast-val"
    t = threading.Thread(target=slow_store.get_secret, args=("slow_bank", "token"))
    t.start()
    assert entered_io.wait(timeout=2.0)
    # While thread `t` is blocked inside OS Keyring I/O, get_status() and cached reads return immediately
    assert slow_store.get_status()["available"] is True
    assert slow_store.get_secret("fast_bank", "token") == "fast-val"
    release_io.set()
    t.join(timeout=2.0)

    # Non-lock read error or partial slot read error on mutation MUST NOT wipe or clobber vault!
    err_backend = _CountingKeyringBackend()
    err_writer = KeyringSecretStore(service_name="test-svc", backend=err_backend, cache_enabled=True, use_single_vault=True)
    err_writer.set_secret("plaid", "client_id", "cid-keep")
    err_writer.set_secret("plaid", "secret", "sec-keep")  # now slot A has seq=1, slot B has seq=2
    err_backend.read_error = KeyringError("Transient I/O error")
    err_fresh = KeyringSecretStore(service_name="test-svc", backend=err_backend, cache_enabled=True, use_single_vault=True)
    with pytest.raises(KeyringError, match="Transient I/O error"):
        err_fresh.set_secret("ibkr", "token", "new-tok")
    # Partial slot error on slot B (seq=2) must NOT let mutation overwrite slot B from stale slot A (seq=1)
    err_backend.read_error_on_key = VAULT_SLOT_B
    with pytest.raises(KeyringError, match="Transient I/O error"):
        err_fresh.set_secret("ibkr", "token", "new-tok")
    err_backend.read_error = None
    err_backend.read_error_on_key = None
    assert err_fresh.get_secret("plaid", "secret") == "sec-keep"

    # Uncached vault mode (cache_enabled=False or cache_ttl_seconds=0.0) reloads cross-process updates immediately
    uncached_backend = _CountingKeyringBackend()
    u_writer = KeyringSecretStore(service_name="test-svc", backend=uncached_backend, cache_enabled=True, use_single_vault=True)
    u_reader = KeyringSecretStore(service_name="test-svc", backend=uncached_backend, cache_enabled=False, use_single_vault=True)
    u_writer.set_secret("schwab", "oauth_token_json", "v1")
    assert u_reader.get_secret("schwab", "oauth_token_json") == "v1"
    u_writer.set_secret("schwab", "oauth_token_json", "v2")
    assert u_reader.get_secret("schwab", "oauth_token_json") == "v2"

    # Vault total size cap enforced
    cap_backend = _CountingKeyringBackend()
    cap_store = KeyringSecretStore(
        service_name="test-svc",
        backend=cap_backend,
        cache_enabled=True,
        use_single_vault=True,
    )
    cap_store.set_secret("a", "k1", "A" * 200_000)
    cap_store.set_secret("a", "k2", "B" * 200_000)
    with pytest.raises(ValueError, match="Keyring vault exceeds maximum supported size"):
        cap_store.set_secret("a", "k3", "C" * (MAX_VAULT_UTF8_BYTES - 300_000))


@pytest.mark.asyncio
async def test_connections_payload_surfaces_keyring_lock_status_and_force_sync_resets_lock(tmp_path: Path) -> None:
    from financial_planner.connections_payload import make_connections_payload_builder
    from financial_planner.main import create_server

    backend = _CountingKeyringBackend()
    backend.read_error = KeyringLocked("Keychain Access Denied (-128)")
    now = [1000.0]
    store = KeyringSecretStore(
        service_name="test-svc",
        backend=backend,
        cache_enabled=True,
        use_single_vault=True,
        lock_cooldown_seconds=60.0,
        clock=lambda: now[0],
    )
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=store)
    build_payload = make_connections_payload_builder(runtime)
    payload = build_payload(include_ui_config=True)

    assert payload["keyring_status"]["available"] is False
    assert payload["keyring_status"]["state"] == "locked"
    assert isinstance(payload["keyring_status"]["reason"], str)
    assert "denied or locked" in payload["keyring_status"]["reason"].lower()
    # Circuit breaker stopped the prompt storm after the very first denied vault slot!
    assert backend.get_calls == [VAULT_SLOT_A]

    # Explicit Re-check Keyring via app_get_dashboard_state(filters={"recheck_keyring": True}) resets cooldown immediately
    backend.read_error = None
    rechecked = await mcp.call_tool(
        "app_get_dashboard_state",
        {"tab": "connections", "currency": "USD", "filters": {"recheck_keyring": True}},
    )
    assert store.is_locked is False
    assert rechecked.structured_content["connections"]["keyring_status"]["available"] is True

    # Explicit force=True sync also resets the lock circuit breaker
    backend.read_error = KeyringLocked("Keychain Access Denied (-128)")
    store.clear_cache()
    assert store.get_secret("plaid", "client_id") is None
    assert store.is_locked is True
    backend.read_error = None
    await mcp.call_tool("sync_sources", {"institution_ids": ["nonexistent_inst"], "force": True, "skip_vpn_check": True})
    assert store.is_locked is False
    payload_after = build_payload(include_ui_config=False)
    assert payload_after["keyring_status"]["available"] is True
    assert payload_after["keyring_status"]["state"] == "unlocked"

    # Single-vault raise_on_locked=True translates -25293 KeyringError and pre-tripped cooldown to KeyringLocked
    strict_backend = _CountingKeyringBackend()
    strict_backend.read_error = KeyringError("Security Auth Failure (-25293)")
    strict_store = KeyringSecretStore(
        service_name="test-svc",
        backend=strict_backend,
        cache_enabled=True,
        use_single_vault=True,
        lock_cooldown_seconds=60.0,
    )
    with pytest.raises(KeyringLocked, match="-25293"):
        strict_store.get_secret("plaid", "client_id", raise_on_locked=True)
    assert strict_store.is_locked is True
    # Pre-tripped cooldown also raises KeyringLocked without re-querying backend
    strict_backend.get_calls.clear()
    with pytest.raises(KeyringLocked):
        strict_store.get_secret("plaid", "secret", raise_on_locked=True)
    assert strict_backend.get_calls == []

    # Transient InitError uses short 10s cooldown (not 300s) and surfaces state="unavailable"
    unavail_backend = _CountingKeyringBackend()
    unavail_backend.read_error = InitError("D-Bus session unavailable")
    init_now = [200.0]
    unavail_store = KeyringSecretStore(
        service_name="test-svc",
        backend=unavail_backend,
        cache_enabled=True,
        use_single_vault=True,
        lock_cooldown_seconds=300.0,
        clock=lambda: init_now[0],
    )
    assert unavail_store.get_secret("plaid", "client_id") is None
    st_unavail = unavail_store.get_status()
    assert st_unavail["available"] is False
    assert st_unavail["state"] == "unavailable"
    init_now[0] += 11.0
    assert unavail_store.is_locked is False

    # Autouse _isolate_os_keyring isolates KeyringSecretStore() with backend=None from host OS Keyring
    default_store = KeyringSecretStore(service_name="test-autouse-isolation")
    default_store.set_secret("demo_iso", "token", "ephemeral-val")
    assert default_store.get_secret("demo_iso", "token") == "ephemeral-val"

    # Corrupt vault is surfaced on initial connections payload & short-circuits repeated vault reads
    corrupt_be = _CountingKeyringBackend()
    corrupt_be.entries[("test-svc", VAULT_SLOT_A)] = "corrupt-blob"
    corrupt_store = KeyringSecretStore(
        service_name="test-svc", backend=corrupt_be, cache_enabled=True, use_single_vault=True
    )
    corrupt_mcp, corrupt_rt = create_server(data_dir=tmp_path / "corrupt_vault", demo=False, secret_store=corrupt_store)
    corrupt_payload = make_connections_payload_builder(corrupt_rt)(include_ui_config=True)
    assert corrupt_payload["keyring_status"]["available"] is False
    assert corrupt_payload["keyring_status"]["state"] == "unavailable"
    assert corrupt_store.has_corrupt_vault is True
    # Subsequent reads in the same payload short-circuited after the initial vault probe
    assert len(corrupt_be.get_calls) <= 3
    # Explicit recheck_keyring still surfaces corrupt status cleanly
    rechecked_corrupt = await corrupt_mcp.call_tool(
        "app_get_dashboard_state",
        {"tab": "connections", "currency": "USD", "filters": {"recheck_keyring": True}},
    )
    assert rechecked_corrupt.structured_content["connections"]["keyring_status"]["available"] is False
    assert rechecked_corrupt.structured_content["connections"]["keyring_status"]["state"] == "unavailable"

    # Empty vault + denied legacy item refreshes connections_payload keyring_status to locked
    leg_p_be = _CountingKeyringBackend()
    leg_p_be.entries[("test-svc", "plaid:client_id")] = "legacy-cid"
    leg_p_be.read_error = KeyringLocked("Keychain Access Denied (-128)")
    leg_p_be.read_error_on_key = "plaid:client_id"
    leg_p_store = KeyringSecretStore(
        service_name="test-svc",
        backend=leg_p_be,
        cache_enabled=True,
        use_single_vault=True,
        lock_cooldown_seconds=60.0,
    )
    _, leg_p_rt = create_server(data_dir=tmp_path / "legacy_paused", demo=False, secret_store=leg_p_store)
    leg_p_payload = make_connections_payload_builder(leg_p_rt)(include_ui_config=True)
    assert leg_p_store.is_legacy_paused is True
    assert leg_p_payload["keyring_status"]["available"] is False
    assert leg_p_payload["keyring_status"]["state"] == "locked"

    # Non-empty vault + denied legacy item keeps connections_payload keyring_status available=True
    leg_ne_be = _CountingKeyringBackend()
    leg_ne_writer = KeyringSecretStore(service_name="test-svc", backend=leg_ne_be, cache_enabled=True, use_single_vault=True)
    leg_ne_writer.set_secret("enable_banking", "app_id", "eb-ok")
    leg_ne_be.entries[("test-svc", "plaid:client_id")] = "legacy-cid"
    leg_ne_be.read_error = KeyringLocked("Keychain Access Denied (-128)")
    leg_ne_be.read_error_on_key = "plaid:client_id"
    leg_ne_store = KeyringSecretStore(
        service_name="test-svc",
        backend=leg_ne_be,
        cache_enabled=True,
        use_single_vault=True,
        lock_cooldown_seconds=60.0,
    )
    _, leg_ne_rt = create_server(data_dir=tmp_path / "legacy_paused_nonempty", demo=False, secret_store=leg_ne_store)
    leg_ne_payload = make_connections_payload_builder(leg_ne_rt)(include_ui_config=True)
    assert leg_ne_store.is_legacy_paused is True
    assert leg_ne_payload["keyring_status"]["available"] is True
    assert leg_ne_payload["keyring_status"]["state"] == "unlocked"


def test_pr165_round2_vault_snapshot_concurrency_gen_cache_and_delete_hardening(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    # 1. Re-check Keyring (clear_cache) during set_secret legacy probe MUST NOT wipe existing vault entries
    snap_be = _CountingKeyringBackend()
    snap_store = KeyringSecretStore(service_name="test-svc", backend=snap_be, cache_enabled=True, use_single_vault=True)
    snap_store.set_secret("plaid", "client_id", "cid-1")
    snap_store.set_secret("plaid", "secret", "sec-1")
    orig_get_snap = snap_be.get_password

    def _clear_on_legacy_probe(service: str, username: str) -> str | None:
        if username == "ibkr:token":
            snap_store.clear_cache()
        return orig_get_snap(service, username)

    snap_be.get_password = _clear_on_legacy_probe  # type: ignore[method-assign]
    snap_store.set_secret("ibkr", "token", "tok-3")
    snap_be.get_password = orig_get_snap  # type: ignore[method-assign]
    recheck_snap = KeyringSecretStore(service_name="test-svc", backend=snap_be, cache_enabled=True, use_single_vault=True)
    assert recheck_snap.get_secret("plaid", "client_id") == "cid-1"
    assert recheck_snap.get_secret("plaid", "secret") == "sec-1"
    assert recheck_snap.get_secret("ibkr", "token") == "tok-3"

    # 2. First legacy denial pauses ALL unmigrated legacy reads; empty vault surfaces locked status
    leg_be = _CountingKeyringBackend()
    for idx in range(8):
        leg_be.entries[("test-svc", f"legacy_{idx}:token")] = f"tok-{idx}"
    leg_be.read_error = KeyringLocked("Keychain Access Denied (-128)")
    leg_be.read_error_on_key = "legacy_0:token"
    leg_store = KeyringSecretStore(
        service_name="test-svc",
        backend=leg_be,
        cache_enabled=True,
        use_single_vault=True,
        lock_cooldown_seconds=60.0,
    )
    leg_be.get_calls.clear()
    for idx in range(8):
        assert leg_store.get_secret(f"legacy_{idx}", "token") is None
    assert leg_be.get_calls.count("legacy_0:token") == 1
    assert not any(c.startswith("legacy_") and c != "legacy_0:token" for c in leg_be.get_calls)
    assert leg_store.is_legacy_paused is True
    assert leg_store.get_status()["available"] is False
    assert leg_store.get_status()["state"] == "locked"

    # 3. Denied newest vault slot (slot B) MUST fail closed & trip breaker instead of serving stale slot A
    slot_be = _CountingKeyringBackend()
    slot_writer = KeyringSecretStore(service_name="test-svc", backend=slot_be, cache_enabled=True, use_single_vault=True)
    slot_writer.set_secret("schwab", "oauth_token_json", "old-v1")
    slot_writer.set_secret("schwab", "oauth_token_json", "new-v2")
    slot_be.read_error = KeyringLocked("Keychain Access Denied (-128)")
    slot_be.read_error_on_key = VAULT_SLOT_B
    slot_reader = KeyringSecretStore(
        service_name="test-svc",
        backend=slot_be,
        cache_enabled=True,
        use_single_vault=True,
        lock_cooldown_seconds=60.0,
    )
    assert slot_reader.get_secret("schwab", "oauth_token_json") is None
    assert slot_reader.is_locked is True
    assert slot_reader.get_status()["available"] is False
    # Failed first slot A stops immediately without wasting a second prompt on slot B
    slot_be.read_error_on_key = VAULT_SLOT_A
    slot_be.get_calls.clear()
    slot_reader_a = KeyringSecretStore(
        service_name="test-svc", backend=slot_be, cache_enabled=True, use_single_vault=True, lock_cooldown_seconds=60.0
    )
    assert slot_reader_a.get_secret("schwab", "oauth_token_json") is None
    assert slot_be.get_calls == [VAULT_SLOT_A]

    # 4. delete_secret scrubs deleted credential from BOTH vault slots (and retries partial scrub cleanly)
    scrub_gen = tmp_path / "scrub.gen"
    scrub_be = _CountingKeyringBackend()
    scrub_store = KeyringSecretStore(
        service_name="test-svc", backend=scrub_be, cache_enabled=True, use_single_vault=True, vault_gen_path=scrub_gen
    )
    scrub_peer = KeyringSecretStore(
        service_name="test-svc", backend=scrub_be, cache_enabled=True, use_single_vault=True, vault_gen_path=scrub_gen
    )
    scrub_store.set_secret("plaid", "client_id", "keep-me")
    scrub_store.set_secret("robinhood", "oauth_token_json", "secret-to-delete")
    assert scrub_peer.get_secret("robinhood", "oauth_token_json") == "secret-to-delete"
    orig_set_scrub = scrub_be.set_password
    scrub_fail_once = [True]

    def _fail_second_slot_once(service: str, username: str, password: str) -> None:
        if username == VAULT_SLOT_B and scrub_fail_once[0]:
            scrub_fail_once[0] = False
            raise KeyringError("Simulated secondary slot write error")
        orig_set_scrub(service, username, password)

    scrub_be.set_password = _fail_second_slot_once  # type: ignore[method-assign]
    with pytest.raises(KeyringError, match="Simulated secondary slot write error"):
        scrub_store.delete_secret("robinhood", "oauth_token_json")
    scrub_be.set_password = orig_set_scrub  # type: ignore[method-assign]
    # Peer store sharing vault_gen_path immediately observes the reduced vault even after partial scrub
    assert scrub_peer.get_secret("robinhood", "oauth_token_json") is None
    # Retrying delete_secret finishes scrubbing the secondary slot even though winning slot removed the key
    scrub_store.delete_secret("robinhood", "oauth_token_json")
    for slot in VAULT_SLOTS:
        raw_slot = scrub_be.entries.get(("test-svc", slot))
        assert raw_slot is not None
        parsed_slot = _parse_vault_blob(raw_slot)
        assert parsed_slot is not None
        assert parsed_slot[1] == {"plaid:client_id": "keep-me"}

    # 5. Overlapping read must NOT overwrite cache with a token just replaced by set_secret
    race_be = _CountingKeyringBackend()
    race_be.entries[("test-svc", "schwab:oauth_token_json")] = "old-token"
    race_store = KeyringSecretStore(service_name="test-svc", backend=race_be, cache_enabled=True, use_single_vault=False)
    entered_read = threading.Event()
    release_read = threading.Event()
    orig_get_race = race_be.get_password

    def _slow_old_read(service: str, username: str) -> str | None:
        if username == "schwab:oauth_token_json" and not entered_read.is_set():
            val = orig_get_race(service, username)
            entered_read.set()
            release_read.wait(timeout=5.0)
            return val
        return orig_get_race(service, username)

    race_be.get_password = _slow_old_read  # type: ignore[method-assign]
    read_result: list[str | None] = []
    rt = threading.Thread(target=lambda: read_result.append(race_store.get_secret("schwab", "oauth_token_json")))
    rt.start()
    assert entered_read.wait(timeout=2.0)
    race_store.set_secret("schwab", "oauth_token_json", "new-rotated-token")
    release_read.set()
    rt.join(timeout=2.0)
    assert race_store.get_secret("schwab", "oauth_token_json") == "new-rotated-token"

    # 6. Concurrent delete_secret during lazy migration MUST NOT resurrect the deleted credential,
    #    and concurrent rotation during lazy migration migrates/returns the NEW value (not stale).
    mig_be = _CountingKeyringBackend()
    mig_be.entries[("test-svc", "ibkr:token")] = "legacy-secret"
    mig_store = KeyringSecretStore(service_name="test-svc", backend=mig_be, cache_enabled=True, use_single_vault=True)
    orig_get_mig = mig_be.get_password
    deleted_during_mig = [False]

    def _delete_before_mig_guard(service: str, username: str) -> str | None:
        val = orig_get_mig(service, username)
        if username == "ibkr:token" and not deleted_during_mig[0]:
            deleted_during_mig[0] = True
            mig_be.entries.pop(("test-svc", "ibkr:token"), None)
        return val

    mig_be.get_password = _delete_before_mig_guard  # type: ignore[method-assign]
    mig_store.get_secret("ibkr", "token")
    mig_be.get_password = orig_get_mig  # type: ignore[method-assign]
    fresh_mig = KeyringSecretStore(service_name="test-svc", backend=mig_be, cache_enabled=True, use_single_vault=True)
    assert fresh_mig.get_secret("ibkr", "token") is None

    rot_be = _CountingKeyringBackend()
    rot_be.entries[("test-svc", "ibkr:token")] = "legacy-v1"
    rot_store = KeyringSecretStore(service_name="test-svc", backend=rot_be, cache_enabled=True, use_single_vault=True)
    orig_get_rot = rot_be.get_password
    rotated_once = [False]

    def _rotate_before_mig_guard(service: str, username: str) -> str | None:
        val = orig_get_rot(service, username)
        if username == "ibkr:token" and not rotated_once[0]:
            rotated_once[0] = True
            rot_be.entries[("test-svc", "ibkr:token")] = "legacy-v2"
        return val

    rot_be.get_password = _rotate_before_mig_guard  # type: ignore[method-assign]
    assert rot_store.get_secret("ibkr", "token") == "legacy-v2"
    rot_be.get_password = orig_get_rot  # type: ignore[method-assign]
    assert rot_store.get_secret("ibkr", "token") == "legacy-v2"

    # Unrelated clear_cache() during vault read returns the valid value (not spurious None)
    cc_be = _CountingKeyringBackend()
    cc_store = KeyringSecretStore(service_name="test-svc", backend=cc_be, cache_enabled=True, use_single_vault=True)
    cc_store.set_secret("plaid", "client_id", "cid-valid")
    cc_reader = KeyringSecretStore(service_name="test-svc", backend=cc_be, cache_enabled=True, use_single_vault=True)
    orig_get_cc = cc_be.get_password
    cleared_once = [False]

    def _clear_mid_vault_read(service: str, username: str) -> str | None:
        val = orig_get_cc(service, username)
        if username == VAULT_SLOT_A and not cleared_once[0]:
            cleared_once[0] = True
            cc_reader.clear_cache()
        return val

    cc_be.get_password = _clear_mid_vault_read  # type: ignore[method-assign]
    assert cc_reader.get_secret("plaid", "client_id") == "cid-valid"

    # 7. Polled file lock timeout: lazy migration skips cleanly; set_secret raises clear KeyringError
    if sys.platform != "win32":
        import fcntl

        lock_file = tmp_path / "contended.lock"
        lock_file.write_text("", encoding="utf-8")
        contend_be = _CountingKeyringBackend()
        contend_be.entries[("test-svc", "ibkr:token")] = "legacy-val"
        contend_store = KeyringSecretStore(
            service_name="test-svc",
            backend=contend_be,
            cache_enabled=True,
            use_single_vault=True,
            vault_lock_path=lock_file,
            vault_lock_timeout_seconds=0.1,
            migration_lock_timeout_seconds=0.05,
        )
        fd = os.open(str(lock_file), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            assert contend_store.get_secret("ibkr", "token") == "legacy-val"
            with pytest.raises(KeyringError, match="Timed out waiting"):
                contend_store.set_secret("plaid", "client_id", "cid-x")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # 8. Real _default_keyring_state_dir() in two SEPARATE subprocesses ignores TMPDIR/TEMP/TMP
    t1 = str(tmp_path / "env_t1")
    t2 = str(tmp_path / "env_t2")
    env1 = {**os.environ, "TMPDIR": t1, "TEMP": t1, "TMP": t1}
    env2 = {**os.environ, "TMPDIR": t2, "TEMP": t2, "TMP": t2}
    probe_cmd = [sys.executable, "-c", "import financial_planner.secrets as s; print(s._default_keyring_state_dir())"]
    d1 = subprocess.run(probe_cmd, env=env1, check=True, capture_output=True, text=True).stdout.strip()
    d2 = subprocess.run(probe_cmd, env=env2, check=True, capture_output=True, text=True).stdout.strip()
    assert d1 == d2
    assert t1 not in d1 and t2 not in d1
    assert Path(d1).name == "antigravity-financial-planner"

    # 9. Full corrupt-vault recovery (load valid -> corrupt -> remove -> clear_cache -> set_secret) succeeds
    rec_be = _CountingKeyringBackend()
    rec_store = KeyringSecretStore(service_name="test-svc", backend=rec_be, cache_enabled=True, use_single_vault=True)
    rec_store.set_secret("plaid", "client_id", "cid-init")
    assert rec_store.get_secret("plaid", "client_id") == "cid-init"
    rec_be.entries[("test-svc", VAULT_SLOT_A)] = "not-valid-json"
    rec_be.entries.pop(("test-svc", VAULT_SLOT_B), None)
    rec_store.clear_cache()
    assert rec_store.get_secret("plaid", "client_id") is None
    assert rec_store.get_status()["state"] == "unavailable"
    rec_be.entries.pop(("test-svc", VAULT_SLOT_A), None)
    rec_store.clear_cache()
    assert rec_store.get_status()["available"] is True
    assert rec_store.get_secret("plaid", "client_id") is None
    rec_store.set_secret("plaid", "client_id", "cid-after-reset")
    assert rec_store.get_secret("plaid", "client_id") == "cid-after-reset"

    # 10. Generation-stamp cache: 0 extra Keychain reads across time until gen file changes
    #     (both vault mode AND non-vault mode after a local write!)
    gen_file = tmp_path / "vault.gen"
    gen_be = _CountingKeyringBackend()
    gen_now = [100.0]
    g_a = KeyringSecretStore(
        service_name="test-svc",
        backend=gen_be,
        cache_enabled=True,
        use_single_vault=True,
        vault_gen_path=gen_file,
        clock=lambda: gen_now[0],
    )
    g_b = KeyringSecretStore(
        service_name="test-svc",
        backend=gen_be,
        cache_enabled=True,
        use_single_vault=True,
        vault_gen_path=gen_file,
        clock=lambda: gen_now[0],
    )
    g_a.set_secret("schwab", "oauth_token_json", "gen-v1")
    assert g_b.get_secret("schwab", "oauth_token_json") == "gen-v1"
    gen_be.get_calls.clear()
    for _ in range(10):
        gen_now[0] += 60.0
        assert g_b.get_secret("schwab", "oauth_token_json") == "gen-v1"
    assert gen_be.get_calls == []
    g_a.set_secret("schwab", "oauth_token_json", "gen-v2")
    assert g_b.get_secret("schwab", "oauth_token_json") == "gen-v2"

    nv_gen_file = tmp_path / "nonvault.gen"
    nv_be = _CountingKeyringBackend()
    nv_a = KeyringSecretStore(
        service_name="test-svc", backend=nv_be, cache_enabled=True, use_single_vault=False, vault_gen_path=nv_gen_file
    )
    nv_b = KeyringSecretStore(
        service_name="test-svc", backend=nv_be, cache_enabled=True, use_single_vault=False, vault_gen_path=nv_gen_file
    )
    nv_a.set_secret("foo", "k", "foo-v1")
    assert nv_b.get_secret("foo", "k") == "foo-v1"
    nv_a.set_secret("foo", "k", "foo-v2")
    # Local unrelated write on nv_b must NOT skip over nv_a's update to `foo`
    nv_b.set_secret("bar", "k", "bar-v1")
    assert nv_b.get_secret("foo", "k") == "foo-v2"

    # Failed _write_gen_file() cleans up .tmp files and falls back to bounded 30s TTL (clearing immortal entries)
    from financial_planner import secrets as secrets_mod

    fail_gen_dir = tmp_path / "fail_gen_dir"
    fail_gen_dir.mkdir()
    fail_gen_file = fail_gen_dir / "vault.gen"
    fb_be = _CountingKeyringBackend()
    fb_now = [100.0]
    fb_store = KeyringSecretStore(
        service_name="test-svc",
        backend=fb_be,
        cache_enabled=True,
        use_single_vault=True,
        vault_gen_path=fail_gen_file,
        clock=lambda: fb_now[0],
    )
    fb_store.set_secret("plaid", "client_id", "cid-before")

    def _fail_replace(src: str, dst: str) -> None:
        raise OSError("Simulated replace failure")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(secrets_mod.os, "replace", _fail_replace)
        fb_store.set_secret("plaid", "secret", "sec-after")
    assert not list(fail_gen_dir.glob("*.tmp"))
    assert fb_store._cache_ttl_seconds == secrets_mod.DEFAULT_CACHE_TTL_SECONDS
    # After 31s, the previously immortal `plaid:client_id` entry is reloaded from the backend
    fb_writer = KeyringSecretStore(service_name="test-svc", backend=fb_be, cache_enabled=True, use_single_vault=True)
    fb_writer.set_secret("plaid", "client_id", "cid-rotated")
    fb_now[0] += 31.0
    assert fb_store.get_secret("plaid", "client_id") == "cid-rotated"

    # Retry safety: failed delete of legacy single-slot VAULT_KEY is retried on next delete_secret()
    leg_v_be = _CountingKeyringBackend()
    leg_v_be.entries[("test-svc", secrets_mod.VAULT_KEY)] = json.dumps(
        {"v": 1, "seq": 1, "entries": {"plaid:client_id": "keep-v", "robinhood:oauth_token_json": "del-v"}}
    )
    leg_v_store = KeyringSecretStore(
        service_name="test-svc", backend=leg_v_be, cache_enabled=True, use_single_vault=True
    )
    orig_del_lv = leg_v_be.delete_password
    fail_lv_once = [True]

    def _fail_legacy_vault_del_once(service: str, username: str) -> None:
        if username == secrets_mod.VAULT_KEY and fail_lv_once[0]:
            fail_lv_once[0] = False
            raise KeyringError("Simulated legacy VAULT_KEY delete failure")
        orig_del_lv(service, username)

    leg_v_be.delete_password = _fail_legacy_vault_del_once  # type: ignore[method-assign]
    with pytest.raises(KeyringError, match="Simulated legacy VAULT_KEY delete failure"):
        leg_v_store.delete_secret("robinhood", "oauth_token_json")
    assert leg_v_store._legacy_vault_scrub_pending is True
    leg_v_store.delete_secret("robinhood", "oauth_token_json")
    assert leg_v_store._legacy_vault_scrub_pending is False
    assert ("test-svc", secrets_mod.VAULT_KEY) not in leg_v_be.entries

    # 11. PasswordDeleteError on an item that still exists MUST raise (not be swallowed as not-found)
    pde_be = _CountingKeyringBackend()
    pde_be.entries[("test-svc", "legacy_keep:token")] = "still-present"
    orig_del_pde = pde_be.delete_password
    pde_msg = ["Unexpected delete error (-25244)"]

    def _raise_pde_without_deleting(service: str, username: str) -> None:
        if username == "legacy_keep:token":
            raise PasswordDeleteError(pde_msg[0])
        orig_del_pde(service, username)

    pde_be.delete_password = _raise_pde_without_deleting  # type: ignore[method-assign]
    pde_store = KeyringSecretStore(service_name="test-svc", backend=pde_be, cache_enabled=True, use_single_vault=True)
    with pytest.raises(PasswordDeleteError, match="-25244"):
        pde_store.delete_secret("legacy_keep", "token")
    # Auth-failure marker (-25293) is translated to KeyringLocked
    pde_msg[0] = "Security Auth Failure (-25293)"
    with pytest.raises(KeyringLocked, match="-25293"):
        pde_store.delete_secret("legacy_keep", "token")
    # Only genuinely absent items ignore PasswordDeleteError cleanly
    pde_be.entries.pop(("test-svc", "legacy_keep:token"), None)
    pde_msg[0] = "Item not found"
    pde_store.delete_secret("legacy_keep", "token")


def test_demo_seed_populates_expected_entities(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "demo.db")
    profile = load_profile(tmp_path)
    counts = seed_demo_data(repo, profile)
    assert counts["institutions"] == 6
    assert counts["holdings"] == 14
    assert counts["properties"] == 3
    assert len(repo.list_latest_holdings(primary_only=True)) == 14
    assert len(repo.list_properties_with_mortgages()) == 3


def test_demo_seed_dates_snapshots_on_utc_day_when_local_date_is_ahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The demo seed dates its snapshots on the UTC calendar day, the same day connectors and
    statement parsers use (``utc_now_iso()[:10]``), not the local day.

    Pins UTC to a fixed instant (``2026-02-28T23:30:00Z``) and the local date one day ahead
    (``2026-03-01``, e.g. 00:30 local at UTC+1) so the test is deterministic even across UTC
    midnight. Before the fix the seed used ``date.today()``, so its snapshots were a day newer
    than a statement recorded "today" and post-write price resolution skipped it.
    """
    from datetime import datetime

    import financial_planner.demo_seed as demo_seed_mod
    import financial_planner.util.dates as dates_mod

    fixed_utc_now = datetime(2026, 2, 28, 23, 30, tzinfo=UTC)
    expected_utc_str = "2026-02-28"

    class _FixedUtcDatetime:
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            assert tz is UTC
            return fixed_utc_now

    class _LocalAheadOfUtcDate(date):
        @classmethod
        def today(cls) -> _LocalAheadOfUtcDate:
            return cls(2026, 3, 1)

    monkeypatch.setattr(dates_mod, "datetime", _FixedUtcDatetime)
    monkeypatch.setattr(demo_seed_mod, "date", _LocalAheadOfUtcDate)

    repo = LedgerRepository(tmp_path / "demo.db")
    seed_demo_data(repo, load_profile(tmp_path))

    holdings = repo.list_latest_holdings(primary_only=True)
    assert holdings
    assert {h["as_of_date"] for h in holdings} == {expected_utc_str}
    accounts = repo.list_accounts()
    assert accounts
    assert {a["balance_as_of"] for a in accounts} == {expected_utc_str}
    _, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")
    assert fx_as_of == expected_utc_str
    props = repo.list_properties_with_mortgages()
    assert props
    assert {p["valuation_as_of"] for p in props} == {expected_utc_str}
    mortgages = [m for p in props for m in p.get("mortgages", [])]
    assert mortgages
    assert {m["balance_as_of"] for m in mortgages} == {expected_utc_str}


def test_demo_seed_v6_history_continuity_rebuild_consistency_and_restart_preservation(
    tmp_path: Path,
) -> None:
    """Verify DEMO_SEED_VERSION v6 fixes:
    1. Historical net worth snapshots anchor smoothly to current balances (no +52% cliff, debt declines).
    2. `rebuild_net_worth_history()` has full coverage via account_balance_history & property_valuations (no fake crash).
    3. Benchmarks cover through `today` and have non-degenerate (< 0.99) cross-correlations.
    4. Real estate cashflows, document summary, mortgage escrow, and ledger entries are internally consistent.
    5. All taxable holdings have matching open tax lots; DRIP & FX pair transactions have full metadata.
    6. `--demo` boot immediately persists today's snapshot + `market_data_global` `ok` + `sync_runs`,
       and reopening an existing `demo_ledger.db` preserves user-customized `allocation_targets` in `runtime.profile`.
    """
    from financial_planner.engines.analyst import analyze_portfolio_performance
    from financial_planner.engines.net_worth import compute_net_worth_summary
    from financial_planner.engines.net_worth_history import rebuild_net_worth_history
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    mcp, runtime = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    repo = runtime.repo

    # 1. Boot --demo persists today's snapshot (24 total) and sync_runs
    snaps = repo.list_net_worth_snapshots()
    assert len(snaps) == 24
    assert snaps[-1]["source"] == "computed"
    assert len(repo.list_recent_sync_runs()) >= 1

    # Smooth transition from Q23 -> today (no artificial cliff; debt amortizes downward)
    q23, today_snap = snaps[-2], snaps[-1]
    assert 0.95 <= (q23["brokers_usd"] / today_snap["brokers_usd"]) <= 1.02
    assert 0.95 <= (q23["retirement_usd"] / today_snap["retirement_usd"]) <= 1.02
    assert q23["total_debt_usd"] >= today_snap["total_debt_usd"]

    # 2. rebuild_net_worth_history produces a smooth full-range curve (2020-01 .. today) with zero
    #    pre-Q0 coverage cliff and zero mortgage-debt sawtooth between demo quarters and reconstructed months
    rb = rebuild_net_worth_history(repo)
    assert rb["status"] == "ok"
    rebuilt_snaps = repo.list_net_worth_snapshots()
    assert len(rebuilt_snaps) >= 24
    assert rebuilt_snaps[0]["as_of_date"] == "2020-01-31"
    assert rebuilt_snaps[-1]["as_of_date"] == today_snap["as_of_date"]
    for s in rebuilt_snaps:
        assert s["brokers_usd"] > 0.0
        assert s["retirement_usd"] > 0.0
        assert s["cash_usd"] > 0.0
    for prev_s, cur_s in zip(rebuilt_snaps, rebuilt_snaps[1:], strict=False):
        tot_jump_pct = abs(cur_s["total_usd"] - prev_s["total_usd"]) / max(prev_s["total_usd"], 1.0) * 100.0
        debt_jump_pct = abs(cur_s["total_debt_usd"] - prev_s["total_debt_usd"]) / max(prev_s["total_debt_usd"], 1.0) * 100.0
        assert tot_jump_pct < 8.0, f"Unexpected Net Worth jump {tot_jump_pct:.2f}% from {prev_s['as_of_date']} to {cur_s['as_of_date']}"
        assert debt_jump_pct < 8.0, f"Unexpected debt sawtooth {debt_jump_pct:.2f}% from {prev_s['as_of_date']} to {cur_s['as_of_date']}"

    # 3. Benchmarks cover through today and are not 1.00-correlated clones
    gspc_rows = repo.list_benchmark_prices("^GSPC")
    assert len(gspc_rows) == 73
    assert gspc_rows[-1]["as_of_date"] == today_snap["as_of_date"]
    perf5y = analyze_portfolio_performance(repo, timeframe="5Y")
    corr = perf5y["correlation_matrix"]
    assert corr["^GSPC"]["^NDX"] < 0.99
    assert perf5y["metrics"]["max_drawdown_pct"] <= -5.0

    # 4. Real estate consistency: doc summary == owner_draw == 1383.0 (owner pays mortgage directly, so PM debt_service == 0),
    # mortgage escrow == 0, 3 mortgage ledger entries
    docs = repo.list_ingested_documents()
    appfolio_doc = next(d for d in docs if d["external_id"] == "DEMO_DRIVE_FILE_001")
    import json as _json

    doc_summary = _json.loads(appfolio_doc["extracted_summary_json"])
    assert doc_summary["net_cashflow"] == pytest.approx(1383.0)
    us_cfs = [cf for cf in repo.list_all_property_cashflows() if cf["property_id"] == "demo_us_rental_1"]
    assert len(us_cfs) == 3
    assert all(float(cf["debt_service"]) == 0.0 for cf in us_cfs)
    newest_cf = next(cf for cf in us_cfs if cf["month"] == doc_summary["month"])
    assert float(newest_cf["owner_draw"]) == pytest.approx(1383.0)
    props = {p["id"]: p for p in repo.list_properties_with_mortgages()}
    us_mtg = props["demo_us_rental_1"]["mortgages"][0]
    assert us_mtg["monthly_escrow"] == 0.0
    assert len(repo.list_property_ledger_entries(property_id="demo_us_rental_1")) == 3

    # 5. Full taxable tax-lot coverage + complete DRIP & paired FX metadata
    taxable_acct_ids = {"demo_ibkr_taxable", "demo_schwab_equity", "demo_rh_taxable"}
    taxable_tickers = {
        (h["account_id"], h["normalized_ticker"])
        for h in repo.list_latest_holdings(primary_only=True)
        if h["account_id"] in taxable_acct_ids
    }
    open_lot_tickers = {
        (lot["account_id"], lot["normalized_ticker"])
        for lot in repo.list_all_tax_lots()
        if lot["is_open"]
    }
    assert taxable_tickers == open_lot_tickers
    with repo.connect() as conn:
        tx_by_ext = {
            r["external_tx_id"]: dict(r)
            for r in conn.execute("SELECT * FROM transactions WHERE external_tx_id IN ('demo_ira_bnd_drip', 'demo_fx_out', 'demo_fx_in')").fetchall()
        }
    assert tx_by_ext["demo_ira_bnd_drip"]["normalized_ticker"] == "BND"
    assert tx_by_ext["demo_ira_bnd_drip"]["quantity"] == pytest.approx(2.0)
    assert tx_by_ext["demo_fx_out"]["amount_eur"] == pytest.approx(-2000.0)
    assert tx_by_ext["demo_fx_out"]["transfer_pair_tx_id"] == tx_by_ext["demo_fx_in"]["id"]
    assert tx_by_ext["demo_fx_in"]["transfer_pair_tx_id"] == tx_by_ext["demo_fx_out"]["id"]

    # 6. Reopening an existing demo_ledger.db preserves customized allocation_targets in runtime.profile
    repo.replace_allocation_targets(
        [{"category": "S&P 500", "target_pct": 100.0, "drift_band_abs_pct": 2.0, "drift_band_rel_pct": 20.0, "preferred_ticker": "VOO"}]
    )
    _, runtime_reopened = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    assert [(t.category, t.target_pct) for t in runtime_reopened.profile.allocation_targets] == [("S&P 500", 100.0)]
    # Sanity check net worth still computes cleanly after reopen
    assert compute_net_worth_summary(runtime_reopened.repo)["totals"]["total_usd"] == pytest.approx(today_snap["total_usd"])


@pytest.mark.parametrize(
    "ref_date",
    [
        date(2027, 1, 2),
        date(2028, 6, 15),
        date(2029, 12, 31),
        date(2032, 1, 15),
    ],
)
def test_demo_seed_rebuild_history_smooth_across_future_years(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ref_date: date,
) -> None:
    """Demo property/mortgage dates stay pre-2020 across future years so rebuild has zero debt sawtooth."""
    from factories import freeze_utc_date

    from financial_planner.engines.net_worth_history import rebuild_net_worth_history

    freeze_utc_date(monkeypatch, ref_date)

    repo = LedgerRepository(tmp_path / f"demo_{ref_date.isoformat()}.db")
    seed_demo_data(repo, load_profile(tmp_path), reference_date=ref_date)

    props = repo.list_properties_with_mortgages()
    assert len(props) == 3
    expected_maturities = {
        "demo_mtg_primary": "2041-06-01",
        "demo_mtg_us1": "2049-09-01",
        "demo_mtg_eu1": "2033-11-01",
    }
    seen_maturities: dict[str, str] = {}
    for p in props:
        assert p["acquired_date"] < "2020-01-01"
        for m in p.get("mortgages", []):
            assert m["origination_date"] < "2020-01-01"
            seen_maturities[str(m["id"])] = str(m["maturity_date"])
    assert seen_maturities == expected_maturities

    rb = rebuild_net_worth_history(repo)
    assert rb["status"] == "ok"
    assert rb["end_date"] == ref_date.isoformat()
    rebuilt_snaps = repo.list_net_worth_snapshots()
    assert len(rebuilt_snaps) >= 24
    assert rebuilt_snaps[0]["as_of_date"] == "2020-01-31"
    assert rebuilt_snaps[-1]["as_of_date"] == ref_date.isoformat()
    for prev_s, cur_s in zip(rebuilt_snaps, rebuilt_snaps[1:], strict=False):
        tot_jump_pct = abs(cur_s["total_usd"] - prev_s["total_usd"]) / max(prev_s["total_usd"], 1.0) * 100.0
        debt_jump_pct = abs(cur_s["total_debt_usd"] - prev_s["total_debt_usd"]) / max(prev_s["total_debt_usd"], 1.0) * 100.0
        assert tot_jump_pct < 8.0, (
            f"Unexpected Net Worth jump {tot_jump_pct:.2f}% ({prev_s['as_of_date']} -> {cur_s['as_of_date']}) for {ref_date}"
        )
        assert debt_jump_pct < 8.0, (
            f"Unexpected debt sawtooth {debt_jump_pct:.2f}% ({prev_s['as_of_date']} -> {cur_s['as_of_date']}) for {ref_date}"
        )


def test_schema_v1_to_v2_migration_adds_category_locked_idempotently(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA foreign_keys = ON;
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2026-01-01T00:00:00Z');
        CREATE TABLE institutions (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, connector_type TEXT NOT NULL,
            country_group TEXT NOT NULL DEFAULT 'GLOBAL', require_vpn_match INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1, sync_cadence_hours INTEGER NOT NULL DEFAULT 24,
            last_synced_at TEXT, last_sync_status TEXT, last_sync_error TEXT,
            consent_expires_at TEXT, portal_url TEXT, config_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY, institution_id TEXT NOT NULL REFERENCES institutions(id) ON DELETE CASCADE,
            external_id TEXT, name TEXT NOT NULL, account_type TEXT NOT NULL,
            tax_bucket TEXT NOT NULL DEFAULT 'taxable', currency TEXT NOT NULL DEFAULT 'USD',
            balance_local REAL NOT NULL DEFAULT 0.0, balance_as_of TEXT, dedup_group TEXT,
            is_dedup_primary INTEGER NOT NULL DEFAULT 1, include_in_net_worth INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE properties (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, property_role TEXT NOT NULL, country TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD', estimated_value REAL NOT NULL DEFAULT 0.0,
            valuation_as_of TEXT, property_manager TEXT, monthly_rent_target REAL DEFAULT 0.0,
            annual_property_tax REAL DEFAULT 0.0, annual_insurance REAL DEFAULT 0.0,
            monthly_hoa REAL DEFAULT 0.0, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE ingested_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source_type TEXT NOT NULL, external_id TEXT,
            source_url TEXT, folder_id TEXT, filename TEXT NOT NULL, mime_type TEXT,
            file_hash_sha256 TEXT NOT NULL, modified_time TEXT, parser_used TEXT,
            status TEXT NOT NULL, extracted_summary_json TEXT, raw_preview_text TEXT,
            ingested_at TEXT NOT NULL
        );
        CREATE TABLE transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            external_tx_id TEXT, booking_date TEXT NOT NULL, amount_local REAL NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD', amount_usd REAL, amount_eur REAL,
            merchant TEXT, description TEXT, category TEXT NOT NULL DEFAULT 'Uncategorized',
            tx_type TEXT NOT NULL DEFAULT 'spend', is_internal_transfer INTEGER NOT NULL DEFAULT 0,
            transfer_pair_tx_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
            is_recurring INTEGER NOT NULL DEFAULT 0,
            property_id TEXT REFERENCES properties(id) ON DELETE SET NULL,
            source TEXT NOT NULL,
            source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
            UNIQUE(account_id, external_tx_id)
        );
        INSERT INTO institutions(id, name, connector_type) VALUES ('legacy_b', 'Legacy Bank', 'manual');
        INSERT INTO accounts(id, institution_id, name, account_type, tax_bucket)
            VALUES ('legacy_chk', 'legacy_b', 'Legacy Checking', 'checking', 'cash');
        INSERT INTO transactions(account_id, external_tx_id, booking_date, amount_local, merchant, category, source)
            VALUES ('legacy_chk', 'tx_old', '2026-01-10', -42.5, 'Old Merchant', 'Dining', 'manual');
        """
    )
    conn.commit()
    conn.close()

    # Opening LedgerRepository migrates v1 -> v2 -> v3 without losing existing rows
    repo = LedgerRepository(db_path)
    txs = repo.list_transactions()
    assert len(txs) == 1
    assert txs[0]["merchant"] == "Old Merchant"
    assert txs[0]["category"] == "Dining"
    assert txs[0]["category_locked"] == 0

    acct = repo.get_account("legacy_chk")
    assert acct is not None
    assert acct["display_name"] is None
    assert acct["account_type_locked"] is False
    assert acct["institution_locked"] is False
    assert acct["origin_institution_id"] is None

    with repo.connect() as c:
        versions = [r["version"] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
        assert versions == [1, 2, 3, 4, 5, 6, 7, 8]
        h_cols = {str(r["name"]) for r in c.execute("PRAGMA table_info(holdings)").fetchall()}
        assert {"raw_asset_class", "source_category"} <= h_cols

    # Re-opening is completely idempotent
    repo2 = LedgerRepository(db_path)
    assert len(repo2.list_transactions()) == 1


def test_upsert_transaction_preserves_locked_category_and_non_pending_tx_type(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "lock_upsert.db")
    repo.upsert_institution({"id": "b1", "name": "Bank 1", "connector_type": "enable_banking", "country_group": "ES"})
    repo.upsert_account({"id": "chk1", "institution_id": "b1", "name": "Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "EUR"})

    # 1. Posted transaction manually overridden to Transfer (category_locked = 1)
    repo.upsert_transaction({
        "account_id": "chk1",
        "external_tx_id": "ext_posted",
        "booking_date": "2026-04-10",
        "amount_local": -500.0,
        "currency": "EUR",
        "merchant": "External Wire",
        "category": "Transfer",
        "category_locked": True,
        "tx_type": "transfer",
        "source": "enable_banking",
    })
    # Bank re-sync attempts to write Uncategorized + spend -> MUST preserve Transfer + transfer!
    repo.upsert_transaction({
        "account_id": "chk1",
        "external_tx_id": "ext_posted",
        "booking_date": "2026-04-10",
        "amount_local": -500.0,
        "currency": "EUR",
        "merchant": "External Wire",
        "category": "Uncategorized",
        "tx_type": "spend",
        "source": "enable_banking",
    })

    # 2. Pending transaction manually categorized -> when bank posts it, category stays locked while tx_type transitions to spend!
    repo.upsert_transaction({
        "account_id": "chk1",
        "external_tx_id": "ext_pend",
        "booking_date": "2026-04-11",
        "amount_local": -25.0,
        "currency": "EUR",
        "merchant": "Corner Shop",
        "category": "Gifts & Donations",
        "category_locked": True,
        "tx_type": "pending",
        "source": "enable_banking",
    })
    repo.upsert_transaction({
        "account_id": "chk1",
        "external_tx_id": "ext_pend",
        "booking_date": "2026-04-12",
        "amount_local": -25.0,
        "currency": "EUR",
        "merchant": "Corner Shop",
        "category": "Uncategorized",
        "tx_type": "spend",
        "source": "enable_banking",
    })

    by_ext = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert by_ext["ext_posted"]["category"] == "Transfer"
    assert by_ext["ext_posted"]["tx_type"] == "transfer"
    assert by_ext["ext_posted"]["category_locked"] == 1
    assert by_ext["ext_pend"]["category"] == "Gifts & Donations"
    assert by_ext["ext_pend"]["tx_type"] == "spend"
    assert by_ext["ext_pend"]["category_locked"] == 1


def test_schema_v3_without_origin_institution_id_migrates_idempotently_and_upsert_lock_semantics(
    tmp_path: Path,
) -> None:
    import sqlite3

    db_path = tmp_path / "early_v3.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA foreign_keys = ON;
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations(version, applied_at) VALUES (3, '2026-07-01T00:00:00Z');
        CREATE TABLE institutions (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, connector_type TEXT NOT NULL,
            country_group TEXT NOT NULL DEFAULT 'GLOBAL', require_vpn_match INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1, sync_cadence_hours INTEGER NOT NULL DEFAULT 24,
            last_synced_at TEXT, last_sync_status TEXT, last_sync_error TEXT,
            consent_expires_at TEXT, portal_url TEXT, config_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY, institution_id TEXT NOT NULL REFERENCES institutions(id) ON DELETE CASCADE,
            external_id TEXT, name TEXT NOT NULL, display_name TEXT, account_type TEXT NOT NULL,
            tax_bucket TEXT NOT NULL DEFAULT 'taxable',
            account_type_locked INTEGER NOT NULL DEFAULT 0,
            institution_locked INTEGER NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'USD',
            balance_local REAL NOT NULL DEFAULT 0.0, balance_as_of TEXT, dedup_group TEXT,
            is_dedup_primary INTEGER NOT NULL DEFAULT 1, include_in_net_worth INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1
        );
        INSERT INTO institutions(id, name, connector_type) VALUES ('inst_a', 'Inst A', 'manual');
        INSERT INTO institutions(id, name, connector_type) VALUES ('inst_b', 'Inst B', 'schwab_api');
        INSERT INTO institutions(id, name, connector_type) VALUES ('inst_c', 'Inst C', 'ibkr_flex');
        INSERT INTO accounts(id, institution_id, name, account_type, tax_bucket, institution_locked)
            VALUES ('early_plain', 'inst_a', 'Plain Early V3', 'checking', 'cash', 0);
        INSERT INTO accounts(id, institution_id, name, account_type, tax_bucket, institution_locked)
            VALUES ('early_moved', 'inst_b', 'Moved Early V3', 'taxable', 'taxable', 1);
        INSERT INTO accounts(
            id, institution_id, name, display_name, account_type, tax_bucket,
            account_type_locked, institution_locked
        )
            VALUES ('early_moved_reset', 'inst_b', 'Legacy Locked V3', 'Legacy Nick', 'roth_ira', 'tax_free', 1, 1);
        """
    )
    conn.commit()
    conn.close()

    # Opening existing v3 DB without origin_institution_id adds the column idempotently
    repo = LedgerRepository(db_path)
    with repo.connect() as c:
        cols = {str(r["name"]) for r in c.execute("PRAGMA table_info(accounts)").fetchall()}
        assert "origin_institution_id" in cols
        versions = [r["version"] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
        assert versions == [3, 4, 5, 6, 7, 8]

    plain = repo.get_account("early_plain")
    moved = repo.get_account("early_moved")
    assert plain is not None and plain["origin_institution_id"] is None
    assert moved is not None and moved["origin_institution_id"] is None

    # Connector re-sync on locked early-v3 row preserves locked institution and backfills origin_institution_id
    repo.upsert_account(
        {
            "id": "early_moved",
            "institution_id": "inst_a",
            "name": "Moved Early V3",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 500.0,
        }
    )
    moved_after = repo.get_account("early_moved")
    assert moved_after is not None
    assert moved_after["institution_id"] == "inst_b"
    assert moved_after["institution_locked"] is True
    assert moved_after["origin_institution_id"] == "inst_a"

    # Moving an unmoved early-v3 row records its pre-move institution_id as origin_institution_id
    plain_moved = repo.update_account_metadata("early_plain", institution_id="inst_b")
    assert plain_moved["institution_id"] == "inst_b"
    assert plain_moved["origin_institution_id"] == "inst_a"
    assert plain_moved["institution_locked"] is True

    # Follow-up re-upsert under the SAME target institution (e.g. OFX/CSV re-import) on a legacy
    # locked row with origin_institution_id=None MUST NOT backfill origin_institution_id with the target
    repo.upsert_account(
        {
            "id": "early_moved_reset",
            "institution_id": "inst_b",
            "name": "Legacy Locked V3",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 777.0,
        }
    )
    after_same_inst_reimport = repo.get_account("early_moved_reset")
    assert after_same_inst_reimport is not None
    assert after_same_inst_reimport["institution_id"] == "inst_b"
    assert after_same_inst_reimport["origin_institution_id"] is None
    assert after_same_inst_reimport["institution_locked"] is True
    assert after_same_inst_reimport["balance_local"] == pytest.approx(777.0)

    # Resetting a legacy locked early-v3 row whose origin_institution_id is still NULL MUST retain
    # institution_locked=True (matching deleted-origin safety) so sync on inst_b never deactivates it
    legacy_reset = repo.update_account_metadata("early_moved_reset", reset_overrides=True)
    assert legacy_reset["display_name"] is None
    assert legacy_reset["account_type_locked"] is False
    assert legacy_reset["institution_id"] == "inst_b"
    assert legacy_reset["origin_institution_id"] is None
    assert legacy_reset["institution_locked"] is True

    with repo.immediate_transaction() as conn:
        deactivated = repo.deactivate_missing_institution_accounts(conn, "inst_b", ["early_moved"])
    assert deactivated == 0
    still_active_legacy = repo.get_account("early_moved_reset")
    assert still_active_legacy is not None and still_active_legacy["active"] is True

    # Re-moving a legacy locked row with origin_institution_id=None does NOT falsely set inst_b as origin
    legacy_moved_c = repo.update_account_metadata("early_moved_reset", institution_id="inst_c")
    assert legacy_moved_c["institution_id"] == "inst_c"
    assert legacy_moved_c["origin_institution_id"] is None
    assert legacy_moved_c["institution_locked"] is True

    # Once a DISTINCT origin connector (inst_a) later upserts the locked row, origin_institution_id DOES backfill
    repo.upsert_account(
        {
            "id": "early_moved_reset",
            "institution_id": "inst_a",
            "name": "Legacy Locked V3",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 888.0,
        }
    )
    after_distinct_origin = repo.get_account("early_moved_reset")
    assert after_distinct_origin is not None
    assert after_distinct_origin["institution_id"] == "inst_c"
    assert after_distinct_origin["origin_institution_id"] == "inst_a"
    assert after_distinct_origin["institution_locked"] is True

    # upsert_account supports explicit origin_institution_id & institution_locked=True on INSERT only
    repo.upsert_account(
        {
            "id": "imported_locked",
            "institution_id": "inst_b",
            "origin_institution_id": "statement_imports",
            "institution_locked": True,
            "name": "Imported Auto-Matched",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 1000.0,
        }
    )
    imp = repo.get_account("imported_locked")
    assert imp is not None
    assert imp["institution_id"] == "inst_b"
    assert imp["origin_institution_id"] == "statement_imports"
    assert imp["institution_locked"] is True

    # Conflict upsert must NOT clobber institution_locked=True or origin_institution_id
    repo.upsert_account(
        {
            "id": "imported_locked",
            "institution_id": "inst_a",
            "origin_institution_id": "inst_a",
            "institution_locked": False,
            "name": "Imported Auto-Matched",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 1200.0,
        }
    )
    imp_after = repo.get_account("imported_locked")
    assert imp_after is not None
    assert imp_after["institution_id"] == "inst_b"
    assert imp_after["origin_institution_id"] == "statement_imports"
    assert imp_after["institution_locked"] is True
    assert imp_after["balance_local"] == pytest.approx(1200.0)

    # Conflict upsert must NOT flip an unlocked account to institution_locked=True
    repo.upsert_account(
        {
            "id": "unlocked_insert",
            "institution_id": "inst_a",
            "name": "Unlocked Insert",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 50.0,
        }
    )
    repo.upsert_account(
        {
            "id": "unlocked_insert",
            "institution_id": "inst_b",
            "institution_locked": True,
            "name": "Unlocked Insert",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 75.0,
        }
    )
    unl = repo.get_account("unlocked_insert")
    assert unl is not None
    assert unl["institution_id"] == "inst_b"
    assert unl["origin_institution_id"] == "inst_a"
    assert unl["institution_locked"] is False

    # Re-opening is completely idempotent
    repo2 = LedgerRepository(db_path)
    assert repo2.get_account("imported_locked") is not None


def test_schema_v3_to_v6_migration_real_estate_crud_cascades_and_loan_masking(tmp_path: Path) -> None:
    import sqlite3

    from financial_planner.db.repository import CURRENT_SCHEMA_VERSION, normalize_loan_suffix

    assert CURRENT_SCHEMA_VERSION == 8

    # 1. Build a genuine legacy v3 database lacking property_portals, property_ledger_entries, and v4 columns
    db_path = tmp_path / "legacy_v3.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA foreign_keys = ON;
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations(version, applied_at) VALUES (3, '2026-08-01T00:00:00Z');
        CREATE TABLE properties (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, property_role TEXT NOT NULL, country TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD', estimated_value REAL NOT NULL DEFAULT 0.0,
            valuation_as_of TEXT, property_manager TEXT, monthly_rent_target REAL DEFAULT 0.0,
            annual_property_tax REAL DEFAULT 0.0, annual_insurance REAL DEFAULT 0.0,
            monthly_hoa REAL DEFAULT 0.0, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE ingested_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source_type TEXT NOT NULL, external_id TEXT,
            source_url TEXT, folder_id TEXT, filename TEXT NOT NULL, mime_type TEXT,
            file_hash_sha256 TEXT NOT NULL, modified_time TEXT, parser_used TEXT,
            status TEXT NOT NULL, extracted_summary_json TEXT, raw_preview_text TEXT,
            ingested_at TEXT NOT NULL
        );
        CREATE TABLE mortgages (
            id TEXT PRIMARY KEY, property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
            servicer TEXT, currency TEXT NOT NULL DEFAULT 'USD', principal_balance REAL NOT NULL DEFAULT 0.0,
            interest_rate_pct REAL NOT NULL DEFAULT 0.0, monthly_pi REAL NOT NULL DEFAULT 0.0,
            monthly_escrow REAL NOT NULL DEFAULT 0.0, maturity_date TEXT, balance_as_of TEXT,
            source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL
        );
        INSERT INTO properties(id, name, property_role, country, estimated_value)
            VALUES ('legacy_r1', 'Legacy Rental 1', 'managed_rental', 'US', 220000.0);
        INSERT INTO mortgages(id, property_id, servicer, principal_balance, interest_rate_pct, monthly_pi)
            VALUES ('legacy_m1', 'legacy_r1', 'Legacy Servicer', 150000.0, 4.25, 950.0);
        """
    )
    conn.commit()
    conn.close()

    # Opening LedgerRepository migrates v3 -> v6 cleanly and preserves legacy rows
    repo = LedgerRepository(db_path)
    with repo.connect() as c:
        prop_cols = {str(r["name"]) for r in c.execute("PRAGMA table_info(properties)").fetchall()}
        mtg_cols = {str(r["name"]) for r in c.execute("PRAGMA table_info(mortgages)").fetchall()}
        tables = {str(r["name"]) for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        versions = [r["version"] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]

    assert {"pm_portal_id", "hoa_portal_id", "hoa_name", "hoa_billing_frequency", "hoa_paid_by", "tax_insurance_paid_by", "statement_match_aliases_json"} <= prop_cols
    assert {"portal_id", "loan_suffix", "escrow_balance", "escrow_includes_tax", "escrow_includes_insurance", "active"} <= mtg_cols
    assert {"property_portals", "property_ledger_entries"} <= tables
    assert versions == [3, 4, 5, 6, 7, 8]

    legacy_prop = repo.get_property("legacy_r1")
    assert legacy_prop is not None
    assert legacy_prop["hoa_paid_by"] == "auto"
    assert legacy_prop["tax_insurance_paid_by"] == "auto"
    assert legacy_prop["statement_match_aliases"] == []
    legacy_mtg_initial = repo.get_mortgage("legacy_m1")
    assert legacy_mtg_initial is not None
    assert legacy_mtg_initial["portal_id"] is None
    assert legacy_mtg_initial["loan_suffix"] is None
    assert legacy_mtg_initial["escrow_includes_tax"] is True
    assert legacy_mtg_initial["escrow_includes_insurance"] is True

    # 2. Loan suffix masking strips full loan numbers strictly down to masked last-4 and rejects invalid inputs
    assert normalize_loan_suffix("001234567894821") == "...4821"
    assert normalize_loan_suffix("****-9012") == "...9012"
    assert normalize_loan_suffix("   ") is None
    for bad_sfx in (True, 12.34, "12", "x" * 65, "1234\n5678"):
        with pytest.raises(ValueError):
            normalize_loan_suffix(bad_sfx)  # type: ignore[arg-type]

    # 3. Portal CRUD + 1-to-many links + partial-update preservation + ON DELETE SET NULL
    repo.upsert_property_portal(
        {
            "id": "pm_portal_1",
            "name": "Demo Multi-Home PM",
            "portal_kind": "property_manager",
            "platform": "propertyware",
            "portal_url": "https://app.propertyware.com/pw/index.html#/login/owner/demo_pm",
            "country_group": "US",
            "parser_hint": "propertyware_pdf",
        }
    )
    repo.upsert_property(
        {
            "id": "legacy_r1",
            "name": "Legacy Rental 1",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 240000.0,
            "pm_portal_id": "pm_portal_1",
            "hoa_paid_by": "owner_direct",
            "tax_insurance_paid_by": "escrow",
            "statement_match_aliases": ["123 Oak St", "Oak House"],
        }
    )
    # Partial upsert omitting v4 fields MUST preserve existing v4 metadata!
    repo.upsert_property(
        {
            "id": "legacy_r1",
            "name": "Legacy Rental 1 Renamed",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 245000.0,
        }
    )
    after_partial = repo.get_property("legacy_r1")
    assert after_partial is not None
    assert after_partial["pm_portal_id"] == "pm_portal_1"
    assert after_partial["hoa_paid_by"] == "owner_direct"
    assert after_partial["tax_insurance_paid_by"] == "escrow"
    assert after_partial["statement_match_aliases"] == ["123 Oak St", "Oak House"]

    # Deleting portal unlinks property cleanly without deleting the property
    assert repo.delete_property_portal("pm_portal_1") is True
    after_portal_del = repo.get_property("legacy_r1")
    assert after_portal_del is not None
    assert after_portal_del["pm_portal_id"] is None

    # 4. Monotonic mortgage balance guard + explicit None clearing + ledger entry SHA-256 dedup + cascade delete
    assert (
        repo.upsert_mortgage(
            {
                "id": "legacy_m1",
                "property_id": "legacy_r1",
                "servicer": "Demo Loan Co",
                "loan_suffix": "9876543214821",
                "currency": "USD",
                "principal_balance": 140000.0,
                "interest_rate_pct": 4.25,
                "monthly_pi": 950.0,
                "monthly_escrow": 350.0,
                "balance_as_of": "2026-06-01",
            },
            monotonic_balance_date=True,
        )
        is True
    )
    # Older balance_as_of MUST NOT overwrite newer balance and returns False!
    assert (
        repo.upsert_mortgage(
            {
                "id": "legacy_m1",
                "property_id": "legacy_r1",
                "servicer": "Demo Loan Co",
                "currency": "USD",
                "principal_balance": 149000.0,
                "interest_rate_pct": 4.25,
                "monthly_pi": 950.0,
                "monthly_escrow": 320.0,
                "balance_as_of": "2024-06-01",
            },
            monotonic_balance_date=True,
        )
        is False
    )
    # Missing balance_as_of with monotonic guard when existing row has balance_as_of also returns False!
    assert (
        repo.upsert_mortgage(
            {
                "id": "legacy_m1",
                "property_id": "legacy_r1",
                "currency": "USD",
                "principal_balance": 155000.0,
                "interest_rate_pct": 4.25,
                "monthly_pi": 950.0,
            },
            monotonic_balance_date=True,
        )
        is False
    )
    mtg = repo.get_mortgage("legacy_m1")
    assert mtg is not None
    assert mtg["principal_balance"] == pytest.approx(140000.0)
    assert mtg["balance_as_of"] == "2026-06-01"
    assert mtg["loan_suffix"] == "...4821"

    # Explicit None clears optional fields on partial upsert while omitted fields stay preserved
    repo.upsert_mortgage(
        {
            "id": "legacy_m1",
            "property_id": "legacy_r1",
            "currency": "USD",
            "principal_balance": 139500.0,
            "interest_rate_pct": 4.25,
            "monthly_pi": 950.0,
            "loan_suffix": None,
        }
    )
    mtg_cleared = repo.get_mortgage("legacy_m1")
    assert mtg_cleared is not None
    assert mtg_cleared["loan_suffix"] is None
    assert mtg_cleared["servicer"] == "Demo Loan Co"

    # Identical ledger entries deduplicate via deterministic external_ref
    e1 = repo.upsert_property_ledger_entry(
        {
            "property_id": "legacy_r1",
            "entry_date": "2026-05-01",
            "entry_type": "hoa_dues",
            "currency": "USD",
            "amount_total": 150.0,
            "payee": "Oakridge HOA",
            "description": "Monthly Assessment",
            "source": "hoa_csv",
        }
    )
    e2 = repo.upsert_property_ledger_entry(
        {
            "property_id": "legacy_r1",
            "entry_date": "2026-05-01",
            "entry_type": "hoa_dues",
            "currency": "USD",
            "amount_total": 150.0,
            "payee": "Oakridge HOA",
            "description": "Monthly Assessment",
            "source": "hoa_csv",
        }
    )
    assert e1 == e2
    assert len(repo.list_property_ledger_entries(property_id="legacy_r1")) == 1

    # Deleting property cascades mortgages & ledger entries cleanly
    assert repo.delete_property("legacy_r1") is True
    assert repo.get_mortgage("legacy_m1") is None
    assert repo.list_property_ledger_entries(property_id="legacy_r1") == []

    # Re-opening migrated DB is idempotent
    repo_again = LedgerRepository(db_path)
    assert repo_again.list_properties_with_mortgages() == []


async def test_schema_v4_ticker_categories_crud_legacy_norm_market_data_and_demo_clear(tmp_path: Path) -> None:
    import sqlite3

    assert CURRENT_SCHEMA_VERSION == 8

    # 1. Seed a legacy v3 DB without ticker_categories and verify idempotent migration to v4
    db_path = tmp_path / "v3_to_v4.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA foreign_keys = ON;
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations(version, applied_at) VALUES (3, '2026-10-01T00:00:00Z');
        CREATE TABLE institutions (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, connector_type TEXT NOT NULL,
            country_group TEXT NOT NULL DEFAULT 'GLOBAL', require_vpn_match INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1, sync_cadence_hours INTEGER NOT NULL DEFAULT 24,
            last_synced_at TEXT, last_sync_status TEXT, last_sync_error TEXT,
            consent_expires_at TEXT, portal_url TEXT, config_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY, institution_id TEXT NOT NULL REFERENCES institutions(id) ON DELETE CASCADE,
            external_id TEXT, name TEXT NOT NULL, display_name TEXT, account_type TEXT NOT NULL,
            tax_bucket TEXT NOT NULL DEFAULT 'taxable',
            account_type_locked INTEGER NOT NULL DEFAULT 0,
            institution_locked INTEGER NOT NULL DEFAULT 0,
            origin_institution_id TEXT,
            currency TEXT NOT NULL DEFAULT 'USD',
            balance_local REAL NOT NULL DEFAULT 0.0, balance_as_of TEXT, dedup_group TEXT,
            is_dedup_primary INTEGER NOT NULL DEFAULT 1, include_in_net_worth INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1
        );
        """
    )
    conn.commit()
    conn.close()

    repo = LedgerRepository(db_path)
    with repo.connect() as c:
        tables = {
            str(r["name"])
            for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "ticker_categories" in tables
        versions = [r["version"] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
        assert versions == [3, 4, 5, 6, 7, 8]

    repo.upsert_institution({"id": "b_us", "name": "Demo Broker", "connector_type": "ibkr_flex", "country_group": "US"})
    repo.upsert_account({"id": "acct_1", "institution_id": "b_us", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD"})
    repo.upsert_account({"id": "acct_2", "institution_id": "b_us", "name": "Roth IRA", "account_type": "roth_ira", "tax_bucket": "tax_free", "currency": "USD"})
    repo.replace_allocation_targets(
        [
            {"category": "S&P 500", "target_pct": 50.0, "drift_band_abs_pct": 2.0, "drift_band_rel_pct": 20.0},
            {"category": "US Fixed Income", "target_pct": 30.0, "drift_band_abs_pct": 2.0, "drift_band_rel_pct": 20.0},
            {"category": "Custom Sleeve", "target_pct": 20.0, "drift_band_abs_pct": 2.0, "drift_band_rel_pct": 20.0},
        ]
    )

    # Seed legacy stale "S&P 500" rows, including legacy unnormalized "BRK B", Options, and Crypto
    for acct_id, ticker, norm, name, cat in (
        ("acct_1", "QQQ", "QQQ", "Invesco QQQ Trust", "S&P 500"),
        ("acct_1", "BRK B", "BRK B", "BERKSHIRE HATHAWAY CL B", "S&P 500"),
        ("acct_1", "OPT_CALL", "OPT_CALL", "Demo Call Contract", "Options"),
        ("acct_1", "BTC-USD", "BTC-USD", "Bitcoin Spot", "Crypto"),
        ("acct_2", "QQQ", "QQQ", "Invesco QQQ Trust", "S&P 500"),
        ("acct_2", "BND", "BND", "Vanguard Total Bond", "S&P 500"),
    ):
        repo.upsert_holding(
            {
                "account_id": acct_id,
                "as_of_date": "2026-12-01",
                "ticker": ticker,
                "normalized_ticker": norm,
                "name": name,
                "asset_category": cat,
                "currency": "USD",
                "quantity": 10.0,
                "market_price_local": 100.0,
                "market_value_local": 1000.0,
                "market_value_usd": 1000.0,
                "market_value_eur": 900.0,
                "source": "ibkr_flex",
            }
        )

    # 2. set_ticker_category normalizes "BRK.B" -> "BRK-B" and updates legacy "BRK B" holding without PK collision!
    set_brk = repo.set_ticker_category("BRK.B", "custom   sleeve")
    assert set_brk == {
        "normalized_ticker": "BRK-B",
        "category": "Custom Sleeve",
        "source": "user",
        "holdings_updated": 1,
    }
    assert repo.get_ticker_category_map() == {"BRK-B": "Custom Sleeve"}
    rows = repo.list_ticker_categories()
    assert len(rows) == 1 and rows[0]["normalized_ticker"] == "BRK-B" and rows[0]["category"] == "Custom Sleeve"

    # 3. upsert_holding honors override unconditionally (even if incoming sync tries to stamp "S&P 500")
    repo.upsert_holding(
        {
            "account_id": "acct_1",
            "as_of_date": "2026-12-02",
            "ticker": "BRK B",
            "normalized_ticker": "BRK B",
            "name": "BERKSHIRE HATHAWAY CL B",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 10.0,
            "market_price_local": 105.0,
            "market_value_local": 1050.0,
            "market_value_usd": 1050.0,
            "market_value_eur": 950.0,
            "source": "ibkr_flex",
        }
    )
    # Also carry forward other acct_1 positions to 2026-12-02
    for ticker, norm, name, cat in (
        ("QQQ", "QQQ", "Invesco QQQ Trust", "S&P 500"),
        ("OPT_CALL", "OPT_CALL", "Demo Call Contract", "Options"),
        ("BTC-USD", "BTC-USD", "Bitcoin Spot", "Crypto"),
    ):
        repo.upsert_holding(
            {
                "account_id": "acct_1",
                "as_of_date": "2026-12-02",
                "ticker": ticker,
                "normalized_ticker": norm,
                "name": name,
                "asset_category": cat,
                "currency": "USD",
                "quantity": 10.0,
                "market_price_local": 100.0,
                "market_value_local": 1000.0,
                "market_value_usd": 1000.0,
                "market_value_eur": 900.0,
                "source": "ibkr_flex",
            }
        )
    brk_holding = next(h for h in repo.list_latest_holdings() if h["normalized_ticker"] == "BRK B")
    assert brk_holding["asset_category"] == "Custom Sleeve"

    # 4. Daily MarketDataConnector refresh ALSO preserves ticker override!
    md_res = await MarketDataConnector(
        benchmarks=[],
        price_fetcher=lambda sym: 470.0 if sym == "BRK-B" else (510.0 if sym == "QQQ" else (1.10 if sym == "EURUSD=X" else None)),
        benchmark_fetcher=lambda s: [],
    ).sync({"id": "market_data_global"}, repo)
    assert md_res.status == "ok"
    brk_after_md = next(h for h in repo.list_latest_holdings() if h["normalized_ticker"] == "BRK B")
    assert brk_after_md["asset_category"] == "Custom Sleeve"

    # 5. reclassify_unlocked_holdings fixes stale "S&P 500" rows while protecting locked BRK-B, Options & Crypto!
    reclass = repo.reclassify_unlocked_holdings()
    assert reclass["locked_count"] == 1
    assert reclass["updated_count"] == 3  # acct_1 QQQ, acct_2 QQQ, acct_2 BND
    assert reclass["unchanged_count"] == 3  # locked BRK B, Options, Crypto
    by_acct_ticker = {(h["account_id"], h["normalized_ticker"]): h["asset_category"] for h in repo.list_latest_holdings()}
    assert by_acct_ticker[("acct_1", "BRK B")] == "Custom Sleeve"
    assert by_acct_ticker[("acct_1", "QQQ")] == "Tech"
    assert by_acct_ticker[("acct_2", "QQQ")] == "Tech"
    assert by_acct_ticker[("acct_2", "BND")] == "US Fixed Income"
    assert by_acct_ticker[("acct_1", "OPT_CALL")] == "Options"
    assert by_acct_ticker[("acct_1", "BTC-USD")] == "Crypto"

    # 6. delete_ticker_category with reclassify=True restores BRK B -> US Equity
    del_res = repo.delete_ticker_category("BRK-B", reclassify=True)
    assert del_res == {
        "normalized_ticker": "BRK-B",
        "deleted": True,
        "new_category": "US Equity",
        "holdings_updated": 1,
    }
    brk_reset = next(h for h in repo.list_latest_holdings() if h["normalized_ticker"] == "BRK B")
    assert brk_reset["asset_category"] == "US Equity"
    assert repo.get_ticker_category_map() == {}

    # 7. bulk_upsert_ticker_categories atomicity, cap enforcement, and available categories ordering
    with pytest.raises(ValueError, match="1000"):
        repo.bulk_upsert_ticker_categories([{"ticker": f"T{i}", "category": "Tech"} for i in range(1001)])
    with pytest.raises(ValueError, match="Uncategorized"):
        repo.bulk_upsert_ticker_categories([{"ticker": "QQQ", "category": "Growth"}, {"ticker": "BND", "category": "Uncategorized"}])
    assert repo.get_ticker_category_map() == {}  # Rolled back completely on validation error!

    bulk_res = repo.bulk_upsert_ticker_categories(
        [
            {"ticker": "QQQ", "category": "Innovation"},
            {"ticker": "BND", "category": "us fixed income"},
        ],
        source="csv_import",
    )
    assert bulk_res["imported_count"] == 2
    assert bulk_res["holdings_updated"] == 3  # QQQ in acct_1 & acct_2 + BND in acct_2
    assert repo.get_ticker_category_map() == {"QQQ": "Innovation", "BND": "US Fixed Income"}

    avail = repo.list_available_investment_categories()
    assert avail[:3] == ["S&P 500", "US Fixed Income", "Custom Sleeve"]
    assert "Innovation" in avail
    assert "Uncategorized" not in avail
    assert len({c.casefold() for c in avail}) == len(avail)

    # 8. Loop 1 regressions: Reset-to-Auto for Crypto/Options overrides, explicit None asset_category, & custom case consistency
    latest_acct1_dt = max(
        h["as_of_date"] for h in repo.list_latest_holdings() if h["account_id"] == "acct_1"
    )
    repo.upsert_holding(
        {
            "account_id": "acct_1",
            "as_of_date": latest_acct1_dt,
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "name": "Vanguard S&P 500 ETF",
            "asset_category": None,
            "currency": "USD",
            "quantity": 5.0,
            "market_value_usd": 2500.0,
            "source": "ibkr_flex",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acct_1",
            "as_of_date": latest_acct1_dt,
            "ticker": "AAPL",
            "normalized_ticker": "AAPL",
            "name": "APPLE INC",
            "asset_category": "US Equity",
            "currency": "USD",
            "quantity": 4.0,
            "market_value_usd": 900.0,
            "source": "ibkr_flex",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acct_1",
            "as_of_date": latest_acct1_dt,
            "ticker": "BTC-USD",
            "normalized_ticker": "BTC-USD",
            "name": "Bitcoin Spot",
            "asset_category": "Crypto",
            "currency": "USD",
            "quantity": 0.1,
            "market_value_usd": 8000.0,
            "source": "robinhood_mcp",
        }
    )
    voo_init = next(h for h in repo.list_latest_holdings() if h["normalized_ticker"] == "VOO")
    assert voo_init["asset_category"] == "Uncategorized"

    # Override VOO -> Crypto and AAPL -> Options, then Reset-to-Auto MUST restore S&P 500 and US Equity!
    repo.set_ticker_category("VOO", "Crypto")
    repo.set_ticker_category("AAPL", "Options")
    voo_reset = repo.delete_ticker_category("VOO", reclassify=True)
    assert voo_reset == {
        "normalized_ticker": "VOO",
        "deleted": True,
        "new_category": "S&P 500",
        "holdings_updated": 1,
    }
    aapl_reset = repo.delete_ticker_category("AAPL", reclassify=True)
    assert aapl_reset == {
        "normalized_ticker": "AAPL",
        "deleted": True,
        "new_category": "US Equity",
        "holdings_updated": 1,
    }
    latest_after_reset = {h["normalized_ticker"]: h["asset_category"] for h in repo.list_latest_holdings() if h["account_id"] == "acct_1"}
    assert latest_after_reset["VOO"] == "S&P 500"
    assert latest_after_reset["AAPL"] == "US Equity"

    # Unlocked VOO stuck with stale "Crypto" gets fixed by reclassify_unlocked_holdings while BTC-USD stays Crypto
    with repo.connect() as c:
        c.execute("UPDATE holdings SET asset_category = 'Crypto' WHERE account_id = 'acct_1' AND normalized_ticker = 'VOO'")
    reclass_crypto = repo.reclassify_unlocked_holdings(account_id="acct_1")
    assert reclass_crypto["updated_count"] == 1
    latest_after_reclass = {h["normalized_ticker"]: h["asset_category"] for h in repo.list_latest_holdings() if h["account_id"] == "acct_1"}
    assert latest_after_reclass["VOO"] == "S&P 500"
    assert latest_after_reclass["BTC-USD"] == "Crypto"

    # Custom category case consistency across tickers (uses list_available_investment_categories)
    repo.set_ticker_category("MSFT", "Alpha Sleeve")
    aapl_same_case = repo.set_ticker_category("AAPL", "alpha sleeve")
    assert aapl_same_case["category"] == "Alpha Sleeve"

    # Loop 2 Blocking #1 & #3: reclassify_unlocked_holdings preserves unlisted Cash/MMF, bond CUSIP,
    # and opaque PLAID_/MANUAL:/TR- holdings; delete_ticker_category resets Cash/Fixed Income overrides;
    # bulk_upsert_ticker_categories enforces intra-batch custom-category case consistency!
    for ticker, norm, name, cat in (
        ("912828XY9", "912828XY9", "DEMO NOTE 2029", "US Fixed Income"),
        ("CUR:USD", "USD", "U S Dollar", "Cash"),
        ("SNVXX", "SNVXX", "SCHWAB VALUE ADVANTAGE", "Cash"),
        ("FDLXX", "FDLXX", "FIDELITY TREASURY ONLY", "Cash"),
        ("PLAID_deadbeef", "PLAID_deadbeef", "Opaque Private Note", "Uncategorized"),
        ("MANUAL:PRIVATE", "MANUAL:PRIVATE", "Private Holding", "Uncategorized"),
    ):
        repo.upsert_holding(
            {
                "account_id": "acct_1",
                "as_of_date": latest_acct1_dt,
                "ticker": ticker,
                "normalized_ticker": norm,
                "name": name,
                "asset_category": cat,
                "currency": "USD",
                "quantity": 10.0,
                "market_value_usd": 1000.0,
                "source": "ofx_statement",
            }
        )
    reclass_preserve = repo.reclassify_unlocked_holdings(account_id="acct_1")
    assert reclass_preserve["updated_count"] == 0
    preserved_map = {
        h["normalized_ticker"]: h["asset_category"]
        for h in repo.list_latest_holdings()
        if h["account_id"] == "acct_1"
    }
    assert preserved_map["912828XY9"] == "US Fixed Income"
    assert preserved_map["USD"] == "Cash"
    assert preserved_map["SNVXX"] == "Cash"
    assert preserved_map["FDLXX"] == "Cash"
    assert preserved_map["PLAID_deadbeef"] == "Uncategorized"
    assert preserved_map["MANUAL:PRIVATE"] == "Uncategorized"

    # Resetting an explicit Cash/Fixed Income override on AAPL still restores US Equity cleanly
    repo.set_ticker_category("AAPL", "Cash")
    aapl_cash_reset = repo.delete_ticker_category("AAPL", reclassify=True)
    assert aapl_cash_reset == {
        "normalized_ticker": "AAPL",
        "deleted": True,
        "new_category": "US Equity",
        "holdings_updated": 1,
    }
    # delete_ticker_category on an unlocked unlisted Cash MMF (deleted=False) preserves Cash
    snvxx_noop = repo.delete_ticker_category("SNVXX", reclassify=True)
    assert snvxx_noop == {
        "normalized_ticker": "SNVXX",
        "deleted": False,
        "new_category": "Cash",
        "holdings_updated": 0,
    }

    # Intra-batch custom category case consistency in bulk_upsert_ticker_categories
    batch_res = repo.bulk_upsert_ticker_categories(
        [
            {"ticker": "ACME", "category": "Core Innovators"},
            {"ticker": "SYNTH1", "category": "core innovators"},
        ],
        source="csv_import",
    )
    assert batch_res["mappings"] == [
        {"normalized_ticker": "ACME", "category": "Core Innovators"},
        {"normalized_ticker": "SYNTH1", "category": "Core Innovators"},
    ]

    # 9. clear_all_data clears ticker_categories (demo-mode isolation)
    repo.clear_all_data()
    assert repo.list_ticker_categories() == []


def test_sheets_bootstrap_setup_parser_importer_and_standalone_rebalancing_targets(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "setup_boot.db")
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()

    # 1. parse_ticker_category_rows across 2-col, 3-col, 4-col, headers, normalization & conflicts
    parsed_4col = parse_ticker_category_rows(
        [
            ["#", "Stock / ETF Ticker Symbol", "Currency", "Investment Category"],
            ["1", "NYSEARCA:SLYG", "USD", "Growth"],
            ["2", "BATS:VALUE", "USD", "Value"],
            ["3", "MUTF:VFIAX", "USD", "S&P 500"],
            ["4", "BME:ELE", "EUR", "European equity"],
            ["5", "ANA:BME", "EUR", "European equity"],
            ["6", "BRK.B", "USD", "US equity"],
            ["7", "TR-IBONDS", "USD", "US fixed income"],
            ["8", "BRK B", "USD", "Value"],  # Intentional conflict with row 6
            ["9", "Total", "USD", "Ignored"],
            ["10", "BAD", "USD", "Uncategorized"],
        ]
    )
    by_norm = {m["normalized_ticker"]: m["category"] for m in parsed_4col["mappings"]}
    assert by_norm == {
        "SLYG": "Growth",
        "VALUE": "Value",
        "VFIAX": "S&P 500",
        "ELE.MC": "European Equity",
        "ANA.MC": "European Equity",
        "BRK-B": "Value",
        "TR-IBONDS": "US Fixed Income",
    }
    assert parsed_4col["skipped_rows"] == 2
    assert any("Conflicting categories for 'BRK-B'" in w for w in parsed_4col["warnings"])
    assert any("Uncategorized" in w for w in parsed_4col["warnings"])

    # 2. Headerless TSV (3-col & 4-col) and CSV (2-col) auto-detection
    parsed_tsv = parse_ticker_category_text(
        "VOO\tUSD\tS&P 500\nQQQ\tUSD\tTech\nVBR\tUSD\tValue\n"
    )
    assert [(m["normalized_ticker"], m["category"]) for m in parsed_tsv["mappings"]] == [
        ("VOO", "S&P 500"),
        ("QQQ", "Tech"),
        ("VBR", "Value"),
    ]
    assert parsed_tsv["skipped_rows"] == 0
    assert parsed_tsv["warnings"] == []

    parsed_csv = parse_ticker_category_text("VTI,US equity\nVNQ,REIT\n")
    assert [(m["normalized_ticker"], m["category"]) for m in parsed_csv["mappings"]] == [
        ("VTI", "US Equity"),
        ("VNQ", "REIT"),
    ]

    # 3. import_tmoap_setup_json records ingested_documents & updates holdings + enforces allowed_root
    repo.upsert_institution({"id": "b1", "name": "Demo Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "a1", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD"})
    repo.upsert_holding(
        {
            "account_id": "a1",
            "as_of_date": "2026-12-05",
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "asset_category": "Uncategorized",
            "currency": "USD",
            "quantity": 10.0,
            "market_value_usd": 5000.0,
            "source": "manual",
        }
    )

    setup_json = imports_dir / "setup.json"
    setup_json.write_text(
        json.dumps(
            {
                "values": [
                    ["Ticker", "Currency", "Investment Category"],
                    ["NYSEARCA:VOO", "USD", "S&P 500"],
                    ["BATS:VALUE", "USD", "Value"],
                ]
            }
        ),
        encoding="utf-8",
    )
    setup_res = import_tmoap_setup_json(repo, setup_json, allowed_root=imports_dir)
    assert setup_res["mappings_imported"] == 2
    assert setup_res["holdings_updated"] == 1
    assert setup_res["skipped_rows"] == 0
    assert repo.get_ticker_category_map() == {"VOO": "S&P 500", "VALUE": "Value"}
    saved_override = {r["normalized_ticker"]: r for r in repo.list_ticker_categories()}
    assert saved_override["VOO"]["source"] == "sheets_setup"
    docs = repo.list_ingested_documents()
    assert any(d["parser_used"] == "sheets_tmoap_setup" for d in docs)

    outside_json = tmp_path / "outside.json"
    outside_json.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        import_tmoap_setup_json(repo, outside_json, allowed_root=imports_dir)

    # 4. Standalone import_rebalancing_targets_json canonicalizes & auto-scales decimals
    rebal_json = imports_dir / "rebal_only.json"
    rebal_json.write_text(
        json.dumps(
            [
                ["Investment Category", "Your Target Asset Allocation %"],
                ["S&P 500", "0.45"],
                ["US fixed income", "0.25"],
                ["International equity", "0.30"],
                ["Total", "1.00"],
            ]
        ),
        encoding="utf-8",
    )
    imported_targets = import_rebalancing_targets_json(repo, rebal_json, allowed_root=imports_dir)
    assert len(imported_targets) == 3
    by_cat = {t["category"]: t["target_pct"] for t in imported_targets}
    assert by_cat == {
        "S&P 500": pytest.approx(45.0),
        "US Fixed Income": pytest.approx(25.0),
        "International Equity": pytest.approx(30.0),
    }
    stored_targets = {t["category"]: t["target_pct"] for t in repo.list_allocation_targets()}
    assert stored_targets == by_cat

    # 5. Loop 1 regressions: UTF-8 BOM, NUL byte guard, multi-table Setup header, 3-col HKEX numeric ticker,
    #    non-persisting parse_rebalancing_targets_json, Grand Total skip, and bool/non-finite _clean_number
    bom_parsed = parse_ticker_category_text("\ufeffVOO,S&P 500\nQQQ,Tech\n")
    assert [(m["normalized_ticker"], m["category"]) for m in bom_parsed["mappings"]] == [
        ("VOO", "S&P 500"),
        ("QQQ", "Tech"),
    ]

    nul_parsed = parse_ticker_category_text("VOO,S&P 500\nBAD\x00SYM,Tech\nQQQ,Tech\n")
    assert [(m["normalized_ticker"], m["category"]) for m in nul_parsed["mappings"]] == [
        ("VOO", "S&P 500"),
        ("QQQ", "Tech"),
    ]
    assert nul_parsed["skipped_rows"] == 1
    assert any("control characters" in w for w in nul_parsed["warnings"])

    multi_table = parse_ticker_category_rows(
        [
            ["Category", "Target %", "", "Ticker", "Currency", "Investment Category"],
            ["S&P 500", "50%", "", "VOO", "USD", "S&P 500"],
            ["Tech", "50%", "", "QQQ", "USD", "Tech"],
        ]
    )
    assert [(m["normalized_ticker"], m["category"]) for m in multi_table["mappings"]] == [
        ("VOO", "S&P 500"),
        ("QQQ", "Tech"),
    ]

    hkex_3col = parse_ticker_category_rows([["0700", "HKD", "International Equity"]])
    assert hkex_3col["mappings"] == [
        {"ticker": "0700", "normalized_ticker": "0700", "category": "International Equity"}
    ]

    assert _clean_number(True) == 0.0
    assert _clean_number(False) == 0.0
    assert _clean_number(float("nan")) == 0.0
    assert _clean_number(float("inf")) == 0.0

    # Non-persisting parse_rebalancing_targets_json skips Grand Total / non-list rows and does NOT touch SQLite
    rebal_nonpersist = imports_dir / "rebal_nonpersist.json"
    rebal_nonpersist.write_text(
        json.dumps(
            [
                ["Investment Category", "Your Target Asset Allocation %"],
                "malformed-non-list-row",
                ["Growth", "0.60"],
                ["Value", "0.40"],
                ["Grand Total", "1.00"],
                ["Portfolio Total", "1.00"],
                ["Sum", "1.00"],
            ]
        ),
        encoding="utf-8",
    )
    parsed_only = parse_rebalancing_targets_json(rebal_nonpersist, allowed_root=imports_dir)
    assert {t["category"]: t["target_pct"] for t in parsed_only} == {
        "Growth": pytest.approx(60.0),
        "Value": pytest.approx(40.0),
    }
    # SQLite allocation_targets remains untouched by parse_rebalancing_targets_json
    assert {t["category"]: t["target_pct"] for t in repo.list_allocation_targets()} == by_cat

    # 6. Loop 2 regressions: combined banner cell in rebalancing JSON (no StopIteration),
    #    duplicate decimal rows deduplicated before 100x scaling, "Security Name" vs "Ticker" header,
    #    and intra-batch custom category case consistency in parse_ticker_category_text/rows
    rebal_banner = imports_dir / "rebal_banner.json"
    rebal_banner.write_text(
        json.dumps(
            [
                ["Target Category Rebalancing Summary"],
                ["Category", "Target %"],
                ["S&P 500", "0.70"],
                ["US Fixed Income", "0.30"],
                ["s&p 500", "0.70"],  # Duplicate decimal row must dedup BEFORE 100x auto-scaling!
            ]
        ),
        encoding="utf-8",
    )
    banner_targets = parse_rebalancing_targets_json(rebal_banner, allowed_root=imports_dir)
    assert {t["category"]: t["target_pct"] for t in banner_targets} == {
        "S&P 500": pytest.approx(70.0),
        "US Fixed Income": pytest.approx(30.0),
    }

    sec_name_header = parse_ticker_category_rows(
        [
            ["Security Name", "Ticker", "Currency", "Category"],
            ["VANGUARD S&P 500 ETF", "VOO", "USD", "S&P 500"],
            ["INVESCO QQQ TRUST", "QQQ", "USD", "Tech"],
        ]
    )
    assert [(m["normalized_ticker"], m["category"]) for m in sec_name_header["mappings"]] == [
        ("VOO", "S&P 500"),
        ("QQQ", "Tech"),
    ]

    intra_batch = parse_ticker_category_text("ACME,Core Innovators\nSYNTH1,core innovators\n")
    assert [(m["normalized_ticker"], m["category"]) for m in intra_batch["mappings"]] == [
        ("ACME", "Core Innovators"),
        ("SYNTH1", "Core Innovators"),
    ]

    # 7. Loop 3 regression: non-list "values" in sheet JSON raises ValueError cleanly (never TypeError)
    for bad_idx, bad_payload in enumerate(({"values": None}, {"values": 123}, {"values": "abc"})):
        bad_path = imports_dir / f"bad_values_{bad_idx}.json"
        bad_path.write_text(json.dumps(bad_payload), encoding="utf-8")
        with pytest.raises(ValueError, match="Unsupported JSON sheet export format"):
            import_tmoap_setup_json(repo, bad_path, allowed_root=imports_dir)
        with pytest.raises(ValueError, match="Unsupported JSON sheet export format"):
            parse_rebalancing_targets_json(bad_path, allowed_root=imports_dir)

    # 8. PR #24 Comment #5: invalid per-row target categories (Uncategorized, >80 chars, control chars, reserved)
    #    are skipped with descriptive warnings instead of aborting bootstrap!
    rebal_with_bad = imports_dir / "rebal_with_bad_rows.json"
    rebal_with_bad.write_text(
        json.dumps(
            [
                ["Investment Category", "Your Target Asset Allocation %"],
                ["S&P 500", "60%"],
                ["US Fixed Income", "38%"],
                ["Uncategorized", "2%"],
                ["A" * 85, "5%"],
                ["Bad\nCategory", "3%"],
                ["__custom__", "1%"],
                ["emerging markets", "4%"],
                ["Total", "113%"],
            ]
        ),
        encoding="utf-8",
    )
    parsed_res = parse_rebalancing_targets_with_warnings(
        rebal_with_bad,
        allowed_root=imports_dir,
        known_categories=("Emerging Markets",),
    )
    assert {t["category"]: t["target_pct"] for t in parsed_res["targets"]} == {
        "S&P 500": pytest.approx(60.0),
        "US Fixed Income": pytest.approx(38.0),
        "Emerging Markets": pytest.approx(4.0),
    }
    assert len(parsed_res["warnings"]) == 4
    assert any("Uncategorized" in w for w in parsed_res["warnings"])
    assert any("80 characters" in w for w in parsed_res["warnings"])
    assert any("control characters" in w for w in parsed_res["warnings"])
    assert any("reserved" in w for w in parsed_res["warnings"])
    # Backward-compatible parse_rebalancing_targets_json returns just the valid targets list
    compat_targets = parse_rebalancing_targets_json(
        rebal_with_bad,
        allowed_root=imports_dir,
        known_categories=("Emerging Markets",),
    )
    assert compat_targets == parsed_res["targets"]

    # Decimal weights with a skipped Uncategorized row still auto-scale cleanly
    rebal_decimal_bad = imports_dir / "rebal_decimal_bad.json"
    rebal_decimal_bad.write_text(
        json.dumps(
            [
                ["Investment Category", "Target Asset Allocation %"],
                ["S&P 500", "0.60"],
                ["US Fixed Income", "0.38"],
                ["Uncategorized", "0.02"],
            ]
        ),
        encoding="utf-8",
    )
    dec_res = parse_rebalancing_targets_with_warnings(rebal_decimal_bad, allowed_root=imports_dir)
    assert {t["category"]: t["target_pct"] for t in dec_res["targets"]} == {
        "S&P 500": pytest.approx(60.0),
        "US Fixed Income": pytest.approx(38.0),
    }
    assert len(dec_res["warnings"]) == 1
    assert "Uncategorized" in dec_res["warnings"][0]

    # Decimal weights with skipped bad rows > 0.10 STILL auto-scale 100x (Loop 1 Blocking #1 regression)
    rebal_decimal_large_skip = imports_dir / "rebal_decimal_large_skip.json"
    rebal_decimal_large_skip.write_text(
        json.dumps(
            [
                ["Investment Category", "Target Asset Allocation %"],
                ["S&P 500", "0.50"],
                ["US Fixed Income", "0.35"],
                ["Uncategorized", "0.15"],
            ]
        ),
        encoding="utf-8",
    )
    dec_large_res = parse_rebalancing_targets_with_warnings(rebal_decimal_large_skip, allowed_root=imports_dir)
    assert {t["category"]: t["target_pct"] for t in dec_large_res["targets"]} == {
        "S&P 500": pytest.approx(50.0),
        "US Fixed Income": pytest.approx(35.0),
    }
    assert len(dec_large_res["warnings"]) == 1
    assert "Uncategorized" in dec_large_res["warnings"][0]

    # File with ONLY invalid target rows still surfaces its warnings cleanly
    rebal_all_bad = imports_dir / "rebal_all_bad.json"
    rebal_all_bad.write_text(
        json.dumps(
            [
                ["Investment Category", "Target Asset Allocation %"],
                ["Uncategorized", "100%"],
            ]
        ),
        encoding="utf-8",
    )
    all_bad_res = parse_rebalancing_targets_with_warnings(rebal_all_bad, allowed_root=imports_dir)
    assert all_bad_res["targets"] == []
    assert len(all_bad_res["warnings"]) == 1


async def test_schema_v4_to_v5_migration_raw_asset_class_source_category_and_reset_reclassify(
    tmp_path: Path,
) -> None:
    """PR #24 Comments #3 & #4: v4->v5 migration, Reset-to-Auto for crypto/bond/MMF/source_category, & Auto-Categorize preservation."""
    import sqlite3

    db_path = tmp_path / "v4_to_v5.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA foreign_keys = ON;
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations(version, applied_at) VALUES (4, '2026-12-01T00:00:00Z');
        CREATE TABLE institutions (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, connector_type TEXT NOT NULL,
            country_group TEXT NOT NULL DEFAULT 'GLOBAL', require_vpn_match INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1, sync_cadence_hours INTEGER NOT NULL DEFAULT 24,
            last_synced_at TEXT, last_sync_status TEXT, last_sync_error TEXT,
            consent_expires_at TEXT, portal_url TEXT, config_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY, institution_id TEXT NOT NULL REFERENCES institutions(id) ON DELETE CASCADE,
            external_id TEXT, name TEXT NOT NULL, display_name TEXT, account_type TEXT NOT NULL,
            tax_bucket TEXT NOT NULL DEFAULT 'taxable',
            account_type_locked INTEGER NOT NULL DEFAULT 0,
            institution_locked INTEGER NOT NULL DEFAULT 0,
            origin_institution_id TEXT,
            currency TEXT NOT NULL DEFAULT 'USD',
            balance_local REAL NOT NULL DEFAULT 0.0, balance_as_of TEXT, dedup_group TEXT,
            is_dedup_primary INTEGER NOT NULL DEFAULT 1, include_in_net_worth INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE ingested_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source_type TEXT NOT NULL, external_id TEXT,
            source_url TEXT, folder_id TEXT, filename TEXT NOT NULL, mime_type TEXT,
            file_hash_sha256 TEXT NOT NULL, modified_time TEXT, parser_used TEXT,
            status TEXT NOT NULL, extracted_summary_json TEXT, raw_preview_text TEXT,
            ingested_at TEXT NOT NULL
        );
        CREATE TABLE holdings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            as_of_date TEXT NOT NULL,
            ticker TEXT NOT NULL,
            normalized_ticker TEXT NOT NULL,
            name TEXT,
            asset_category TEXT NOT NULL DEFAULT 'Uncategorized',
            currency TEXT NOT NULL DEFAULT 'USD',
            quantity REAL NOT NULL,
            cost_basis_local REAL NOT NULL DEFAULT 0.0,
            market_price_local REAL NOT NULL DEFAULT 0.0,
            market_value_local REAL NOT NULL DEFAULT 0.0,
            market_value_usd REAL NOT NULL DEFAULT 0.0,
            market_value_eur REAL NOT NULL DEFAULT 0.0,
            expense_ratio_bps REAL,
            dividend_yield_pct REAL,
            geography TEXT,
            sector TEXT,
            source TEXT NOT NULL,
            source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
            UNIQUE(account_id, as_of_date, normalized_ticker)
        );
        CREATE TABLE ticker_categories (
            normalized_ticker TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'user',
            updated_at TEXT NOT NULL
        );
        INSERT INTO institutions(id, name, connector_type) VALUES ('legacy_b', 'Legacy Broker', 'manual');
        INSERT INTO accounts(id, institution_id, name, account_type, tax_bucket)
            VALUES ('legacy_acct', 'legacy_b', 'Legacy Taxable', 'taxable', 'taxable');
        INSERT INTO holdings(account_id, as_of_date, ticker, normalized_ticker, name, asset_category, currency, quantity, market_value_usd, source)
            VALUES ('legacy_acct', '2026-12-01', 'LEGACY_EM', 'LEGACY_EM', 'Legacy EM Fund', 'Emerging Markets', 'USD', 10.0, 1000.0, 'sheets_bootstrap');
        INSERT INTO holdings(account_id, as_of_date, ticker, normalized_ticker, name, asset_category, currency, quantity, market_value_usd, source)
            VALUES ('legacy_acct', '2026-12-01', 'QQQ', 'QQQ', 'Invesco QQQ Trust', 'S&P 500', 'USD', 5.0, 2500.0, 'schwab_api');
        """
    )
    conn.commit()
    conn.close()

    # 1. Opening v4 DB migrates idempotently to v5 adding raw_asset_class & source_category
    repo = LedgerRepository(db_path)
    with repo.connect() as c:
        h_cols = {str(r["name"]) for r in c.execute("PRAGMA table_info(holdings)").fetchall()}
        assert {"raw_asset_class", "source_category"} <= h_cols
        versions = [r["version"] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
        assert versions == [4, 5, 6, 7, 8]
    repo2 = LedgerRepository(db_path)
    assert len(repo2.list_latest_holdings()) == 2

    # 2. Pre-v5 legacy custom non-standard category ("Emerging Markets") survives Auto-Categorize,
    #    while stale standard "S&P 500" on QQQ is fixed to "Tech"
    reclass_legacy = repo.reclassify_unlocked_holdings(account_id="legacy_acct")
    assert reclass_legacy["updated_count"] == 1
    by_legacy = {h["normalized_ticker"]: h["asset_category"] for h in repo.list_latest_holdings()}
    assert by_legacy["LEGACY_EM"] == "Emerging Markets"
    assert by_legacy["QQQ"] == "Tech"

    # 3. Upsert v5 holdings with raw_asset_class & source_category (including COALESCE preservation on conflict)
    for row in (
        {"ticker": "BTC-USD", "norm": "BTC-USD", "name": "Bitcoin", "cat": "Crypto", "raw": "crypto", "src": None},
        {"ticker": "VOO", "norm": "VOO", "name": "Vanguard S&P 500", "cat": "S&P 500", "raw": "etf", "src": None},
        {"ticker": "912828XY9", "norm": "912828XY9", "name": "US NOTE 2029", "cat": "US Fixed Income", "raw": "bond", "src": None},
        {"ticker": "SNVXX", "norm": "SNVXX", "name": "SCHWAB VALUE ADVANTAGE", "cat": "Cash", "raw": "cash", "src": None},
        {"ticker": "TMOAP_XYZ", "norm": "TMOAP_XYZ", "name": "Custom EM Sleeve", "cat": "Emerging Markets", "raw": None, "src": "  Emerging   Markets  "},
    ):
        repo.upsert_holding(
            {
                "account_id": "legacy_acct",
                "as_of_date": "2026-12-01",
                "ticker": row["ticker"],
                "normalized_ticker": row["norm"],
                "name": row["name"],
                "asset_category": row["cat"],
                "raw_asset_class": row["raw"],
                "source_category": row["src"],
                "currency": "USD",
                "quantity": 10.0,
                "market_price_local": 100.0,
                "market_value_local": 1000.0,
                "market_value_usd": 1000.0,
                "market_value_eur": 900.0,
                "source": "test",
            }
        )

    # Conflict upsert omitting raw_asset_class / source_category preserves them via COALESCE
    repo.upsert_holding(
        {
            "account_id": "legacy_acct",
            "as_of_date": "2026-12-01",
            "ticker": "BTC-USD",
            "normalized_ticker": "BTC-USD",
            "name": "Bitcoin",
            "asset_category": "Crypto",
            "currency": "USD",
            "quantity": 10.0,
            "market_price_local": 105.0,
            "market_value_local": 1050.0,
            "market_value_usd": 1050.0,
            "market_value_eur": 950.0,
            "source": "test",
        }
    )
    # MarketDataConnector carry-forward preserves both columns on the new date!
    md_res = await MarketDataConnector(
        benchmarks=[],
        price_fetcher=lambda sym: 560.0 if sym == "VOO" else (1.10 if sym == "EURUSD=X" else None),
        benchmark_fetcher=lambda s: [],
    ).sync({"id": "market_data_global"}, repo)
    assert md_res.status == "ok"
    carried = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert carried["BTC-USD"]["raw_asset_class"] == "CRYPTO"
    assert carried["912828XY9"]["raw_asset_class"] == "BOND"
    assert carried["SNVXX"]["raw_asset_class"] == "CASH"
    assert carried["TMOAP_XYZ"]["source_category"] == "Emerging Markets"

    # 4. PR #24 Comment #4: Override -> Reset-to-Auto restores exact class from raw_asset_class / source_category!
    repo.set_ticker_category("BTC-USD", "Crypto - Core")
    repo.set_ticker_category("VOO", "Crypto")
    repo.set_ticker_category("912828XY9", "Short Duration")
    repo.set_ticker_category("SNVXX", "US Fixed Income")
    repo.set_ticker_category("TMOAP_XYZ", "Tech")

    assert repo.delete_ticker_category("BTC-USD", reclassify=True)["new_category"] == "Crypto"
    assert repo.delete_ticker_category("VOO", reclassify=True)["new_category"] == "S&P 500"
    assert repo.delete_ticker_category("912828XY9", reclassify=True)["new_category"] == "US Fixed Income"
    assert repo.delete_ticker_category("SNVXX", reclassify=True)["new_category"] == "Cash"
    assert repo.delete_ticker_category("TMOAP_XYZ", reclassify=True)["new_category"] == "Emerging Markets"

    after_reset = {h["normalized_ticker"]: h["asset_category"] for h in repo.list_latest_holdings()}
    assert after_reset["BTC-USD"] == "Crypto"
    assert after_reset["VOO"] == "S&P 500"
    assert after_reset["912828XY9"] == "US Fixed Income"
    assert after_reset["SNVXX"] == "Cash"
    assert after_reset["TMOAP_XYZ"] == "Emerging Markets"

    # 5. PR #24 Comment #3 + Loop 1 Blocking #2: import_tmoap_holdings_json persists source_category
    #    and normalizes generic classes ("CASH", "CRYPTO", "OPTIONS", "Fixed Income", "ETF") via infer_asset_category
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    tmoap_path = imports_dir / "tmoap_holdings.json"
    tmoap_path.write_text(
        json.dumps(
            [
                ["Ticker", "Currency", "Investment Category", "Quantity", "Cost Base", "Google Finance Price"],
                ["XYZEM", "USD", "Emerging Markets", "100", "20", "25"],
                ["VOO", "USD", "S&P 500", "10", "400", "550"],
                ["SNVXX", "USD", "Cash  and  Money  Market", "500", "1", "1"],
                ["BTC-USD", "USD", "CRYPTO", "0.1", "50000", "80000"],
                ["AAPL270115C250", "USD", "OPTIONS", "1", "300", "500"],
                ["912828XY9", "USD", "Fixed  Income", "10", "100", "100"],
                ["QQQ", "USD", "ETF", "5", "400", "500"],
                ["SCHD", "USD", "", "3", "70", "80"],
            ]
        ),
        encoding="utf-8",
    )
    boot_res = import_tmoap_holdings_json(repo, tmoap_path, allowed_root=imports_dir)
    assert boot_res["holdings_imported"] == 8
    tmoap_rows = {
        h["normalized_ticker"]: h
        for h in repo.list_latest_holdings()
        if h["account_id"] == "bootstrap_portfolio"
    }
    assert tmoap_rows["XYZEM"]["source_category"] == "Emerging Markets"
    assert tmoap_rows["VOO"]["source_category"] == "S&P 500"
    assert tmoap_rows["SNVXX"]["asset_category"] == "Cash"
    assert tmoap_rows["SNVXX"]["raw_asset_class"] == "CASH AND MONEY MARKET"
    assert tmoap_rows["SNVXX"]["source_category"] is None
    assert tmoap_rows["BTC-USD"]["asset_category"] == "Crypto"
    assert tmoap_rows["BTC-USD"]["raw_asset_class"] == "CRYPTO"
    assert tmoap_rows["AAPL270115C250"]["asset_category"] == "Options"
    assert tmoap_rows["AAPL270115C250"]["raw_asset_class"] == "OPTIONS"
    assert tmoap_rows["912828XY9"]["asset_category"] == "US Fixed Income"
    assert tmoap_rows["912828XY9"]["raw_asset_class"] == "FIXED INCOME"
    assert tmoap_rows["QQQ"]["asset_category"] == "Tech"
    assert tmoap_rows["QQQ"]["raw_asset_class"] == "ETF"
    # Blank Investment Category cell still infers from the ticker (never stuck at Uncategorized)
    assert tmoap_rows["SCHD"]["asset_category"] == "US Equity"
    assert tmoap_rows["SCHD"]["source_category"] is None

    reclass_tmoap = repo.reclassify_unlocked_holdings(account_id="bootstrap_portfolio")
    assert reclass_tmoap["updated_count"] == 0
    repo.set_ticker_category("XYZEM", "Tech")
    assert repo.delete_ticker_category("XYZEM", reclassify=True)["new_category"] == "Emerging Markets"

    # 6. Loop 1 Should-Fix #2 & #4: post-v5 unlocked broker row (raw_asset_class set, source_category None)
    #    reclassifies out of stale custom override after delete_ticker_category(reclassify=False),
    #    and delete_ticker_category with no active holding preserves foreign suffixes (.ST, .TO, .T)
    repo.set_ticker_category("VOO", "My Custom Core")
    repo.delete_ticker_category("VOO", reclassify=False)
    reclass_post_v5 = repo.reclassify_unlocked_holdings(account_id="legacy_acct")
    assert reclass_post_v5["updated_count"] == 1
    voo_reclassified = next(
        h for h in repo.list_latest_holdings() if h["account_id"] == "legacy_acct" and h["normalized_ticker"] == "VOO"
    )
    assert voo_reclassified["asset_category"] == "S&P 500"

    repo.set_ticker_category("VOLV.ST", "Nordic Sleeve")
    repo.set_ticker_category("RY.TO", "Canada Sleeve")
    assert repo.delete_ticker_category("VOLV.ST", reclassify=True)["new_category"] == "European Equity"
    assert repo.delete_ticker_category("RY.TO", reclassify=True)["new_category"] == "International Equity"

    # Loop 2 Nit #1: upsert_holding rejects control characters in raw_asset_class before whitespace folding
    latest_boot_dt = tmoap_rows["VOO"]["as_of_date"]
    repo.upsert_holding(
        {
            "account_id": "bootstrap_portfolio",
            "as_of_date": latest_boot_dt,
            "ticker": "CTRLCHK",
            "normalized_ticker": "CTRLCHK",
            "asset_category": "US Equity",
            "raw_asset_class": "Fixed\tIncome",
            "currency": "USD",
            "quantity": 1.0,
            "market_value_usd": 100.0,
            "source": "test",
        }
    )
    ctrl_row = next(
        h for h in repo.list_latest_holdings() if h["account_id"] == "bootstrap_portfolio" and h["normalized_ticker"] == "CTRLCHK"
    )
    assert ctrl_row["raw_asset_class"] is None


def test_schema_v7_to_v8_migration_adds_retirement_usd_idempotently(tmp_path: Path) -> None:
    """Opening a v7 database lacking net_worth_snapshots.retirement_usd inspects, migrates to v8, and stays idempotent."""
    import sqlite3

    from financial_planner.db.migrations import (
        SCHEMA_PATH,
        inspect_sqlite_database,
        run_schema_migrations,
    )

    db_path = tmp_path / "v7_legacy.db"
    v8_ddl = SCHEMA_PATH.read_text(encoding="utf-8")
    v7_ddl = v8_ddl.replace("    retirement_usd REAL NOT NULL DEFAULT 0.0,\n", "")
    assert "retirement_usd" not in v7_ddl

    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(v7_ddl)
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (7, '2026-12-01T00:00:00Z')")
        conn.execute(
            """
            INSERT INTO net_worth_snapshots (
                as_of_date, fx_usd_per_eur, brokers_usd, cash_usd,
                primary_residence_net_usd, rental_real_estate_net_usd,
                total_debt_usd, total_usd, total_eur, source
            ) VALUES ('2026-12-01', 1.14, 500000.0, 25000.0, 0.0, 0.0, 0.0, 525000.0, 460526.32, 'computed')
            """
        )
        conn.commit()
    finally:
        conn.close()

    # 1. Read-only inspection detects v7 and reports pending v7 -> v8 column migration
    info = inspect_sqlite_database(db_path)
    assert info["compatible"] is True
    assert info["detected_schema_version"] == 7
    assert info["migration_required"] is True
    assert "v7 -> v8: Add net_worth_snapshots.retirement_usd column" in info["pending_migrations"]

    # 2. Opening LedgerRepository upgrades v7 -> v8, preserving existing brokers_usd with retirement_usd = 0.0
    repo = LedgerRepository(db_path)
    snaps = repo.list_net_worth_snapshots()
    assert len(snaps) == 1
    assert snaps[0]["brokers_usd"] == pytest.approx(500000.0)
    assert snaps[0]["retirement_usd"] == pytest.approx(0.0)

    info_after = inspect_sqlite_database(db_path)
    assert info_after["detected_schema_version"] == 8
    assert info_after["migration_required"] is False
    assert info_after["pending_migrations"] == []

    # 3. Re-running migration is strictly idempotent
    with sqlite3.connect(db_path) as c2:
        res2 = run_schema_migrations(c2, now_iso="2026-12-12T00:00:00Z")
        assert res2["applied_steps"] == []
        assert res2["to_version"] == 8


def test_demo_seed_all_features_have_non_empty_data(tmp_path: Path) -> None:
    """Every Financial Planner engine and UI feature produces non-empty, valid demo data in Demo Mode."""
    from financial_planner.engines.accounts import compute_accounts_overview
    from financial_planner.engines.accumulation import simulate_working_years_plan
    from financial_planner.engines.analyst import analyze_portfolio_performance
    from financial_planner.engines.drawdown import simulate_retirement_drawdown
    from financial_planner.engines.net_worth import compute_net_worth_summary
    from financial_planner.engines.real_estate import get_real_estate_summary
    from financial_planner.engines.rebalancer import compute_rebalancing_plan
    from financial_planner.engines.spending import analyze_spending
    from financial_planner.engines.tax_planner import analyze_tax_loss_harvesting, simulate_tax_plan
    from financial_planner.runtime import AppRuntime

    rt = AppRuntime(data_dir=tmp_path, demo=True)
    assert rt.demo is True

    # 1. Overview / Net Worth
    nw = compute_net_worth_summary(rt.repo, currency="USD")
    assert nw["totals"]["total_usd"] > 1_000_000.0
    assert nw["totals"]["investable_usd"] > 1_000_000.0
    assert len(nw["history"]) >= 24
    assert nw["fx_warnings"] == []

    # 2. Accounts
    acct = compute_accounts_overview(rt.repo, currency="USD", include_holdings=True, include_zero_balance=True)
    assert len(acct["broker_institutions"]) >= 3
    assert len(acct["retirement_institutions"]) >= 3
    assert len(acct["bank_institutions"]) >= 3
    assert acct["totals"]["dedup_excluded_count"] >= 1

    # 3. Allocation / Rebalancing
    rebal = compute_rebalancing_plan(rt.repo, contribution_usd=5000.0, mode="cash_only")
    assert len(rebal["categories"]) >= 6
    assert len(rebal["drift_alerts"]) >= 1
    assert len(rebal["concentration_alerts"]) >= 1

    # 4. Analyst
    for tf in ("1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"):
        an = analyze_portfolio_performance(
            rt.repo,
            timeframe=tf,
            benchmarks=["^GSPC", "^NDX", "VT", "VGK", "AGG"],
            currency="USD",
        )
        assert an["data_points"] >= 2
        assert len(an["benchmarks"]) == 5
    an_5y = analyze_portfolio_performance(rt.repo, timeframe="5Y", benchmarks=["^GSPC", "^NDX"], currency="USD")
    assert an_5y["metrics"]["sharpe_ratio"] is not None
    assert an_5y["metrics"]["max_drawdown_pct"] < 0.0
    assert an_5y["xray"]["holdings_count"] >= 10

    # 5. Tax & TLH (incl. parsed 1099-DIV & 1098 ingested tax forms)
    tlh = analyze_tax_loss_harvesting(rt.repo, rt.profile)
    assert len(tlh["opportunities"]) >= 2
    assert any(o.get("wash_sale_risk") for o in tlh["opportunities"])
    tp = simulate_tax_plan(rt.repo, rt.profile, roth_conversion_usd=25000.0, gain_harvest_target_usd=15000.0)
    assert len(tp["gain_harvest_candidates"]) >= 1
    assert len(tp["asset_location_audit"]) >= 14
    assert len(tp["cross_border_watchpoints"]) >= 1
    tax_form_types = {f["form_type"] for f in tp["ytd_summary"]["ingested_tax_forms"]}
    assert {"1099-DIV", "1098"} <= tax_form_types

    # 6. Spending (6 months history, rental cashflow exclusion, pending toggle, recurring, uncategorized, FX pair)
    sp = analyze_spending(rt.repo, currency="USD", include_pending=False)
    sp_pending = analyze_spending(rt.repo, currency="USD", include_pending=True)
    assert sp["summary"]["total_spend_usd"] > 0.0
    assert sp["summary"]["total_income_usd"] > 0.0
    assert len(sp["monthly_trend"]) >= 6
    assert sp["summary"]["internal_transfers_excluded_count"] >= 2
    assert sp["summary"]["rental_cashflow_excluded_count"] == 6
    assert sp["summary"]["rental_income_excluded_usd"] > 0.0
    assert sp["summary"]["rental_expenses_excluded_usd"] > 0.0
    assert len(sp["recurring_charges"]) >= 3
    assert sp["uncategorized_summary"]["tx_count"] >= 1
    assert sp_pending["summary"]["total_spend_usd"] > sp["summary"]["total_spend_usd"]

    # 7. Real Estate (primary residence excluded from NOI, managed rental w/ reconciled bank_reconciliation, self-managed rental)
    re_sum = get_real_estate_summary(rt.repo, currency="USD", period="TTM")
    assert len(re_sum["primary_residences"]) == 1
    assert len(re_sum["rentals"]) == 2
    assert len(re_sum["portals"]) == 3
    us_rental = next(r for r in re_sum["rentals"] if r["id"] == "demo_us_rental_1")
    assert us_rental["cashflow_basis"] == "observed_statements"
    assert us_rental["bank_reconciliation"] is not None
    assert us_rental["bank_reconciliation"]["reconciled"] is True
    assert us_rental["bank_reconciliation"]["bank_rent_inflows_usd"] == pytest.approx(1383.0 + 1418.0 + 1348.0)
    assert us_rental["bank_reconciliation"]["bank_expense_outflows_usd"] == pytest.approx(3.0 * 1080.0)
    assert us_rental["bank_reconciliation"]["draw_variance_usd"] == pytest.approx(0.0)
    assert us_rental["bank_reconciliation"]["outflow_variance_usd"] == pytest.approx(0.0)
    assert all(
        float(cf["debt_service"]) == 0.0
        for cf in rt.repo.list_all_property_cashflows()
        if cf["property_id"] == "demo_us_rental_1"
    )
    assert all(float(s["owner_draw"]) == pytest.approx(float(s["noi"])) for s in us_rental["recent_statements"])

    # 8. Planning: Working Years Accumulation
    acc = simulate_working_years_plan(rt.repo, rt.profile, monthly_surplus_usd=3500.0, extra_mortgage_usd=500.0)
    assert acc["summary"]["current_investable_usd"] > 1_000_000.0
    assert len(acc["waterfall"]) >= 4
    assert len(acc["diversification_schedule"]) >= 1
    assert len(acc["trajectory"]) >= 10

    # 9. Planning: Retirement Drawdown (all 3 strategies, SWR guide, mortgage payoffs, stress tests, bridge)
    for strat in ("fixed_real", "guardrails", "vpw"):
        dd = simulate_retirement_drawdown(rt.repo, rt.profile, strategy=strat, runs=400, seed=42)
        assert dd["summary"]["starting_portfolio_at_retirement_usd"] > 1_000_000.0
        assert dd["summary"]["success_probability_pct"] >= 90.0
        assert len(dd["summary"]["mortgage_payoff_events"]) == 3
        assert len(dd["historical_stress"]) == 4
        assert len(dd["trajectories"]) >= 30
        assert len(dd["cashflow_bridge"]) >= 30
        assert dd["warnings"] == []
        if strat in ("fixed_real", "guardrails"):
            assert len(dd["safe_withdrawal_guide"]["tiers"]) == 3
            assert all(t["achievable"] is True for t in dd["safe_withdrawal_guide"]["tiers"])


