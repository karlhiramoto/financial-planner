"""Regression and property-based tests for runtime PII and secret redaction."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from financial_planner.connectors.base import redact_secrets
from financial_planner.connectors.broker_snapshot import (
    mask_broker_account_label,
    persist_broker_snapshot,
    resolve_broker_account_id,
)
from financial_planner.connectors.gdrive_statements import (
    _redact_sensitive_preview,
    _sanitize_ingestion_error,
    ingest_document_manifest,
)
from financial_planner.connectors.ibkr import normalize_generic_broker_mcp_payload
from financial_planner.connectors.statement_parsers.ibkr_statement import _should_use_historical_only
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.accounts import compute_accounts_overview
from financial_planner.engines.net_worth import compute_net_worth_summary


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
        ],
        raw_positions=[],
        raw_balances=[],
        raw_transactions=[],
    )
    assert len(parsed["accounts"]) == 3
    names = [a["name"] for a in parsed["accounts"]]
    assert names[0] == "IBKR ...7766"
    assert names[1] == "IBKR ...3344"
    assert names[2] == "Individual ...7788"
    for raw in ("U99887766", "U11223344", "U55667788"):
        assert all(raw not in n for n in names)
    assert mask_broker_account_label("rh_primary") == "rh_primary"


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
        ("DNI titular: 12345678Z", "12345678Z", "[REDACTED-ID]"),
        ("DNI lowercase: 12345678z", "12345678z", "[REDACTED-ID]"),
        ("NIE titular: X1234567L", "X1234567L", "[REDACTED-ID]"),
        ("NIE lowercase: x1234567l", "x1234567l", "[REDACTED-ID]"),
        ("NIF: Y-7654321-T", "Y-7654321-T", "[REDACTED-ID]"),
        ("Card Number: 4111-2222-3333-4444", "4111-2222-3333", "****4444"),
        ("Visa 4111 2222 3333 4444 ending", "4111 2222 3333", "****4444"),
        ("Amex 3782 822463 10005 charged", "3782 822463", "****0005"),
        ("Contact: alice.demo@example.org for billing", "alice.demo@example.org", "[REDACTED-EMAIL]"),
        ("IBAN ES91 2100 0418 4502 0005 1332", "2100 0418", "[REDACTED-IBAN]"),
    ],
)
def test_redact_sensitive_preview_scrubs_pii(raw_text: str, forbidden_fragment: str, expected_marker: str) -> None:
    redacted = _redact_sensitive_preview(raw_text)
    assert forbidden_fragment not in redacted
    assert expected_marker in redacted


def test_redact_sensitive_preview_preserves_dates_amounts_tickers_cards_and_multiline_years() -> None:
    sample = (
        "Statement Date: 2026-12-18 | Ticker: VOO | ISIN: US9229083632 | Amount: $12,345.67 | EUR 9,876.54\n"
        "Card: Visa | Credit Card: Chase Sapphire\n"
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
    assert "2023\n2024\n2025\n2026" in redacted


def test_redact_sensitive_preview_email_regex_is_linear_time() -> None:
    """Adversarial ReDoS check: dot-alternating text without '@' must finish in linear time."""
    payload = "a." * 10_000
    t0 = time.perf_counter()
    out = _redact_sensitive_preview(payload)
    elapsed = time.perf_counter() - t0
    assert out == payload
    assert elapsed < 0.25


@settings(max_examples=50)
@given(
    dni_digits=st.integers(min_value=10_000_000, max_value=99_999_999),
    dni_letter=st.sampled_from(list("ABCDEFGHJKLMNPQRSTVWXYZ")),
    card_g1=st.integers(min_value=1000, max_value=9999),
    card_g2=st.integers(min_value=1000, max_value=9999),
    card_g3=st.integers(min_value=1000, max_value=9999),
    card_g4=st.integers(min_value=1000, max_value=9999),
    sep=st.sampled_from(["-", " "]),
)
def test_redact_sensitive_preview_property_dni_and_cards(
    dni_digits: int,
    dni_letter: str,
    card_g1: int,
    card_g2: int,
    card_g3: int,
    card_g4: int,
    sep: str,
) -> None:
    dni = f"{dni_digits}{dni_letter}"
    card = f"{card_g1}{sep}{card_g2}{sep}{card_g3}{sep}{card_g4}"
    text = f"Titular {dni} pago tarjeta {card} fecha 2026-12-18"
    out = _redact_sensitive_preview(text)
    assert dni not in out
    assert f"{card_g1}{sep}{card_g2}" not in out
    assert f"****{card_g4}" in out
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
