"""Regression and property-based tests for runtime PII and secret redaction."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from financial_planner.connectors.base import redact_secrets
from financial_planner.connectors.broker_snapshot import (
    mask_broker_account_label,
    mask_broker_account_name,
    persist_broker_snapshot,
    resolve_broker_account_id,
)
from financial_planner.connectors.gdrive_statements import (
    _read_bounded_text_preview,
    _redact_sensitive_preview,
    _sanitize_ingestion_error,
    extract_pdf_preview,
    ingest_document_manifest,
)
from financial_planner.connectors.ibkr import normalize_generic_broker_mcp_payload
from financial_planner.connectors.statement_parsers.ibkr_statement import (
    _resolve_ibkr_institution_id,
    _should_use_historical_only,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.accounts import (
    _extract_account_suffix,
    _is_hash_like_external_id,
    compute_accounts_overview,
)
from financial_planner.engines.net_worth import compute_net_worth_summary
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore


def _make_repo(tmp_path: Path) -> LedgerRepository:
    return LedgerRepository(tmp_path / "pii_test.db")


# ── 1. Broker Account IDs & Fallback Names ────────────────────────────────────


def test_persist_broker_snapshot_hashes_account_numbers_and_masks_fallback_names(tmp_path: Path) -> None:
    """Raw broker account numbers must never appear in `accounts.id`, `accounts.name`, or engine outputs."""
    repo = _make_repo(tmp_path)
    repo.upsert_institution(
        {
            "id": "ibkr_live",
            "name": "IBKR Live",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "enabled": True,
        }
    )

    raw_acct_1 = "U9876543"
    raw_acct_2 = "876543210"
    parsed = {
        "accounts": [
            {
                "external_id": raw_acct_1,
                "name": "IBKR (...6543)",
                "account_type": "taxable",
                "tax_bucket": "taxable",
                "currency": "USD",
                "balance_local": 1500.0,
                "balance_as_of": "2026-12-18",
            }
        ],
        "holdings": [
            {
                "account_external_id": raw_acct_1,
                "ticker": "VOO",
                "normalized_ticker": "VOO",
                "name": "Vanguard S&P 500 ETF",
                "quantity": 10.0,
                "cost_basis_local": 5000.0,
                "market_price_local": 550.0,
                "market_value_local": 5500.0,
                "currency": "USD",
                "as_of_date": "2026-12-18",
            },
            # Holding referencing an account missing from `accounts` triggers fallback creation
            {
                "account_external_id": raw_acct_2,
                "ticker": "BND",
                "normalized_ticker": "BND",
                "name": "Vanguard Total Bond Market ETF",
                "quantity": 20.0,
                "cost_basis_local": 1400.0,
                "market_price_local": 72.0,
                "market_value_local": 1440.0,
                "currency": "USD",
                "as_of_date": "2026-12-18",
            },
        ],
        "tax_lots": [],
        "transactions": [],
    }

    res = persist_broker_snapshot(repo, inst_id="ibkr_live", source_tag="ibkr_flex", parsed=parsed)
    assert res.status == "ok"

    accounts = repo.list_accounts(active_only=False)
    assert len(accounts) == 2
    for acc in accounts:
        assert raw_acct_1.lower() not in acc["id"].lower()
        assert raw_acct_2 not in acc["id"]
        assert raw_acct_1 not in acc["name"]
        assert raw_acct_2 not in acc["name"]
        assert acc["id"].startswith("ibkr_live_bh_")

    fallback_acc = next(a for a in accounts if a["external_id"] == raw_acct_2)
    assert "...3210" in fallback_acc["name"]

    # Verify engine payloads emitted to LLM/UI contain zero raw account numbers and still preserve suffixes
    overview = compute_accounts_overview(repo)
    nw = compute_net_worth_summary(repo)
    overview_json = json.dumps(overview)
    nw_json = json.dumps(nw)
    assert raw_acct_1 not in overview_json
    assert raw_acct_2 not in overview_json
    assert raw_acct_1 not in nw_json
    assert raw_acct_2 not in nw_json
    assert "...6543" in overview_json
    assert "...3210" in overview_json


def test_persist_broker_snapshot_preserves_legacy_account_id_on_upgrade(tmp_path: Path) -> None:
    """Pre-existing legacy `<inst_id>_<ext>` rows must update in place without duplicating accounts."""
    repo = _make_repo(tmp_path)
    repo.upsert_institution(
        {
            "id": "schwab_api",
            "name": "Schwab API",
            "connector_type": "schwab_api",
            "country_group": "US",
            "enabled": True,
        }
    )
    raw_acct = "12345678"
    legacy_id = f"schwab_api_{raw_acct}"
    repo.upsert_account(
        {
            "id": legacy_id,
            "institution_id": "schwab_api",
            "external_id": raw_acct,
            "name": "Schwab Brokerage (...5678)",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 100.0,
            "balance_as_of": "2026-12-01",
        }
    )

    resolved = resolve_broker_account_id(repo, inst_id="schwab_api", external_id=raw_acct)
    assert resolved == legacy_id

    persist_broker_snapshot(
        repo,
        inst_id="schwab_api",
        source_tag="schwab_api",
        parsed={
            "accounts": [
                {
                    "external_id": raw_acct,
                    "name": "Schwab Brokerage (...5678)",
                    "account_type": "taxable",
                    "tax_bucket": "taxable",
                    "currency": "USD",
                    "balance_local": 250.0,
                    "balance_as_of": "2026-12-18",
                }
            ],
            "holdings": [],
            "tax_lots": [],
            "transactions": [],
        },
    )

    accounts = repo.list_accounts(active_only=False)
    assert len(accounts) == 1
    assert accounts[0]["id"] == legacy_id
    assert accounts[0]["balance_local"] == pytest.approx(250.0)


def test_generic_broker_mcp_masks_account_number_in_default_and_echoed_names() -> None:
    parsed = normalize_generic_broker_mcp_payload(
        broker_prefix="IBKR",
        raw_accounts=[
            {"account_id": "U99887766", "cash_balance": 100.0, "currency": "USD"},
            {"account_id": "U11223344", "name": "U11223344", "cash_balance": 50.0, "currency": "USD"},
            {"account_id": "U55667788", "name": "Individual U55667788", "cash_balance": 25.0, "currency": "USD"},
            {"account_id": "U55667788", "name": "Individual 55667788", "cash_balance": 10.0, "currency": "USD"},
            {"account_id": "U55667788", "name": "Individual u55667788", "cash_balance": 10.0, "currency": "USD"},
            {"account_id": "U55667788", "name": "Account 1234-5678", "cash_balance": 10.0, "currency": "USD"},
            {"account_id": "DU1234567", "name": "Individual DU1234567", "cash_balance": 10.0, "currency": "USD"},
            {"account_id": "DF7654321", "name": "DF7654321", "cash_balance": 10.0, "currency": "USD"},
            {"account_id": "U55667788", "name": "401(k) Plan", "cash_balance": 10.0, "currency": "USD"},
        ],
        raw_positions=[],
        raw_balances=[],
        raw_transactions=[],
    )
    assert len(parsed["accounts"]) == 9
    names = [a["name"] for a in parsed["accounts"]]
    assert names[0] == "IBKR ...7766"
    assert names[1] == "IBKR ...3344"
    assert names[2] == "Individual ...7788"
    assert names[3] == "Individual ...7788"
    assert names[4] == "Individual ...7788"
    assert names[5] == "Account ...5678"
    assert names[6] == "Individual ...4567"
    assert names[7] == "IBKR ...4321"
    assert names[8] == "401(k) Plan"
    for raw in ("U99887766", "U11223344", "U55667788", "55667788", "1234-5678", "DU1234567", "DF7654321"):
        assert all(raw not in n for n in names)
    assert mask_broker_account_label("rh_primary") == "rh_primary"


def test_persist_broker_snapshot_merges_case_variant_external_ids(tmp_path: Path) -> None:
    """Case variants (`U9876543` vs `u9876543`) must resolve to a single hashed broker account."""
    repo = _make_repo(tmp_path)
    repo.upsert_institution(
        {"id": "ibkr_case", "name": "IBKR Case", "connector_type": "ibkr_flex", "country_group": "US", "enabled": True}
    )
    assert resolve_broker_account_id(repo, inst_id="ibkr_case", external_id="U9876543") == resolve_broker_account_id(
        repo, inst_id="ibkr_case", external_id="u9876543"
    )
    res = persist_broker_snapshot(
        repo,
        inst_id="ibkr_case",
        source_tag="ibkr_flex",
        parsed={
            "accounts": [
                {
                    "external_id": "U9876543",
                    "name": "IBKR (...6543)",
                    "account_type": "taxable",
                    "tax_bucket": "taxable",
                    "currency": "USD",
                    "balance_local": 500.0,
                    "balance_as_of": "2026-12-18",
                }
            ],
            "holdings": [
                {
                    "account_external_id": "u9876543",
                    "ticker": "VOO",
                    "normalized_ticker": "VOO",
                    "name": "Vanguard S&P 500 ETF",
                    "quantity": 2.0,
                    "cost_basis_local": 1000.0,
                    "market_price_local": 550.0,
                    "market_value_local": 1100.0,
                    "currency": "USD",
                    "as_of_date": "2026-12-18",
                }
            ],
            "tax_lots": [],
            "transactions": [],
        },
    )
    assert res.status == "ok"
    accounts = repo.list_accounts(active_only=False)
    assert len(accounts) == 1
    holdings = repo.list_latest_holdings()
    assert len(holdings) == 1
    assert holdings[0]["account_id"] == accounts[0]["id"]


def test_resolve_broker_account_id_prefers_own_deterministic_id_over_reassigned_row(tmp_path: Path) -> None:
    """A reassigned account from another institution must not hijack an institution's own deterministic row."""
    repo = _make_repo(tmp_path)
    repo.upsert_institution(
        {"id": "z_ibkr", "name": "Z IBKR", "connector_type": "ibkr_flex", "country_group": "US", "enabled": True}
    )
    raw_acct = "U9876543"
    # Pre-existing reassigned account from statement_imports ('s' < 'z' alphabetically)
    repo.upsert_account(
        {
            "id": "statement_imports_bh_000000000001",
            "institution_id": "z_ibkr",
            "external_id": raw_acct,
            "name": "Reassigned Account",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 10.0,
        }
    )
    # Institution's own legacy account
    own_legacy_id = f"z_ibkr_{raw_acct.lower()}"
    repo.upsert_account(
        {
            "id": own_legacy_id,
            "institution_id": "z_ibkr",
            "external_id": raw_acct,
            "name": "Own Legacy Account",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 20.0,
        }
    )
    assert resolve_broker_account_id(repo, inst_id="z_ibkr", external_id=raw_acct) == own_legacy_id


def test_ibkr_statement_should_use_historical_only_recognizes_hashed_account(tmp_path: Path) -> None:
    """Reverting `_should_use_historical_only` to legacy `inst_ext` lookup would miss hashed `_bh_` accounts."""
    repo = _make_repo(tmp_path)
    repo.upsert_institution(
        {"id": "ibkr_live", "name": "IBKR Live", "connector_type": "ibkr_flex", "country_group": "US", "enabled": True}
    )
    persist_broker_snapshot(
        repo,
        inst_id="ibkr_live",
        source_tag="ibkr_flex",
        parsed={
            "accounts": [
                {
                    "external_id": "U9876543",
                    "name": "IBKR (...6543)",
                    "account_type": "taxable",
                    "tax_bucket": "taxable",
                    "currency": "USD",
                    "balance_local": 500.0,
                    "balance_as_of": "2026-12-18",
                }
            ],
            "holdings": [],
            "tax_lots": [],
            "transactions": [],
        },
    )
    with repo.connect() as conn:
        assert _should_use_historical_only(
            repo,
            inst_id="ibkr_live",
            accounts=[{"external_id": "U9876543", "balance_as_of": "2026-11-01"}],
            conn=conn,
        ) is True
        assert _should_use_historical_only(
            repo,
            inst_id="ibkr_live",
            accounts=[{"external_id": "U9876543", "balance_as_of": "2026-12-18"}],
            conn=conn,
        ) is False


# ── 2. Statement Preview PII Redaction ────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw_text", "forbidden_fragment", "expected_marker"),
    [
        ("Taxpayer SSN: 123-45-6789", "123-45-6789", "[REDACTED-SSN]"),
        ("Taxpayer SSN: 123 45 6789", "123 45 6789", "[REDACTED-SSN]"),
        ("SSN #123 45 6789", "123 45 6789", "[REDACTED-SSN]"),
        ("SSN # 123 45 6789", "123 45 6789", "[REDACTED-SSN]"),
        ("SSN No. 123 45 6789", "123 45 6789", "[REDACTED-SSN]"),
        ("SSN: 123  45  6789", "6789", "[REDACTED-SSN]"),
        ("Social Security Number 123 45 6789", "123 45 6789", "[REDACTED-SSN]"),
        ("Social Security #123 45 6789", "123 45 6789", "[REDACTED-SSN]"),
        ("Tax ID #123 45 6789", "123 45 6789", "[REDACTED-SSN]"),
        ("DNI titular: 12345678Z", "12345678Z", "[REDACTED-ID]"),
        ("DNI lowercase: 12345678z", "12345678z", "[REDACTED-ID]"),
        ("NIE titular: X1234567L", "X1234567L", "[REDACTED-ID]"),
        ("NIE lowercase: x1234567l", "x1234567l", "[REDACTED-ID]"),
        ("NIF: Y-7654321-T", "Y-7654321-T", "[REDACTED-ID]"),
        ("Card Number: 4111-1111-1111-1111", "4111-1111-1111", "****1111"),
        ("Visa 4111 1111 1111 1111 ending", "4111 1111 1111", "****1111"),
        ("Amex 3782 822463 10005 charged", "3782 822463", "****0005"),
        ("Contact: alice.demo@example.org for billing", "alice.demo@example.org", "[REDACTED-EMAIL]"),
        ("IBAN ES91 2100 0418 4502 0005 1332", "2100 0418", "[REDACTED-IBAN]"),
    ],
)
def test_redact_sensitive_preview_scrubs_pii(raw_text: str, forbidden_fragment: str, expected_marker: str) -> None:
    redacted = _redact_sensitive_preview(raw_text)
    assert forbidden_fragment not in redacted
    assert expected_marker in redacted


def test_redact_sensitive_preview_preserves_dates_amounts_tickers_cards_and_table_rows() -> None:
    sample = (
        "Statement Date: 2026-12-18 | Ticker: VOO | ISIN: US9229083632 | Amount: $12,345.67 | EUR 9,876.54\n"
        "Card: Visa | Credit Card: Chase Sapphire\n"
        "Tax Year 2023 2024 2025 2026\n"
        "2026 4500 3200 1805\n"
        "Ref 1000 2000 3000 4001\n"
        "Totals 1000 2000 3000 4000\n"
        "Zeros 0000 0000 0000 0000\n"
        "VOO 100 55 5500.00\n"
        "2023\n2024\n2025\n2026"
    )
    redacted = _redact_sensitive_preview(sample)
    assert "2026-12-18" in redacted
    assert "VOO" in redacted
    assert "US9229083632" in redacted
    assert "$12,345.67" in redacted
    assert "EUR 9,876.54" in redacted
    assert "Card: Visa" in redacted
    assert "Credit Card: Chase Sapphire" in redacted
    assert "Tax Year 2023 2024 2025 2026" in redacted
    assert "2026 4500 3200 1805" in redacted
    assert "Ref 1000 2000 3000 4001" in redacted
    assert "Totals 1000 2000 3000 4000" in redacted
    assert "Zeros 0000 0000 0000 0000" in redacted
    assert "VOO 100 55 5500.00" in redacted
    assert "2023\n2024\n2025\n2026" in redacted


def test_redact_sensitive_preview_email_regex_is_linear_time() -> None:
    """Adversarial ReDoS check: dot-alternating text without '@' must finish in linear time."""
    payload = "a." * 10_000
    t0 = time.perf_counter()
    out = _redact_sensitive_preview(payload)
    elapsed = time.perf_counter() - t0
    assert out == payload
    assert elapsed < 0.25


def _make_luhn_16(prefix15: str) -> str:
    total = 0
    for idx, ch in enumerate(prefix15):
        d = ord(ch) - 48
        if idx % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    check = (10 - (total % 10)) % 10
    return f"{prefix15}{check}"


@settings(max_examples=50)
@given(
    dni_digits=st.integers(min_value=10_000_000, max_value=99_999_999),
    dni_letter=st.sampled_from(list("ABCDEFGHJKLMNPQRSTVWXYZ")),
    card_prefix=st.integers(min_value=400_000_000_000_000, max_value=599_999_999_999_999),
    sep=st.sampled_from(["-", " "]),
)
def test_redact_sensitive_preview_property_dni_and_cards(
    dni_digits: int,
    dni_letter: str,
    card_prefix: int,
    sep: str,
) -> None:
    dni = f"{dni_digits}{dni_letter}"
    pan = _make_luhn_16(str(card_prefix))
    card = sep.join(pan[i : i + 4] for i in range(0, 16, 4))
    text = f"Titular {dni} pago tarjeta {card} fecha 2026-12-18"
    out = _redact_sensitive_preview(text)
    assert dni not in out
    assert f"{pan[:4]}{sep}{pan[4:8]}" not in out
    assert f"****{pan[-4:]}" in out
    assert "2026-12-18" in out


# ── 3. Secret Redaction in Base Connector ─────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "leaked"),
    [
        ('{"secret": "plaid-secret-xyz", "ok": true}', "plaid-secret-xyz"),
        ('{"password": "don\'t-leak-me"}', "don't-leak-me"),
        ('{"secret": "abc\\"tail_secret"}', "tail_secret"),
        ('{\'secret\': \'sec"ret123\'}', 'sec"ret123'),
        ('{"sandbox_secret": "sbx-999", "public_token": "pub-tok-123"}', "sbx-999"),
        ('{"public_token": "pub-tok-123", "link_token": "link-tok-456"}', "pub-tok-123"),
        ('{"link_token": "link-tok-456", "session_id": "sess-789"}', "link-tok-456"),
        ('{"session_id": "sess-789", "id_token": "id-tok-000"}', "sess-789"),
        ("{'access_token': 'py-dict-tok', 'secret': 'py-dict-sec'}", "py-dict-tok"),
        ("{'access_token': 'py-dict-tok', 'secret': 'py-dict-sec'}", "py-dict-sec"),
        ("https://api.example.com/cb?code=oauth_code_123&session_id=sess_abc", "oauth_code_123"),
        ("https://api.example.com/cb?code=oauth_code_123&session_id=sess_abc", "sess_abc"),
        ("https://api.example.com/tok?client_secret=cs_987654", "cs_987654"),
    ],
)
def test_redact_secrets_covers_plaid_oauth_json_dict_and_query_params(raw: str, leaked: str) -> None:
    redacted = redact_secrets(raw)
    assert redacted is not None
    assert leaked not in redacted
    assert "[REDACTED]" in redacted


# ── 4. Ingestion Error Redaction ──────────────────────────────────────────────


def test_sanitize_ingestion_error_redacts_pii_secrets_and_os_paths() -> None:
    os_err = FileNotFoundError(2, "No such file or directory", "/Users/" + "alice_real/private/stmt.pdf")
    sanitized_os = _sanitize_ingestion_error(os_err)
    assert "alice_real" not in sanitized_os
    assert "FileNotFoundError" in sanitized_os

    val_err = ValueError(
        'Failed parsing ' + '/Users/' + 'alice_real/stmt.pdf SSN 123-45-6789 with {"secret": "top-secret-val"}'
    )
    sanitized_val = _sanitize_ingestion_error(val_err)
    assert "alice_real" not in sanitized_val
    assert "[REDACTED-PATH]" in sanitized_val
    assert "123-45-6789" not in sanitized_val
    assert "top-secret-val" not in sanitized_val
    assert "[REDACTED-SSN]" in sanitized_val
    assert "[REDACTED]" in sanitized_val

    # Secret spanning the 2000-char truncation boundary MUST be redacted BEFORE truncation
    tok_prefix = "ya29."
    long_body = ("x" * 1980) + f'{{"access_token": "{tok_prefix}a0AfB_byC_secret_boundary_value_9999"}}' + ("y" * 500)
    sanitized_long = _sanitize_ingestion_error(ValueError(f"bad response: {long_body}"))
    assert "ya29" not in sanitized_long
    assert "secret_boundary_value" not in sanitized_long
    assert len(sanitized_long) <= 2000


def test_ingest_local_documents_redacts_parser_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_repo(tmp_path)
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    doc_path = imports_dir / "bad.csv"
    doc_path.write_text("col1,col2\n1,2\n", encoding="utf-8")

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("Boom on SSN 123-45-6789 and Bearer secretToken999")

    monkeypatch.setattr("financial_planner.connectors.gdrive_statements.dispatch_statement_parser", _boom)
    res = ingest_document_manifest(
        repo,
        source="local_import",
        manifest=[{"local_path": str(doc_path), "filename": "bad.csv"}],
        allowed_root=imports_dir,
    )
    assert len(res["errors"]) == 1
    err_msg = res["errors"][0]["error"]
    assert "123-45-6789" not in err_msg
    assert "secretToken999" not in err_msg
    assert "[REDACTED-SSN]" in err_msg
    assert "[REDACTED]" in err_msg


def test_mask_broker_account_name_handles_all_formats_and_preserves_dates_and_suffixes(tmp_path: Path) -> None:
    """Broker IDs (digit-prefixed, 4-letter prefix, underscore, trailing letter, UUID) are masked while dates/ranges stay intact."""
    assert mask_broker_account_name("Robinhood 5RH11111", "5RH11111", "Robinhood") == "Robinhood ...1111"
    assert mask_broker_account_name("Robinhood 5RH1234", "5RH1234", "Robinhood") == "Robinhood ...1234"
    assert mask_broker_account_name("5RH11111", "5RH11111", "Robinhood") == "Robinhood ...1111"
    assert mask_broker_account_name("Broker ACCT12345678", "ACCT12345678", "Broker") == "Broker ...5678"
    assert mask_broker_account_name("IBKR U1234567A", "U1234567A", "IBKR") == "IBKR ...4567"
    assert mask_broker_account_name("Account 1234-5678A", "1234-5678A", "IBKR") == "Account ...5678"
    assert mask_broker_account_name("IBKR U_9876543", "U_9876543", "IBKR") == "IBKR ...6543"
    assert mask_broker_account_name("Broker 12AB34567", "12AB34567", "Broker") == "Broker ...4567"
    assert mask_broker_account_label("12345678-1234-1234-1234-1234567890ab") == "Account"
    assert (
        mask_broker_account_name(
            "12345678-1234-1234-1234-1234567890ab",
            "12345678-1234-1234-1234-1234567890ab",
            "Robinhood",
        )
        == "Robinhood Account"
    )
    assert mask_broker_account_name("Schwab 2026-12-18", "12345678", "Schwab") == "Schwab 2026-12-18"
    assert mask_broker_account_name("Roth IRA 2020-2025", "U9876543", "IBKR") == "Roth IRA 2020-2025"
    assert mask_broker_account_name("IBKR 2026-12", "U9876543", "IBKR") == "IBKR 2026-12"
    assert mask_broker_account_name("Trust 12-31-2026", "U9876543", "IBKR") == "Trust 12-31-2026"

    # Defense-in-depth inside persist_broker_snapshot + downstream suffix extraction check
    repo = _make_repo(tmp_path)
    repo.upsert_institution(
        {"id": "rh_live", "name": "Robinhood", "connector_type": "robinhood_mcp", "country_group": "US", "enabled": True}
    )
    persist_broker_snapshot(
        repo,
        inst_id="rh_live",
        source_tag="robinhood_mcp",
        parsed={
            "accounts": [
                {
                    "external_id": "5RH987654",
                    "name": "Robinhood Brokerage 5RH987654",
                    "account_type": "taxable",
                    "tax_bucket": "taxable",
                    "currency": "USD",
                    "balance_local": 100.0,
                    "balance_as_of": "2026-12-18",
                },
                {
                    "external_id": "U9876543",
                    "name": "Roth IRA 2020-2025",
                    "account_type": "roth_ira",
                    "tax_bucket": "tax_free",
                    "currency": "USD",
                    "balance_local": 200.0,
                    "balance_as_of": "2026-12-18",
                },
            ],
            "holdings": [],
            "tax_lots": [],
            "transactions": [],
        },
    )
    accts = {a["external_id"]: a for a in repo.list_accounts(active_only=False)}
    assert "5RH987654" not in accts["5RH987654"]["name"]
    assert "...7654" in accts["5RH987654"]["name"]
    assert accts["U9876543"]["name"] == "Roth IRA 2020-2025"

    # Verify year-range nickname did NOT hijack `account_suffix` in `compute_accounts_overview`
    overview = compute_accounts_overview(repo)
    flat_accts = [
        acct
        for inst in (overview["broker_institutions"] + overview["retirement_institutions"])
        for acct in inst["accounts"]
    ]
    roth = next(a for a in flat_accts if a["name"] == "Roth IRA 2020-2025")
    assert roth["account_suffix"] == "...6543"


def test_accounts_engine_recognizes_bh_hash_tail_and_suppresses_fake_suffix() -> None:
    """Anti-tautology test for `bh_[0-9a-f]{12}` in `engines/accounts.py::_ID_HASH_TAIL_RE`."""
    all_digit_bh_id = "ibkr_live_bh_012345678901"
    assert _is_hash_like_external_id(all_digit_bh_id) is True
    assert _extract_account_suffix(all_digit_bh_id, None, "IBKR Brokerage") is None


def test_sanitize_ingestion_error_redacts_double_escaped_windows_user_path() -> None:
    raw = r"Bad file: C:\\Users\\" + r"alice_real\\Documents\\stmt.pdf"
    sanitized = _sanitize_ingestion_error(ValueError(raw))
    assert "alice_real" not in sanitized
    assert "[REDACTED-PATH]" in sanitized


def test_ibkr_statement_resolve_institution_id_is_case_insensitive(tmp_path: Path) -> None:
    """Case-variant external_id in IBKR CSV resolves to the existing IBKR institution rather than splitting."""
    repo = _make_repo(tmp_path)
    repo.upsert_institution(
        {"id": "ibkr_custom", "name": "IBKR Custom", "connector_type": "ibkr_flex", "country_group": "US", "enabled": True}
    )
    persist_broker_snapshot(
        repo,
        inst_id="ibkr_custom",
        source_tag="ibkr_flex",
        parsed={
            "accounts": [
                {
                    "external_id": "u9876543",
                    "name": "IBKR (...6543)",
                    "account_type": "taxable",
                    "tax_bucket": "taxable",
                    "currency": "USD",
                    "balance_local": 50.0,
                    "balance_as_of": "2026-12-18",
                }
            ],
            "holdings": [],
            "tax_lots": [],
            "transactions": [],
        },
    )
    with repo.connect() as conn:
        assert _resolve_ibkr_institution_id(repo, conn, account_external_ids=["U9876543"]) == "ibkr_custom"


def test_read_bounded_text_preview_redacts_pii_crossing_boundary_and_shrinkage(tmp_path: Path) -> None:
    """Tokens spanning `max_chars` or pulled in by >512-char redaction shrinkage must never leak half-sliced."""
    doc_path = tmp_path / "boundary.txt"
    prefix = "A" * 92
    # `123-45-6789` spans offsets 96..107, crossing max_chars=105
    doc_path.write_text(f"{prefix}SSN 123-45-6789 trailing", encoding="utf-8")
    preview = _read_bounded_text_preview(doc_path, max_chars=105)
    assert len(preview) <= 105
    assert "123-45" not in preview
    assert "[REDACTED" in preview
    assert _read_bounded_text_preview(doc_path, max_chars=0) == ""

    # Shrinkage > 512 chars (48 long email lines) + trailing unlabeled SSN & DNI must never leak half-sliced
    shrink_path = tmp_path / "shrinkage.txt"
    email_lines = "Email: very.long.customer.email.address@financialinstitution.example.org\n" * 48
    shrink_path.write_text(f"{email_lines}Trailing 123-45-6789 and 12345678Z\n", encoding="utf-8")
    shrunk_preview = _read_bounded_text_preview(shrink_path, max_chars=3000)
    assert "123-45" not in shrunk_preview
    assert "123456" not in shrunk_preview
    assert "[REDACTED-SSN]" in shrunk_preview
    assert "[REDACTED-ID]" in shrunk_preview

    # Huge single-line files (> 64 KiB) with high redaction shrinkage so the 64 KiB read cut lands
    # inside `[:3000]` — multi-space PII tokens straddling byte 65,536 must never leak half-sliced.
    cases = [
        ("huge_ssn.txt", ("9" * 65_525) + " 123-45-6789 end", "123-45"),
        ("huge_csv_card.txt", ("9" * 65_518) + ", 4111 1111 1111 1111 end", "4111 1111"),
        ("huge_space_card.txt", ("9" * 65_519) + " 4111 1111 1111 1111 end", "4111 1111"),
        ("huge_space_iban.txt", ("9" * 65_519) + " ES91 2100 0418 4502 0005 1332 end", "ES91 2100"),
        ("huge_cr_line.txt", ("9" * 65_519) + "\r4111 1111 1111 1111 end", "4111 1111"),
    ]
    for fname, body, forbidden in cases:
        p = tmp_path / fname
        p.write_text(body, encoding="utf-8")
        out = _read_bounded_text_preview(p, max_chars=3000)
        assert forbidden not in out, f"{fname} leaked '{forbidden}': {out!r}"


def test_extract_pdf_preview_redacts_before_truncating_and_sanitizes_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`extract_pdf_preview` must redact tokens crossing `max_chars`, honor `max_chars=0`, and sanitize errors."""
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 synthetic")

    opened = False

    class _FakePage:
        def __init__(self, text: str) -> None:
            self._text = text

        def extract_text(self) -> str:
            return self._text

    class _FakePdf:
        def __init__(self, text: str) -> None:
            self.pages = [_FakePage(text)]

        def __enter__(self) -> _FakePdf:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    fake_mod = types.ModuleType("pdfplumber")

    def _fake_open(_path: str) -> _FakePdf:
        nonlocal opened
        opened = True
        return _FakePdf(("A" * 92) + "SSN 123-45-6789 trailing")

    fake_mod.open = _fake_open  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pdfplumber", fake_mod)

    # max_chars=0 returns early without invoking pdfplumber
    assert extract_pdf_preview(pdf_path, max_chars=0) == ""
    assert opened is False

    # SSN crossing max_chars=105 is redacted BEFORE slicing
    out = extract_pdf_preview(pdf_path, max_chars=105)
    assert opened is True
    assert len(out) <= 105
    assert "123-45" not in out
    assert "[REDACTED" in out

    # Runtime extraction error redacts secrets and OS paths
    def _boom_open(_path: str) -> Any:
        raise RuntimeError('Broken /Users/' + 'alice_real/stmt.pdf with {"access_token": "tok_pdf_secret_99"}')

    fake_mod.open = _boom_open  # type: ignore[attr-defined]
    err_out = extract_pdf_preview(pdf_path, max_chars=200)
    assert "alice_real" not in err_out
    assert "tok_pdf_secret_99" not in err_out
    assert "[REDACTED-PATH]" in err_out
    assert "[REDACTED]" in err_out

    # Missing file OSError omits user home path
    missing = tmp_path / "missing.pdf"
    miss_out = extract_pdf_preview(missing, max_chars=200)
    assert "FileNotFoundError" in miss_out
    assert str(missing) not in miss_out


def test_import_sheets_bootstrap_precheck_sanitizes_os_and_json_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`tools/sync.py` JSON precheck must omit OS paths on OSError and redact secrets on decode/JSON errors."""
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    imports_dir = runtime.data_dir / "imports"
    imports_dir.mkdir(parents=True, exist_ok=True)
    bad_json = imports_dir / "bad_nw.json"
    bad_json.write_text('{"access_token": "tok_precheck_secret_123"', encoding="utf-8")

    # 1. JSONDecodeError runs redact_secrets on the exception text
    orig_loads = json.loads

    def _boom_loads(_raw: str, *_a: object, **_kw: object) -> Any:
        raise json.JSONDecodeError('Invalid {"access_token": "tok_precheck_secret_123"}', "{}", 0)

    monkeypatch.setattr("financial_planner.tools.sync.json.loads", _boom_loads)
    with pytest.raises(Exception) as exc_json:
        asyncio.run(mcp.call_tool("import_sheets_bootstrap", {"net_worth_json_path": str(bad_json)}))
    msg_json = str(exc_json.value)
    assert "tok_precheck_secret_123" not in msg_json
    assert "[REDACTED]" in msg_json
    monkeypatch.setattr("financial_planner.tools.sync.json.loads", orig_loads)

    # 2. OSError omits raw filesystem path containing user directory
    def _boom_read_text(self: Path, *_a: object, **_kw: object) -> str:
        raise PermissionError(13, "Permission denied", "/Users/" + "alice_real/private/bad_nw.json")

    monkeypatch.setattr(Path, "read_text", _boom_read_text)
    with pytest.raises(Exception) as exc_os:
        asyncio.run(mcp.call_tool("import_sheets_bootstrap", {"net_worth_json_path": str(bad_json)}))
    msg_os = str(exc_os.value)
    assert "alice_real" not in msg_os
    assert "Permission denied" in msg_os
