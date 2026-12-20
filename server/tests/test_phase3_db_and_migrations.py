"""Regression tests for Phase 3 DB repository, declarative migrations, and connector helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from financial_planner.connections_payload import _credentials_present
from financial_planner.connectors.enable_banking import (
    SHARED_ENABLE_BANKING_SECRET_ID,
    resolve_enable_banking_credentials,
)
from financial_planner.db.enums import AccountType, TaxBucket, parse_account_type, parse_tax_bucket
from financial_planner.db.migrations import (
    CURRENT_SCHEMA_VERSION,
    DELETE_ORDER_TABLES,
    MIGRATABLE_ADDITIVE_COLUMNS_BY_TABLE,
    MIGRATION_STEPS,
    SUMMARY_COUNT_TABLES,
    TABLE_DDL_STATEMENTS,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.secrets import MemorySecretStore


def test_declarative_migration_steps_are_contiguous_and_complete() -> None:
    versions = [step.version for step in MIGRATION_STEPS]
    assert versions == list(range(2, CURRENT_SCHEMA_VERSION + 1))
    assert len(TABLE_DDL_STATEMENTS) > 0
    assert set(MIGRATABLE_ADDITIVE_COLUMNS_BY_TABLE) <= set(DELETE_ORDER_TABLES)
    for table_name, cols in MIGRATABLE_ADDITIVE_COLUMNS_BY_TABLE.items():
        assert len(cols) > 0, f"Table {table_name} has no derived additive columns"


def test_delete_order_and_summary_tables_match_schema_tables(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    with repo.connect() as conn:
        schema_tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
    expected_data_tables = schema_tables - {"schema_migrations"}
    assert set(DELETE_ORDER_TABLES) == expected_data_tables
    assert set(SUMMARY_COUNT_TABLES) == expected_data_tables
    # clear_all_data must execute cleanly with foreign_keys=ON
    repo.clear_all_data()


def test_delete_by_id_rejects_unknown_table(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    with pytest.raises(ValueError, match="Unsupported table"):
        repo._delete_by_id("nonexistent_table; DROP TABLE accounts;", "id1")


def test_get_display_fx_rates_uses_single_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.12, "yfinance")
    repo.upsert_fx_rate("2026-04-01", "GBP", "USD", 1.28, "yfinance")

    connect_calls = 0
    orig_connect = repo.connect

    def _counting_connect():
        nonlocal connect_calls
        connect_calls += 1
        return orig_connect()

    monkeypatch.setattr(repo, "connect", _counting_connect)
    rates, as_of = repo.get_display_fx_rates()
    assert connect_calls == 1
    assert rates["USD"] == 1.0
    assert rates["EUR"] == pytest.approx(1.12)
    assert rates["GBP"] == pytest.approx(1.28)
    assert as_of["EUR"] == "2026-04-01"
    assert as_of["JPY"] == "fallback"


def test_new_engine_read_helpers(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    repo.upsert_fx_rate("2026-03-01", "EUR", "USD", 1.08, "yfinance")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "yfinance")
    fx_rows = repo.list_all_fx_rates()
    assert [r["as_of_date"] for r in fx_rows] == ["2026-03-01", "2026-04-01"]

    repo.upsert_institution(
        {
            "id": "inst_bank",
            "name": "Test Bank",
            "connector_type": "simplefin",
            "country_group": "US",
        }
    )
    repo.upsert_account(
        {
            "id": "acct_taxable",
            "institution_id": "inst_bank",
            "name": "Taxable Brokerage",
            "account_type": "brokerage",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 10000.0,
        }
    )
    repo.upsert_property(
        {
            "id": "prop_1",
            "name": "Rental A",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 250000.0,
        }
    )
    doc_id = repo.record_ingested_document(
        {
            "source_type": "local_file",
            "external_id": "doc_pm_1",
            "filename": "owner_2026_03.pdf",
            "file_hash_sha256": "a" * 64,
            "status": "parsed",
            "source_url": "https://drive.google.com/file/d/abc",
        }
    )
    repo.upsert_property_cashflow(
        {
            "property_id": "prop_1",
            "month": "2026-03",
            "currency": "USD",
            "gross_rent": 2000.0,
            "source_document_id": doc_id,
        }
    )
    cf_rows = repo.list_property_cashflows_with_documents()
    assert len(cf_rows) == 1
    assert cf_rows[0]["doc_filename"] == "owner_2026_03.pdf"
    assert cf_rows[0]["doc_source_url"] == "https://drive.google.com/file/d/abc"

    repo.upsert_transaction(
        {
            "account_id": "acct_taxable",
            "external_tx_id": "tx_rent_1",
            "booking_date": "2026-03-05",
            "amount_local": 2000.0,
            "currency": "USD",
            "tx_type": "rent",
            "property_id": "prop_1",
        }
    )
    bank_rows = repo.list_property_bank_transactions()
    assert len(bank_rows) == 1
    assert bank_rows[0]["property_id"] == "prop_1"
    assert bank_rows[0]["tx_type"] == "rent"

    with repo.connect() as conn:
        conn.execute(
            """
            INSERT INTO tax_lots (
                account_id, normalized_ticker, acquired_date, disposed_date,
                quantity, cost_basis_local, cost_basis_usd, proceeds_usd, is_open, source
            ) VALUES ('acct_taxable', 'VTI', '2024-01-10', '2026-02-15', 10, 2000, 2000, 2500, 0, 'test')
            """
        )
    closed = repo.list_closed_tax_lots(start_date="2026-01-01", end_date="2026-12-31")
    assert len(closed) == 1
    assert closed[0]["normalized_ticker"] == "VTI"
    assert closed[0]["proceeds_usd"] == 2500.0


def test_robinhood_mcp_credentials_configured_matches_oauth_loader() -> None:
    inst = {
        "id": "rh_us",
        "name": "Robinhood",
        "connector_type": "robinhood_mcp",
        "country_group": "US",
        "config": {},
    }
    secrets = MemorySecretStore()

    # Empty / corrupt JSON -> False
    secrets.set_secret("rh_us", "oauth_token_json", "{not-json")
    assert _credentials_present(inst, secrets) is False

    # Valid refresh_token without access_token -> True
    secrets.set_secret("rh_us", "oauth_token_json", json.dumps({"refresh_token": "rt_123"}))
    assert _credentials_present(inst, secrets) is True


def test_enable_banking_shared_app_id_override() -> None:
    secrets = MemorySecretStore()
    synthetic_pem = "-----BEGIN " + "PRIVATE KEY-----\nabc"
    secrets.set_secret(SHARED_ENABLE_BANKING_SECRET_ID, "private_key_pem", synthetic_pem)
    app_id, pem, session_id = resolve_enable_banking_credentials(
        secrets, "eb_bank", {}, shared_app_id="shared-app-123"
    )
    assert (app_id, pem, session_id) == ("shared-app-123", synthetic_pem, "")


def test_enum_parsers_strict_and_fallback() -> None:
    assert parse_account_type("taxable") == AccountType.TAXABLE
    assert parse_account_type("unknown_type", strict=False) == AccountType.OTHER
    with pytest.raises(ValueError, match="Unsupported account_type"):
        parse_account_type("unknown_type", strict=True)

    assert parse_tax_bucket("tax_free") == TaxBucket.TAX_FREE
    assert parse_tax_bucket("unknown_bucket", strict=False) == TaxBucket.TAXABLE
    with pytest.raises(ValueError, match="Unsupported tax_bucket"):
        parse_tax_bucket("unknown_bucket", strict=True)
