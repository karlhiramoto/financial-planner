"""Tests for SQLite repository, private profile.yaml, and secret store."""

from __future__ import annotations

import json
import threading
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


def test_demo_seed_populates_expected_entities(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "demo.db")
    profile = load_profile(tmp_path)
    counts = seed_demo_data(repo, profile)
    assert counts["institutions"] == 6
    assert counts["holdings"] == 14
    assert counts["properties"] == 3
    assert len(repo.list_latest_holdings(primary_only=True)) == 14
    assert len(repo.list_properties_with_mortgages()) == 3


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
        assert versions == [1, 2, 3]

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
        assert versions == [3]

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
