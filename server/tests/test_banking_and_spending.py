"""Offline tests for Open Banking connectors (Enable Banking, SimpleFIN, Teller) and Spending engine.

All tests run strictly offline using `httpx.MockTransport`, ephemeral in-memory RSA keys/certs
generated dynamically via `cryptography`, and anonymized synthetic fixtures (zero real data).
"""

from __future__ import annotations

import base64
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from financial_planner.connectors.base import SyncOrchestrator
from financial_planner.connectors.enable_banking import (
    EnableBankingConnector,
    build_ais_authorization_payload,
)
from financial_planner.connectors.simplefin import (
    SimpleFinConnector,
    claim_simplefin_setup_token,
)
from financial_planner.connectors.teller import (
    TellerConnector,
    _create_mtls_context,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import DEMO_FX_USD_PER_EUR, seed_demo_data
from financial_planner.engines.spending import (
    analyze_spending,
    apply_categorization_and_dedup,
)
from financial_planner.profile import UserProfile
from financial_planner.secrets import MemorySecretStore


def _generate_ephemeral_rsa_keypair() -> tuple[str, str]:
    """Generate a throwaway in-memory 2048-bit RSA keypair (never committed or written to repo)."""
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return priv_pem, pub_pem


def _generate_ephemeral_self_signed_cert() -> tuple[str, str]:
    """Generate a throwaway in-memory self-signed X.509 cert + key for testing mTLS context loading."""
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-test.example")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(priv.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .sign(priv, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return cert_pem, key_pem


# ── Enable Banking (EU PSD2 AIS-only) Tests ────────────────────────────────


@pytest.mark.asyncio
async def test_enable_banking_rs256_jwt_pagination_consent_warning_and_zero_pis(tmp_path: Path) -> None:
    priv_pem, pub_pem = _generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")

    # 1. AIS authorization helper caps valid_days <= 180 and validates HTTPS redirect
    auth_payload = build_ais_authorization_payload(
        "Demo Euro Bank",
        "es",
        "https://app.financial-planner.example/callback",
        valid_days=365,
    )
    assert auth_payload["access"]["balances"] is True
    assert auth_payload["access"]["transactions"] is True
    assert "payments" not in json.dumps(auth_payload).lower()
    assert auth_payload["aspsp"] == {"name": "Demo Euro Bank", "country": "ES"}
    valid_until_dt = datetime.fromisoformat(auth_payload["access"]["valid_until"].replace("Z", "+00:00"))
    assert (valid_until_dt - datetime.now(timezone.utc)).days <= 180
    with pytest.raises(ValueError, match="HTTPS"):
        build_ais_authorization_payload("Bank", "ES", "http://insecure.example/cb")

    # 2. Configure institution + keyring secret (with special char in session_id to test URL quoting!)
    inst_id = "eu_bank_test"
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Demo Euro Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": {"application_id": "app-demo-123", "session_id": "sess/demo 999"},
        }
    )
    secrets = MemorySecretStore()
    secrets.set_secret(inst_id, "private_key_pem", priv_pem)

    exp_soon = (datetime.now(timezone.utc) + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    verified_jwt_claims: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert "/payment" not in request.url.path.lower()

        auth_hdr = request.headers.get("Authorization", "")
        assert auth_hdr.startswith("Bearer ")
        raw_jwt = auth_hdr.split(" ", 1)[1]
        unverified_hdr = jwt.get_unverified_header(raw_jwt)
        assert unverified_hdr["alg"] == "RS256"
        assert unverified_hdr["kid"] == "app-demo-123"
        claims = jwt.decode(
            raw_jwt,
            pub_pem,
            algorithms=["RS256"],
            audience="api.enablebanking.com",
            issuer="enablebanking.com",
        )
        assert claims["exp"] - claims["iat"] == 3600
        verified_jwt_claims.append(claims)

        raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        if raw_path == "/sessions/sess%2Fdemo%20999":
            return httpx.Response(
                200,
                json={
                    "access": {"valid_until": exp_soon},
                    "accounts": [
                        {
                            "uid": "uid_chk",
                            "account_id": {"iban": "ES9121000418450200051332"},
                            "cash_account_type": "CACC",
                            "currency": "EUR",
                            "name": "Cuenta ES9121000418450200051332",
                        },
                        {
                            "uid": "uid_card",
                            "account_id": {"other": {"identification": "4111222233334444"}},
                            "cash_account_type": "CARD",
                            "currency": "EUR",
                            "name": "Euro Travel Card",
                        },
                    ],
                },
            )
        if raw_path == "/accounts/uid_chk/balances":
            return httpx.Response(
                200,
                json={
                    "balances": [
                        {
                            "balance_type": "CLBD",
                            "balance_amount": {"amount": "4250.50", "currency": "EUR"},
                            "credit_debit_indicator": "CRDT",
                            "reference_date": "2026-06-15",
                        }
                    ]
                },
            )
        if raw_path == "/accounts/uid_card/balances":
            return httpx.Response(
                200,
                json={
                    "balances": [
                        {
                            "balance_type": "CLBD",
                            "balance_amount": {"amount": "320.00", "currency": "EUR"},
                            "credit_debit_indicator": "DBIT",
                            "reference_date": "2026-06-15",
                        }
                    ]
                },
            )
        if raw_path == "/accounts/uid_chk/transactions":
            ck = request.url.params.get("continuation_key")
            if not ck:
                return httpx.Response(
                    200,
                    json={
                        "continuation_key": "page_2_tok",
                        "transactions": [
                            {
                                "entry_reference": "eb_tx_1",
                                "booking_date": "2026-06-10",
                                "transaction_amount": {"amount": "85.40", "currency": "EUR"},
                                "credit_debit_indicator": "DBIT",
                                "creditor": {"name": "Mercadona Valencia"},
                                "remittance_information": ["Weekly Groceries"],
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "transactions": [
                        {
                            "entry_reference": "eb_tx_2",
                            "booking_date": "2026-06-12",
                            "transaction_amount": {"amount": "2400.00", "currency": "EUR"},
                            "credit_debit_indicator": "CRDT",
                            "debtor": {"name": "Demo Employer EU"},
                            "remittance_information": ["Monthly Payroll"],
                        }
                    ]
                },
            )
        if raw_path == "/accounts/uid_card/transactions":
            return httpx.Response(200, json={"transactions": []})
        return httpx.Response(404)

    # Run via SyncOrchestrator to verify `consent_expires_at` survives orchestrator status update!
    connector = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    orch = SyncOrchestrator(repo, UserProfile())
    orch.register(connector)
    summary = await orch.run_sync(country="ES", force=True, skip_vpn_check=True)
    assert summary["overall_status"] == "ok"
    res_dict = summary["results"][0]
    assert res_dict["accounts_updated"] == 2
    assert res_dict["transactions_added"] == 2
    assert any("expires in" in w.lower() for w in res_dict["warnings"])
    assert len(verified_jwt_claims) >= 5

    accounts = {a["account_type"]: a for a in repo.list_accounts()}
    assert "ES9121000418450200051332" not in json.dumps(accounts)
    assert accounts["checking"]["external_id"].endswith("1332")
    assert accounts["checking"]["balance_local"] == pytest.approx(4250.50)
    assert accounts["credit_card"]["balance_local"] == pytest.approx(-320.00)
    assert accounts["credit_card"]["tax_bucket"] == "debt"
    assert repo.list_institutions()[0]["consent_expires_at"] == exp_soon

    # 3. Pagination cycle detection (A -> B -> A must stop in 3 requests, NOT 20!)
    tx_calls = 0

    def cycle_handler(request: httpx.Request) -> httpx.Response:
        nonlocal tx_calls
        p = request.url.path
        if p.startswith("/sessions/"):
            return httpx.Response(200, json={"accounts": [{"uid": "u1", "cash_account_type": "CACC", "currency": "EUR"}]})
        if p.endswith("/balances"):
            return httpx.Response(200, json={"balances": []})
        tx_calls += 1
        ck = request.url.params.get("continuation_key")
        next_ck = "A" if ck is None else ("B" if ck == "A" else "A")
        return httpx.Response(200, json={"continuation_key": next_ck, "transactions": []})

    cycle_conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(cycle_handler))
    res_cycle = await cycle_conn.sync(repo.list_institutions()[0], repo, force=True)
    assert res_cycle.status == "ok"
    assert tx_calls == 3  # page 1 (-> A), page 2 (A -> B), page 3 (B -> A cycle stopped!)
    assert any("cycle" in w.lower() for w in res_cycle.warnings)

    # 4. Expired consent (never clobbers last_sync_status/last_sync_error mid-sync!) + HTTP 401/403
    repo.update_institution_sync_state(inst_id, status="error", error="prior_error")
    expired_iso = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    expired_conn = EnableBankingConnector(
        secrets,
        http_transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"access": {"valid_until": expired_iso}, "accounts": []})
        ),
    )
    res_exp = await expired_conn.sync(repo.list_institutions()[0], repo, force=True)
    assert res_exp.status == "needs_consent"
    assert repo.list_institutions()[0]["last_sync_status"] == "error"
    assert repo.list_institutions()[0]["last_sync_error"] == "prior_error"
    assert repo.list_institutions()[0]["consent_expires_at"] == expired_iso

    unauth_conn = EnableBankingConnector(
        secrets,
        http_transport=httpx.MockTransport(lambda req: httpx.Response(401, json={"message": "Unauthorized"})),
    )
    assert (await unauth_conn.sync(repo.list_institutions()[0], repo, force=True)).status == "needs_consent"

    # Malformed tx_lookback_days returns clean SyncResult(status="error") instead of raising
    bad_cfg_inst = {**repo.list_institutions()[0], "config": {"application_id": "app-demo-123", "session_id": "s1", "tx_lookback_days": "not_an_int"}}
    res_bad_cfg = await unauth_conn.sync(bad_cfg_inst, repo, force=True)
    assert res_bad_cfg.status == "error"


# ── SimpleFIN Bridge Tests ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_simplefin_setup_token_auto_claim_classification_and_ssrf_guards(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")
    secrets = MemorySecretStore()
    inst_id = "us_bank_sf"
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Demo US Bank (SimpleFIN)",
            "connector_type": "simplefin",
            "country_group": "US",
        }
    )

    # 1. SSRF / host-validation guards on claim_simplefin_setup_token
    local_tok = base64.b64encode(b"http://127.0.0.1:9999/internal").decode("ascii")
    with pytest.raises(ValueError, match="HTTPS"):
        await claim_simplefin_setup_token(local_tok, secrets, inst_id)  # allow_localhost=False without mock transport!

    claim_url = "https://bridge.simplefin.example/simplefin/claim/SYNTHETIC_ONE_TIME_TOKEN"
    setup_token = base64.b64encode(claim_url.encode("utf-8")).decode("ascii")
    returned_access = "https://sfuser99:sfpassSecretXYZ@bridge.simplefin.example/simplefin"

    # Untrusted host returned by claim endpoint MUST be rejected and scrubbed
    with pytest.raises(ValueError, match="unexpected host") as exc_info:
        await claim_simplefin_setup_token(
            setup_token,
            secrets,
            inst_id,
            http_transport=httpx.MockTransport(
                lambda req: httpx.Response(200, text="https://u:secretPW@evil.attacker.example/api")
            ),
        )
    assert "secretPW" not in str(exc_info.value)

    # HTTP error during claim MUST scrub claim_url token
    with pytest.raises(RuntimeError) as claim_err:
        await claim_simplefin_setup_token(
            setup_token,
            secrets,
            inst_id,
            http_transport=httpx.MockTransport(lambda req: httpx.Response(403, text="Forbidden")),
        )
    assert "SYNTHETIC_ONE_TIME_TOKEN" not in str(claim_err.value)

    # 2. End-to-end auto-claim inside SimpleFinConnector.sync() + account classification + non-numeric `posted`
    secrets.set_secret(inst_id, "setup_token", setup_token)
    bal_ts = int(datetime(2026, 6, 15, tzinfo=timezone.utc).timestamp())
    tx_ts = int(datetime(2026, 6, 10, tzinfo=timezone.utc).timestamp())

    def combined_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert str(request.url) == claim_url
            return httpx.Response(200, text=returned_access)
        assert request.method == "GET"
        assert "sfpassSecretXYZ" not in str(request.url)
        expected_basic = base64.b64encode(b"sfuser99:sfpassSecretXYZ").decode("ascii")
        assert request.headers.get("Authorization") == f"Basic {expected_basic}"
        return httpx.Response(
            200,
            json={
                "errors": [],
                "accounts": [
                    {
                        "id": "ACT-9988776655",
                        "name": "Demo Credit Union Checking 99887766",
                        "currency": "USD",
                        "balance": "15200.40",
                        "balance-date": bal_ts,
                        "transactions": [
                            {
                                "id": "sf_tx_1",
                                "posted": tx_ts,
                                "amount": "-72.50",
                                "payee": "Whole Foods Market",
                                "description": "WHOLE FOODS #1042",
                            },
                            {
                                "id": "sf_tx_pending",
                                "posted": "pending",  # Non-numeric posted value must NOT crash!
                                "transacted_at": bal_ts,
                                "amount": "-18.00",
                                "payee": "Demo Coffee Shop",
                                "description": "Pending coffee",
                            },
                        ],
                    },
                    {
                        "id": "DEB-11223344",
                        "name": "Debit Card Checking",
                        "currency": "USD",
                        "balance": "2100.00",
                        "balance-date": bal_ts,
                        "transactions": [],
                    },
                    {
                        "id": "CARD-44332211",
                        "name": "Credit Union Visa Credit Card",
                        "currency": "USD",
                        "balance": "-1150.25",
                        "balance-date": bal_ts,
                        "transactions": [],
                    },
                ],
            },
        )

    connector = SimpleFinConnector(secrets, http_transport=httpx.MockTransport(combined_handler))
    inst = repo.list_institutions()[0]
    assert (await connector.check_health(inst)).ok is True

    res = await connector.sync(inst, repo, force=True)
    assert res.status == "ok"
    assert res.accounts_updated == 3
    assert res.transactions_added == 2
    # setup_token consumed and deleted; access_url persisted!
    assert secrets.has_secret(inst_id, "setup_token") is False
    assert secrets.get_secret(inst_id, "access_url") == returned_access

    accts_by_name = {a["name"]: a for a in repo.list_accounts()}
    assert "99887766" not in json.dumps(accts_by_name)
    assert accts_by_name["Demo Credit Union Checking ****7766"]["account_type"] == "checking"
    assert accts_by_name["Demo Credit Union Checking ****7766"]["tax_bucket"] == "cash"
    assert accts_by_name["Debit Card Checking"]["account_type"] == "checking"
    assert accts_by_name["Credit Union Visa Credit Card"]["account_type"] == "credit_card"
    assert accts_by_name["Credit Union Visa Credit Card"]["balance_local"] == pytest.approx(-1150.25)

    txs = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert txs["sf_tx_1"]["tx_type"] == "spend"
    assert txs["sf_tx_pending"]["tx_type"] == "pending"

    # 3. Error redaction: raw credentials MUST NOT leak if server fails
    err_conn = SimpleFinConnector(
        secrets,
        http_transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(RuntimeError(f"Fail {returned_access}"))),
    )
    res_err = await err_conn.sync(inst, repo, force=True)
    assert res_err.status == "error"
    assert "sfpassSecretXYZ" not in (res_err.error or "")
    assert "sfuser99" not in (res_err.error or "")


# ── Teller.io mTLS Connector Tests ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_teller_sync_credit_card_ledger_only_and_mtls_cleanup(tmp_path: Path) -> None:
    cert_pem, key_pem = _generate_ephemeral_self_signed_cert()
    ctx = _create_mtls_context(cert_pem, key_pem)
    assert ctx is not None

    repo = LedgerRepository(tmp_path / "teller.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")
    inst_id = "us_teller"
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Demo US Card (Teller)",
            "connector_type": "teller",
            "country_group": "US",
        }
    )
    secrets = MemorySecretStore()
    secrets.set_secret(inst_id, "access_token", "test_teller_tok_abc123")
    secrets.set_secret(inst_id, "cert_pem", cert_pem)
    secrets.set_secret(inst_id, "key_pem", key_pem)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        expected_basic = base64.b64encode(b"test_teller_tok_abc123:").decode("ascii")
        assert request.headers.get("Authorization") == f"Basic {expected_basic}"
        path = request.url.path
        if path == "/accounts":
            return httpx.Response(
                200,
                json=[
                    {"id": "acc_dep_001", "name": "Everyday Checking", "type": "depository", "subtype": "checking", "currency": "USD", "last_four": "1122"},
                    {"id": "acc_cc_002", "name": "Sapphire Rewards", "type": "credit", "subtype": "credit_card", "currency": "USD", "last_four": "8899"},
                    {"id": "acc_cc_null", "name": "No-Ledger Card", "type": "credit", "subtype": "credit_card", "currency": "USD", "last_four": "7766"},
                ],
            )
        if path == "/accounts/acc_dep_001/balances":
            return httpx.Response(200, json={"ledger": None, "available": "5400.00"})
        if path == "/accounts/acc_cc_002/balances":
            return httpx.Response(200, json={"ledger": "845.20", "available": "9154.80"})
        if path == "/accounts/acc_cc_null/balances":
            # Blocking #4 regression: ledger=None on credit card MUST NOT negate available credit limit!
            return httpx.Response(200, json={"ledger": None, "available": "9154.80"})
        if path == "/accounts/acc_cc_002/transactions":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "txn_cc_1",
                        "date": "2026-06-11",
                        "amount": "-62.30",
                        "status": "posted",
                        "description": "DEMO BISTRO",
                        "details": {"category": "dining", "counterparty": {"name": "Demo Bistro"}},
                    }
                ],
            )
        if path.endswith("/transactions"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    connector = TellerConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.list_institutions()[0]
    res = await connector.sync(inst, repo, force=True)
    assert res.status == "ok"
    assert res.accounts_updated == 3
    assert res.transactions_added == 1
    assert any("No-Ledger Card" in w for w in res.warnings)

    by_name = {a["name"]: a for a in repo.list_accounts()}
    assert by_name["Everyday Checking"]["balance_local"] == pytest.approx(5400.00)
    assert by_name["Sapphire Rewards"]["balance_local"] == pytest.approx(-845.20)
    assert by_name["No-Ledger Card"]["balance_local"] == pytest.approx(0.0)


# ── Spending Engine: Categorization, Dedup, Recurring & Multi-Currency ─────


def test_spending_categorization_transfer_dedup_fx_pairing_and_recurring(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "spend.db")
    # Distinct historical FX rates vs latest spot FX (1.10 in Feb, 1.15 in Apr, 1.25 spot in Jun)
    repo.upsert_fx_rate("2026-01-01", "EUR", "USD", 1.10, "test")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.15, "test")
    repo.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.25, "test")

    repo.upsert_institution({"id": "us_b", "name": "Demo US Bank", "connector_type": "simplefin", "country_group": "US"})
    repo.upsert_institution({"id": "eu_b", "name": "Demo EU Bank", "connector_type": "enable_banking", "country_group": "ES"})
    repo.upsert_institution({"id": "us_br", "name": "Demo Broker", "connector_type": "ibkr_flex", "country_group": "US"})

    repo.upsert_account({"id": "chk_us", "institution_id": "us_b", "name": "US Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 10000.0})
    repo.upsert_account({"id": "chk_us_shadow", "institution_id": "us_b", "name": "US Checking Shadow", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 10000.0, "dedup_group": "chk_grp", "is_dedup_primary": False})
    repo.upsert_account({"id": "cc_us", "institution_id": "us_b", "name": "US Card", "account_type": "credit_card", "tax_bucket": "debt", "currency": "USD", "balance_local": -500.0})
    repo.upsert_account({"id": "chk_eu", "institution_id": "eu_b", "name": "EU Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "EUR", "balance_local": 8000.0})
    repo.upsert_account({"id": "brk_us", "institution_id": "us_br", "name": "US Brokerage", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 1000.0})

    # Custom regex rules + invalid regex + broad rule with tx_type="spend" (Blocking #1 regression!)
    repo.upsert_category_rule(r"[unclosed_regex(", "Broken", priority=1)
    repo.upsert_category_rule(r"demo\s+gym", "Fitness", priority=10)
    repo.upsert_category_rule(r"(voo|pending\s+bistro)", "Dining", tx_type="spend", priority=20)

    # 1. Custom rule + built-in fallback + shadow account tx (shadow MUST be excluded!)
    repo.upsert_transaction({"account_id": "cc_us", "external_tx_id": "gym_1", "booking_date": "2026-04-05", "amount_local": -60.0, "currency": "USD", "merchant": "Demo Gym Club", "tx_type": "spend", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "groc_1", "booking_date": "2026-04-06", "amount_local": -200.0, "currency": "EUR", "merchant": "Mercadona #12", "tx_type": "spend", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_us_shadow", "external_tx_id": "shadow_spend", "booking_date": "2026-04-07", "amount_local": -999.0, "currency": "USD", "merchant": "Shadow Duplicate", "tx_type": "spend", "source": "test"})

    # 2. Same-currency credit card bill payoff (±2 days) -> MUST pair & exclude!
    repo.upsert_transaction({"account_id": "chk_us", "external_tx_id": "cc_pay_out", "booking_date": "2026-04-10", "amount_local": -1200.0, "currency": "USD", "merchant": "Card Autopay", "tx_type": "spend", "source": "test"})
    repo.upsert_transaction({"account_id": "cc_us", "external_tx_id": "cc_pay_in", "booking_date": "2026-04-11", "amount_local": 1200.0, "currency": "USD", "merchant": "Payment Thank You", "tx_type": "income", "source": "test"})

    # 3. Cross-currency USD -> EUR AND EUR -> USD FX transfers within ±3% of 1.15 -> BOTH MUST pair!
    repo.upsert_transaction({"account_id": "chk_us", "external_tx_id": "fx_ok_out", "booking_date": "2026-04-12", "amount_local": -1160.0, "currency": "USD", "merchant": "Wise Transfer Out", "tx_type": "spend", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "fx_ok_in", "booking_date": "2026-04-13", "amount_local": 1000.0, "currency": "EUR", "merchant": "Wise Transfer In", "tx_type": "income", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "fx_rev_out", "booking_date": "2026-04-14", "amount_local": -500.0, "currency": "EUR", "merchant": "Euro Wire Out", "tx_type": "spend", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_us", "external_tx_id": "fx_rev_in", "booking_date": "2026-04-15", "amount_local": 575.0, "currency": "USD", "merchant": "Euro Wire In", "tx_type": "income", "source": "test"})

    # 4. Cross-currency > 3% mismatch (1.15 -> 1300/1000 = 1.30, +13%) -> MUST NOT pair!
    repo.upsert_transaction({"account_id": "chk_us", "external_tx_id": "fx_bad_out", "booking_date": "2026-04-20", "amount_local": -1300.0, "currency": "USD", "merchant": "Unrelated USD Out", "tx_type": "spend", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "fx_bad_in", "booking_date": "2026-04-21", "amount_local": 1000.0, "currency": "EUR", "merchant": "Unrelated EUR In", "tx_type": "income", "source": "test"})

    # 5. Monthly recurring (3x, 30d spacing) + irregular high-variance (NOT recurring) + Annual recurring (3x, 365d)
    for idx, dt_s in enumerate(["2026-02-01", "2026-03-03", "2026-04-02"]):
        repo.upsert_transaction({"account_id": "cc_us", "external_tx_id": f"sub_{idx}", "booking_date": dt_s, "amount_local": -50.0 - idx, "currency": "USD", "merchant": "Demo Cloud SaaS", "tx_type": "spend", "source": "test"})
    for idx, (dt_s, amt) in enumerate([("2026-02-05", -40.0), ("2026-03-07", -120.0), ("2026-04-06", -42.0)]):
        repo.upsert_transaction({"account_id": "cc_us", "external_tx_id": f"var_{idx}", "booking_date": dt_s, "amount_local": amt, "currency": "USD", "merchant": "Irregular Boutique", "tx_type": "spend", "source": "test"})
    for idx, dt_s in enumerate(["2024-04-15", "2025-04-15", "2026-04-15"]):
        repo.upsert_transaction({"account_id": "cc_us", "external_tx_id": f"ann_{idx}", "booking_date": dt_s, "amount_local": -120.0, "currency": "USD", "merchant": "Demo Domain Registrar", "tx_type": "spend", "source": "test"})

    # 6. Income + pending tx + brokerage buy (Blocking #1: rule MUST NOT mutate brokerage buy or pending tx_type!)
    repo.upsert_transaction({"account_id": "chk_us", "external_tx_id": "sal_apr", "booking_date": "2026-04-01", "amount_local": 5000.0, "currency": "USD", "merchant": "Employer Payroll", "tx_type": "income", "source": "test"})
    repo.upsert_transaction({"account_id": "cc_us", "external_tx_id": "pend_1", "booking_date": "2026-04-28", "amount_local": -100.0, "currency": "USD", "merchant": "Pending Bistro", "tx_type": "pending", "source": "test"})
    repo.upsert_transaction({"account_id": "brk_us", "external_tx_id": "buy_voo", "booking_date": "2026-04-18", "amount_local": -2000.0, "currency": "USD", "merchant": "BUY VOO", "tx_type": "buy", "source": "test"})

    stats1 = apply_categorization_and_dedup(repo, start_date="2026-04-01", end_date="2026-04-30")
    assert stats1["transfers_paired"] == 3  # cc_pay + fx_ok (USD->EUR) + fx_rev (EUR->USD)
    # Idempotency check: re-running pipeline must NOT re-pair or double-categorize!
    stats2 = apply_categorization_and_dedup(repo, start_date="2026-04-01", end_date="2026-04-30")
    assert stats2["transfers_paired"] == 0
    assert stats2["categorized"] == 0

    all_tx = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert all_tx["gym_1"]["category"] == "Fitness"
    assert all_tx["groc_1"]["category"] == "Groceries"
    # Blocking #1 assertions: brokerage 'buy' and pending 'pending' tx_type preserved!
    assert all_tx["buy_voo"]["tx_type"] == "buy"
    assert all_tx["pend_1"]["tx_type"] == "pending"
    assert all_tx["pend_1"]["category"] == "Dining"
    assert all_tx["fx_rev_out"]["is_internal_transfer"] == 1
    assert all_tx["fx_rev_in"]["is_internal_transfer"] == 1
    assert all_tx["fx_bad_out"]["is_internal_transfer"] == 0

    # Analyze April 2026 (1-month window!) -> Blocking #2: annual $120/yr charge MUST stay `cadence="annual"` ($10/mo, NOT $120/mo!)
    report = analyze_spending(
        repo,
        start_date="2026-04-01",
        end_date="2026-04-30",
        currency="EUR",
        include_pending=False,
        run_pipeline=False,
    )
    assert report["summary"]["total_spend_usd"] == pytest.approx(1804.0)
    assert report["summary"]["total_income_usd"] == pytest.approx(6150.0)
    assert report["summary"]["internal_transfers_excluded_count"] == 6
    assert report["summary"]["internal_transfers_excluded_usd"] == pytest.approx(1200.0 + 1160.0 + 575.0)
    # Should-Fix #6: exact historical EUR consistency (total_income_eur - total_spend_eur == net_savings_eur)
    assert report["summary"]["net_savings_eur"] == pytest.approx(
        report["summary"]["total_income_eur"] - report["summary"]["total_spend_eur"], abs=0.02
    )
    assert report["summary"]["monthly_income_eur"] == pytest.approx(
        report["summary"]["total_income_eur"] / report["months_covered"], abs=0.02
    )
    assert all("monthly_avg_eur" in c for c in report["by_category"])

    # Blocking #2 check inside 1-month window!
    apr_rec = {r["merchant"]: r for r in report["recurring_charges"]}
    assert apr_rec["Demo Domain Registrar"]["cadence"] == "annual"
    assert apr_rec["Demo Domain Registrar"]["annualized_usd"] == pytest.approx(120.0)
    assert apr_rec["Demo Cloud SaaS"]["cadence"] == "monthly"
    assert report["summary"]["recurring_monthly_usd"] == pytest.approx(52.0 + 10.0)

    # With include_pending=True, $100 pending spend is included
    report_pend = analyze_spending(
        repo,
        start_date="2026-04-01",
        end_date="2026-04-30",
        include_pending=True,
        run_pipeline=False,
    )
    assert report_pend["summary"]["total_spend_usd"] == pytest.approx(1904.0)

    # Should-Fix #8: empty one-sided end_date range guarantees start_date <= end_date
    one_sided = analyze_spending(repo, start_date=None, end_date="2020-12-31", run_pipeline=False)
    assert one_sided["start_date"] <= one_sided["end_date"]
    assert one_sided["end_date"] == "2020-12-31"

    # Strict validation checks
    with pytest.raises(ValueError, match="Unsupported currency"):
        analyze_spending(repo, currency="GBP")
    with pytest.raises(ValueError, match="start_date"):
        analyze_spending(repo, start_date="2026-05-01", end_date="2026-04-01")
    with pytest.raises(ValueError, match="transaction_limit"):
        analyze_spending(repo, transaction_limit=0)


def test_spending_demo_seed_end_to_end_and_zero_income_savings_rate(tmp_path: Path) -> None:
    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "demo_spend.db")
    profile = UserProfile()
    seed_demo_data(repo, profile, reference_date=ref_date)

    res = analyze_spending(repo, currency="USD", include_pending=False)
    assert res["display_currency"] == "USD"
    assert res["fx_usd_per_eur"] == pytest.approx(DEMO_FX_USD_PER_EUR)
    assert res["summary"]["total_spend_usd"] == pytest.approx(2335.80)
    assert res["summary"]["total_income_usd"] == pytest.approx(28500.0)
    assert res["summary"]["internal_transfers_excluded_count"] == 2
    assert res["summary"]["internal_transfers_excluded_usd"] == pytest.approx(2280.0)
    assert res["summary"]["recurring_monthly_usd"] == pytest.approx(49.0 + 640.0 * DEMO_FX_USD_PER_EUR)
    assert res["summary"]["savings_rate_pct"] == pytest.approx((28500.0 - 2335.80) / 28500.0 * 100.0, abs=0.02)
    assert any(r["merchant"] == "Demo Cloud Hosting" and r["cadence"] == "monthly" for r in res["recurring_charges"])
    assert any(c["currency"] == "EUR" for c in res["by_currency"])
    assert any(c["currency"] == "USD" for c in res["by_currency"])

    empty_res = analyze_spending(repo, start_date="2020-01-01", end_date="2020-01-31")
    assert empty_res["summary"]["total_income_usd"] == 0.0
    assert empty_res["summary"]["savings_rate_pct"] is None
