"""Tests for canonical account enums, schema v3 migration, sync-safe overrides,
per-broker/per-bank Accounts Overview engine reconciliation, and MCP protocol contracts.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from financial_planner.db import enums as db_enums
from financial_planner.db import repository as repo_mod
from financial_planner.db.enums import (
    DEFAULT_TAX_BUCKET_BY_TYPE,
    AccountGroup,
    AccountType,
    TaxBucket,
    classify_account_group,
    parse_account_type,
    parse_tax_bucket,
)
from financial_planner.db.repository import CURRENT_SCHEMA_VERSION, LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.engines import net_worth as nw_mod
from financial_planner.engines.accounts import _extract_account_suffix, _mask_external_id, compute_accounts_overview
from financial_planner.engines.net_worth import compute_net_worth_summary
from financial_planner.main import SERVER_API_VERSION, create_server
from financial_planner.secrets import MemorySecretStore


def test_account_enums_strict_writes_graceful_reads_and_reexports(tmp_path: Path) -> None:
    # Every AccountType has a default TaxBucket mapping
    assert set(DEFAULT_TAX_BUCKET_BY_TYPE.keys()) == set(AccountType)
    assert str(AccountType.ROTH_IRA) == "roth_ira"
    assert AccountType.ROTH_IRA == "roth_ira"
    assert str(TaxBucket.TAX_FREE) == "tax_free"
    assert str(AccountGroup.BROKER) == "broker"

    # Backward-compatible re-exports on net_worth.py and repository.py
    for attr in ("BROKER_ACCOUNT_TYPES", "CASH_ACCOUNT_TYPES", "CREDIT_CARD_TYPES", "STANDALONE_DEBT_TYPES"):
        assert getattr(nw_mod, attr) == getattr(db_enums, attr)
        assert getattr(repo_mod, attr) == getattr(db_enums, attr)

    # Strict write parsing rejects invalid values, empty strings, None, and booleans
    assert parse_account_type("  ROTH_IRA ", strict=True) is AccountType.ROTH_IRA
    assert parse_tax_bucket("tax_free", strict=True) is TaxBucket.TAX_FREE
    for bad in ("", "   ", "bogus_type", None, True, 123):  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            parse_account_type(bad, strict=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            parse_tax_bucket(bad, strict=True)  # type: ignore[arg-type]

    # Graceful read parsing falls back cleanly
    assert parse_account_type("legacy_crypto_vault", strict=False) is AccountType.OTHER
    assert parse_tax_bucket("legacy_bucket", strict=False) is TaxBucket.TAXABLE
    assert classify_account_group("legacy_crypto_vault") is AccountGroup.BROKER
    assert classify_account_group("savings") is AccountGroup.BANK
    assert classify_account_group("credit_card") is AccountGroup.DEBT
    assert classify_account_group("loan") is AccountGroup.DEBT

    # Unexpected legacy SQLite rows never crash compute_accounts_overview or compute_net_worth_summary
    repo = LedgerRepository(tmp_path / "legacy_enum.db")
    repo.upsert_institution({"id": "legacy_inst", "name": "Legacy Inst", "connector_type": "manual", "country_group": "US"})
    with repo.connect() as conn:
        conn.execute(
            """
            INSERT INTO accounts (id, institution_id, name, account_type, tax_bucket, currency, balance_local)
            VALUES ('legacy_acct', 'legacy_inst', 'Legacy Account', 'weird_legacy_type', 'weird_bucket', 'USD', 1234.56)
            """
        )
    nw = compute_net_worth_summary(repo, currency="USD")
    ov = compute_accounts_overview(repo, currency="USD")
    assert ov["totals"]["brokers_usd"] == nw["totals"]["brokers_usd"] == pytest.approx(1234.56, abs=0.001)
    acct = ov["broker_institutions"][0]["accounts"][0]
    assert acct["account_type"] == "other"
    assert acct["tax_bucket"] == "taxable"
    assert acct["account_group"] == "broker"


def test_accounts_overview_reconciles_to_exact_cent_with_net_worth(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "reconcile.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))

    # Add edge cases: standalone loan, missing-FX GBP account, zero-balance broker account,
    # user-excluded account, 0-account configured broker & bank, empty gdrive_folder, and market_data_global
    repo.upsert_institution(
        {
            "id": "market_data_global",
            "name": "Daily Market Prices, FX & Benchmarks",
            "connector_type": "market_data",
            "country_group": "GLOBAL",
        }
    )
    repo.upsert_institution(
        {
            "id": "empty_schwab",
            "name": "Configured Empty Broker",
            "connector_type": "schwab_api",
            "country_group": "US",
        }
    )
    repo.upsert_institution(
        {
            "id": "empty_eu_bank",
            "name": "Configured Empty Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
        }
    )
    repo.upsert_institution(
        {
            "id": "empty_gdrive",
            "name": "Empty Drive Folder",
            "connector_type": "gdrive_folder",
            "country_group": "GLOBAL",
        }
    )
    repo.upsert_account(
        {
            "id": "demo_auto_loan",
            "institution_id": "demo_us_bank",
            "name": "Demo Auto Loan",
            "account_type": "loan",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": -15000.0,
        }
    )
    repo.upsert_account(
        {
            "id": "demo_gbp_checking",
            "institution_id": "demo_eu_bank",
            "name": "Demo GBP Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "GBP",
            "balance_local": 1000.0,
        }
    )
    repo.upsert_account(
        {
            "id": "demo_zero_broker",
            "institution_id": "demo_robinhood",
            "name": "Demo Empty Margin",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )
    repo.upsert_account(
        {
            "id": "demo_excluded_savings",
            "institution_id": "demo_us_bank",
            "name": "Demo Kids Custody Savings",
            "account_type": "savings",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 5000.0,
            "include_in_net_worth": False,
        }
    )
    # Add a holding with cost_basis_local == 0 to verify None unrealized P&L
    repo.upsert_holding(
        {
            "account_id": "demo_rh_taxable",
            "as_of_date": "2026-11-27",
            "ticker": "ZERO_CB",
            "normalized_ticker": "ZERO_CB",
            "name": "No Basis Security",
            "asset_category": "Single Stock",
            "currency": "USD",
            "quantity": 10.0,
            "cost_basis_local": 0.0,
            "market_price_local": 25.0,
            "market_value_local": 250.0,
            "market_value_usd": 250.0,
            "market_value_eur": 219.3,
            "source": "test",
        }
    )

    nw = compute_net_worth_summary(repo, currency="USD")
    ov = compute_accounts_overview(repo, currency="USD")

    # 1. Exact cent-for-cent reconciliation with compute_net_worth_summary
    assert ov["totals"]["brokers_usd"] == nw["totals"]["brokers_usd"]
    assert ov["totals"]["net_cash_usd"] == nw["totals"]["cash_usd"]
    assert ov["totals"]["brokers_usd"] == round(
        ov["totals"]["broker_holdings_usd"] + ov["totals"]["broker_cash_usd"], 2
    )
    assert ov["totals"]["net_cash_usd"] == round(
        ov["totals"]["banks_gross_cash_usd"] - ov["totals"]["credit_card_debt_usd"], 2
    )
    assert ov["totals"]["credit_card_debt_usd"] == pytest.approx(2400.0, abs=0.01)
    assert ov["totals"]["standalone_loan_debt_usd"] == pytest.approx(15000.0, abs=0.01)
    assert ov["totals"]["dedup_excluded_count"] == 1
    assert ov["totals"]["zero_balance_accounts_count"] == 1
    assert any("GBP/USD" in w for w in ov["fx_warnings"])

    # 2. Mixed institutions split cleanly across broker_institutions, retirement_institutions, and bank_institutions
    broker_by_id = {g["institution_id"]: g for g in ov["broker_institutions"]}
    retirement_by_id = {g["institution_id"]: g for g in ov["retirement_institutions"]}
    bank_by_id = {g["institution_id"]: g for g in ov["bank_institutions"]}
    assert "demo_eu_bank" not in broker_by_id
    assert "demo_eu_bank" in retirement_by_id
    assert "demo_eu_bank" in bank_by_id
    assert "demo_ibkr" in broker_by_id and "demo_ibkr" in retirement_by_id
    assert "demo_schwab" in broker_by_id and "demo_schwab" in retirement_by_id
    assert [a["id"] for a in retirement_by_id["demo_eu_bank"]["accounts"]] == ["demo_eu_pension"]
    assert {a["id"] for a in bank_by_id["demo_eu_bank"]["accounts"]} == {"demo_eu_checking", "demo_gbp_checking"}
    assert retirement_by_id["demo_eu_bank"]["currencies"]["EUR"] > 0.0
    assert bank_by_id["demo_eu_bank"]["currencies"]["EUR"] == pytest.approx(24000.0, abs=0.01)
    assert bank_by_id["demo_eu_bank"]["currencies"]["GBP"] == pytest.approx(1000.0, abs=0.01)
    assert ov["totals"]["retirement_usd"] == pytest.approx(nw["totals"]["retirement_usd"], abs=0.01)
    assert ov["totals"]["investable_usd"] == pytest.approx(
        ov["totals"]["brokers_usd"] + ov["totals"]["retirement_usd"], abs=0.01
    )

    # 3. Configured 0-account broker/bank surfaced; market_data_global & empty gdrive_folder excluded
    assert "empty_schwab" in broker_by_id
    assert broker_by_id["empty_schwab"]["accounts_count"] == 0
    assert broker_by_id["empty_schwab"]["currencies"] == {}
    assert "empty_eu_bank" in bank_by_id
    assert bank_by_id["empty_eu_bank"]["accounts_count"] == 0
    assert "market_data_global" not in broker_by_id and "market_data_global" not in bank_by_id
    assert "empty_gdrive" not in broker_by_id and "empty_gdrive" not in bank_by_id
    # Non-empty gdrive_folder (`demo_gdrive_docs`) IS surfaced so shadow duplicate can be inspected
    assert "demo_gdrive_docs" in bank_by_id
    shadow = bank_by_id["demo_gdrive_docs"]["accounts"][0]
    assert shadow["excluded_from_net_worth_reason"] == "shadow_duplicate"
    assert bank_by_id["demo_gdrive_docs"]["gross_cash_usd"] == 0.0

    # Excluded-by-user account is visible with reason and excluded from bank totals
    us_bank_accts = {a["id"]: a for a in bank_by_id["demo_us_bank"]["accounts"]}
    assert us_bank_accts["demo_excluded_savings"]["excluded_from_net_worth_reason"] == "excluded_by_user"
    assert us_bank_accts["demo_excluded_savings"]["portfolio_share_pct"] == 0.0

    # 4. available_institutions excludes market_data_global
    avail_ids = {i["id"] for i in ov["available_institutions"]}
    assert "market_data_global" not in avail_ids
    assert {"demo_ibkr", "demo_schwab", "demo_us_bank", "empty_schwab", "empty_eu_bank"} <= avail_ids
    for item in ov["available_institutions"]:
        assert set(item.keys()) == {"id", "name", "connector_type", "country_group"}

    # 5. Holdings sorted by market_value_usd DESC; zero cost basis yields None unrealized P&L
    ibkr_tax = next(a for a in broker_by_id["demo_ibkr"]["accounts"] if a["id"] == "demo_ibkr_taxable")
    mv_list = [h["market_value_usd"] for h in ibkr_tax["holdings"]]
    assert mv_list == sorted(mv_list, reverse=True)
    assert ibkr_tax["holdings"][0]["ticker"] == "VOO"
    assert ibkr_tax["holdings"][0]["account_weight_pct"] > 0.0
    assert ibkr_tax["holdings"][0]["portfolio_weight_pct"] > 0.0
    assert ibkr_tax["holdings"][0]["unrealized_gain_usd"] is not None

    rh_tax = next(a for a in broker_by_id["demo_robinhood"]["accounts"] if a["id"] == "demo_rh_taxable")
    zero_cb_h = next(h for h in rh_tax["holdings"] if h["ticker"] == "ZERO_CB")
    assert zero_cb_h["cost_basis_local"] == 0.0
    assert zero_cb_h["unrealized_gain_usd"] is None
    assert zero_cb_h["unrealized_gain_pct"] is None

    # 6. Net worth institution_summary reconciles cleanly and classifies mixed/broker/retirement/bank
    summary_by_id = {row["institution_id"]: row for row in nw["institution_summary"]}
    assert "market_data_global" not in summary_by_id
    assert "empty_gdrive" not in summary_by_id
    assert "demo_gdrive_docs" not in summary_by_id  # only has a shadow account
    assert summary_by_id["demo_ibkr"]["kind"] == "mixed"
    assert summary_by_id["demo_ibkr"]["has_broker"] is True
    assert summary_by_id["demo_ibkr"]["has_retirement"] is True
    assert summary_by_id["demo_robinhood"]["kind"] == "broker"
    assert summary_by_id["demo_us_bank"]["kind"] == "bank"
    assert summary_by_id["demo_eu_bank"]["kind"] == "mixed"
    assert summary_by_id["demo_eu_bank"]["has_broker"] is False
    assert summary_by_id["demo_eu_bank"]["has_retirement"] is True
    assert summary_by_id["demo_eu_bank"]["has_bank"] is True
    assert summary_by_id["empty_schwab"]["kind"] == "broker"
    assert summary_by_id["empty_eu_bank"]["kind"] == "bank"
    assert round(sum(r["brokers_usd"] for r in nw["institution_summary"]), 2) == nw["totals"]["brokers_usd"]
    assert round(sum(r["retirement_usd"] for r in nw["institution_summary"]), 2) == nw["totals"]["retirement_usd"]
    assert round(sum(r["cash_usd"] for r in nw["institution_summary"]), 2) == nw["totals"]["cash_usd"]


def test_accounts_overview_filters_limits_and_needs_review_count(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "filters.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))
    repo.upsert_account(
        {
            "id": "demo_zero",
            "institution_id": "demo_us_bank",
            "name": "Zero Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )
    repo.upsert_account(
        {
            "id": "demo_closed",
            "institution_id": "demo_us_bank",
            "name": "Closed Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 100.0,
            "active": False,
        }
    )
    repo.record_ingested_document(
        {
            "source_type": "local_import",
            "filename": "unparsed_stmt.pdf",
            "file_hash_sha256": "a" * 64,
            "status": "needs_review",
        }
    )

    # Group filters
    brokers_only = compute_accounts_overview(repo, group="brokers", currency="EUR")
    assert brokers_only["display_currency"] == "EUR"
    assert brokers_only["bank_institutions"] == []
    assert brokers_only["retirement_institutions"] == []
    assert len(brokers_only["broker_institutions"]) == 3
    assert brokers_only["needs_review_documents_count"] == 1

    retirement_only = compute_accounts_overview(repo, group="retirement", currency="USD")
    assert retirement_only["broker_institutions"] == []
    assert retirement_only["bank_institutions"] == []
    assert len(retirement_only["retirement_institutions"]) == 3
    assert all(
        a["account_group"] == "retirement"
        for inst in retirement_only["retirement_institutions"]
        for a in inst["accounts"]
    )

    banks_only = compute_accounts_overview(repo, group="banks")
    assert banks_only["broker_institutions"] == []
    assert banks_only["retirement_institutions"] == []
    assert all(
        a["account_group"] == "bank"
        for inst in banks_only["bank_institutions"]
        for a in inst["accounts"]
    )

    debt_only = compute_accounts_overview(repo, group="debt")
    assert debt_only["broker_institutions"] == []
    assert [a["id"] for inst in debt_only["bank_institutions"] for a in inst["accounts"]] == ["demo_us_card"]

    # Institution filter + holdings_limit_per_account + include_holdings=False
    ibkr_limited = compute_accounts_overview(repo, institution_id="demo_ibkr", holdings_limit_per_account=1)
    assert len(ibkr_limited["broker_institutions"]) == 1
    assert ibkr_limited["bank_institutions"] == []
    tax_acct = next(a for a in ibkr_limited["broker_institutions"][0]["accounts"] if a["id"] == "demo_ibkr_taxable")
    assert tax_acct["holdings_count"] == 5  # true count preserved
    assert len(tax_acct["holdings"]) == 1  # payload sliced
    assert tax_acct["holdings_truncated"] is True

    ibkr_full = compute_accounts_overview(repo, institution_id="demo_ibkr", holdings_limit_per_account=None)
    tax_full = next(a for a in ibkr_full["broker_institutions"][0]["accounts"] if a["id"] == "demo_ibkr_taxable")
    assert tax_full["holdings_count"] == 5
    assert len(tax_full["holdings"]) == 5
    assert tax_full["holdings_truncated"] is False

    ibkr_no_h = compute_accounts_overview(repo, institution_id="demo_ibkr", include_holdings=False)
    tax_no_h = next(a for a in ibkr_no_h["broker_institutions"][0]["accounts"] if a["id"] == "demo_ibkr_taxable")
    assert tax_no_h["holdings"] == []
    assert tax_no_h["holdings_count"] == 5
    assert tax_no_h["holdings_truncated"] is False
    assert tax_no_h["holdings_value_usd"] > 0.0

    # include_zero_balance=False hides zero-balance rows while preserving zero_balance_accounts_count
    no_zero = compute_accounts_overview(repo, include_zero_balance=False)
    assert no_zero["totals"]["zero_balance_accounts_count"] == 1
    all_visible_ids = {
        a["id"]
        for inst in (*no_zero["broker_institutions"], *no_zero["bank_institutions"])
        for a in inst["accounts"]
    }
    assert "demo_zero" not in all_visible_ids
    assert "demo_closed" not in all_visible_ids

    # include_inactive=True surfaces inactive accounts with excluded_from_net_worth_reason="inactive"
    with_inactive = compute_accounts_overview(repo, include_inactive=True)
    us_bank = next(i for i in with_inactive["bank_institutions"] if i["institution_id"] == "demo_us_bank")
    closed = next(a for a in us_bank["accounts"] if a["id"] == "demo_closed")
    assert closed["active"] is False
    assert closed["excluded_from_net_worth_reason"] == "inactive"

    # Validation errors
    with pytest.raises(ValueError):
        compute_accounts_overview(repo, currency="GBP")
    with pytest.raises(ValueError):
        compute_accounts_overview(repo, group="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        compute_accounts_overview(repo, holdings_limit_per_account=-1)


def test_duplicate_name_disambiguation_and_sync_safe_overrides(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "overrides.db")
    repo.upsert_institution({"id": "eu_bank", "name": "Demo EU Bank", "connector_type": "enable_banking", "country_group": "ES"})
    repo.upsert_institution({"id": "us_broker", "name": "Demo US Broker", "connector_type": "schwab_api", "country_group": "US"})
    repo.upsert_institution({"id": "statement_imports", "name": "Statement Imports", "connector_type": "gdrive_folder", "country_group": "GLOBAL"})
    repo.upsert_institution({"id": "market_data_global", "name": "Market Data", "connector_type": "market_data", "country_group": "GLOBAL"})

    # Two accounts at the same bank with identical owner name and distinct masked suffixes
    repo.upsert_account(
        {
            "id": "eb_eu_bank_1001",
            "institution_id": "eu_bank",
            "external_id": "ebih:abcdef1234567890abcdef12",
            "name": "Account Holder",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 5000.0,
        }
    )
    repo.upsert_account(
        {
            "id": "eb_eu_bank_1002",
            "institution_id": "eu_bank",
            "external_id": "ES1200000000000000001002",
            "name": "  account   holder ",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 2500.0,
        }
    )
    # Two accounts with same name & no suffix, differing by currency
    repo.upsert_account(
        {
            "id": "eu_bank_vault_eur",
            "institution_id": "eu_bank",
            "name": "Multi-Currency Vault",
            "account_type": "savings",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 1000.0,
        }
    )
    repo.upsert_account(
        {
            "id": "eu_bank_vault_usd",
            "institution_id": "eu_bank",
            "name": "Multi-Currency Vault",
            "account_type": "savings",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 1000.0,
        }
    )
    # Two accounts where name, suffix, AND currency all collide -> must disambiguate via account id
    repo.upsert_account(
        {
            "id": "eu_bank_dup_a",
            "institution_id": "eu_bank",
            "external_id": "****2001",
            "name": "Shared Vault",
            "account_type": "savings",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 300.0,
        }
    )
    repo.upsert_account(
        {
            "id": "eu_bank_dup_b",
            "institution_id": "eu_bank",
            "external_id": "****2001",
            "name": "Shared Vault",
            "account_type": "savings",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 400.0,
        }
    )
    # Plaid-style hash external_id with Unicode bullet mask in name
    repo.upsert_account(
        {
            "id": "plaid_chase_1",
            "institution_id": "eu_bank",
            "external_id": "plaid:a1b2c3d4e5f6",
            "name": "Demo Checking (\u2022\u2022\u2022\u20223001)",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 1500.0,
        }
    )
    # Imported brokerage account initially under statement_imports
    repo.upsert_account(
        {
            "id": "imp_broker_901",
            "institution_id": "statement_imports",
            "external_id": "U9900901",
            "name": "Broker Account ...901",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 500.0,
        }
    )
    repo.upsert_holding(
        {
            "account_id": "imp_broker_901",
            "as_of_date": "2026-11-27",
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "name": "Vanguard S&P 500 ETF",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 10.0,
            "cost_basis_local": 4000.0,
            "market_price_local": 500.0,
            "market_value_local": 5000.0,
            "market_value_usd": 5000.0,
            "market_value_eur": 4500.0,
            "source": "test",
        }
    )

    ov1 = compute_accounts_overview(repo)
    eu_accts = {a["id"]: a for a in ov1["bank_institutions"][0]["accounts"]}
    assert eu_accts["eb_eu_bank_1001"]["account_suffix"] == "...1001"
    assert eu_accts["eb_eu_bank_1002"]["account_suffix"] == "...1002"
    # Raw IBAN / broker account numbers MUST be masked in emitted external_id
    assert eu_accts["eb_eu_bank_1002"]["external_id"] == "ES...1002"
    assert eu_accts["eb_eu_bank_1001"]["effective_name"] == "Account Holder (...1001)"
    assert eu_accts["eb_eu_bank_1002"]["effective_name"] == "account   holder (...1002)"
    assert eu_accts["eu_bank_vault_eur"]["effective_name"] == "Multi-Currency Vault (EUR)"
    assert eu_accts["eu_bank_vault_usd"]["effective_name"] == "Multi-Currency Vault (USD)"
    # Full collision (name + suffix + currency) falls back to unique account id
    assert eu_accts["eu_bank_dup_a"]["effective_name"] == "Shared Vault (eu_bank_dup_a)"
    assert eu_accts["eu_bank_dup_b"]["effective_name"] == "Shared Vault (eu_bank_dup_b)"
    assert eu_accts["eu_bank_dup_a"]["effective_name"] != eu_accts["eu_bank_dup_b"]["effective_name"]
    # Plaid hash external_id is NOT scraped for hex digits; bullet mask in name wins
    assert eu_accts["plaid_chase_1"]["account_suffix"] == "...3001"
    assert eu_accts["plaid_chase_1"]["external_id"] == "plaid:a1b2c3d4e5f6"

    imp_acct = ov1["broker_institutions"][0]["accounts"][0]
    assert imp_acct["external_id"] == "U...0901"

    # Editing ONLY display_name (even when echoing unchanged type/bucket/institution) keeps lock flags False
    nick_only = repo.update_account_metadata(
        "eb_eu_bank_1001",
        display_name="  Joint Bills  ",
        account_type="checking",
        tax_bucket="cash",
        institution_id="eu_bank",
    )
    assert nick_only["display_name"] == "Joint Bills"
    assert nick_only["account_type_locked"] is False
    assert nick_only["institution_locked"] is False

    # Changing account_type auto-derives default tax_bucket and locks account_type_locked=True
    moved = repo.update_account_metadata(
        "imp_broker_901",
        display_name="My Roth IRA",
        account_type=AccountType.ROTH_IRA,
        institution_id="us_broker",
    )
    assert moved["display_name"] == "My Roth IRA"
    assert moved["account_type"] == "roth_ira"
    assert moved["tax_bucket"] == "tax_free"
    assert moved["account_type_locked"] is True
    assert moved["institution_id"] == "us_broker"
    assert moved["origin_institution_id"] == "statement_imports"
    assert moved["institution_locked"] is True

    # list_latest_holdings reflects COALESCE(display_name, name)
    latest_h = repo.list_latest_holdings(primary_only=True)
    assert latest_h[0]["account_name"] == "My Roth IRA"

    # Subsequent connector upsert_account MUST preserve display_name, locked type/bucket, and locked institution_id
    repo.upsert_account(
        {
            "id": "imp_broker_901",
            "institution_id": "statement_imports",
            "name": "Broker Account ...901 (Resynced)",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 750.0,
        }
    )
    after_sync = repo.get_account("imp_broker_901")
    assert after_sync is not None
    assert after_sync["balance_local"] == 750.0
    assert after_sync["name"] == "Broker Account ...901 (Resynced)"
    assert after_sync["display_name"] == "My Roth IRA"
    assert after_sync["account_type"] == "roth_ira"
    assert after_sync["tax_bucket"] == "tax_free"
    assert after_sync["institution_id"] == "us_broker"
    assert after_sync["account_type_locked"] is True
    assert after_sync["institution_locked"] is True

    # Automated sync on us_broker returning only a different account MUST NOT deactivate institution_locked account!
    repo.upsert_account(
        {
            "id": "us_broker_api_1",
            "institution_id": "us_broker",
            "name": "API Account",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 100.0,
        }
    )
    with repo.immediate_transaction() as conn:
        deactivated = repo.deactivate_missing_institution_accounts(conn, "us_broker", ["us_broker_api_1"])
    assert deactivated == 0
    still_active = repo.get_account("imp_broker_901")
    assert still_active is not None and still_active["active"] is True

    # Empty string display_name clears nickname to NULL
    cleared = repo.update_account_metadata("eb_eu_bank_1001", display_name="   ")
    assert cleared["display_name"] is None

    # reset_overrides=True restores institution_id to origin_institution_id and clears display_name + both lock flags
    reset = repo.update_account_metadata("imp_broker_901", reset_overrides=True)
    assert reset["display_name"] is None
    assert reset["account_type_locked"] is False
    assert reset["institution_id"] == "statement_imports"
    assert reset["origin_institution_id"] == "statement_imports"
    assert reset["institution_locked"] is False
    repo.upsert_account(
        {
            "id": "imp_broker_901",
            "institution_id": "statement_imports",
            "name": "Broker Account ...901",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 800.0,
        }
    )
    unlocked_sync = repo.get_account("imp_broker_901")
    assert unlocked_sync is not None
    assert unlocked_sync["institution_id"] == "statement_imports"
    assert unlocked_sync["account_type"] == "taxable"
    assert unlocked_sync["tax_bucket"] == "taxable"

    # Strict validation checks
    with pytest.raises(ValueError, match="80"):
        repo.update_account_metadata("eb_eu_bank_1001", display_name="A" * 81)
    with pytest.raises(ValueError, match="control"):
        repo.update_account_metadata("eb_eu_bank_1001", display_name="Line1\nLine2")
    with pytest.raises(ValueError):
        repo.update_account_metadata("eb_eu_bank_1001", account_type="not_a_type")
    with pytest.raises(ValueError):
        repo.update_account_metadata("eb_eu_bank_1001", tax_bucket="not_a_bucket")
    with pytest.raises(ValueError, match="market_data_global"):
        repo.update_account_metadata("eb_eu_bank_1001", institution_id="market_data_global")
    with pytest.raises(ValueError, match="not found"):
        repo.update_account_metadata("eb_eu_bank_1001", institution_id="missing_inst")
    with pytest.raises(ValueError, match="boolean"):
        repo.update_account_metadata("eb_eu_bank_1001", include_in_net_worth="true")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="boolean"):
        repo.update_account_metadata("eb_eu_bank_1001", reset_overrides=1)  # type: ignore[arg-type]


def test_debt_sign_normalization_debt_holdings_skip_and_shadow_broker_holdings_count(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "debt_edge.db")
    repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "bank_a", "name": "Demo Bank A", "connector_type": "simplefin", "country_group": "US"})
    repo.upsert_institution({"id": "broker_a", "name": "Demo Broker A", "connector_type": "ibkr_flex", "country_group": "US"})

    # Positive-stored credit card balance (+2400.0) and zero-balance credit card (0.0)
    repo.upsert_account(
        {
            "id": "cc_pos",
            "institution_id": "bank_a",
            "name": "Positive Stored Card",
            "account_type": "credit_card",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": 2400.0,
        }
    )
    repo.upsert_account(
        {
            "id": "cc_zero",
            "institution_id": "bank_a",
            "name": "Zero Card",
            "account_type": "credit_card",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )
    # Attach a stale CHF holding row to a debt account -> must be skipped in BOTH Net Worth and Accounts Overview
    repo.upsert_holding(
        {
            "account_id": "cc_pos",
            "as_of_date": "2026-11-27",
            "ticker": "STALE",
            "normalized_ticker": "STALE",
            "name": "Stale Reclassified Position",
            "asset_category": "Single Stock",
            "currency": "CHF",
            "quantity": 5.0,
            "cost_basis_local": 100.0,
            "market_price_local": 50.0,
            "market_value_local": 250.0,
            "market_value_usd": 250.0,
            "market_value_eur": 227.27,
            "source": "test",
        }
    )
    # Tiny sub-cent credit card balance (0.001) must clamp cleanly to 0.0 (never -0.0)
    repo.upsert_account(
        {
            "id": "cc_tiny",
            "institution_id": "bank_a",
            "name": "Tiny Dust Card",
            "account_type": "credit_card",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": 0.001,
        }
    )
    # Mixed institution with 1 broker holding + 1 debt account carrying a stale CHF holding
    repo.upsert_institution({"id": "mixed_a", "name": "Demo Mixed A", "connector_type": "enable_banking", "country_group": "ES"})
    repo.upsert_account(
        {
            "id": "mixed_pension",
            "institution_id": "mixed_a",
            "name": "Mixed Pension",
            "account_type": "eu_pension",
            "tax_bucket": "eu_pension",
            "currency": "EUR",
            "balance_local": 0.0,
        }
    )
    repo.upsert_holding(
        {
            "account_id": "mixed_pension",
            "as_of_date": "2026-11-27",
            "ticker": "IEUR",
            "normalized_ticker": "IEUR",
            "name": "Euro Index Fund",
            "asset_category": "European Equity",
            "currency": "EUR",
            "quantity": 10.0,
            "cost_basis_local": 500.0,
            "market_price_local": 60.0,
            "market_value_local": 600.0,
            "market_value_usd": 660.0,
            "market_value_eur": 600.0,
            "source": "test",
        }
    )
    repo.upsert_account(
        {
            "id": "mixed_loan",
            "institution_id": "mixed_a",
            "name": "Mixed Personal Loan",
            "account_type": "loan",
            "tax_bucket": "debt",
            "currency": "EUR",
            "balance_local": 1000.0,
        }
    )
    repo.upsert_holding(
        {
            "account_id": "mixed_loan",
            "as_of_date": "2026-11-27",
            "ticker": "STALE_MIXED",
            "normalized_ticker": "STALE_MIXED",
            "name": "Stale Mixed Debt Holding",
            "asset_category": "Single Stock",
            "currency": "CHF",
            "quantity": 2.0,
            "cost_basis_local": 100.0,
            "market_price_local": 50.0,
            "market_value_local": 100.0,
            "market_value_usd": 100.0,
            "market_value_eur": 90.91,
            "source": "test",
        }
    )
    # Primary broker account + shadow/excluded broker account with holdings
    repo.upsert_account(
        {
            "id": "brk_primary",
            "institution_id": "broker_a",
            "name": "Primary Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 100.0,
            "dedup_group": "brk_grp",
            "is_dedup_primary": True,
        }
    )
    repo.upsert_account(
        {
            "id": "brk_shadow",
            "institution_id": "broker_a",
            "name": "Shadow Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 100.0,
            "dedup_group": "brk_grp",
            "is_dedup_primary": False,
        }
    )
    for aid in ("brk_primary", "brk_shadow"):
        repo.upsert_holding(
            {
                "account_id": aid,
                "as_of_date": "2026-11-27",
                "ticker": "VOO",
                "normalized_ticker": "VOO",
                "name": "Vanguard S&P 500 ETF",
                "asset_category": "S&P 500",
                "currency": "USD",
                "quantity": 10.0,
                "cost_basis_local": 4000.0,
                "market_price_local": 500.0,
                "market_value_local": 5000.0,
                "market_value_usd": 5000.0,
                "market_value_eur": 4545.45,
                "source": "test",
            }
        )

    nw = compute_net_worth_summary(repo, currency="USD")
    ov = compute_accounts_overview(repo, currency="USD")

    bank_grp = next(g for g in ov["bank_institutions"] if g["institution_id"] == "bank_a")
    bank_accts = {a["id"]: a for a in bank_grp["accounts"]}
    cc_pos = bank_accts["cc_pos"]
    assert cc_pos["cash_balance_local"] == -2400.0
    assert cc_pos["cash_balance_usd"] == -2400.0
    assert cc_pos["cash_balance_eur"] == round(-2400.0 / 1.10, 2)
    assert cc_pos["total_value_usd"] == -2400.0
    assert cc_pos["holdings"] == []
    assert cc_pos["holdings_count"] == 0
    assert cc_pos["holdings_value_usd"] == 0.0
    assert bank_grp["currencies"] == {"USD": -2400.0}

    cc_zero = bank_accts["cc_zero"]
    assert cc_zero["cash_balance_local"] == 0.0 and not str(cc_zero["cash_balance_local"]).startswith("-")
    assert cc_zero["total_value_usd"] == 0.0 and not str(cc_zero["total_value_usd"]).startswith("-")
    cc_tiny = bank_accts["cc_tiny"]
    assert cc_tiny["cash_balance_local"] == 0.0 and not str(cc_tiny["cash_balance_local"]).startswith("-")
    assert cc_tiny["cash_balance_usd"] == 0.0 and not str(cc_tiny["cash_balance_usd"]).startswith("-")
    assert cc_tiny["total_value_usd"] == 0.0 and not str(cc_tiny["total_value_usd"]).startswith("-")

    # Totals, BrokerInstitutionGroup, and net_worth.institution_summary exclude debt stale holdings & shadow holdings
    assert ov["totals"]["holdings_count"] == 2  # brk_primary + mixed_pension only
    assert ov["totals"]["unique_tickers_count"] == 2
    assert not any("CHF/USD" in w for w in ov["fx_warnings"])
    assert not any("CHF/USD" in w for w in nw["fx_warnings"])

    nw_by_inst = {r["institution_id"]: r for r in nw["institution_summary"]}
    assert nw_by_inst["bank_a"]["holdings_count"] == 0
    assert nw_by_inst["mixed_a"]["kind"] == "mixed"
    assert nw_by_inst["mixed_a"]["holdings_count"] == 1

    broker_grp = next(g for g in ov["broker_institutions"] if g["institution_id"] == "broker_a")
    assert broker_grp["holdings_count"] == 1
    assert broker_grp["holdings_count"] == nw_by_inst["broker_a"]["holdings_count"]
    mixed_ret_grp = next(g for g in ov["retirement_institutions"] if g["institution_id"] == "mixed_a")
    assert mixed_ret_grp["holdings_count"] == nw_by_inst["mixed_a"]["holdings_count"] == 1


def test_iban_and_numeric_external_id_masking_and_suffix_extraction() -> None:
    # Real EU IBANs with hex-letter country prefixes (DE, BE, EE, AD, AE) + [A-F] broker IDs + numeric acct_* IDs
    # MUST be masked and yield ...last4 (never bypassed as opaque hex hashes!)
    cases = [
        ("acct_de", "DE00100000000000001001", "DE...1001", "...1001"),
        ("acct_de_lc", "de00100000000000001001", "de...1001", "...1001"),
        ("acct_be", "BE00100000001002", "BE...1002", "...1002"),
        ("acct_ee", "EE001000000000001003", "EE...1003", "...1003"),
        ("acct_af", "A10000001004", "A...1004", "...1004"),
        ("acct_num", "acct_100000001005", "acct_...1005", "...1005"),
    ]
    for aid, raw_ext, expected_masked, expected_suffix in cases:
        assert _mask_external_id(raw_ext) == expected_masked
        assert _extract_account_suffix(aid, raw_ext, "Account Holder") == expected_suffix

    # Multi-currency Enable Banking ID preserves ...last4 before currency suffix
    assert _extract_account_suffix("openbank_es:openbank_es_1006_eur", None, "Account Holder") == "...1006"

    # Real Enable Banking `ebih:<24hex>:<final_slug>` and multi-pocket hashed slug formats
    ebih_prefix = "ebih:1234567890abcdef12345678"
    assert _mask_external_id(f"{ebih_prefix}:openbank_es_1001") == f"{ebih_prefix}:openbank_es_1001"
    assert _extract_account_suffix("openbank_es:openbank_es_1001", f"{ebih_prefix}:openbank_es_1001", "Checking") == "...1001"
    assert (
        _extract_account_suffix(
            "revolut_es:revolut_es_1001_usd_3f928412",
            f"{ebih_prefix}:revolut_es_1001_usd_3f928412",
            "Revolut (USD)",
        )
        == "...1001"
    )
    assert (
        _extract_account_suffix(
            "revolut_es:revolut_es_1001_usd_3f928412",
            "revolut_es_1001_usd_3f928412",
            "Revolut (USD)",
        )
        == "...1001"
    )
    assert (
        _extract_account_suffix(
            "revolut_es:revolut_es_1001_usd_3f928412_2",
            f"{ebih_prefix}:revolut_es_1001_usd_3f928412_2",
            "Revolut",
        )
        == "...1001"
    )
    assert (
        _extract_account_suffix(
            "openbank_es:openbank_es_ih_a1b2c3d4_eur",
            f"{ebih_prefix}:openbank_es_ih_a1b2c3d4_eur",
            "Checking",
        )
        is None
    )
    assert _extract_account_suffix("n26_eu:n26_eu_eur", f"{ebih_prefix}:n26_eu_eur", "N26 Main") is None

    # Hyphenated account number with trailing check letter is masked while calendar dates stay intact
    assert _mask_external_id("1234-5678A") == "...5678A"
    assert _mask_external_id("stmt_2026-11-27") == "stmt_2026-11-27"

    # Genuine opaque hashes remain skipped for raw digit extraction
    assert _extract_account_suffix("eb_demo_ih_a1b2c3d4", "ebih:abcdef1234567890abcdef12", "Holder") is None
    assert _extract_account_suffix("eb_demo_acct_a1b2c3d4", "eb_demo_acct_a1b2c3d4", "Holder") is None
    assert _extract_account_suffix("plaid_1", "plaid:a1b2c3d4e5f6", "Demo Checking (\u2022\u2022\u2022\u20222001)") == "...2001"
    assert _extract_account_suffix("uuid_1", "550e8400-e29b-41d4-a716-446655440000", "Vault") is None


def test_dedup_excluded_count_upsert_none_safety_and_net_worth_neg_zero_clamp(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "loop3_edges.db")
    repo.upsert_institution({"id": "b1", "name": "Demo Bank", "connector_type": "manual", "country_group": "US"})

    # 1. Sub-cent credit card alone clamps cash_usd to 0.0 (not -0.0) in both Net Worth and Accounts Overview
    repo.upsert_account(
        {
            "id": "dust_cc",
            "institution_id": "b1",
            "name": "Dust Card",
            "account_type": "credit_card",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": 0.001,
        }
    )
    nw_dust = compute_net_worth_summary(repo, currency="USD")
    ov_dust = compute_accounts_overview(repo, currency="USD")
    assert nw_dust["totals"]["cash_usd"] == 0.0 and not str(nw_dust["totals"]["cash_usd"]).startswith("-")
    assert ov_dust["totals"]["net_cash_usd"] == 0.0 and not str(ov_dust["totals"]["net_cash_usd"]).startswith("-")

    # 2. Account with BOTH include_in_net_worth=False and is_dedup_primary=False has reason "excluded_by_user"
    #    and must NOT inflate dedup_excluded_count (matching net_worth.py)
    repo.upsert_account(
        {
            "id": "user_excl_shadow",
            "institution_id": "b1",
            "name": "Excluded Shadow",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 500.0,
            "dedup_group": "grp1",
            "is_dedup_primary": False,
            "include_in_net_worth": False,
        }
    )
    nw_after = compute_net_worth_summary(repo, currency="USD")
    ov_after = compute_accounts_overview(repo, currency="USD")
    assert nw_after["dedup_excluded_accounts"] == []
    assert ov_after["totals"]["dedup_excluded_count"] == 0

    # 3. upsert_account with tax_bucket=None defaults to 'taxable'; account_type=None raises IntegrityError
    repo.upsert_account(
        {
            "id": "none_bucket_acct",
            "institution_id": "b1",
            "name": "None Bucket",
            "account_type": "taxable",
            "tax_bucket": None,
            "currency": "USD",
            "balance_local": 100.0,
        }
    )
    saved = repo.get_account("none_bucket_acct")
    assert saved is not None and saved["tax_bucket"] == "taxable"

    with pytest.raises(sqlite3.IntegrityError):
        repo.upsert_account(
            {
                "id": "none_type_acct",
                "institution_id": "b1",
                "name": "None Type",
                "account_type": None,
                "tax_bucket": "taxable",
                "currency": "USD",
            }
        )


def test_schema_v2_to_v3_migration_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v2.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA foreign_keys = ON;
        CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_migrations(version, applied_at) VALUES (2, '2026-06-01T00:00:00Z');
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
            category_locked INTEGER NOT NULL DEFAULT 0,
            tx_type TEXT NOT NULL DEFAULT 'spend', is_internal_transfer INTEGER NOT NULL DEFAULT 0,
            transfer_pair_tx_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
            is_recurring INTEGER NOT NULL DEFAULT 0,
            property_id TEXT REFERENCES properties(id) ON DELETE SET NULL,
            source TEXT NOT NULL,
            source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
            UNIQUE(account_id, external_tx_id)
        );
        INSERT INTO institutions(id, name, connector_type) VALUES ('v2_bank', 'V2 Bank', 'manual');
        INSERT INTO accounts(id, institution_id, name, account_type, tax_bucket, balance_local)
            VALUES ('v2_chk', 'v2_bank', 'V2 Checking', 'checking', 'cash', 1234.0);
        """
    )
    conn.commit()
    conn.close()

    assert CURRENT_SCHEMA_VERSION == 8
    repo = LedgerRepository(db_path)
    acct = repo.get_account("v2_chk")
    assert acct is not None
    assert acct["balance_local"] == pytest.approx(1234.0)
    assert acct["display_name"] is None
    assert acct["account_type_locked"] is False
    assert acct["institution_locked"] is False
    assert acct["origin_institution_id"] is None

    # Moving a v2-migrated account captures original institution_id and reset_overrides restores it cleanly
    repo.upsert_institution({"id": "v2_other", "name": "V2 Other Bank", "connector_type": "manual", "country_group": "US"})
    moved_v2 = repo.update_account_metadata("v2_chk", institution_id="v2_other")
    assert moved_v2["institution_id"] == "v2_other"
    assert moved_v2["origin_institution_id"] == "v2_bank"
    assert moved_v2["institution_locked"] is True
    reset_v2 = repo.update_account_metadata("v2_chk", reset_overrides=True)
    assert reset_v2["institution_id"] == "v2_bank"
    assert reset_v2["origin_institution_id"] == "v2_bank"
    assert reset_v2["institution_locked"] is False

    with repo.connect() as c:
        versions = [r["version"] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]
        assert versions == [2, 3, 4, 5, 6, 7, 8]

    # Re-opening is idempotent
    repo2 = LedgerRepository(db_path)
    assert repo2.get_account("v2_chk") is not None


async def test_mcp_accounts_tools_dashboard_and_app_update_account(tmp_path: Path) -> None:
    assert SERVER_API_VERSION == 12
    mcp, runtime = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}

    # 1. Tool registration & visibility & enum schema
    assert "get_accounts_overview" in by_name
    assert "app_update_account" in by_name
    assert by_name["app_update_account"].meta == {"ui": {"visibility": ["app"]}}
    update_schema_str = str(by_name["app_update_account"].parameters)
    assert "roth_ira" in update_schema_str
    assert "tax_free" in update_schema_str

    # 2. Model-facing get_accounts_overview
    ov_res = await mcp.call_tool("get_accounts_overview", {"currency": "USD", "group": "all"})
    ov = ov_res.structured_content
    assert ov["display_currency"] == "USD"
    assert len(ov["broker_institutions"]) == 3
    assert len(ov["retirement_institutions"]) == 3
    assert len(ov["bank_institutions"]) >= 2

    # 3. Dashboard state + open_financial_dashboard for tab="accounts"
    state_res = await mcp.call_tool("app_get_dashboard_state", {"tab": "accounts", "currency": "EUR"})
    state = state_res.structured_content
    assert state["server_api_version"] == 12
    assert "app_update_account" in state["server_app_tools"]
    assert {"app_set_ticker_category", "app_import_ticker_categories", "app_reclassify_holdings"} <= set(
        state["server_app_tools"]
    )
    assert state["accounts_overview"]["display_currency"] == "EUR"
    assert isinstance(state["ticker_categories"], list)
    assert isinstance(state["available_categories"], list)
    assert "S&P 500" in state["available_categories"]
    assert state["accounts_overview"]["available_categories"] == state["available_categories"]

    dash_res = await mcp.call_tool("open_financial_dashboard", {"tab": "accounts", "currency": "USD"})
    assert "accounts_overview" in dash_res.structured_content
    assert "institution_summary" in dash_res.structured_content["net_worth"]

    # Unsupported currency in open_financial_dashboard(tab="accounts") clamps to USD (consistent with overview/app state)
    dash_clamped = await mcp.call_tool("open_financial_dashboard", {"tab": "accounts", "currency": "GBP"})
    assert dash_clamped.structured_content["currency"] == "USD"
    assert dash_clamped.structured_content["accounts_overview"]["display_currency"] == "USD"

    # Whitespace-only currency in app_update_account falls back cleanly to profile base_currency (consistent with "")
    ws_upd = await mcp.call_tool(
        "app_update_account",
        {"account_id": "demo_ibkr_roth", "display_name": "Roth Whitespace Test", "currency": "   "},
    )
    assert ws_upd.structured_content["status"] == "ok"
    assert ws_upd.structured_content["accounts_overview"]["display_currency"] == "USD"

    # 4. app_update_account mutates nickname + type -> auto-derives tax_free & refreshes net_worth + snapshot
    before_nw = compute_net_worth_summary(runtime.repo, currency="USD")
    before_tax_free = before_nw["tax_buckets_usd"].get("tax_free", 0.0)

    upd_res = await mcp.call_tool(
        "app_update_account",
        {
            "account_id": "demo_ibkr_taxable",
            "display_name": "IBKR Main Converted",
            "account_type": "roth_ira",
            "currency": "USD",
        },
    )
    upd = upd_res.structured_content
    assert upd["status"] == "ok"
    assert upd["account"]["display_name"] == "IBKR Main Converted"
    assert upd["account"]["account_type"] == "roth_ira"
    assert upd["account"]["tax_bucket"] == "tax_free"
    assert upd["account"]["account_type_locked"] is True
    assert upd["net_worth"]["tax_buckets_usd"]["tax_free"] > before_tax_free
    assert upd["accounts_overview"]["totals"]["brokers_usd"] == upd["net_worth"]["totals"]["brokers_usd"]

    # Verify today's net_worth_snapshots row was persisted
    snapshots = runtime.repo.list_net_worth_snapshots()
    assert snapshots[-1]["as_of_date"] == upd["net_worth"]["as_of_date"]

    # app_update_account masks raw IBANs / long numbers in returned account.external_id
    runtime.repo.upsert_account(
        {
            "id": "demo_de_iban_acct",
            "institution_id": "demo_eu_bank",
            "external_id": "DE00100000000000001009",
            "name": "Demo DE Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 500.0,
        }
    )
    iban_upd = await mcp.call_tool(
        "app_update_account",
        {"account_id": "demo_de_iban_acct", "display_name": "DE Main"},
    )
    assert iban_upd.structured_content["account"]["external_id"] == "DE...1009"
    # Stored SQLite external_id stays intact for connector sync matching
    stored = runtime.repo.get_account("demo_de_iban_acct")
    assert stored is not None and stored["external_id"] == "DE00100000000000001009"

    # 5. Strict validation rejects invalid arguments
    for bad_args in (
        {"account_id": "demo_ibkr_roth", "account_type": "invalid_type"},
        {"account_id": "demo_ibkr_roth", "tax_bucket": "invalid_bucket"},
        {"account_id": "demo_ibkr_roth", "institution_id": "market_data_global"},
        {"account_id": "demo_ibkr_roth", "institution_id": "nonexistent_inst"},
        {"account_id": "demo_ibkr_roth", "include_in_net_worth": "yes"},
        {"account_id": "demo_ibkr_roth", "reset_overrides": "true"},
        {"account_id": "demo_ibkr_roth", "display_name": "x" * 81},
        {"account_id": "demo_ibkr_roth", "display_name": "bad\x00char"},
        {"account_id": "demo_ibkr_roth", "currency": "GBP"},
        {"account_id": "does_not_exist", "display_name": "Ghost"},
    ):
        with pytest.raises(Exception):
            await mcp.call_tool("app_update_account", bad_args)


def test_origin_institution_id_and_reset_overrides_deleted_origin_cases(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "reset_origin.db")
    repo.upsert_institution(
        {"id": "us_broker", "name": "Demo US Broker", "connector_type": "schwab_api", "country_group": "US"}
    )
    repo.upsert_institution(
        {"id": "old_broker", "name": "Demo Old Broker", "connector_type": "ibkr_flex", "country_group": "US"}
    )
    repo.upsert_institution(
        {
            "id": "statement_imports",
            "name": "Statement Imports (Drive / Local)",
            "connector_type": "gdrive_folder",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
        }
    )

    # 1. Statement-imported account moved to us_broker, then statement_imports deleted ->
    #    moved account survives (no FK cascade on origin_institution_id), and reset_overrides recreates statement_imports
    repo.upsert_account(
        {
            "id": "stmt_acct_1",
            "institution_id": "statement_imports",
            "name": "Imported Roth",
            "account_type": "roth_ira",
            "tax_bucket": "tax_free",
            "currency": "USD",
            "balance_local": 1500.0,
        }
    )
    moved_stmt = repo.update_account_metadata(
        "stmt_acct_1", display_name="Moved Roth", institution_id="us_broker"
    )
    assert moved_stmt["institution_id"] == "us_broker"
    assert moved_stmt["origin_institution_id"] == "statement_imports"
    assert moved_stmt["institution_locked"] is True

    deleted, deleted_count = repo.delete_institution("statement_imports")
    assert deleted is True and deleted_count == 0
    assert repo.get_institution("statement_imports") is None
    assert repo.get_account("stmt_acct_1") is not None

    # Invalid target institution alongside reset_overrides must fail before recreating statement_imports
    with pytest.raises(ValueError, match="not found"):
        repo.update_account_metadata("stmt_acct_1", reset_overrides=True, institution_id="does_not_exist")
    assert repo.get_institution("statement_imports") is None

    # Combining reset_overrides=True with an explicit valid target institution must NOT recreate a phantom statement_imports
    moved_reset = repo.update_account_metadata(
        "stmt_acct_1", reset_overrides=True, institution_id="old_broker"
    )
    assert moved_reset["display_name"] is None
    assert moved_reset["institution_id"] == "old_broker"
    assert moved_reset["origin_institution_id"] == "statement_imports"
    assert moved_reset["institution_locked"] is True
    assert repo.get_institution("statement_imports") is None

    restored_stmt = repo.update_account_metadata("stmt_acct_1", reset_overrides=True)
    assert restored_stmt["display_name"] is None
    assert restored_stmt["institution_id"] == "statement_imports"
    assert restored_stmt["origin_institution_id"] == "statement_imports"
    assert restored_stmt["institution_locked"] is False
    recreated_inst = repo.get_institution("statement_imports")
    assert recreated_inst is not None
    assert recreated_inst["name"] == "Statement Imports (Drive / Local)"
    assert recreated_inst["connector_type"] == "gdrive_folder"
    assert recreated_inst["country_group"] == "GLOBAL"
    assert recreated_inst["require_vpn_match"] is False

    # 2. Auto-assigned imported account inserted with origin_institution_id='statement_imports' & institution_locked=True
    #    when statement_imports does not exist -> reset_overrides recreates statement_imports & restores it
    repo.delete_institution("statement_imports")
    repo.upsert_account(
        {
            "id": "stmt_auto_assigned",
            "institution_id": "us_broker",
            "origin_institution_id": "statement_imports",
            "institution_locked": True,
            "name": "Auto-Assigned CSV Account",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 2500.0,
        }
    )
    restored_auto = repo.update_account_metadata("stmt_auto_assigned", reset_overrides=True)
    assert restored_auto["institution_id"] == "statement_imports"
    assert restored_auto["institution_locked"] is False
    assert repo.get_institution("statement_imports") is not None

    # 3. Account moved from a non-statement_imports origin that is later deleted ->
    #    reset_overrides clears display_name & account_type_locked, keeps institution_id AND institution_locked=True
    #    so a synced target institution never deactivates the account!
    repo.upsert_account(
        {
            "id": "old_broker_acct",
            "institution_id": "old_broker",
            "name": "Legacy Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 4200.0,
        }
    )
    repo.update_account_metadata(
        "old_broker_acct",
        display_name="Moved Legacy",
        account_type=AccountType.ROTH_IRA,
        institution_id="us_broker",
    )
    del_old, del_old_cnt = repo.delete_institution("old_broker")
    assert del_old is True and del_old_cnt == 0
    assert repo.get_institution("old_broker") is None

    reset_deleted_origin = repo.update_account_metadata("old_broker_acct", reset_overrides=True)
    assert reset_deleted_origin["display_name"] is None
    assert reset_deleted_origin["account_type_locked"] is False
    assert reset_deleted_origin["institution_id"] == "us_broker"
    assert reset_deleted_origin["origin_institution_id"] == "old_broker"
    assert reset_deleted_origin["institution_locked"] is True

    # Sync on us_broker returning only an unrelated API account MUST NOT deactivate old_broker_acct
    repo.upsert_account(
        {
            "id": "us_broker_api_only",
            "institution_id": "us_broker",
            "name": "US Broker API Account",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 300.0,
        }
    )
    with repo.immediate_transaction() as conn:
        deactivated = repo.deactivate_missing_institution_accounts(conn, "us_broker", ["us_broker_api_only"])
    assert deactivated == 0
    surviving = repo.get_account("old_broker_acct")
    assert surviving is not None and surviving["active"] is True


def test_accounts_overview_holding_category_locked_and_available_categories(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "acct_cat_locks.db")
    repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Demo Broker", "connector_type": "ibkr_flex", "country_group": "US"})
    repo.upsert_account(
        {
            "id": "b1_tax",
            "institution_id": "b1",
            "name": "Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 500.0,
        }
    )
    repo.upsert_holding(
        {
            "account_id": "b1_tax",
            "as_of_date": "2026-11-27",
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "name": "Vanguard S&P 500 ETF",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 10.0,
            "cost_basis_local": 4000.0,
            "market_price_local": 500.0,
            "market_value_local": 5000.0,
            "market_value_usd": 5000.0,
            "market_value_eur": 4545.45,
            "source": "test",
        }
    )
    # Legacy unnormalized ticker "BRK B" should match canonical override "BRK-B"
    repo.upsert_holding(
        {
            "account_id": "b1_tax",
            "as_of_date": "2026-11-27",
            "ticker": "BRK B",
            "normalized_ticker": "BRK B",
            "name": "Synthetic Class B Shares",
            "asset_category": "US Equity",
            "currency": "USD",
            "quantity": 5.0,
            "cost_basis_local": 2000.0,
            "market_price_local": 450.0,
            "market_value_local": 2250.0,
            "market_value_usd": 2250.0,
            "market_value_eur": 2045.45,
            "source": "test",
        }
    )

    ov_before = compute_accounts_overview(repo, currency="USD")
    h_before = {h["ticker"]: h for h in ov_before["broker_institutions"][0]["accounts"][0]["holdings"]}
    assert h_before["VOO"]["category_locked"] is False
    assert h_before["BRK B"]["category_locked"] is False
    assert "S&P 500" in ov_before["available_categories"]
    assert "US Equity" in ov_before["available_categories"]

    repo.set_ticker_category("BRK-B", "Core Compounders", source="user")

    ov_after = compute_accounts_overview(repo, currency="USD")
    h_after = {h["ticker"]: h for h in ov_after["broker_institutions"][0]["accounts"][0]["holdings"]}
    assert h_after["VOO"]["category_locked"] is False
    assert h_after["BRK B"]["category_locked"] is True
    assert h_after["BRK B"]["asset_category"] == "Core Compounders"
    assert "Core Compounders" in ov_after["available_categories"]


def test_retirement_split_classification_other_tax_buckets_and_downstream_continuity(tmp_path: Path) -> None:
    """Verify tax_bucket-aligned Retirement classification, other-account tax_buckets_usd, and downstream continuity."""
    from financial_planner.engines.accumulation import simulate_working_years_plan
    from financial_planner.engines.analyst import analyze_portfolio_performance
    from financial_planner.engines.net_worth import infer_empty_institution_kind
    from financial_planner.profile import UserProfile

    # 1. Per-account classification aligned with tax_bucket (cash/debt always take precedence)
    assert classify_account_group("401k") is AccountGroup.RETIREMENT
    assert classify_account_group("traditional_ira") is AccountGroup.RETIREMENT
    assert classify_account_group("roth_ira") is AccountGroup.RETIREMENT
    assert classify_account_group("eu_pension") is AccountGroup.RETIREMENT
    assert classify_account_group("taxable") is AccountGroup.BROKER
    assert classify_account_group("bond") is AccountGroup.BROKER
    assert classify_account_group("bond", tax_bucket="tax_deferred") is AccountGroup.RETIREMENT
    assert classify_account_group("other", tax_bucket="tax_free") is AccountGroup.RETIREMENT
    assert classify_account_group("other", tax_bucket="taxable") is AccountGroup.BROKER
    assert classify_account_group("checking", tax_bucket="tax_free") is AccountGroup.BANK
    assert classify_account_group("credit_card", tax_bucket="tax_deferred") is AccountGroup.DEBT

    # 2. Empty retirement institution inference (no false positive on bare "Roth")
    assert infer_empty_institution_kind(
        {"id": "trp_401k", "name": "T. Rowe Price", "connector_type": "browser_fallback", "config": {"parser_hint": "troweprice_csv"}}
    ) == "retirement"
    assert infer_empty_institution_kind(
        {"id": "san_pen", "name": "Santander Plan de Pensiones", "connector_type": "browser_fallback", "config": {}}
    ) == "retirement"
    assert infer_empty_institution_kind(
        {"id": "roth_cap", "name": "Roth Capital Partners", "connector_type": "browser_fallback", "config": {}}
    ) == "broker"
    assert infer_empty_institution_kind(
        {"id": "ira_advisors", "name": "Ira Smith Advisors", "connector_type": "browser_fallback", "config": {}}
    ) == "broker"
    for plan_name in ("Vanguard IRA", "Vanguard Roth IRA", "Fidelity roth ira", "Fidelity 403(b)", "State 457b Plan", "Acme 401(k) Plan"):
        assert infer_empty_institution_kind(
            {"id": "plan", "name": plan_name, "connector_type": "browser_fallback", "config": {}}
        ) == "retirement", plan_name

    # 3. `other` account populates tax_buckets_usd & downstream analyst/accumulation stay continuous across v7->v8
    repo = LedgerRepository(tmp_path / "split_continuity.db")
    repo.upsert_fx_rate("2026-01-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "ibkr", "name": "IBKR", "connector_type": "ibkr_flex", "country_group": "US"})
    repo.upsert_account(
        {"id": "ibkr_tax", "institution_id": "ibkr", "name": "IBKR Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 60000.0}
    )
    repo.upsert_account(
        {"id": "ibkr_roth", "institution_id": "ibkr", "name": "IBKR Roth", "account_type": "roth_ira", "tax_bucket": "tax_free", "currency": "USD", "balance_local": 30000.0}
    )
    repo.upsert_account(
        {"id": "ibkr_other_hsa", "institution_id": "ibkr", "name": "IBKR HSA", "account_type": "other", "tax_bucket": "tax_free", "currency": "USD", "balance_local": 10000.0}
    )

    nw = compute_net_worth_summary(repo, currency="USD")
    assert nw["totals"]["brokers_usd"] == pytest.approx(60000.0)
    assert nw["totals"]["retirement_usd"] == pytest.approx(40000.0)
    assert nw["totals"]["investable_usd"] == pytest.approx(100000.0)
    assert nw["tax_buckets_usd"]["taxable"] == pytest.approx(60000.0)
    assert nw["tax_buckets_usd"]["tax_free"] == pytest.approx(40000.0)

    # Legacy v7 snapshot had combined $100k in brokers_usd and $0 in retirement_usd; today splits $60k/$40k -> 0% return!
    repo.upsert_net_worth_snapshot(
        {
            "as_of_date": "2026-01-01",
            "fx_usd_per_eur": 1.10,
            "brokers_usd": 100000.0,
            "retirement_usd": 0.0,
            "cash_usd": 0.0,
            "primary_residence_net_usd": 0.0,
            "rental_real_estate_net_usd": 0.0,
            "total_debt_usd": 0.0,
            "total_usd": 100000.0,
            "total_eur": 90909.09,
            "source": "computed",
        }
    )
    perf = analyze_portfolio_performance(repo, timeframe="ALL", benchmarks=[], currency="USD")
    assert perf["metrics"]["twr_pct"] == pytest.approx(0.0, abs=0.01)

    acc_plan = simulate_working_years_plan(repo, UserProfile(), monthly_surplus_usd=2000.0, horizon_years=5)
    assert acc_plan["summary"]["current_investable_usd"] == pytest.approx(100000.0)
