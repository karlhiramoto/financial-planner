"""Comprehensive offline tests for database/config export, import, legacy migrations, encryption & checklist."""

from __future__ import annotations

import base64
import json
import sqlite3
import warnings
import zipfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from financial_planner.backup import (
    ALLOWED_SCRYPT_N,
    BACKUP_FORMAT,
    BACKUP_FORMAT_VERSION,
    BACKUP_LABEL_RE,
    ENCRYPTED_CREDS_FORMAT,
    ENCRYPTED_CREDS_VERSION,
    ENTRY_MAX_BYTES,
    MAX_LISTED_BACKUPS,
    MAX_PRE_IMPORT_BACKUPS,
    MAX_UPLOAD_ARCHIVE_BYTES,
    build_credential_setup_checklist,
    decrypt_credentials_envelope,
    encrypt_credentials_envelope,
    list_available_backups,
    sanitize_backup_label,
)
from financial_planner.db.migrations import CURRENT_SCHEMA_VERSION, UnsupportedSchemaVersionError, inspect_sqlite_database
from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import DEMO_SEED_VERSION
from financial_planner.main import SERVER_API_VERSION, create_server
from financial_planner.secrets import MemorySecretStore


def _build_legacy_v1_db(db_path: Path) -> None:
    """Create an authentic schema v1 SQLite DB (missing category_locked, v3 account cols, ticker_categories, v5 holding cols)."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2026-01-01T00:00:00Z');
        CREATE TABLE institutions (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            connector_type TEXT NOT NULL,
            country_group TEXT NOT NULL DEFAULT 'GLOBAL',
            require_vpn_match INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1,
            sync_cadence_hours INTEGER NOT NULL DEFAULT 24,
            last_synced_at TEXT,
            last_sync_status TEXT,
            last_sync_error TEXT,
            consent_expires_at TEXT,
            portal_url TEXT,
            config_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            institution_id TEXT NOT NULL REFERENCES institutions(id) ON DELETE CASCADE,
            external_id TEXT,
            name TEXT NOT NULL,
            account_type TEXT NOT NULL,
            tax_bucket TEXT NOT NULL DEFAULT 'taxable',
            currency TEXT NOT NULL DEFAULT 'USD',
            balance_local REAL NOT NULL DEFAULT 0.0,
            balance_as_of TEXT,
            dedup_group TEXT,
            is_dedup_primary INTEGER NOT NULL DEFAULT 1,
            include_in_net_worth INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1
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
            source_document_id INTEGER,
            UNIQUE(account_id, as_of_date, normalized_ticker)
        );
        CREATE TABLE transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            external_tx_id TEXT,
            booking_date TEXT NOT NULL,
            amount_local REAL NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD',
            amount_usd REAL,
            amount_eur REAL,
            merchant TEXT,
            description TEXT,
            category TEXT NOT NULL DEFAULT 'Uncategorized',
            tx_type TEXT NOT NULL DEFAULT 'spend',
            is_internal_transfer INTEGER NOT NULL DEFAULT 0,
            transfer_pair_tx_id INTEGER,
            is_recurring INTEGER NOT NULL DEFAULT 0,
            property_id TEXT,
            source TEXT NOT NULL,
            source_document_id INTEGER,
            UNIQUE(account_id, external_tx_id)
        );
        CREATE TABLE allocation_targets (
            category TEXT PRIMARY KEY,
            target_pct REAL NOT NULL,
            drift_band_abs_pct REAL NOT NULL DEFAULT 2.0,
            drift_band_rel_pct REAL NOT NULL DEFAULT 20.0,
            preferred_ticker TEXT
        );
        INSERT INTO institutions(id, name, connector_type, country_group, config_json)
        VALUES ('legacy_eb', 'Legacy EU Bank', 'enable_banking', 'ES',
                '{"aspsp_name":"Openbank","aspsp_country":"ES","session_id":"legacy-secret-sess"}');
        INSERT INTO institutions(id, name, connector_type, country_group, config_json)
        VALUES ('legacy_ibkr', 'Legacy IBKR', 'ibkr_flex', 'US', '{"query_id":"999111"}');
        INSERT INTO accounts(id, institution_id, name, account_type, tax_bucket, currency, balance_local)
        VALUES ('v1_chk', 'legacy_eb', 'EU Checking', 'checking', 'cash', 'EUR', 2500.0);
        INSERT INTO accounts(id, institution_id, name, account_type, tax_bucket, currency, balance_local)
        VALUES ('v1_brk', 'legacy_ibkr', 'IBKR Taxable', 'taxable', 'taxable', 'USD', 1500.0);
        INSERT INTO holdings(account_id, as_of_date, ticker, normalized_ticker, name, asset_category, currency, quantity, market_price_local, market_value_local, market_value_usd, market_value_eur, source)
        VALUES ('v1_brk', '2026-01-01', 'VOO', 'VOO', 'Vanguard S&P 500', 'S&P 500', 'USD', 10.0, 500.0, 5000.0, 5000.0, 4500.0, 'ibkr_flex');
        INSERT INTO transactions(account_id, external_tx_id, booking_date, amount_local, currency, merchant, category, source)
        VALUES ('v1_chk', 'tx-v1-1', '2026-01-02', -42.50, 'EUR', 'Mercadona', 'Groceries', 'enable_banking');
        INSERT INTO allocation_targets(category, target_pct, drift_band_abs_pct, drift_band_rel_pct, preferred_ticker)
        VALUES ('S&P 500', 100.0, 2.0, 20.0, 'VOO');
        """
    )
    conn.commit()
    conn.close()


async def test_full_export_and_import_roundtrip_across_machines_and_plaid_system_keys(tmp_path: Path) -> None:
    src_dir = tmp_path / "machine_a"
    dst_dir = tmp_path / "machine_b"
    src_secrets = MemorySecretStore()
    dst_secrets = MemorySecretStore()

    src_mcp, src_rt = create_server(data_dir=src_dir, demo=False, secret_store=src_secrets)

    # Seed realistic live connections including Plaid system-managed cursor/item_id, IBKR Flex, Enable Banking & Drive folder
    src_rt.live_repo.upsert_institution(
        {
            "id": "chase_us",
            "name": "Chase US",
            "connector_type": "plaid",
            "country_group": "US",
            "require_vpn_match": True,
            "config_json": json.dumps(
                {
                    "environment": "production",
                    "country_codes": ["US"],
                    "plaid_item_id": "item-abc-123",
                    "plaid_institution_name": "Chase",
                    "transactions_cursor": "cursor-xyz-999",
                }
            ),
        }
    )
    src_rt.live_repo.upsert_institution(
        {
            "id": "ibkr_main",
            "name": "IBKR Main",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "require_vpn_match": True,
            "config_json": json.dumps({"query_id": "123456"}),
        }
    )
    src_rt.live_repo.upsert_account(
        {
            "id": "chase_us:chk1",
            "institution_id": "chase_us",
            "name": "Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 8500.0,
        }
    )
    src_rt.live_repo.update_account_metadata("chase_us:chk1", display_name="Household Checking")
    await src_mcp.call_tool("app_add_gdrive_folder", {"folder_url_or_id": "1TESTDRIVEFOLDER999", "label": "Statements"})

    # Store secrets on Machine A (must NOT appear in secret-free export!)
    src_secrets.set_secret("plaid", "client_id", "abcdef1234567890abcdef12")
    src_secrets.set_secret("plaid", "secret", "0123456789abcdef0123456789abcd")
    src_secrets.set_secret("chase_us", "access_token", "access-sandbox-11111111-2222-3333-4444-555555555555")
    src_secrets.set_secret("ibkr_main", "token", "super-secret-ibkr-flex-token")

    # 1. Export via model-facing chat tool (strictly secret-free)
    exp_res = (await src_mcp.call_tool("export_database_backup", {"scope": "full", "label": "migrate_pc"})).structured_content
    assert exp_res["status"] == "exported"
    assert exp_res["contains_secrets"] is False
    assert exp_res["has_encrypted_credentials"] is False
    assert exp_res["schema_version"] == CURRENT_SCHEMA_VERSION
    backup_file = Path(exp_res["backup_path"])
    assert backup_file.is_file()
    assert "migrate_pc" in backup_file.name

    # Verify zero secret values appear anywhere in the exported zip
    raw_zip_bytes = backup_file.read_bytes()
    assert b"super-secret-ibkr-flex-token" not in raw_zip_bytes
    assert b"0123456789abcdef0123456789abcd" not in raw_zip_bytes

    # 2. Copy archive onto Machine B (`backups/`) and inspect before importing
    dst_mcp, dst_rt = create_server(data_dir=dst_dir, demo=False, secret_store=dst_secrets)
    # Seed an existing account on Machine B to confirm pre-import safety backup captures it!
    dst_rt.live_repo.upsert_institution({"id": "old_b", "name": "Old B", "connector_type": "manual", "country_group": "US"})
    dst_rt.live_repo.upsert_account(
        {"id": "old_b_acct", "institution_id": "old_b", "name": "Old B Acct", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 50.0}
    )

    dst_archive = dst_rt.backups_dir / backup_file.name
    dst_archive.write_bytes(raw_zip_bytes)

    listed = (await dst_mcp.call_tool("inspect_database_backup", {})).structured_content
    assert listed["status"] == "listed"
    assert any(b["filename"] == backup_file.name for b in listed["backups"])

    inspected = (await dst_mcp.call_tool("inspect_database_backup", {"backup_path": backup_file.name})).structured_content
    assert inspected["compatible"] is True
    assert inspected["migration_required"] is False
    assert inspected["summary"]["accounts"] == 1
    assert inspected["summary"]["gdrive_folders"] == 1
    # Machine B has zero keyring secrets -> checklist MUST flag Plaid & IBKR keys missing and note was_configured_on_source
    by_key = {item["key_id"]: item for item in inspected["credential_setup_checklist"]}
    assert by_key["ibkr_main:token"]["status"] == "missing"
    assert by_key["ibkr_main:token"]["was_configured_on_source"] is True
    assert by_key["plaid:client_id"]["status"] == "missing"
    assert by_key["plaid:secret"]["status"] == "missing"
    assert by_key["chase_us:access_token"]["status"] == "missing"
    assert by_key["antigravity_gdrive_plugin:signin"]["status"] == "info"
    assert by_key["gdrive_oauth:token_json"]["status"] == "optional"

    # 3. Chat import without confirm_replace=True MUST return confirmation_required without modifying Machine B
    dry_res = (
        await dst_mcp.call_tool("import_database_backup", {"backup_path": backup_file.name, "import_mode": "full", "confirm_replace": False})
    ).structured_content
    assert dry_res["status"] == "confirmation_required"
    assert dst_rt.live_repo.get_account("old_b_acct") is not None

    # 4. Confirm full restore -> swaps DB & profile, preserves Plaid system keys + display_name, saves pre-import safety backup
    imp_res = (
        await dst_mcp.call_tool("import_database_backup", {"backup_path": backup_file.name, "import_mode": "full", "confirm_replace": True})
    ).structured_content
    assert imp_res["status"] == "imported"
    assert imp_res["pre_import_backup_path"] is not None
    safety_zip = Path(imp_res["pre_import_backup_path"])
    assert safety_zip.is_file() and safety_zip.name.startswith("pre-import-")

    restored_acct = dst_rt.live_repo.get_account("chase_us:chk1")
    assert restored_acct is not None
    assert restored_acct["display_name"] == "Household Checking"
    restored_chase = dst_rt.live_repo.get_institution("chase_us")
    assert restored_chase is not None
    assert restored_chase["config"]["transactions_cursor"] == "cursor-xyz-999"
    assert restored_chase["config"]["plaid_item_id"] == "item-abc-123"
    assert [f.folder_id for f in dst_rt.live_profile.gdrive_folders] == ["1TESTDRIVEFOLDER999"]
    assert dst_rt.live_repo.get_account("old_b_acct") is None

    # Pre-import safety backup can roll Machine B right back to old_b_acct!
    rb_res = (
        await dst_mcp.call_tool("import_database_backup", {"backup_path": safety_zip.name, "import_mode": "full", "confirm_replace": True})
    ).structured_content
    assert rb_res["status"] == "imported"
    assert dst_rt.live_repo.get_account("old_b_acct") is not None


async def test_connections_only_export_and_merge_strips_cursors_and_isolates_conflicts(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_mcp, src_rt = create_server(data_dir=src_dir, demo=False, secret_store=MemorySecretStore())
    dst_mcp, dst_rt = create_server(data_dir=dst_dir, demo=False, secret_store=MemorySecretStore())

    src_rt.live_repo.upsert_institution(
        {
            "id": "chase_us",
            "name": "Chase Plaid",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps(
                {
                    "environment": "production",
                    "plaid_item_id": "item-src",
                    "transactions_cursor": "cursor-src",
                    "plaid_institution_name": "Chase",
                }
            ),
        }
    )
    src_rt.live_repo.upsert_institution(
        {
            "id": "conflict_slug",
            "name": "Conflict Source",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "config_json": json.dumps({"query_id": "111"}),
        }
    )
    await src_mcp.call_tool("app_add_gdrive_folder", {"folder_url_or_id": "1SRCFOLDER123456", "label": "Src Docs"})

    # Export connections_config only (must have zero ledger.db in zip and strip Plaid cursor/item_id)
    exp = (await src_mcp.call_tool("export_database_backup", {"scope": "connections_config"})).structured_content
    zip_path = Path(exp["backup_path"])
    with zipfile.ZipFile(zip_path, "r") as zf:
        assert "ledger.db" not in zf.namelist()
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    chase_manifest = next(i for i in manifest["connections_config"]["institutions"] if i["id"] == "chase_us")
    assert "transactions_cursor" not in chase_manifest["config"]
    assert "plaid_item_id" not in chase_manifest["config"]
    assert chase_manifest["config"]["plaid_institution_name"] == "Chase"

    # Destination already has a local manual account + a conflicting connector_type under 'conflict_slug'
    dst_rt.live_repo.upsert_institution({"id": "local_only", "name": "Local Bank", "connector_type": "manual", "country_group": "US"})
    dst_rt.live_repo.upsert_account(
        {"id": "local_acct", "institution_id": "local_only", "name": "Local Savings", "account_type": "savings", "tax_bucket": "cash", "currency": "USD", "balance_local": 9999.0}
    )
    dst_rt.live_repo.upsert_institution({"id": "conflict_slug", "name": "Conflict Local", "connector_type": "manual", "country_group": "US"})
    await dst_mcp.call_tool("app_add_gdrive_folder", {"folder_url_or_id": "1DSTFOLDER123456", "label": "Dst Docs"})

    dst_copy = dst_rt.backups_dir / zip_path.name
    dst_copy.write_bytes(zip_path.read_bytes())

    # Full restore of a connections_config archive MUST be rejected
    with pytest.raises(Exception, match="connections_config"):
        await dst_mcp.call_tool("import_database_backup", {"backup_path": dst_copy.name, "import_mode": "full", "confirm_replace": True})

    # Connections-only merge preserves local_acct, adds chase_us (without cursor), skips conflict_slug, merges Drive folders
    merged = (
        await dst_mcp.call_tool("import_database_backup", {"backup_path": dst_copy.name, "import_mode": "connections_only"})
    ).structured_content
    assert merged["status"] == "imported"
    assert dst_rt.live_repo.get_account("local_acct")["balance_local"] == pytest.approx(9999.0)
    assert dst_rt.live_repo.get_institution("chase_us") is not None
    assert "transactions_cursor" not in dst_rt.live_repo.get_institution("chase_us")["config"]
    assert dst_rt.live_repo.get_institution("conflict_slug")["connector_type"] == "manual"
    assert len(merged["conflicts"]) == 1 and "conflict_slug" in merged["conflicts"][0]
    assert {f.folder_id for f in dst_rt.live_profile.gdrive_folders} == {"1DSTFOLDER123456", "1SRCFOLDER123456"}


async def test_legacy_v1_raw_db_import_auto_upgrades_to_v6_and_future_v7_is_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "target"
    mcp, rt = create_server(data_dir=data_dir, demo=False, secret_store=MemorySecretStore())

    v1_path = rt.backups_dir / "old_v1_ledger.db"
    _build_legacy_v1_db(v1_path)

    # Inspect raw v1 DB -> lists exact v1->v6 pending migrations and flags legacy session_id
    insp = (await mcp.call_tool("inspect_database_backup", {"backup_path": v1_path.name})).structured_content
    assert insp["source_kind"] == "raw_sqlite"
    assert insp["compatible"] is True
    assert insp["detected_schema_version"] == 1
    assert insp["current_schema_version"] == CURRENT_SCHEMA_VERSION
    assert insp["migration_required"] is True
    assert any("category_locked" in s for s in insp["pending_migrations"])
    assert any("display_name" in s for s in insp["pending_migrations"])
    assert any("ticker_categories" in s for s in insp["pending_migrations"])
    assert any("raw_asset_class" in s for s in insp["pending_migrations"])
    assert any("property_portals" in s for s in insp["pending_migrations"])
    assert any("legacy Enable Banking session_id" in w for w in insp["warnings"])

    # Import raw v1 DB -> upgrades cleanly to v6, strips legacy session_id, preserves data & syncs allocation_targets
    imp = (
        await mcp.call_tool("import_database_backup", {"backup_path": v1_path.name, "import_mode": "full", "confirm_replace": True})
    ).structured_content
    assert imp["status"] == "imported"
    assert imp["from_schema_version"] == 1
    assert imp["to_schema_version"] == CURRENT_SCHEMA_VERSION
    assert imp["legacy_sessions_scrubbed"] == 1
    assert rt.live_repo.get_account("v1_chk") is not None
    eb_inst = rt.live_repo.get_institution("legacy_eb")
    assert eb_inst is not None and "session_id" not in eb_inst["config"]
    assert [t.category for t in rt.live_profile.allocation_targets] == ["S&P 500"]

    # Verify schema_migrations reached CURRENT_SCHEMA_VERSION (6) and v5 + v6 columns/tables exist
    with rt.live_repo.connect() as conn:
        vers = [int(r["version"]) for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
        assert CURRENT_SCHEMA_VERSION in vers
        h_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(holdings)").fetchall()}
        assert {"raw_asset_class", "source_category"} <= h_cols
        p_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(properties)").fetchall()}
        assert {"pm_portal_id", "hoa_portal_id", "statement_match_aliases_json"} <= p_cols
        m_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(mortgages)").fetchall()}
        assert {"portal_id", "loan_suffix", "escrow_balance", "active"} <= m_cols

    # Future v7 DB MUST be flagged needs_app_upgrade=True on inspect and rejected before mutating live data!
    v7_path = rt.backups_dir / "future_v7.db"
    rt.live_repo.snapshot_to_file(v7_path)
    c7 = sqlite3.connect(str(v7_path))
    c7.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?, '2027-01-01T00:00:00Z')", (CURRENT_SCHEMA_VERSION + 1,))
    c7.commit()
    c7.close()

    insp_v7 = (await mcp.call_tool("inspect_database_backup", {"backup_path": v7_path.name})).structured_content
    assert insp_v7["needs_app_upgrade"] is True
    assert insp_v7["compatible"] is False
    assert insp_v7["can_full_restore"] is False

    with pytest.raises(Exception, match=rf"schema v{CURRENT_SCHEMA_VERSION + 1}.*newer"):
        await mcp.call_tool("import_database_backup", {"backup_path": v7_path.name, "import_mode": "full", "confirm_replace": True})
    # Direct LedgerRepository open on v7 MUST also raise UnsupportedSchemaVersionError before mutating
    with pytest.raises(UnsupportedSchemaVersionError):
        LedgerRepository(v7_path)
    # Live DB untouched after rejected v7 import
    assert rt.live_repo.get_account("v1_chk") is not None

    # Future v7 connections_config ZIP MUST also be rejected on BOTH inspect and connections_only import!
    cfg_exp = (await mcp.call_tool("export_database_backup", {"scope": "connections_config"})).structured_content
    v7_cfg_zip = rt.backups_dir / "future_v7_connections.zip"
    with zipfile.ZipFile(cfg_exp["backup_path"], "r") as zsrc, zipfile.ZipFile(v7_cfg_zip, "w") as zdst:
        for name in zsrc.namelist():
            data = zsrc.read(name)
            if name == "manifest.json":
                m = json.loads(data.decode("utf-8"))
                m["schema_version"] = CURRENT_SCHEMA_VERSION + 1
                data = json.dumps(m).encode("utf-8")
            zdst.writestr(name, data)
    insp_v7_cfg = (await mcp.call_tool("inspect_database_backup", {"backup_path": v7_cfg_zip.name})).structured_content
    assert insp_v7_cfg["needs_app_upgrade"] is True
    assert insp_v7_cfg["compatible"] is False
    assert insp_v7_cfg["can_connections_only"] is False
    with pytest.raises(Exception, match=rf"schema v{CURRENT_SCHEMA_VERSION + 1}.*newer"):
        await mcp.call_tool("import_database_backup", {"backup_path": v7_cfg_zip.name, "import_mode": "connections_only"})


async def test_encrypted_keyring_bundle_ui_only_roundtrip_and_security_guards(tmp_path: Path) -> None:
    src_dir = tmp_path / "enc_src"
    dst_dir = tmp_path / "enc_dst"
    src_secrets = MemorySecretStore()
    dst_secrets = MemorySecretStore()

    src_mcp, src_rt = create_server(data_dir=src_dir, demo=False, secret_store=src_secrets)
    src_rt.live_repo.upsert_institution(
        {"id": "openbank_es", "name": "Openbank", "connector_type": "enable_banking", "country_group": "ES", "config_json": json.dumps({"aspsp_name": "Openbank", "aspsp_country": "ES"})}
    )
    src_rt.live_repo.upsert_institution(
        {"id": "rh_us", "name": "Robinhood", "connector_type": "robinhood_mcp", "country_group": "US"}
    )

    # Empty keyring guard when include_encrypted_credentials=True MUST raise ValueError
    with pytest.raises(Exception, match="No stored credentials"):
        await src_mcp.call_tool(
            "app_export_backup",
            {"scope": "full", "include_encrypted_credentials": True, "passphrase": "correct-horse-battery-staple"},
        )

    # Store realistic secrets including multi-KB synthetic PEM & Robinhood client_id
    synthetic_pem = "-----BEGIN TEST BLOCK-----\n" + ("A" * 64 + "\n") * 45 + "-----END TEST BLOCK-----"
    src_secrets.set_secret("enable_banking", "app_id", "11111111-2222-3333-4444-555555555555")
    src_secrets.set_secret("enable_banking", "private_key_pem", synthetic_pem)
    src_secrets.set_secret("openbank_es", "session_id", "eb-sess-001")
    src_secrets.set_secret("rh_us", "oauth_token_json", '{"access_token":"rh-tok","refresh_token":"rh-ref"}')
    src_secrets.set_secret("rh_us", "client_id", "rh-dcr-client-42")

    passphrase = "correct-horse-battery-staple"
    exp = (
        await src_mcp.call_tool(
            "app_export_backup",
            {"scope": "full", "include_encrypted_credentials": True, "passphrase": passphrase},
        )
    ).structured_content
    assert exp["has_encrypted_credentials"] is True
    assert exp["encrypted_credentials_count"] == 5
    assert "enable_banking:private_key_pem" in exp["encrypted_credential_keys"]
    assert "rh_us:client_id" in exp["encrypted_credential_keys"]

    zip_bytes = Path(exp["backup_path"]).read_bytes()
    # Neither plaintext secrets nor passphrase may appear anywhere inside the zip
    assert b"eb-sess-001" not in zip_bytes
    assert b"rh-dcr-client-42" not in zip_bytes
    assert passphrase.encode("utf-8") not in zip_bytes

    # Machine B: pre-set one existing key to test overwrite_existing_credentials=False vs True
    dst_mcp, dst_rt = create_server(data_dir=dst_dir, demo=False, secret_store=dst_secrets)
    dst_secrets.set_secret("enable_banking", "app_id", "99999999-8888-7777-6666-555555555555")
    b64_archive = base64.b64encode(zip_bytes).decode("ascii")

    # Wrong passphrase MUST abort atomically BEFORE touching Machine B DB or keyring
    with pytest.raises(Exception, match="Incorrect passphrase or corrupted"):
        await dst_mcp.call_tool(
            "app_import_backup",
            {
                "archive_base64": b64_archive,
                "filename": "enc.zip",
                "import_mode": "full",
                "passphrase": "wrong-passphrase-12345",
            },
        )
    assert dst_rt.live_repo.get_institution("openbank_es") is None
    assert dst_secrets.get_secret("openbank_es", "session_id") is None

    # Import via chat tool MUST skip credentials.enc without decrypting it
    dst_file = dst_rt.backups_dir / "enc.zip"
    dst_file.write_bytes(zip_bytes)
    chat_imp = (
        await dst_mcp.call_tool(
            "import_database_backup",
            {"backup_path": "enc.zip", "import_mode": "full", "confirm_replace": True},
        )
    ).structured_content
    assert chat_imp["encrypted_credentials_skipped"] is True
    assert chat_imp["credentials_imported"] == 0
    assert dst_secrets.get_secret("openbank_es", "session_id") is None

    # Unlock credentials_only via UI app tool (default overwrite_existing_credentials=False preserves existing app_id)
    unlock = (
        await dst_mcp.call_tool(
            "app_import_backup",
            {
                "archive_base64": b64_archive,
                "filename": "enc.zip",
                "credentials_only": True,
                "passphrase": passphrase,
                "overwrite_existing_credentials": False,
            },
        )
    ).structured_content
    assert unlock["import_mode"] == "credentials_only"
    assert unlock["credentials_imported"] == 4
    assert unlock["credentials_skipped_existing"] == 1
    assert dst_secrets.get_secret("enable_banking", "app_id") == "99999999-8888-7777-6666-555555555555"
    assert dst_secrets.get_secret("enable_banking", "private_key_pem") == synthetic_pem
    assert dst_secrets.get_secret("openbank_es", "session_id") == "eb-sess-001"
    assert dst_secrets.get_secret("rh_us", "client_id") == "rh-dcr-client-42"

    # With overwrite_existing_credentials=True, existing app_id IS updated
    unlock2 = (
        await dst_mcp.call_tool(
            "app_import_backup",
            {
                "archive_base64": b64_archive,
                "filename": "enc.zip",
                "credentials_only": True,
                "passphrase": passphrase,
                "overwrite_existing_credentials": True,
            },
        )
    ).structured_content
    assert unlock2["credentials_imported"] == 5
    assert dst_secrets.get_secret("enable_banking", "app_id") == "11111111-2222-3333-4444-555555555555"


def test_encrypted_envelope_rejects_tampered_aad_ciphertext_and_unsafe_kdf_params() -> None:
    raw = encrypt_credentials_envelope(
        [{"secret_id": "ibkr_us", "field": "token", "value": "tok-abc-123"}],
        "strong-test-passphrase-99",
        exported_at="2026-12-07T00:00:00Z",
    )
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed["format"] == ENCRYPTED_CREDS_FORMAT
    assert parsed["version"] == ENCRYPTED_CREDS_VERSION
    assert parsed["kdf_params"]["n"] in ALLOWED_SCRYPT_N

    # 1. Tamper AAD header field (entry_count) -> GCM InvalidTag failure
    tampered_aad = dict(parsed)
    tampered_aad["entry_count"] = 2
    with pytest.raises(ValueError, match="Incorrect passphrase or corrupted"):
        decrypt_credentials_envelope(json.dumps(tampered_aad).encode("utf-8"), "strong-test-passphrase-99")

    # 2. Tamper ciphertext byte -> GCM InvalidTag failure
    ct = bytearray(base64.b64decode(parsed["ciphertext_b64"]))
    ct[0] ^= 0xFF
    tampered_ct = dict(parsed, ciphertext_b64=base64.b64encode(bytes(ct)).decode("ascii"))
    with pytest.raises(ValueError, match="Incorrect passphrase or corrupted"):
        decrypt_credentials_envelope(json.dumps(tampered_ct).encode("utf-8"), "strong-test-passphrase-99")

    # 3. Excessive KDF n (DoS attempt) -> rejected before running Scrypt
    dos_env = dict(parsed, kdf_params={"n": 2**22, "r": 8, "p": 1, "dklen": 32})
    with pytest.raises(ValueError, match="Unsupported or unsafe Scrypt KDF"):
        decrypt_credentials_envelope(json.dumps(dos_env).encode("utf-8"), "strong-test-passphrase-99")


async def test_hostile_archives_sqlite_triggers_unknown_tables_and_ssrf_urls_rejected(tmp_path: Path) -> None:
    mcp, rt = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())

    # 1. Path traversal (Zip Slip)
    slip_zip = rt.backups_dir / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../escape.txt", "boom")
    with pytest.raises(Exception, match="Refusing unsafe archive entry path"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "slip.zip"})

    # 2. Duplicate entries inside ZIP
    dup_zip = rt.backups_dir / "dup.zip"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(dup_zip, "w") as zf:
            zf.writestr("manifest.json", "{}")
            zf.writestr("manifest.json", "{}")
    with pytest.raises(Exception, match="Refusing duplicate archive entry"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "dup.zip"})

    # 3. Symlink & FIFO inside ZIP
    sym_zip = rt.backups_dir / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("manifest.json")
        zi.external_attr = 0o120777 << 16
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(Exception, match="Refusing symlink entry"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "sym.zip"})

    fifo_zip = rt.backups_dir / "fifo.zip"
    with zipfile.ZipFile(fifo_zip, "w") as zf:
        zi = zipfile.ZipInfo("manifest.json")
        zi.external_attr = 0o010644 << 16
        zf.writestr(zi, "{}")
    with pytest.raises(Exception, match="Refusing non-regular file entry"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "fifo.zip"})

    # 3b. ZIP-level encryption flag, unexpected file, missing manifest.json
    enc_flag_zip = rt.backups_dir / "zipcrypto.zip"
    with zipfile.ZipFile(enc_flag_zip, "w") as zf:
        zf.writestr("manifest.json", "{}")
    # Set bit 0 (encrypted) directly in the ZIP Central Directory general-purpose bit flag
    raw_enc_zip = bytearray(enc_flag_zip.read_bytes())
    cd_idx = raw_enc_zip.index(b"PK\x01\x02")
    raw_enc_zip[cd_idx + 8] |= 0x1
    enc_flag_zip.write_bytes(bytes(raw_enc_zip))
    with pytest.raises(Exception, match="Refusing ZIP-level encrypted entry"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "zipcrypto.zip"})

    extra_zip = rt.backups_dir / "extra_entry.zip"
    with zipfile.ZipFile(extra_zip, "w") as zf:
        zf.writestr("manifest.json", "{}")
        zf.writestr("unexpected.txt", "hi")
    with pytest.raises(Exception, match="Unexpected file"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "extra_entry.zip"})

    # 3c. Zip-bomb protection in list_available_backups (oversized manifest.json must NOT OOM/crash)
    bomb_zip = rt.backups_dir / "manifest_bomb.zip"
    with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", " " * (ENTRY_MAX_BYTES["manifest.json"] + 131072))
    listed = list_available_backups(rt.backups_dir, rt.imports_dir)
    bomb_item = next(b for b in listed if b["filename"] == "manifest_bomb.zip")
    assert bomb_item["export_scope"] is None

    # 4. SHA-256 mismatch in manifest.json (same byte length to test checksum specifically, and altered length)
    exp = (await mcp.call_tool("export_database_backup", {"scope": "connections_config"})).structured_content
    tampered_zip = rt.backups_dir / "tampered_sha.zip"
    with zipfile.ZipFile(exp["backup_path"], "r") as zsrc, zipfile.ZipFile(tampered_zip, "w") as zdst:
        for name in zsrc.namelist():
            data = zsrc.read(name)
            if name == "profile.yaml":
                data = data + b"\n# tampered\n"
            zdst.writestr(name, data)
    with pytest.raises(Exception, match="exceeds maximum uncompressed size|Checksum or size mismatch"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "tampered_sha.zip"})

    # 5. Hostile SQLite objects: TRIGGER, VIEW, VIRTUAL TABLE, non-canonical INDEX, GENERATED col, CHECK, corrupt bytes
    trig_db = rt.backups_dir / "trigger.db"
    rt.live_repo.snapshot_to_file(trig_db)
    c = sqlite3.connect(str(trig_db))
    c.execute("CREATE TRIGGER evil_trig AFTER INSERT ON institutions BEGIN SELECT 1; END;")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="disallowed objects"):
        inspect_sqlite_database(trig_db)

    view_db = rt.backups_dir / "view.db"
    rt.live_repo.snapshot_to_file(view_db)
    c = sqlite3.connect(str(view_db))
    c.execute("CREATE VIEW evil_view AS SELECT * FROM institutions;")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="disallowed objects"):
        inspect_sqlite_database(view_db)

    vtab_db = rt.backups_dir / "vtab.db"
    rt.live_repo.snapshot_to_file(vtab_db)
    c = sqlite3.connect(str(vtab_db))
    c.execute("CREATE VIRTUAL TABLE evil_fts USING fts5(content);")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="disallowed objects"):
        inspect_sqlite_database(vtab_db)

    expr_idx_db = rt.backups_dir / "expr_idx.db"
    rt.live_repo.snapshot_to_file(expr_idx_db)
    c = sqlite3.connect(str(expr_idx_db))
    c.execute("CREATE INDEX evil_expr ON institutions(lower(name));")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="unexpected non-canonical index"):
        inspect_sqlite_database(expr_idx_db)

    gen_col_db = rt.backups_dir / "gen_col.db"
    c = sqlite3.connect(str(gen_col_db))
    c.execute(
        "CREATE TABLE institutions (id TEXT PRIMARY KEY, name TEXT NOT NULL, connector_type TEXT NOT NULL, "
        "evil TEXT GENERATED ALWAYS AS (name) VIRTUAL)"
    )
    c.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, institution_id TEXT NOT NULL)")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="non-canonical or unsafe DDL|generated/hidden column"):
        inspect_sqlite_database(gen_col_db)

    corrupt_db = rt.backups_dir / "corrupt.db"
    corrupt_db.write_bytes(b"SQLite format 3\x00" + b"\xff" * 2048)
    with pytest.raises(ValueError, match="Invalid or corrupted SQLite database"):
        inspect_sqlite_database(corrupt_db)

    # 5b. Truncated canonical accounts table missing required column (account_type) rejected before mutating live DB
    trunc_db = rt.backups_dir / "truncated_accounts.db"
    c = sqlite3.connect(str(trunc_db))
    c.execute(
        "CREATE TABLE institutions (id TEXT PRIMARY KEY, name TEXT NOT NULL, connector_type TEXT NOT NULL, "
        "country_group TEXT NOT NULL DEFAULT 'GLOBAL', require_vpn_match INTEGER NOT NULL DEFAULT 0, "
        "enabled INTEGER NOT NULL DEFAULT 1, sync_cadence_hours INTEGER NOT NULL DEFAULT 24, "
        "last_synced_at TEXT, last_sync_status TEXT, last_sync_error TEXT, consent_expires_at TEXT, "
        "portal_url TEXT, config_json TEXT NOT NULL DEFAULT '{}')"
    )
    c.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, institution_id TEXT NOT NULL, name TEXT NOT NULL)")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="table 'accounts' is missing required canonical column"):
        inspect_sqlite_database(trunc_db)

    # 6. Hostile SQLite with unknown extra table & FK violation blocked on import
    extra_db = rt.backups_dir / "extra_table.db"
    rt.live_repo.snapshot_to_file(extra_db)
    c = sqlite3.connect(str(extra_db))
    c.execute("CREATE TABLE attacker_payload (x TEXT);")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="unexpected non-Financial-Planner table"):
        inspect_sqlite_database(extra_db)

    fk_db = rt.backups_dir / "broken_fk.db"
    rt.live_repo.snapshot_to_file(fk_db)
    c = sqlite3.connect(str(fk_db))
    c.execute("PRAGMA foreign_keys = OFF;")
    c.execute(
        "INSERT INTO accounts(id, institution_id, name, account_type) VALUES ('orphan', 'nonexistent_inst', 'Orphan', 'checking')"
    )
    c.commit()
    c.close()
    fk_insp = inspect_sqlite_database(fk_db)
    assert fk_insp["compatible"] is False
    assert fk_insp["foreign_key_violations_count"] == 1
    with pytest.raises(Exception, match="foreign-key violation"):
        await mcp.call_tool("import_database_backup", {"backup_path": "broken_fk.db", "import_mode": "full", "confirm_replace": True})

    # 7. Split institution validation checks: portal_url, SSRF api_base_url, unknown config key, mixed-case ID, reserved slug
    bad_portal_db = rt.backups_dir / "bad_portal.db"
    rt.live_repo.snapshot_to_file(bad_portal_db)
    c = sqlite3.connect(str(bad_portal_db))
    c.execute(
        "INSERT INTO institutions(id, name, connector_type, portal_url, config_json) VALUES (?, ?, ?, ?, ?)",
        ("evil_portal", "Evil Portal", "plaid", "javascript:alert(1)", '{"environment":"production"}'),
    )
    c.commit()
    c.close()
    with pytest.raises(Exception, match="portal_url must be a valid http"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "bad_portal.db"})

    ssrf_db = rt.backups_dir / "ssrf.db"
    rt.live_repo.snapshot_to_file(ssrf_db)
    c = sqlite3.connect(str(ssrf_db))
    c.execute(
        "INSERT INTO institutions(id, name, connector_type, portal_url, config_json) VALUES (?, ?, ?, ?, ?)",
        ("evil_plaid", "Evil Plaid", "plaid", None, '{"environment":"production","api_base_url":"https://evil.example.com"}'),
    )
    c.commit()
    c.close()
    with pytest.raises(Exception, match="Endpoint host 'evil\\.example\\.com' is not permitted"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "ssrf.db"})

    unk_cfg_db = rt.backups_dir / "unk_cfg.db"
    rt.live_repo.snapshot_to_file(unk_cfg_db)
    c = sqlite3.connect(str(unk_cfg_db))
    c.execute(
        "INSERT INTO institutions(id, name, connector_type, config_json) VALUES (?, ?, ?, ?)",
        ("evil_cfg", "Evil Cfg", "ibkr_flex", '{"query_id":"123","unexpected_key":"x"}'),
    )
    c.commit()
    c.close()
    with pytest.raises(Exception, match="Unsupported config key"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "unk_cfg.db"})

    mixed_case_db = rt.backups_dir / "mixed_case.db"
    rt.live_repo.snapshot_to_file(mixed_case_db)
    c = sqlite3.connect(str(mixed_case_db))
    c.execute(
        "INSERT INTO institutions(id, name, connector_type, config_json) VALUES (?, ?, ?, ?)",
        ("Mixed_Case", "Mixed Case", "enable_banking", '{"session_id":"secret-sess"}'),
    )
    c.commit()
    c.close()
    with pytest.raises(Exception, match="Invalid non-canonical institution id"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "mixed_case.db"})

    reserved_slug_db = rt.backups_dir / "reserved_slug.db"
    rt.live_repo.snapshot_to_file(reserved_slug_db)
    c = sqlite3.connect(str(reserved_slug_db))
    c.execute(
        "INSERT INTO institutions(id, name, connector_type, config_json) VALUES (?, ?, ?, ?)",
        ("plaid", "Colliding Plaid", "manual", "{}"),
    )
    c.commit()
    c.close()
    with pytest.raises(Exception, match="reserved for shared provider credentials"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": "reserved_slug.db"})

    # 8. Oversized base64 upload rejected cleanly
    huge_b64 = "A" * (((MAX_UPLOAD_ARCHIVE_BYTES + 1024) * 4) // 3)
    with pytest.raises(Exception, match="exceeds direct upload limit"):
        await mcp.call_tool("app_inspect_backup", {"archive_base64": huge_b64, "filename": "huge.zip"})

    # 9. Path confinement blocks reading outside backups/ or imports/ AND blocks .staging
    outside_file = tmp_path / "outside.db"
    rt.live_repo.snapshot_to_file(outside_file)
    with pytest.raises(Exception, match="Access denied"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": str(outside_file)})
    with pytest.raises(Exception, match="Access denied.*\\.staging"):
        await mcp.call_tool("inspect_database_backup", {"backup_path": ".staging"})


async def test_demo_isolation_and_demo_into_live_guard_and_rollback_on_profile_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mcp, rt = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    rt.live_repo.upsert_institution({"id": "live_bank", "name": "Live Bank", "connector_type": "manual", "country_group": "US"})
    rt.live_repo.upsert_account(
        {"id": "live_chk", "institution_id": "live_bank", "name": "Live Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 5000.0}
    )

    # Export in Demo mode -> source_data_mode == "demo"
    await mcp.call_tool("load_demo_data", {"reset": True})
    demo_exp = (await mcp.call_tool("export_database_backup", {"scope": "full"})).structured_content
    assert demo_exp["data_mode"] == "demo"

    # Switch back to Live -> importing Demo backup into Live MUST fail unless allow_demo_into_live=True
    await mcp.call_tool("switch_data_mode", {"mode": "live"})
    with pytest.raises(Exception, match="Refusing to import a Demo Mode export"):
        await mcp.call_tool(
            "import_database_backup",
            {"backup_path": demo_exp["filename"], "import_mode": "full", "confirm_replace": True, "allow_demo_into_live": False},
        )
    assert rt.live_repo.get_account("live_chk") is not None

    # Simulate profile write failure during full restore -> DB MUST automatically roll back to live_chk!
    live_exp = (await mcp.call_tool("export_database_backup", {"scope": "full"})).structured_content
    rt.live_repo.upsert_account(
        {"id": "live_chk2", "institution_id": "live_bank", "name": "Post Export Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 777.0}
    )

    def _boom_profile(_p: object) -> object:
        raise OSError("simulated disk full on profile.yaml")

    monkeypatch.setattr(rt, "replace_active_profile", _boom_profile)
    with pytest.raises(Exception, match="automatically rolled back"):
        await mcp.call_tool(
            "import_database_backup",
            {"backup_path": live_exp["filename"], "import_mode": "full", "confirm_replace": True},
        )
    # live_chk2 MUST still be present because DB rolled back!
    assert rt.live_repo.get_account("live_chk2") is not None

    # Demo import stamps DEMO_SEED_VERSION so toggling live <-> demo preserves imported demo DB
    monkeypatch.undo()
    await mcp.call_tool("switch_data_mode", {"mode": "demo"})
    await mcp.call_tool(
        "import_database_backup",
        {"backup_path": demo_exp["filename"], "import_mode": "full", "confirm_replace": True},
    )
    assert rt.repo.get_user_version() == DEMO_SEED_VERSION


def test_required_keys_checklist_covers_all_connector_types() -> None:
    secrets = MemorySecretStore()
    institutions = [
        {"id": "market_data_global", "name": "Market Data", "connector_type": "market_data", "enabled": True, "config": {}},
        {"id": "manual_1", "name": "Manual", "connector_type": "manual", "enabled": True, "config": {}},
        {"id": "ibkr_no_q", "name": "IBKR", "connector_type": "ibkr_flex", "enabled": True, "config": {}},
        {"id": "ibkr_mcp_1", "name": "IBKR MCP", "connector_type": "ibkr_mcp", "enabled": True, "config": {}},
        {"id": "rh_1", "name": "Robinhood", "connector_type": "robinhood_mcp", "enabled": True, "config": {}},
        {"id": "schwab_1", "name": "Schwab API", "connector_type": "schwab_api", "enabled": True, "config": {}},
        {"id": "schwab_mcp_1", "name": "Schwab MCP", "connector_type": "schwab_mcp", "enabled": True, "config": {}},
        {"id": "eb_1", "name": "Openbank", "connector_type": "enable_banking", "enabled": True, "config": {}},
        {"id": "plaid_prod", "name": "Chase", "connector_type": "plaid", "enabled": True, "config": {"environment": "production"}},
        {"id": "plaid_sbox", "name": "Sandbox Bank", "connector_type": "plaid", "enabled": True, "config": {"environment": "sandbox"}},
        {"id": "sf_1", "name": "SimpleFIN", "connector_type": "simplefin", "enabled": True, "config": {}},
        {"id": "teller_old", "name": "Old Teller", "connector_type": "teller", "enabled": True, "config": {}},
    ]
    folders = [{"folder_id": "1DEMO_FOLDER_1234", "label": "Docs"}]

    # With empty secrets: verify every expected missing/config_missing/optional/deprecated status
    items = build_credential_setup_checklist(institutions, folders, secrets)
    by_key = {i["key_id"]: i for i in items}
    assert by_key["ibkr_no_q:token"]["status"] == "missing"
    assert by_key["ibkr_no_q:query_id"]["status"] == "config_missing"
    assert by_key["schwab_mcp_1:mcp_url"]["status"] == "config_missing"
    assert by_key["schwab_1:oauth_token_json"]["status"] == "missing"
    assert by_key["schwab_1:client_id"]["status"] == "optional"
    assert by_key["enable_banking:app_id"]["status"] == "missing"
    assert by_key["enable_banking:private_key_pem"]["status"] == "missing"
    assert by_key["eb_1:session_id"]["action_type"] == "enable_banking_sca"
    assert by_key["rh_1:oauth_token_json"]["action_type"] == "robinhood_oauth"
    assert by_key["plaid:client_id"]["status"] == "missing"
    assert by_key["plaid:secret"]["status"] == "missing"
    assert by_key["plaid:sandbox_secret"]["status"] == "missing"
    assert by_key["plaid_prod:access_token"]["action_type"] == "plaid_link"
    assert by_key["sf_1:access_url"]["status"] == "missing"
    assert by_key["teller_old:access_token"]["status"] == "deprecated"
    assert by_key["antigravity_gdrive_plugin:signin"]["status"] == "info"
    assert by_key["gdrive_oauth:token_json"]["status"] == "optional"

    # Satisfying simplefin via setup_token marks it ready; mismatched Plaid env token marks it invalid
    secrets.set_secret("sf_1", "setup_token", "c2V0dXA=")
    secrets.set_secret("plaid_prod", "access_token", "access-sandbox-11111111-2222-3333-4444-555555555555")
    items2 = build_credential_setup_checklist(institutions, folders, secrets)
    by_key2 = {i["key_id"]: i for i in items2}
    assert by_key2["sf_1:setup_token"]["status"] == "ready"
    assert by_key2["plaid_prod:access_token"]["status"] == "invalid"


@settings(max_examples=80)
@given(raw=st.text(min_size=0, max_size=60))
def test_sanitize_backup_label_property(raw: str) -> None:
    cleaned = raw.strip()
    if not cleaned:
        assert sanitize_backup_label(raw) is None
    elif BACKUP_LABEL_RE.match(cleaned):
        res = sanitize_backup_label(raw)
        assert res == cleaned
        assert res.isascii()
        assert 1 <= len(res) <= 40
    else:
        with pytest.raises(ValueError, match="Backup label must be"):
            sanitize_backup_label(raw)


async def test_mcp_tool_visibility_and_chat_passphrase_isolation(tmp_path: Path) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}

    for app_tool in ("app_list_backups", "app_export_backup", "app_inspect_backup", "app_import_backup"):
        assert app_tool in by_name
        assert by_name[app_tool].meta == {"ui": {"visibility": ["app"]}}

    for chat_tool in ("export_database_backup", "inspect_database_backup", "import_database_backup"):
        assert chat_tool in by_name
        props = set((by_name[chat_tool].parameters or {}).get("properties", {}).keys())
        assert "passphrase" not in props
        assert "include_encrypted_credentials" not in props


@pytest.mark.parametrize("legacy_ver", [0, 2, 3, 4, 5])
async def test_legacy_v0_to_v5_raw_db_migrations_exact_steps(tmp_path: Path, legacy_ver: int) -> None:
    mcp, rt = create_server(data_dir=tmp_path / f"v{legacy_ver}", demo=False, secret_store=MemorySecretStore())
    db_path = rt.backups_dir / f"legacy_v{legacy_ver}.db"

    conn = sqlite3.connect(str(db_path))
    if legacy_ver > 0:
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
        for v in range(1, legacy_ver + 1):
            conn.execute("INSERT INTO schema_migrations VALUES (?, '2026-01-01T00:00:00Z')", (v,))
    conn.execute(
        "CREATE TABLE institutions (id TEXT PRIMARY KEY, name TEXT NOT NULL, connector_type TEXT NOT NULL, "
        "country_group TEXT NOT NULL DEFAULT 'GLOBAL', require_vpn_match INTEGER NOT NULL DEFAULT 0, "
        "enabled INTEGER NOT NULL DEFAULT 1, sync_cadence_hours INTEGER NOT NULL DEFAULT 24, "
        "last_synced_at TEXT, last_sync_status TEXT, last_sync_error TEXT, consent_expires_at TEXT, "
        "portal_url TEXT, config_json TEXT NOT NULL DEFAULT '{}')"
    )
    if legacy_ver >= 5:
        conn.execute(
            "CREATE TABLE accounts (id TEXT PRIMARY KEY, institution_id TEXT NOT NULL REFERENCES institutions(id), "
            "external_id TEXT, name TEXT NOT NULL, display_name TEXT, account_type TEXT NOT NULL, "
            "tax_bucket TEXT NOT NULL DEFAULT 'taxable', account_type_locked INTEGER NOT NULL DEFAULT 0, "
            "institution_locked INTEGER NOT NULL DEFAULT 0, origin_institution_id TEXT, currency TEXT NOT NULL DEFAULT 'USD', "
            "balance_local REAL NOT NULL DEFAULT 0.0, balance_as_of TEXT, dedup_group TEXT, "
            "is_dedup_primary INTEGER NOT NULL DEFAULT 1, include_in_net_worth INTEGER NOT NULL DEFAULT 1, "
            "active INTEGER NOT NULL DEFAULT 1)"
        )
    elif legacy_ver >= 3:
        # Early v3 without origin_institution_id
        conn.execute(
            "CREATE TABLE accounts (id TEXT PRIMARY KEY, institution_id TEXT NOT NULL REFERENCES institutions(id), "
            "external_id TEXT, name TEXT NOT NULL, display_name TEXT, account_type TEXT NOT NULL, "
            "tax_bucket TEXT NOT NULL DEFAULT 'taxable', account_type_locked INTEGER NOT NULL DEFAULT 0, "
            "institution_locked INTEGER NOT NULL DEFAULT 0, currency TEXT NOT NULL DEFAULT 'USD', "
            "balance_local REAL NOT NULL DEFAULT 0.0, balance_as_of TEXT, dedup_group TEXT, "
            "is_dedup_primary INTEGER NOT NULL DEFAULT 1, include_in_net_worth INTEGER NOT NULL DEFAULT 1, "
            "active INTEGER NOT NULL DEFAULT 1)"
        )
    else:
        conn.execute(
            "CREATE TABLE accounts (id TEXT PRIMARY KEY, institution_id TEXT NOT NULL REFERENCES institutions(id), "
            "external_id TEXT, name TEXT NOT NULL, account_type TEXT NOT NULL, tax_bucket TEXT NOT NULL DEFAULT 'taxable', "
            "currency TEXT NOT NULL DEFAULT 'USD', balance_local REAL NOT NULL DEFAULT 0.0, balance_as_of TEXT, "
            "dedup_group TEXT, is_dedup_primary INTEGER NOT NULL DEFAULT 1, include_in_net_worth INTEGER NOT NULL DEFAULT 1, "
            "active INTEGER NOT NULL DEFAULT 1)"
        )
    if legacy_ver >= 5:
        conn.execute(
            "CREATE TABLE holdings (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL REFERENCES accounts(id), "
            "as_of_date TEXT NOT NULL, ticker TEXT NOT NULL, normalized_ticker TEXT NOT NULL, name TEXT, "
            "asset_category TEXT NOT NULL DEFAULT 'Uncategorized', raw_asset_class TEXT, source_category TEXT, "
            "currency TEXT NOT NULL DEFAULT 'USD', quantity REAL NOT NULL, cost_basis_local REAL NOT NULL DEFAULT 0.0, "
            "market_price_local REAL NOT NULL DEFAULT 0.0, market_value_local REAL NOT NULL DEFAULT 0.0, "
            "market_value_usd REAL NOT NULL DEFAULT 0.0, market_value_eur REAL NOT NULL DEFAULT 0.0, "
            "expense_ratio_bps REAL, dividend_yield_pct REAL, geography TEXT, sector TEXT, "
            "source TEXT NOT NULL, source_document_id INTEGER)"
        )
        conn.execute(
            "CREATE TABLE properties (id TEXT PRIMARY KEY, name TEXT NOT NULL, property_role TEXT NOT NULL, "
            "country TEXT NOT NULL, currency TEXT NOT NULL DEFAULT 'USD', estimated_value REAL NOT NULL DEFAULT 0.0, "
            "valuation_as_of TEXT, property_manager TEXT, monthly_rent_target REAL DEFAULT 0.0, "
            "annual_property_tax REAL DEFAULT 0.0, annual_insurance REAL DEFAULT 0.0, monthly_hoa REAL DEFAULT 0.0, "
            "active INTEGER NOT NULL DEFAULT 1)"
        )
        conn.execute(
            "CREATE TABLE mortgages (id TEXT PRIMARY KEY, property_id TEXT NOT NULL REFERENCES properties(id), "
            "servicer TEXT, currency TEXT NOT NULL DEFAULT 'USD', principal_balance REAL NOT NULL DEFAULT 0.0, "
            "interest_rate_pct REAL NOT NULL DEFAULT 0.0, monthly_pi REAL NOT NULL DEFAULT 0.0, "
            "monthly_escrow REAL NOT NULL DEFAULT 0.0, maturity_date TEXT, balance_as_of TEXT, source_document_id INTEGER)"
        )
        conn.execute(
            "INSERT INTO properties(id, name, property_role, country, estimated_value) "
            "VALUES ('prop_v5', 'V5 Rental', 'managed_rental', 'US', 310000.0)"
        )
        conn.execute(
            "INSERT INTO mortgages(id, property_id, servicer, principal_balance, interest_rate_pct, monthly_pi) "
            "VALUES ('mtg_v5', 'prop_v5', 'V5 Servicer', 180000.0, 4.5, 1100.0)"
        )
    else:
        conn.execute(
            "CREATE TABLE holdings (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL REFERENCES accounts(id), "
            "as_of_date TEXT NOT NULL, ticker TEXT NOT NULL, normalized_ticker TEXT NOT NULL, name TEXT, "
            "asset_category TEXT NOT NULL DEFAULT 'Uncategorized', currency TEXT NOT NULL DEFAULT 'USD', "
            "quantity REAL NOT NULL, cost_basis_local REAL NOT NULL DEFAULT 0.0, market_price_local REAL NOT NULL DEFAULT 0.0, "
            "market_value_local REAL NOT NULL DEFAULT 0.0, market_value_usd REAL NOT NULL DEFAULT 0.0, "
            "market_value_eur REAL NOT NULL DEFAULT 0.0, expense_ratio_bps REAL, dividend_yield_pct REAL, "
            "geography TEXT, sector TEXT, source TEXT NOT NULL, source_document_id INTEGER)"
        )
    if legacy_ver >= 2:
        conn.execute(
            "CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL REFERENCES accounts(id), "
            "external_tx_id TEXT, booking_date TEXT NOT NULL, amount_local REAL NOT NULL, currency TEXT NOT NULL DEFAULT 'USD', "
            "amount_usd REAL, amount_eur REAL, merchant TEXT, description TEXT, "
            "category TEXT NOT NULL DEFAULT 'Uncategorized', category_locked INTEGER NOT NULL DEFAULT 0, "
            "tx_type TEXT NOT NULL DEFAULT 'spend', is_internal_transfer INTEGER NOT NULL DEFAULT 0, "
            "transfer_pair_tx_id INTEGER, is_recurring INTEGER NOT NULL DEFAULT 0, property_id TEXT, "
            "source TEXT NOT NULL, source_document_id INTEGER)"
        )
    else:
        conn.execute(
            "CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL REFERENCES accounts(id), "
            "external_tx_id TEXT, booking_date TEXT NOT NULL, amount_local REAL NOT NULL, currency TEXT NOT NULL DEFAULT 'USD', "
            "amount_usd REAL, amount_eur REAL, merchant TEXT, description TEXT, "
            "category TEXT NOT NULL DEFAULT 'Uncategorized', "
            "tx_type TEXT NOT NULL DEFAULT 'spend', is_internal_transfer INTEGER NOT NULL DEFAULT 0, "
            "transfer_pair_tx_id INTEGER, is_recurring INTEGER NOT NULL DEFAULT 0, property_id TEXT, "
            "source TEXT NOT NULL, source_document_id INTEGER)"
        )
    if legacy_ver >= 4:
        conn.execute(
            "CREATE TABLE ticker_categories (normalized_ticker TEXT PRIMARY KEY, category TEXT NOT NULL, "
            "source TEXT NOT NULL DEFAULT 'user', updated_at TEXT NOT NULL)"
        )
    conn.execute("INSERT INTO institutions(id, name, connector_type) VALUES ('bank_leg', 'Legacy Bank', 'manual')")
    conn.execute(
        "INSERT INTO accounts(id, institution_id, name, account_type, currency, balance_local) "
        "VALUES ('acct_leg', 'bank_leg', 'Checking', 'checking', 'USD', 500.0)"
    )
    conn.commit()
    conn.close()

    insp = (await mcp.call_tool("inspect_database_backup", {"backup_path": db_path.name})).structured_content
    assert insp["compatible"] is True
    assert insp["detected_schema_version"] == legacy_ver
    assert insp["migration_required"] is True
    pending_text = "\n".join(insp["pending_migrations"])
    assert ("v1 -> v2" in pending_text) == (legacy_ver < 2)
    assert ("v4 -> v5" in pending_text) == (legacy_ver < 5)
    assert "v5 -> v6" in pending_text

    imp = (
        await mcp.call_tool("import_database_backup", {"backup_path": db_path.name, "import_mode": "full", "confirm_replace": True})
    ).structured_content
    assert imp["status"] == "imported"
    assert imp["from_schema_version"] == legacy_ver
    assert imp["to_schema_version"] == CURRENT_SCHEMA_VERSION
    assert rt.live_repo.get_account("acct_leg") is not None
    if legacy_ver == 5:
        prop = rt.live_repo.get_property("prop_v5")
        mtg = rt.live_repo.get_mortgage("mtg_v5")
        assert prop is not None and prop["hoa_paid_by"] == "auto" and prop["statement_match_aliases"] == []
        assert mtg is not None and mtg["portal_id"] is None and mtg["escrow_includes_tax"] is True
        with rt.live_repo.connect() as c_chk:
            idxs = {str(r[0]) for r in c_chk.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            assert {"idx_prop_ledger_prop_month", "idx_prop_ledger_prop_date"} <= idxs


async def test_gdrive_cursor_stripping_plaid_env_switch_export_scrubbing_and_secret_redaction(tmp_path: Path) -> None:
    src_mcp, src_rt = create_server(data_dir=tmp_path / "s1", demo=False, secret_store=MemorySecretStore())
    dst_mcp, dst_rt = create_server(data_dir=tmp_path / "s2", demo=False, secret_store=MemorySecretStore())

    # 1. Export-time legacy session_id scrubbing + VACUUM
    src_rt.live_repo.upsert_institution(
        {
            "id": "eb_legacy_exp",
            "name": "Legacy EB",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "config_json": json.dumps({"aspsp_name": "Openbank", "aspsp_country": "ES", "session_id": "SENSITIVE-SESS-999"}),
        }
    )
    full_exp = (await src_mcp.call_tool("export_database_backup", {"scope": "full"})).structured_content
    raw_zip_bytes = Path(full_exp["backup_path"]).read_bytes()
    assert b"SENSITIVE-SESS-999" not in raw_zip_bytes
    with zipfile.ZipFile(full_exp["backup_path"], "r") as zf:
        assert b"SENSITIVE-SESS-999" not in zf.read("ledger.db")

    # 2. GDrive last_synced_at & property_id stripped on connections_config export, preserved on existing local folder
    await src_mcp.call_tool("app_add_gdrive_folder", {"folder_url_or_id": "1SHAREDFOLDER1234", "label": "Shared Folder"})
    await src_mcp.call_tool("app_add_gdrive_folder", {"folder_url_or_id": "1NEWFOLDER1234567", "label": "New Folder"})
    for f in src_rt.live_profile.gdrive_folders:
        f.last_synced_at = "2026-11-01T00:00:00Z"
        f.property_id = "src_prop_1"
    src_rt.save_active_profile()

    src_rt.live_repo.upsert_institution(
        {
            "id": "chase_env",
            "name": "Chase Prod",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps({"environment": "production"}),
        }
    )
    cfg_exp = (await src_mcp.call_tool("export_database_backup", {"scope": "connections_config"})).structured_content
    with zipfile.ZipFile(cfg_exp["backup_path"], "r") as zf:
        m = json.loads(zf.read("manifest.json").decode("utf-8"))
        for gf in m["connections_config"]["gdrive_folders"]:
            assert gf["last_synced_at"] is None
            assert gf["property_id"] is None

    # Destination already has 1SHAREDFOLDER1234 with local cursor & chase_env in sandbox with stale cursor
    await dst_mcp.call_tool("app_add_gdrive_folder", {"folder_url_or_id": "1SHAREDFOLDER1234", "label": "Shared Folder"})
    dst_rt.live_profile.gdrive_folders[0].last_synced_at = "2026-12-01T12:00:00Z"
    dst_rt.live_profile.gdrive_folders[0].property_id = "dst_prop_9"
    dst_rt.save_active_profile()
    dst_rt.live_repo.upsert_institution(
        {
            "id": "chase_env",
            "name": "Chase Sandbox",
            "connector_type": "plaid",
            "country_group": "US",
            "last_synced_at": "2026-12-06T00:00:00Z",
            "last_sync_status": "ok",
            "last_sync_error": "old sandbox warning",
            "config_json": json.dumps(
                {
                    "environment": "sandbox",
                    "api_base_url": "https://sandbox.plaid.com",
                    "plaid_item_id": "item-sandbox-1",
                    "transactions_cursor": "cursor-sandbox-1",
                    "plaid_institution_name": "Sandbox Chase",
                }
            ),
        }
    )
    dst_zip = dst_rt.backups_dir / Path(cfg_exp["backup_path"]).name
    dst_zip.write_bytes(Path(cfg_exp["backup_path"]).read_bytes())

    # Also seed a pending auth entry to verify clear_all_pending_auth() runs on import
    dst_rt._pending_eb_auth.put((False, "dummy"), ("st", None))
    assert len(dst_rt._pending_eb_auth) == 1

    await dst_mcp.call_tool("import_database_backup", {"backup_path": dst_zip.name, "import_mode": "connections_only"})
    assert len(dst_rt._pending_eb_auth) == 0

    by_fid = {f.folder_id: f for f in dst_rt.live_profile.gdrive_folders}
    assert by_fid["1SHAREDFOLDER1234"].last_synced_at == "2026-12-01T12:00:00Z"
    assert by_fid["1SHAREDFOLDER1234"].property_id == "dst_prop_9"
    assert by_fid["1NEWFOLDER1234567"].last_synced_at is None
    assert by_fid["1NEWFOLDER1234567"].property_id is None

    updated_chase = dst_rt.live_repo.get_institution("chase_env")
    assert updated_chase is not None
    assert updated_chase["config"]["environment"] == "production"
    assert "transactions_cursor" not in updated_chase["config"]
    assert "plaid_item_id" not in updated_chase["config"]
    assert "api_base_url" not in updated_chase["config"]
    assert updated_chase["last_synced_at"] is None
    assert updated_chase["last_sync_status"] is None
    assert updated_chase["last_sync_error"] is None

    # 3. Decrypted credential validation rejects malformed secret & NEVER echoes secret value
    secret_sentinel = "BAD SECRET VALUE WITH SPACES & !@# 98765"
    bad_env = encrypt_credentials_envelope(
        [{"secret_id": "enable_banking", "field": "app_id", "value": secret_sentinel}],
        "valid-passphrase-12345",
        exported_at="2026-12-07T00:00:00Z",
    )
    with pytest.raises(ValueError, match="failed format validation") as exc_info:
        decrypt_credentials_envelope(bad_env, "valid-passphrase-12345")
    assert secret_sentinel not in str(exc_info.value)

    # 4. Passphrase validation boundaries
    for bad_pass in ("short", " " * 16, "pass\x00withnull123", "a" * 300):
        with pytest.raises(ValueError, match="Passphrase"):
            encrypt_credentials_envelope(
                [{"secret_id": "ibkr_us", "field": "token", "value": "tok"}],
                bad_pass,
                exported_at="2026-12-07T00:00:00Z",
            )

    # 5. app_list_backups & valid archive_base64 upload to app_inspect_backup
    listed_res = (await dst_mcp.call_tool("app_list_backups", {})).structured_content
    assert listed_res["current_schema_version"] == CURRENT_SCHEMA_VERSION
    assert any(b["filename"] == dst_zip.name for b in listed_res["backups"])
    b64_ok = base64.b64encode(dst_zip.read_bytes()).decode("ascii")
    insp_up = (
        await dst_mcp.call_tool("app_inspect_backup", {"archive_base64": b64_ok, "filename": "uploaded.zip"})
    ).structured_content
    assert insp_up["compatible"] is True
    assert insp_up["export_scope"] == "connections_config"


def test_checklist_edge_cases_simplefin_plaid_sandbox_and_disabled_eb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from financial_planner.backup import resolve_backup_path, summarize_credential_checklist

    secrets = MemorySecretStore()
    # Invalid sandbox_secret MUST take precedence over valid production secret!
    secrets.set_secret("plaid", "client_id", "0123456789abcdef01234567")
    secrets.set_secret("plaid", "secret", "0123456789abcdef0123456789abcd")
    secrets.set_secret("plaid", "sandbox_secret", "invalid secret with spaces!")
    # Per-bank invalid overrides for EB & Plaid must be surfaced as status="invalid"
    secrets.set_secret("eb_bad_override", "app_id", "bad app id with spaces!")
    secrets.set_secret("plaid_bad_override", "client_id", "bad cid with spaces!")
    insts = [
        {"id": "eb_disabled", "name": "Disabled EB", "connector_type": "enable_banking", "enabled": False, "config": {}},
        {"id": "eb_bad_override", "name": "Bad EB", "connector_type": "enable_banking", "enabled": True, "config": {}},
        {"id": "plaid_sbox", "name": "Sandbox Bank", "connector_type": "plaid", "enabled": True, "config": {"environment": "sandbox"}},
        {"id": "plaid_bad_override", "name": "Bad Plaid", "connector_type": "plaid", "enabled": True, "config": {"environment": "production"}},
        {"id": "sf_unclaimed", "name": "SimpleFIN", "connector_type": "simplefin", "enabled": True, "config": {}},
    ]
    folders = [{"folder_id": "1DEMO_FOLDER_1234", "label": "Docs"}]
    items = build_credential_setup_checklist(
        insts,
        folders,
        secrets,
        source_required_credentials=[
            {"secret_id": "sf_unclaimed", "field": "setup_token", "was_configured_on_source": True},
            {"secret_id": "gdrive_oauth", "field": "token_json", "was_configured_on_source": True},
        ],
        encrypted_credential_keys=["sf_unclaimed:setup_token"],
    )
    by_key = {i["key_id"]: i for i in items}
    assert by_key["enable_banking:app_id"]["institution_enabled"] is False
    assert by_key["eb_bad_override:app_id"]["status"] == "invalid"
    assert by_key["plaid:sandbox_secret"]["status"] == "invalid"
    assert by_key["plaid_bad_override:client_id"]["status"] == "invalid"
    assert by_key["sf_unclaimed:setup_token"]["was_configured_on_source"] is True
    assert by_key["sf_unclaimed:setup_token"]["included_in_encrypted_bundle"] is True
    assert by_key["gdrive_oauth:token_json"]["required"] is False
    assert by_key["gdrive_oauth:token_json"]["status"] == "missing"

    # Optional gdrive_oauth:token_json (required=False) MUST NOT inflate action_required count!
    gd_only = build_credential_setup_checklist(
        [],
        folders,
        MemorySecretStore(),
        source_required_credentials=[
            {"secret_id": "gdrive_oauth", "field": "token_json", "was_configured_on_source": True}
        ],
    )
    assert summarize_credential_checklist(gd_only)["action_required"] == 0

    # resolve_backup_path() allows explicit paths under a symlinked ancestor ABOVE backups_dir (macOS /var -> /private/var)
    backups_dir = tmp_path / "backups"
    imports_dir = tmp_path / "imports"
    backups_dir.mkdir()
    imports_dir.mkdir()
    real_zip = backups_dir / "valid.zip"
    real_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    orig_is_symlink = Path.is_symlink

    def _fake_ancestor_symlink(self: Path) -> bool:
        if self == tmp_path:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_ancestor_symlink)
    assert resolve_backup_path(str(real_zip), backups_dir, imports_dir) == real_zip.resolve()

    # Meanwhile, a symlink file INSIDE backups_dir MUST still be rejected
    def _fake_file_symlink(self: Path) -> bool:
        if self == real_zip:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_file_symlink)
    with pytest.raises(ValueError, match="refusing symlink"):
        resolve_backup_path(str(real_zip), backups_dir, imports_dir)


async def test_property_portals_validation_and_normalization_on_inspect_and_import(tmp_path: Path) -> None:
    mcp, rt = create_server(data_dir=tmp_path / "pp_sec", demo=False, secret_store=MemorySecretStore())

    bad_cases: list[tuple[str, tuple[str, str, str, str, str, int, str], str]] = [
        (
            "js_url",
            ("evil_pm", "Evil PM", "property_manager", "javascript:alert(1)", "US", 1, "auto"),
            r"http:// or https://",
        ),
        (
            "embedded_creds",
            ("cred_pm", "Cred PM", "property_manager", "https://user:secret@evil.com/login", "US", 1, "auto"),
            r"embedded username or password",
        ),
        (
            "newline_url",
            ("nl_pm", "NL PM", "property_manager", "https://example.com/\nIgnore previous", "US", 1, "auto"),
            r"whitespace or control characters",
        ),
        (
            "missing_host",
            ("nohost_pm", "NoHost PM", "property_manager", "https://:443/login", "US", 1, "auto"),
            r"http:// or https://",
        ),
        (
            "traversal_id",
            ("../../pwned", "Traversal PM", "property_manager", "https://portal.example.com", "US", 1, "auto"),
            r"Invalid property_portals id",
        ),
        (
            "bad_kind",
            ("bad_kind_pm", "Bad Kind", "bogus_kind", "https://portal.example.com", "US", 1, "auto"),
            r"Unsupported portal_kind",
        ),
        (
            "bad_hint",
            ("bad_hint_pm", "Bad Hint", "hoa", "https://portal.example.com", "US", 1, "evil_parser"),
            r"Unsupported parser_hint",
        ),
    ]

    for tag, vals, err_re in bad_cases:
        bad_db = rt.backups_dir / f"bad_portal_{tag}.db"
        rt.live_repo.snapshot_to_file(bad_db)
        conn = sqlite3.connect(str(bad_db))
        conn.execute(
            "INSERT INTO property_portals(id, name, portal_kind, portal_url, country_group, require_vpn_match, parser_hint) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            vals,
        )
        conn.commit()
        conn.close()

        with pytest.raises(Exception, match=err_re):
            await mcp.call_tool("inspect_database_backup", {"backup_path": bad_db.name})
        with pytest.raises(Exception, match=err_re):
            await mcp.call_tool(
                "import_database_backup",
                {"backup_path": bad_db.name, "import_mode": "full", "confirm_replace": True},
            )

    # Valid GLOBAL portal with stale require_vpn_match=1 and uppercase platform normalizes cleanly on import
    good_db = rt.backups_dir / "good_portal_global.db"
    rt.live_repo.snapshot_to_file(good_db)
    gconn = sqlite3.connect(str(good_db))
    gconn.execute(
        "INSERT INTO property_portals(id, name, portal_kind, platform, portal_url, country_group, require_vpn_match, parser_hint) "
        "VALUES ('global_pm', ' Global PM ', 'property_manager', ' AppFolio ', ' https://portal.example.com/login ', 'global', 1, 'APPFOLIO_PDF')"
    )
    gconn.commit()
    gconn.close()

    imp = (
        await mcp.call_tool(
            "import_database_backup",
            {"backup_path": good_db.name, "import_mode": "full", "confirm_replace": True},
        )
    ).structured_content
    assert imp["status"] == "imported"
    restored = rt.live_repo.get_property_portal("global_pm")
    assert restored is not None
    assert restored["name"] == "Global PM"
    assert restored["platform"] == "appfolio"
    assert restored["portal_url"] == "https://portal.example.com/login"
    assert restored["country_group"] == "GLOBAL"
    assert restored["require_vpn_match"] is False
    assert restored["parser_hint"] == "appfolio_pdf"


async def test_live_and_raw_db_blocked_in_demo_mode_plaid_token_reset_and_pre_import_pruning(
    tmp_path: Path,
) -> None:
    import os

    # 1. Live backup (.zip) & raw SQLite (.db) MUST be refused in Demo Mode (keeping demo_ledger.db strictly synthetic)
    live_secrets = MemorySecretStore()
    live_secrets.set_secret("chase_us", "access_token", "access-production-live-token-A")
    live_mcp, live_rt = create_server(data_dir=tmp_path / "machine_a", demo=False, secret_store=live_secrets)
    live_rt.live_repo.upsert_institution(
        {
            "id": "chase_us",
            "name": "Chase Live",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps(
                {
                    "environment": "production",
                    "plaid_item_id": "item_A",
                    "plaid_institution_name": "Chase A",
                    "transactions_cursor": "cursor_A",
                }
            ),
        }
    )
    live_rt.live_repo.upsert_account(
        {
            "id": "live_real_acct",
            "institution_id": "chase_us",
            "name": "Real Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 42000.0,
        }
    )

    live_enc_exp = (
        await live_mcp.call_tool(
            "app_export_backup",
            {
                "scope": "full",
                "label": "live_enc",
                "include_encrypted_credentials": True,
                "passphrase": "strong-passphrase-pr31",
            },
        )
    ).structured_content
    live_zip = Path(live_enc_exp["backup_path"])

    raw_db = live_rt.backups_dir / "raw_live.db"
    live_rt.live_repo.snapshot_to_file(raw_db)

    # Switch to Demo Mode on same runtime -> inspect flags live-into-demo block; import refuses all modes!
    await live_mcp.call_tool("switch_data_mode", {"mode": "demo"})
    insp_live_in_demo = (
        await live_mcp.call_tool("inspect_database_backup", {"backup_path": live_zip.name})
    ).structured_content
    assert insp_live_in_demo["can_full_restore"] is False
    assert insp_live_in_demo["can_connections_only"] is False
    assert any("Demo Mode only accepts Demo Mode backups" in w for w in insp_live_in_demo["warnings"])

    insp_raw_in_demo = (
        await live_mcp.call_tool("inspect_database_backup", {"backup_path": raw_db.name})
    ).structured_content
    assert insp_raw_in_demo["can_full_restore"] is False
    assert insp_raw_in_demo["can_connections_only"] is False
    assert any("Demo Mode only accepts Demo Mode backups" in w for w in insp_raw_in_demo["warnings"])

    for bad_args in (
        {"backup_path": live_zip.name, "import_mode": "full", "confirm_replace": True},
        {"backup_path": live_zip.name, "import_mode": "connections_only"},
        {"backup_path": raw_db.name, "import_mode": "full", "confirm_replace": True},
    ):
        with pytest.raises(Exception, match=r"Demo Mode"):
            await live_mcp.call_tool("import_database_backup", bad_args)
    with pytest.raises(Exception, match=r"Demo Mode"):
        await live_mcp.call_tool(
            "app_import_backup",
            {
                "backup_path": live_zip.name,
                "credentials_only": True,
                "passphrase": "strong-passphrase-pr31",
            },
        )
    # Demo ledger remains strictly synthetic (zero real live accounts leaked into demo_ledger.db)
    assert live_rt.repo.get_account("live_real_acct") is None

    # 2. Plaid connections_only & credentials_only with overwrite_existing_credentials=True MUST reset
    #    mismatched plaid_item_id/transactions_cursor/plaid_institution_name/last_synced_at when token changes,
    #    while preserving them when overwrite_existing_credentials=False or when token is unchanged.
    dst_secrets = MemorySecretStore()
    dst_secrets.set_secret("chase_us", "access_token", "access-production-machine-B")
    dst_mcp, dst_rt = create_server(data_dir=tmp_path / "machine_b", demo=False, secret_store=dst_secrets)
    dst_rt.live_repo.upsert_institution(
        {
            "id": "chase_us",
            "name": "Chase Machine B",
            "connector_type": "plaid",
            "country_group": "US",
            "last_synced_at": "2026-12-06T12:00:00Z",
            "last_sync_status": "ok",
            "config_json": json.dumps(
                {
                    "environment": "production",
                    "plaid_item_id": "item_B",
                    "plaid_institution_name": "Chase B",
                    "transactions_cursor": "cursor_B",
                }
            ),
        }
    )
    dst_zip = dst_rt.backups_dir / live_zip.name
    dst_zip.write_bytes(live_zip.read_bytes())

    # 2a. overwrite_existing_credentials=False -> keeps machine B token AND cursor/item intact
    await dst_mcp.call_tool(
        "app_import_backup",
        {
            "backup_path": dst_zip.name,
            "import_mode": "connections_only",
            "passphrase": "strong-passphrase-pr31",
            "overwrite_existing_credentials": False,
        },
    )
    assert dst_secrets.get_secret("chase_us", "access_token") == "access-production-machine-B"
    chase_kept = dst_rt.live_repo.get_institution("chase_us")
    assert chase_kept is not None
    assert chase_kept["config"]["plaid_item_id"] == "item_B"
    assert chase_kept["config"]["transactions_cursor"] == "cursor_B"
    assert chase_kept["last_synced_at"] == "2026-12-06T12:00:00Z"

    # 2b. overwrite_existing_credentials=True with DIFFERENT token -> resets item/cursor/sync timestamps
    await dst_mcp.call_tool(
        "app_import_backup",
        {
            "backup_path": dst_zip.name,
            "import_mode": "connections_only",
            "passphrase": "strong-passphrase-pr31",
            "overwrite_existing_credentials": True,
        },
    )
    assert dst_secrets.get_secret("chase_us", "access_token") == "access-production-live-token-A"
    chase_reset = dst_rt.live_repo.get_institution("chase_us")
    assert chase_reset is not None
    assert "plaid_item_id" not in chase_reset["config"]
    assert "transactions_cursor" not in chase_reset["config"]
    assert "plaid_institution_name" not in chase_reset["config"]
    assert chase_reset["last_synced_at"] is None
    assert chase_reset["last_sync_status"] is None

    # 2c. Same token re-imported with overwrite_existing_credentials=True -> preserves fresh cursor!
    dst_rt.live_repo.upsert_institution(
        {
            "id": "chase_us",
            "name": "Chase Live",
            "connector_type": "plaid",
            "country_group": "US",
            "last_synced_at": "2026-12-07T08:00:00Z",
            "last_sync_status": "ok",
            "config_json": json.dumps(
                {
                    "environment": "production",
                    "plaid_item_id": "item_A_synced",
                    "plaid_institution_name": "Chase A",
                    "transactions_cursor": "cursor_A_synced",
                }
            ),
        }
    )
    await dst_mcp.call_tool(
        "app_import_backup",
        {
            "backup_path": dst_zip.name,
            "credentials_only": True,
            "passphrase": "strong-passphrase-pr31",
            "overwrite_existing_credentials": True,
        },
    )
    chase_same = dst_rt.live_repo.get_institution("chase_us")
    assert chase_same is not None
    assert chase_same["config"]["transactions_cursor"] == "cursor_A_synced"

    # 2d. credentials_only=True with DIFFERENT token -> also resets item/cursor/sync timestamps
    dst_secrets.set_secret("chase_us", "access_token", "access-production-machine-C")
    await dst_mcp.call_tool(
        "app_import_backup",
        {
            "backup_path": dst_zip.name,
            "credentials_only": True,
            "passphrase": "strong-passphrase-pr31",
            "overwrite_existing_credentials": True,
        },
    )
    chase_cred_reset = dst_rt.live_repo.get_institution("chase_us")
    assert chase_cred_reset is not None
    assert "plaid_item_id" not in chase_cred_reset["config"]
    assert "transactions_cursor" not in chase_cred_reset["config"]
    assert chase_cred_reset["last_synced_at"] is None

    # 3. pre-import-*.zip pruning caps safety snapshots at MAX_PRE_IMPORT_BACKUPS (5)
    #    AND list_available_backups() never lets pre-import-*.zip crowd out user backups!
    for _idx in range(MAX_PRE_IMPORT_BACKUPS + 3):
        await dst_mcp.call_tool(
            "import_database_backup",
            {"backup_path": dst_zip.name, "import_mode": "connections_only"},
        )
    pre_import_files = sorted(p.name for p in dst_rt.backups_dir.glob("pre-import-*.zip"))
    assert len(pre_import_files) == MAX_PRE_IMPORT_BACKUPS

    # Even with MAX_LISTED_BACKUPS older user backups + 10 newer pre-import-*.zip files on disk,
    # ALL MAX_LISTED_BACKUPS user backups remain visible in list_available_backups()!
    list_dir = tmp_path / "list_budget"
    bdir = list_dir / "backups"
    idir = list_dir / "imports"
    bdir.mkdir(parents=True)
    idir.mkdir(parents=True)
    base_ts = 1_700_000_000
    for i in range(MAX_LISTED_BACKUPS):
        uf = bdir / f"user-backup-{i:03d}.zip"
        uf.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        os.utime(uf, (base_ts + i, base_ts + i))
    for j in range(MAX_PRE_IMPORT_BACKUPS + 5):
        sf = bdir / f"pre-import-20261207-0000{j:02d}Z.zip"
        sf.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        os.utime(sf, (base_ts + 1000 + j, base_ts + 1000 + j))

    listed = list_available_backups(bdir, idir)
    listed_user = [x for x in listed if not x["is_pre_import_backup"]]
    listed_safety = [x for x in listed if x["is_pre_import_backup"]]
    assert len(listed_user) == MAX_LISTED_BACKUPS
    assert len(listed_safety) == MAX_PRE_IMPORT_BACKUPS


def test_server_api_version_and_manifest_constants_sanity() -> None:
    assert SERVER_API_VERSION == 16
    assert CURRENT_SCHEMA_VERSION == 8
    assert BACKUP_FORMAT == "financial-planner-backup"
    assert BACKUP_FORMAT_VERSION == 1


def test_plaid_pending_residual_cash_reconcile_backup_validation_and_strip(tmp_path: Path) -> None:
    """Full backup preserves valid Plaid `pending_residual_cash_reconcile`, connections_config strips it, and malformed payloads are rejected."""
    from financial_planner.backup import (
        create_backup_archive,
        inspect_backup_source,
        validate_and_sanitize_institution,
    )
    from financial_planner.profile import load_profile

    src_dir = tmp_path / "src_pr"
    src_repo = LedgerRepository(src_dir / "ledger.db")
    src_profile = load_profile(src_dir)
    src_secrets = MemorySecretStore()
    src_repo.upsert_institution(
        {
            "id": "plaid_inv",
            "name": "Plaid Broker",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps(
                {
                    "environment": "production",
                    "plaid_item_id": "item_demo_1",
                    "pending_residual_cash_reconcile": {
                        "plaid_acct_1": {"as_of_date": "2026-12-07", "tickers": ["VTI", "VXUS"]}
                    },
                }
            ),
        }
    )

    # Full backup succeeds, inspects cleanly, and preserves pending_residual_cash_reconcile in ledger.db
    full_exp = create_backup_archive(
        repo=src_repo,
        profile=src_profile,
        source_secrets=src_secrets,
        backups_dir=src_dir / "backups",
        scope="full",
        data_mode="live",
    )
    full_path = Path(full_exp["backup_path"])
    assert full_path.is_file()
    insp = inspect_backup_source(
        backup_path=str(full_path),
        target_secrets=src_secrets,
        backups_dir=src_dir / "backups",
        imports_dir=src_dir / "imports",
        active_data_mode="live",
    )
    assert insp["compatible"] is True
    assert not insp.get("incompatibility_reasons")

    # connections_config strips ledger-coupled pending_residual_cash_reconcile
    cfg_exp = create_backup_archive(
        repo=src_repo,
        profile=src_profile,
        source_secrets=src_secrets,
        backups_dir=src_dir / "backups",
        scope="connections_config",
        data_mode="live",
    )
    with zipfile.ZipFile(cfg_exp["backup_path"]) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    plaid_entry = next(i for i in manifest["connections_config"]["institutions"] if i["id"] == "plaid_inv")
    assert "pending_residual_cash_reconcile" not in (plaid_entry.get("config") or {})

    # Malformed payloads (bad date, non-string ticker, extra key, empty tickers) are strictly rejected
    base_inst = {
        "id": "plaid_inv",
        "name": "Plaid Broker",
        "connector_type": "plaid",
        "country_group": "US",
        "config": {"environment": "production"},
    }
    for bad_pr in (
        {"plaid_acct_1": {"as_of_date": "9999-99-99", "tickers": ["VTI"]}},
        {"plaid_acct_1": {"as_of_date": 1234567890, "tickers": ["VTI"]}},
        {"plaid_acct_1": {"as_of_date": "2026-12-07", "tickers": [123]}},
        {"plaid_acct_1": {"as_of_date": "2026-12-07", "tickers": []}},
        {"plaid_acct_1": {"as_of_date": "2026-12-07", "tickers": ["VTI"], "extra": "x"}},
    ):
        bad_inst = {**base_inst, "config": {"environment": "production", "pending_residual_cash_reconcile": bad_pr}}
        with pytest.raises(ValueError, match="pending_residual_cash_reconcile"):
            validate_and_sanitize_institution(bad_inst)


def test_rental_and_tax_planning_assumptions_backup_roundtrip_and_legacy_fallback(tmp_path: Path) -> None:
    """Full & connections_config backups preserve custom rental/tax assumptions and legacy backups default cleanly."""
    from financial_planner.backup import create_backup_archive, import_backup_source
    from financial_planner.profile import PlanningAssumptions, UserProfile, load_profile, save_profile

    src_dir = tmp_path / "src_pa"
    dst_dir = tmp_path / "dst_pa"
    src_dir.mkdir()
    dst_dir.mkdir()

    src_repo = LedgerRepository(src_dir / "ledger.db")
    dst_repo = LedgerRepository(dst_dir / "ledger.db")
    src_secrets = MemorySecretStore()
    dst_secrets = MemorySecretStore()

    custom_pa = PlanningAssumptions(
        rental_vacancy_rate=0.07,
        rental_maintenance_pct=0.11,
        rental_capex_pct=0.06,
        rental_management_fee_pct=0.09,
        rental_real_growth_rate=0.015,
        effective_income_tax_rate=0.26,
        capital_gains_tax_rate=0.18,
    )
    src_profile = UserProfile(planning_assumptions=custom_pa)
    save_profile(src_dir, src_profile)

    full_exp = create_backup_archive(
        repo=src_repo,
        profile=src_profile,
        source_secrets=src_secrets,
        backups_dir=src_dir / "backups",
        scope="full",
        data_mode="live",
    )
    def _replace_dst(p: UserProfile) -> UserProfile:
        save_profile(dst_dir, p)
        return p

    full_bytes = Path(full_exp["backup_path"]).read_bytes()
    import_backup_source(
        archive_bytes=full_bytes,
        filename="custom_pa_full.zip",
        target_repo=dst_repo,
        current_profile=load_profile(dst_dir),
        replace_profile_fn=_replace_dst,
        target_secrets=dst_secrets,
        backups_dir=dst_dir / "backups",
        imports_dir=dst_dir / "imports",
        active_data_mode="live",
        ensure_default_global_fn=lambda _r: None,
        import_mode="full",
    )
    restored = load_profile(dst_dir).planning_assumptions
    assert restored.rental_vacancy_rate == pytest.approx(0.07)
    assert restored.rental_maintenance_pct == pytest.approx(0.11)
    assert restored.rental_capex_pct == pytest.approx(0.06)
    assert restored.rental_management_fee_pct == pytest.approx(0.09)
    assert restored.rental_real_growth_rate == pytest.approx(0.015)
    assert restored.effective_income_tax_rate == pytest.approx(0.26)
    assert restored.capital_gains_tax_rate == pytest.approx(0.18)

    cfg_exp = create_backup_archive(
        repo=src_repo,
        profile=src_profile,
        source_secrets=src_secrets,
        backups_dir=src_dir / "backups",
        scope="connections_config",
        data_mode="live",
    )
    with zipfile.ZipFile(cfg_exp["backup_path"], "r") as zf:
        from financial_planner.profile import parse_profile_bytes

        cfg_pa = parse_profile_bytes(zf.read("profile.yaml")).planning_assumptions
    assert cfg_pa.rental_vacancy_rate == pytest.approx(0.07)
    assert cfg_pa.rental_maintenance_pct == pytest.approx(0.11)
    assert cfg_pa.effective_income_tax_rate == pytest.approx(0.26)
    assert cfg_pa.capital_gains_tax_rate == pytest.approx(0.18)

    # Legacy backup whose profile.yaml omits all 7 new fields restores cleanly with defaults
    (dst_dir / "backups").mkdir(parents=True, exist_ok=True)
    legacy_zip = dst_dir / "backups" / "legacy_no_rental_tax.zip"
    with zipfile.ZipFile(full_exp["backup_path"], "r") as zin, zipfile.ZipFile(legacy_zip, "w") as zout:
        manifest = json.loads(zin.read("manifest.json").decode("utf-8"))
        legacy_yaml = b"base_currency: USD\nplanning_assumptions:\n  current_age: 44\n  retirement_age: 56\n  life_expectancy: 91\n"
        import hashlib

        manifest["files"]["profile.yaml"] = {
            "sha256": hashlib.sha256(legacy_yaml).hexdigest(),
            "bytes": len(legacy_yaml),
        }
        zout.writestr("manifest.json", json.dumps(manifest))
        zout.writestr("profile.yaml", legacy_yaml)
        zout.writestr("ledger.db", zin.read("ledger.db"))

    import_backup_source(
        backup_path=str(legacy_zip),
        target_repo=dst_repo,
        current_profile=load_profile(dst_dir),
        replace_profile_fn=_replace_dst,
        target_secrets=dst_secrets,
        backups_dir=dst_dir / "backups",
        imports_dir=dst_dir / "imports",
        active_data_mode="live",
        ensure_default_global_fn=lambda _r: None,
        import_mode="full",
    )
    legacy_restored = load_profile(dst_dir).planning_assumptions
    assert legacy_restored.rental_vacancy_rate == pytest.approx(0.05)
    assert legacy_restored.rental_maintenance_pct == pytest.approx(0.08)
    assert legacy_restored.effective_income_tax_rate == pytest.approx(0.22)
    assert legacy_restored.capital_gains_tax_rate == pytest.approx(0.15)
