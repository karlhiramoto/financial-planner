"""Offline tests for Open Banking connectors (Enable Banking, SimpleFIN, Teller) and Spending engine.

All tests run strictly offline using `httpx.MockTransport`, ephemeral in-memory RSA keys/certs
generated dynamically via `cryptography`, and anonymized synthetic fixtures (zero real data).
"""

from __future__ import annotations

import base64
import json
import sqlite3
from datetime import date, datetime, timedelta, UTC
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from factories import generate_ephemeral_rsa_keypair

from financial_planner.connectors.base import SyncOrchestrator
from financial_planner.connectors.enable_banking import (
    EnableBankingAuthError,
    EnableBankingConnector,
    build_ais_authorization_payload,
    exchange_enable_banking_session,
    list_enable_banking_aspsps,
    parse_enable_banking_callback,
    start_enable_banking_ais_auth,
    validate_enable_banking_api_base,
    validate_enable_banking_app_id,
    validate_enable_banking_aspsp_name,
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
from financial_planner.engines.accounts import compute_accounts_overview
from financial_planner.engines.spending import (
    analyze_spending,
    apply_categorization_and_dedup,
    preview_category_rule,
)
from financial_planner.profile import UserProfile
from financial_planner.secrets import MemorySecretStore


def _generate_ephemeral_self_signed_cert() -> tuple[str, str]:
    """Generate a throwaway in-memory self-signed X.509 cert + key for testing mTLS context loading."""
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-test.example")])
    now = datetime.now(UTC)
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


async def test_enable_banking_rs256_jwt_pagination_consent_warning_and_zero_pis(tmp_path: Path) -> None:
    priv_pem, pub_pem = generate_ephemeral_rsa_keypair()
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
    assert (valid_until_dt - datetime.now(UTC)).days <= 180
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

    exp_soon = (datetime.now(UTC) + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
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
    expired_iso = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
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


async def test_enable_banking_shared_credentials_multicurrency_same_iban_and_ais_sca_flow(tmp_path: Path) -> None:
    priv_pem, pub_pem = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_multi.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")

    # 1. Application ID validator catches stray punctuation/whitespace (e.g. copied trailing ')')
    assert validate_enable_banking_app_id("  app-uuid-1234  ") == "app-uuid-1234"
    with pytest.raises(ValueError, match="unexpected characters"):
        validate_enable_banking_app_id("app-uuid-1234)")
    with pytest.raises(ValueError, match="unexpected characters"):
        validate_enable_banking_app_id("app uuid 1234")

    # 2. Store shared Enable Banking credentials ONCE under slug 'enable_banking'
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "shared-eb-app-001")

    # 3. AIS ASPSP discovery + POST /auth (honoring 90-day bank max cap) + callback parser + POST /sessions
    seen_auth_payloads: list[dict[str, object]] = []
    seen_session_codes: list[str] = []

    def sca_handler(request: httpx.Request) -> httpx.Response:
        assert "/payment" not in request.url.path.lower()
        raw_jwt = request.headers["Authorization"].split(" ", 1)[1]
        assert jwt.get_unverified_header(raw_jwt)["kid"] == "shared-eb-app-001"
        jwt.decode(raw_jwt, pub_pem, algorithms=["RS256"], audience="api.enablebanking.com", issuer="enablebanking.com")

        if request.method == "GET" and request.url.path == "/aspsps":
            return httpx.Response(
                200,
                json={
                    "aspsps": [
                        {"name": "Openbank", "country": "ES", "maximum_consent_validity": 90 * 86400, "psu_types": ["personal"]},
                        {"name": "Revolut", "country": "ES", "maximum_consent_validity": 180 * 86400, "psu_types": ["personal"]},
                    ]
                },
            )
        if request.method == "POST" and request.url.path == "/auth":
            body = json.loads(request.content.decode("utf-8"))
            seen_auth_payloads.append(body)
            return httpx.Response(200, json={"url": "https://tilasto.enablebanking.example/sca/openbank"})
        if request.method == "POST" and request.url.path == "/sessions":
            body = json.loads(request.content.decode("utf-8"))
            seen_session_codes.append(body["code"])
            return httpx.Response(
                200,
                json={
                    "session_id": "sess-revolut-fresh",
                    "access": {"valid_until": "2027-05-01T00:00:00Z"},
                    "accounts": [
                        {"uid": "u_eur", "account_id": {"iban": "ES8100000000000000001111"}, "currency": "EUR", "cash_account_type": "CACC"},
                        {"uid": "u_usd", "account_id": {"iban": "ES8100000000000000001111"}, "currency": "USD", "cash_account_type": "CACC"},
                    ],
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(sca_handler)
    aspsps = await list_enable_banking_aspsps("shared-eb-app-001", priv_pem, country="es", http_transport=transport)
    assert [a["name"] for a in aspsps] == ["Openbank", "Revolut"]
    assert aspsps[0]["maximum_consent_validity_days"] == 90

    auth_res = await start_enable_banking_ais_auth(
        "shared-eb-app-001",
        priv_pem,
        "openbank",  # case-insensitive lookup canonicalizes to 'Openbank'
        "es",
        "https://callback.example/eb",
        valid_days=180,
        http_transport=transport,
    )
    assert auth_res["aspsp_name"] == "Openbank"
    assert auth_res["effective_valid_days"] <= 90
    assert auth_res["max_consent_days"] == 90
    assert auth_res["auth_url"].startswith("https://")
    assert seen_auth_payloads[0]["access"]["balances"] is True
    assert seen_auth_payloads[0]["access"]["transactions"] is True

    # Callback parsing: full URL with code+state succeeds; bare code, missing state, and errors are rejected
    code, st = parse_enable_banking_callback("https://callback.example/eb?code=authCode99&state=stXYZ")
    assert (code, st) == ("authCode99", "stXYZ")
    q_code, q_st = parse_enable_banking_callback("?code=qCode1&state=qState2")
    assert (q_code, q_st) == ("qCode1", "qState2")
    with pytest.raises(ValueError, match="full redirect callback URL"):
        parse_enable_banking_callback("bareCode123")
    with pytest.raises(ValueError, match="missing the 'state'"):
        parse_enable_banking_callback("https://callback.example/eb?code=onlyCode")
    with pytest.raises(ValueError, match="access_denied"):
        parse_enable_banking_callback("https://callback.example/eb?error=access_denied&error_description=User+cancelled")
    long_desc = "X" * 400
    with pytest.raises(ValueError) as long_err:
        parse_enable_banking_callback(f"https://callback.example/eb?error=server_error&error_description={long_desc}")
    assert len(str(long_err.value)) < 260
    with pytest.raises(ValueError, match="missing the 'code'"):
        parse_enable_banking_callback("https://callback.example/eb?state=onlyState")

    # Short max_validity_seconds (< 1h and <= 300s) MUST never exceed bank cap (S10)
    short_payload = build_ais_authorization_payload(
        "Short Cap Bank", "ES", "https://callback.example/eb", valid_days=180, max_validity_seconds=1800
    )
    short_dt = datetime.fromisoformat(short_payload["access"]["valid_until"].replace("Z", "+00:00"))
    assert 0 < (short_dt - datetime.now(UTC)).total_seconds() <= 1800
    tiny_payload = build_ais_authorization_payload(
        "Tiny Cap Bank", "ES", "https://callback.example/eb", valid_days=180, max_validity_seconds=120
    )
    tiny_dt = datetime.fromisoformat(tiny_payload["access"]["valid_until"].replace("Z", "+00:00"))
    assert 0 < (tiny_dt - datetime.now(UTC)).total_seconds() <= 125

    # aspsp_name control-char validation
    with pytest.raises(ValueError, match="control characters"):
        validate_enable_banking_aspsp_name("Openbank\x00ES")

    # Auth error (HTTP 401) from /aspsps raises EnableBankingAuthError (S11) and does NOT fall through
    with pytest.raises(EnableBankingAuthError) as auth_err:
        await start_enable_banking_ais_auth(
            "shared-eb-app-001",
            priv_pem,
            "Openbank",
            "ES",
            "https://callback.example/eb",
            http_transport=httpx.MockTransport(lambda req: httpx.Response(401, text="Invalid JWT")),
        )
    assert auth_err.value.status_code == 401

    # Unsupported psu_type for matched bank raises ValueError
    with pytest.raises(ValueError, match="supports psu_type"):
        await start_enable_banking_ais_auth(
            "shared-eb-app-001",
            priv_pem,
            "BizOnly Bank",
            "ES",
            "https://callback.example/eb",
            psu_type="personal",
            http_transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={"aspsps": [{"name": "BizOnly Bank", "country": "ES", "psu_types": ["business"]}]},
                )
            ),
        )

    # Non-HTTPS /auth redirect URL from upstream MUST be rejected (allow_localhost=False)
    for bad_auth_url in ("http://insecure.example/sca", "http://127.0.0.1:8080/sca"):
        with pytest.raises(ValueError, match="HTTPS"):
            await start_enable_banking_ais_auth(
                "shared-eb-app-001",
                priv_pem,
                "Openbank",
                "ES",
                "https://callback.example/eb",
                http_transport=httpx.MockTransport(
                    lambda req, u=bad_auth_url: (
                        httpx.Response(200, json={"aspsps": []})
                        if req.url.path == "/aspsps"
                        else httpx.Response(200, json={"url": u})
                    )
                ),
            )

    sess_res = await exchange_enable_banking_session("shared-eb-app-001", priv_pem, code, http_transport=transport)
    assert sess_res["session_id"] == "sess-revolut-fresh"
    assert sess_res["accounts_count"] == 2
    assert "ES8100000000000000001111" not in json.dumps(sess_res)  # raw IBAN strictly masked!
    assert seen_session_codes == ["authCode99"]

    # 4. Sync Revolut multi-currency pockets sharing the SAME IBAN (EUR, USD, GBP, plus duplicate EUR!)
    #    using ONLY shared `enable_banking` app_id + private_key_pem and per-bank `revolut_es:session_id`
    repo.upsert_institution(
        {
            "id": "revolut_es",
            "name": "Revolut Spain",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": {"aspsp_name": "Revolut", "aspsp_country": "ES"},
        }
    )
    secrets.set_secret("revolut_es", "session_id", "sess-revolut-fresh")

    shared_iban = "ES8100000000000000001111"

    def revolut_sync_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-revolut-fresh":
            return httpx.Response(
                200,
                json={
                    "access": {"valid_until": "2027-05-01T00:00:00Z"},
                    "accounts": [
                        {"uid": "rev_eur_1", "account_id": {"iban": shared_iban}, "currency": "EUR", "name": "Revolut Pocket"},
                        {"uid": "rev_eur_2", "account_id": {"iban": shared_iban}, "currency": "EUR", "name": "Revolut Pocket"},
                        {"uid": "rev_usd", "account_id": {"iban": shared_iban}, "currency": "USD", "name": "Revolut Pocket"},
                        {"uid": "rev_gbp", "account_id": {"iban": shared_iban}, "currency": "GBP", "name": "Revolut Pocket"},
                    ],
                },
            )
        bal_map = {
            "/accounts/rev_eur_1/balances": ("1200.00", "EUR"),
            "/accounts/rev_eur_2/balances": ("350.00", "EUR"),
            "/accounts/rev_usd/balances": ("800.00", "USD"),
            "/accounts/rev_gbp/balances": ("420.00", "GBP"),
        }
        if p in bal_map:
            amt, ccy = bal_map[p]
            return httpx.Response(
                200,
                json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": amt, "currency": ccy}, "credit_debit_indicator": "CRDT"}]},
            )
        if p.endswith("/transactions"):
            uid_part = p.split("/")[2]
            return httpx.Response(
                200,
                json={
                    "transactions": [
                        {
                            "entry_reference": f"tx_{uid_part}",
                            "booking_date": "2026-06-14",
                            "transaction_amount": {"amount": "15.00", "currency": "EUR"},
                            "credit_debit_indicator": "DBIT",
                            "creditor": {"name": f"Shop {uid_part}"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    rev_conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(revolut_sync_handler))
    res_rev = await rev_conn.sync(repo.get_institution("revolut_es"), repo, force=True)  # type: ignore[arg-type]
    assert res_rev.status == "ok"
    assert res_rev.accounts_updated == 4
    assert res_rev.transactions_added == 4

    saved_accts = repo.list_accounts()
    assert len(saved_accts) == 4  # ZERO collisions across same-IBAN pockets!
    assert shared_iban not in json.dumps(saved_accts)
    assert sorted(a["balance_local"] for a in saved_accts) == [350.0, 420.0, 800.0, 1200.0]
    assert sorted(a["currency"] for a in saved_accts) == ["EUR", "EUR", "GBP", "USD"]
    assert any("(USD)" in a["name"] for a in saved_accts)
    assert any("(GBP)" in a["name"] for a in saved_accts)


async def test_enable_banking_stable_primary_id_uid_rotation_and_stale_deactivation(tmp_path: Path) -> None:
    """Regression test for B1 (no primary rename / no duplicate txs / stale deactivation) & B2 (identification_hash across uid rotation)."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_stable.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "shared-eb-app-002")
    secrets.set_secret("revolut_es", "session_id", "sess-stable-1")
    repo.upsert_institution(
        {
            "id": "revolut_es",
            "name": "Revolut Spain",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )

    shared_iban = "ES8100000000000000001111"
    phase = {"step": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-stable-1":
            if phase["step"] == 1:
                accts = [
                    {
                        "uid": "u_eur_s1",
                        "identification_hash": "perm_hash_eur_main",
                        "account_id": {"iban": shared_iban},
                        "currency": "EUR",
                        "name": "Europe Main",
                    }
                ]
            elif phase["step"] == 2:
                # USD and GBP pockets open alongside existing EUR pocket
                accts = [
                    {
                        "uid": "u_usd_s2",
                        "identification_hash": "perm_hash_usd",
                        "account_id": {"iban": shared_iban},
                        "currency": "USD",
                        "name": "Europe Travel",
                    },
                    {
                        "uid": "u_eur_s2",
                        "identification_hash": "perm_hash_eur_main",
                        "account_id": {"iban": shared_iban},
                        "currency": "EUR",
                        "name": "Europe Main",
                    },
                    {
                        "uid": "u_gbp_s2",
                        "identification_hash": "perm_hash_gbp",
                        "account_id": {"iban": shared_iban},
                        "currency": "GBP",
                        "name": "Europe Travel",
                    },
                ]
            elif phase["step"] == 3:
                # GBP pocket removed; second EUR pocket added with persistent identification_hash
                accts = [
                    {
                        "uid": "u_eur_a_s3",
                        "identification_hash": "perm_hash_eur_main",
                        "account_id": {"iban": shared_iban},
                        "currency": "EUR",
                        "name": "Europe Main",
                    },
                    {
                        "uid": "u_eur_b_s3",
                        "identification_hash": "perm_hash_eur_vault",
                        "account_id": {"iban": shared_iban},
                        "currency": "EUR",
                        "name": "Europe Vault",
                    },
                    {
                        "uid": "u_usd_s3",
                        "identification_hash": "perm_hash_usd",
                        "account_id": {"iban": shared_iban},
                        "currency": "USD",
                        "name": "Europe Travel",
                    },
                ]
            else:
                # Step 4: 180-day renewal rotates EVERY uid AND reverses list order!
                accts = [
                    {
                        "uid": "u_usd_renewed",
                        "identification_hash": "perm_hash_usd",
                        "account_id": {"iban": shared_iban},
                        "currency": "USD",
                        "name": "Europe Travel",
                    },
                    {
                        "uid": "u_eur_b_renewed",
                        "identification_hash": "perm_hash_eur_vault",
                        "account_id": {"iban": shared_iban},
                        "currency": "EUR",
                        "name": "Europe Vault",
                    },
                    {
                        "uid": "u_eur_a_renewed",
                        "identification_hash": "perm_hash_eur_main",
                        "account_id": {"iban": shared_iban},
                        "currency": "EUR",
                        "name": "Europe Main",
                    },
                ]
            return httpx.Response(200, json={"access": {"valid_until": "2027-06-01T00:00:00Z"}, "accounts": accts})

        if p.endswith("/balances"):
            uid = p.split("/")[2]
            if "usd" in uid:
                amt, ccy = ("900.00", "USD")
            elif "gbp" in uid:
                amt, ccy = ("400.00", "GBP")
            elif "eur_b" in uid:
                amt, ccy = ("555.00" if phase["step"] == 4 else "500.00", "EUR")
            else:
                amt, ccy = ("1300.00" if phase["step"] == 4 else "1000.00", "EUR")
            return httpx.Response(
                200,
                json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": amt, "currency": ccy}, "credit_debit_indicator": "CRDT"}]},
            )
        if p.endswith("/transactions"):
            uid = p.split("/")[2]
            if "eur_a" in uid or uid in {"u_eur_s1", "u_eur_s2"}:
                txs = [
                    {
                        "entry_reference": "tx_eur_shared_1",
                        "booking_date": "2026-06-10",
                        "transaction_amount": {"amount": "42.00", "currency": "EUR"},
                        "credit_debit_indicator": "DBIT",
                        "creditor": {"name": "Cafe Madrid"},
                    }
                ]
            else:
                txs = []
            return httpx.Response(200, json={"transactions": txs})
        return httpx.Response(404)

    conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.get_institution("revolut_es")
    assert inst is not None

    # Step 1: Single EUR account gets bare masked ID
    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    accts1 = repo.list_accounts(active_only=True)
    assert [a["id"] for a in accts1] == ["revolut_es:revolut_es_1111"]

    # Step 2: USD + GBP appear -> EUR MUST retain bare ID and tx_eur_shared_1 MUST NOT duplicate!
    phase["step"] = 2
    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    accts2 = {a["id"]: a for a in repo.list_accounts(active_only=True)}
    assert set(accts2.keys()) == {
        "revolut_es:revolut_es_1111",
        "revolut_es:revolut_es_1111_usd",
        "revolut_es:revolut_es_1111_gbp",
    }
    assert accts2["revolut_es:revolut_es_1111"]["currency"] == "EUR"
    # Whole-word regex ensures "Europe Travel" still appends (USD) / (GBP)
    assert "(USD)" in accts2["revolut_es:revolut_es_1111_usd"]["name"]
    with repo.connect() as db:
        tx_rows = db.execute("SELECT account_id, external_tx_id FROM transactions WHERE external_tx_id = 'tx_eur_shared_1'").fetchall()
    assert len(tx_rows) == 1
    assert tx_rows[0]["account_id"] == "revolut_es:revolut_es_1111"

    # Step 3: GBP removed, second EUR pocket added -> GBP deactivated (active = 0)
    phase["step"] = 3
    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    active3 = {a["id"]: a for a in repo.list_accounts(active_only=True)}
    all3 = {a["id"]: a for a in repo.list_accounts(active_only=False)}
    assert "revolut_es:revolut_es_1111_gbp" not in active3
    assert all3["revolut_es:revolut_es_1111_gbp"]["active"] is False
    assert len(active3) == 3
    ids_before_renewal = set(active3.keys())

    # Step 4: 180-day renewal rotates all UIDs and reverses order -> IDs MUST stay 100% identical!
    phase["step"] = 4
    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    active4 = {a["id"]: a for a in repo.list_accounts(active_only=True)}
    assert set(active4.keys()) == ids_before_renewal
    assert sorted(a["balance_local"] for a in active4.values() if a["currency"] == "EUR") == [555.0, 1300.0]


async def test_enable_banking_disappearing_eur_second_usd_and_dedup_reactivation(tmp_path: Path) -> None:
    """Regression test for S-A (EUR disappears -> USD keeps _usd; second USD keeps first _usd) & S-B (dedup primary promotion on deactivation + clean reactivation without IntegrityError)."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_sa_sb.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "shared-eb-app-003")
    secrets.set_secret("revolut_es", "session_id", "sess-sasb-1")
    repo.upsert_institution(
        {
            "id": "revolut_es",
            "name": "Revolut Spain",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )
    repo.upsert_institution(
        {
            "id": "manual_shadow",
            "name": "Manual Shadow",
            "connector_type": "manual",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )

    shared_iban = "ES8100000000000000002222"
    step = {"n": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-sasb-1":
            if step["n"] == 1:
                accts = [
                    {"uid": "u_eur_1", "identification_hash": "ih_eur_1", "account_id": {"iban": shared_iban}, "currency": "EUR", "name": "Revolut Main"},
                    {"uid": "u_usd_1", "identification_hash": "ih_usd_1", "account_id": {"iban": shared_iban}, "currency": "USD", "name": "Revolut USD"},
                ]
            elif step["n"] == 2:
                # S-A Case 1: EUR disappears (only USD returned) -> USD MUST keep _usd, NEVER overwrite bare EUR!
                accts = [
                    {"uid": "u_usd_2", "identification_hash": "ih_usd_1", "account_id": {"iban": shared_iban}, "currency": "USD", "name": "Revolut USD"},
                ]
            else:
                # S-A Case 2 + S-B: EUR returns (reactivation with dedup_group!) AND a SECOND USD pocket opens!
                accts = [
                    {"uid": "u_eur_3", "identification_hash": "ih_eur_1", "account_id": {"iban": shared_iban}, "currency": "EUR", "name": "Revolut Main"},
                    {"uid": "u_usd_3a", "identification_hash": "ih_usd_1", "account_id": {"iban": shared_iban}, "currency": "USD", "name": "Revolut USD"},
                    {"uid": "u_usd_3b", "identification_hash": "ih_usd_2", "account_id": {"iban": shared_iban}, "currency": "USD", "name": "Revolut USD Savings"},
                ]
            return httpx.Response(200, json={"access": {"valid_until": "2027-06-01T00:00:00Z"}, "accounts": accts})

        if p.endswith("/balances"):
            uid = p.split("/")[2]
            if "eur" in uid:
                amt, ccy = ("1000.00", "EUR")
            elif "3b" in uid:
                amt, ccy = ("250.00", "USD")
            else:
                amt, ccy = ("700.00", "USD")
            return httpx.Response(
                200,
                json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": amt, "currency": ccy}, "credit_debit_indicator": "CRDT"}]},
            )
        if p.endswith("/transactions"):
            uid = p.split("/")[2]
            if "usd_1" in uid or "usd_2" in uid or "usd_3a" in uid:
                txs = [
                    {
                        "entry_reference": "tx_usd_orig_1",
                        "booking_date": "2026-06-11",
                        "transaction_amount": {"amount": "19.99", "currency": "USD"},
                        "credit_debit_indicator": "DBIT",
                        "creditor": {"name": "US Merchant"},
                    }
                ]
            else:
                txs = []
            return httpx.Response(200, json={"transactions": txs})
        return httpx.Response(404)

    conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.get_institution("revolut_es")
    assert inst is not None

    # Step 1: EUR (bare) + USD (_usd)
    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    accts1 = {a["id"]: a for a in repo.list_accounts(active_only=True)}
    assert set(accts1.keys()) == {"revolut_es:revolut_es_2222", "revolut_es:revolut_es_2222_usd"}

    # Assign bare EUR as is_dedup_primary=1 in dedup_group 'rev_eur_grp' with a shadow account in manual_shadow
    with repo.connect() as db:
        db.execute(
            "UPDATE accounts SET dedup_group = 'rev_eur_grp', is_dedup_primary = 1 WHERE id = 'revolut_es:revolut_es_2222'"
        )
    repo.upsert_account(
        {
            "id": "manual_shadow:eur_shadow",
            "institution_id": "manual_shadow",
            "name": "Shadow EUR",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 1000.0,
            "dedup_group": "rev_eur_grp",
            "is_dedup_primary": False,
        }
    )

    # Step 2: EUR disappears, ONLY USD returned ->
    #   S-A: USD MUST stay on `revolut_es:revolut_es_2222_usd` (bare EUR keeps currency=EUR and is marked active=0!)
    #   S-B: shadow EUR MUST be promoted to is_dedup_primary=1!
    step["n"] = 2
    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    all2 = {a["id"]: a for a in repo.list_accounts(active_only=False)}
    assert all2["revolut_es:revolut_es_2222"]["currency"] == "EUR"
    assert all2["revolut_es:revolut_es_2222"]["active"] is False
    assert all2["revolut_es:revolut_es_2222_usd"]["currency"] == "USD"
    assert all2["revolut_es:revolut_es_2222_usd"]["active"] is True
    assert all2["manual_shadow:eur_shadow"]["is_dedup_primary"] is True
    with repo.connect() as db:
        usd_txs = db.execute("SELECT account_id FROM transactions WHERE external_tx_id = 'tx_usd_orig_1'").fetchall()
    assert [r["account_id"] for r in usd_txs] == ["revolut_es:revolut_es_2222_usd"]

    # Step 3: EUR reappears AND a 2nd USD pocket opens ->
    #   S-B: Reactivating bare EUR MUST demote it to is_dedup_primary=0 (zero IntegrityError!) while shadow stays primary.
    #   S-A: Original USD stays at `revolut_es:revolut_es_2222_usd` (zero tx duplication!) and ONLY the 2nd USD gets a hash suffix!
    step["n"] = 3
    res3 = await conn.sync(inst, repo, force=True)
    assert res3.status == "ok"
    active3 = {a["id"]: a for a in repo.list_accounts(active_only=True) if a["institution_id"] == "revolut_es"}
    assert "revolut_es:revolut_es_2222" in active3
    assert "revolut_es:revolut_es_2222_usd" in active3
    assert len(active3) == 3
    second_usd_ids = [aid for aid in active3 if aid.startswith("revolut_es:revolut_es_2222_usd_")]
    assert len(second_usd_ids) == 1
    assert active3["revolut_es:revolut_es_2222"]["is_dedup_primary"] is False
    all3 = {a["id"]: a for a in repo.list_accounts(active_only=True)}
    assert all3["manual_shadow:eur_shadow"]["is_dedup_primary"] is True
    with repo.connect() as db:
        usd_txs3 = db.execute("SELECT account_id FROM transactions WHERE external_tx_id = 'tx_usd_orig_1'").fetchall()
    assert [r["account_id"] for r in usd_txs3] == ["revolut_es:revolut_es_2222_usd"]


async def test_enable_banking_real_sessions_shape_uid_only_identical_names_txs_balances_and_partial_429(
    tmp_path: Path,
) -> None:
    """Comprehensive deep-review regression test covering C1, H1, H2, H3, H4, H5, M2, M3, M4, M5, M8."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_deep.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "shared-eb-app-deep")
    secrets.set_secret("revolut_es", "session_id", "sess-real-shape-1")
    repo.upsert_institution(
        {
            "id": "revolut_es",
            "name": "Revolut Spain",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )

    # H1: api_base_url host pinning rejects untrusted hosts
    assert validate_enable_banking_api_base("https://api.enablebanking.com/") == "https://api.enablebanking.com"
    with pytest.raises(ValueError, match="not permitted"):
        validate_enable_banking_api_base("https://attacker.example")
    with pytest.raises(ValueError, match="HTTPS|not permitted"):
        validate_enable_banking_api_base("http://127.0.0.1:8080")

    shared_iban = "ES8100000000000000003333"
    step = {"n": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-real-shape-1":
            # C1: REAL Enable Banking GET /sessions/{id} shape — `accounts` is list[str] of UIDs,
            # `accounts_data` maps uid -> identification_hash, metadata fetched via GET /accounts/{uid}/details!
            # M8: nanosecond fractional timestamp normalized to UTC Z.
            if step["n"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "access": {"valid_until": "2027-06-15T12:30:45.123456789+00:00"},
                        "accounts": ["u_main_1", "u_twin_1", "u_vault_uid_only_1", "u_card_1"],
                        "accounts_data": [
                            {"uid": "u_main_1", "identification_hash": "ih_eur_main"},
                            {"uid": "u_twin_1", "identification_hash": "ih_eur_twin"},
                            {"uid": "u_vault_uid_only_1", "identification_hash": "ih_vault_no_iban"},
                            {"uid": "u_card_1", "identification_hash": "ih_cc_1"},
                        ],
                    },
                )
            if step["n"] == 2:
                # Step 2: 180-day renewal rotates EVERY uid, renames u_main -> "Renamed Main",
                # drops pending -> booked, tests card ITAV-only & empty balance preservation!
                return httpx.Response(
                    200,
                    json={
                        "access": {"valid_until": "2027-09-01T00:00:00Z"},
                        "accounts": ["u_twin_2", "u_main_2", "u_vault_uid_only_2", "u_card_2"],
                        "accounts_data": [
                            {"uid": "u_twin_2", "identification_hash": "ih_eur_twin"},
                            {"uid": "u_main_2", "identification_hash": "ih_eur_main"},
                            {"uid": "u_vault_uid_only_2", "identification_hash": "ih_vault_no_iban"},
                            {"uid": "u_card_2", "identification_hash": "ih_cc_1"},
                        ],
                    },
                )
            if step["n"] == 3:
                # Step 3 (M2 + Row-Takeover Guard): u_twin_3 hits HTTP 429 while a brand-new 3rd EUR pocket
                # (u_third_3, ih_eur_third) appears on the SAME IBAN! Third MUST NOT take over Twin's bare row!
                return httpx.Response(
                    200,
                    json={
                        "access": {"valid_until": "2027-09-01T00:00:00Z"},
                        "accounts": ["u_main_3", "u_twin_3", "u_third_3"],
                        "accounts_data": [
                            {"uid": "u_main_3", "identification_hash": "ih_eur_main"},
                            {"uid": "u_twin_3", "identification_hash": "ih_eur_twin"},
                            {"uid": "u_third_3", "identification_hash": "ih_eur_third"},
                        ],
                    },
                )
            if step["n"] == 35:
                # Step 3.5: Twin recovers from 429 -> all 3 EUR pockets (main, twin, third) keep their own distinct IDs!
                return httpx.Response(
                    200,
                    json={
                        "access": {"valid_until": "2027-09-01T00:00:00Z"},
                        "accounts": ["u_main_35", "u_twin_35", "u_third_35"],
                        "accounts_data": [
                            {"uid": "u_main_35", "identification_hash": "ih_eur_main"},
                            {"uid": "u_twin_35", "identification_hash": "ih_eur_twin"},
                            {"uid": "u_third_35", "identification_hash": "ih_eur_third"},
                        ],
                    },
                )
            # Step 4: Only u_main_4 returned (u_vault closed cleanly; verify M3 historical spending!)
            return httpx.Response(
                200,
                json={
                    "access": {"valid_until": "2027-09-01T00:00:00Z"},
                    "accounts": ["u_main_4"],
                    "accounts_data": [{"uid": "u_main_4", "identification_hash": "ih_eur_main"}],
                },
            )

        # GET /accounts/{uid}/details
        if p.endswith("/details"):
            uid = p.split("/")[2]
            if uid == "u_twin_3":
                return httpx.Response(429, headers={"Retry-After": "60"}, text="Too Many Requests")
            if uid.startswith("u_main"):
                name = "Renamed Main" if step["n"] >= 2 else "Main"
                return httpx.Response(200, json={"account_id": {"iban": shared_iban}, "currency": "EUR", "cash_account_type": "CACC", "name": name})
            if uid.startswith("u_twin"):
                # H3: IDENTICAL name "Main" in same currency EUR!
                return httpx.Response(200, json={"account_id": {"iban": shared_iban}, "currency": "EUR", "cash_account_type": "CACC", "name": "Main"})
            if uid.startswith("u_third"):
                return httpx.Response(200, json={"account_id": {"iban": shared_iban}, "currency": "EUR", "cash_account_type": "CACC", "name": "Main"})
            if uid.startswith("u_vault"):
                # H2: UID-only vault with NO IBAN and NO other.identification!
                return httpx.Response(200, json={"currency": "EUR", "cash_account_type": "SVGS", "name": "Holiday Vault"})
            if uid.startswith("u_card"):
                return httpx.Response(200, json={"account_id": {"other": {"identification": "4111222233339999"}}, "currency": "EUR", "cash_account_type": "CARD", "name": "Travel Card"})

        # GET /accounts/{uid}/balances
        if p.endswith("/balances"):
            uid = p.split("/")[2]
            if uid.startswith("u_main"):
                # H5: Checking with ONLY ITAV available balance works properly!
                return httpx.Response(
                    200,
                    json={"balances": [{"balance_type": "ITAV", "balance_amount": {"amount": "1500.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
                )
            if uid.startswith("u_twin"):
                # H5 Step 2: empty balances list MUST preserve Step 1's 400.00 balance (NOT zero it out!)
                if step["n"] == 2:
                    return httpx.Response(200, json={"balances": []})
                return httpx.Response(
                    200,
                    json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "400.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
                )
            if uid.startswith("u_third"):
                return httpx.Response(
                    200,
                    json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "99.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
                )
            if uid.startswith("u_vault"):
                return httpx.Response(
                    200,
                    json={"balances": [{"balance_type": "CLAV", "balance_amount": {"amount": "750.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
                )
            if uid.startswith("u_card"):
                # H5: Step 1 returns real CLBD debt (-200); Step 2 returns ONLY ITAV (4800 remaining limit) -> MUST preserve -200!
                if step["n"] == 2:
                    return httpx.Response(
                        200,
                        json={"balances": [{"balance_type": "ITAV", "balance_amount": {"amount": "4800.00", "currency": "EUR"}}]},
                    )
                return httpx.Response(
                    200,
                    json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "200.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT"}]},
                )

        # GET /accounts/{uid}/transactions
        if p.endswith("/transactions"):
            uid = p.split("/")[2]
            if uid.startswith("u_main"):
                if step["n"] == 1:
                    return httpx.Response(
                        200,
                        json={
                            "transactions": [
                                # H4: Two identical same-day €3.50 coffees with NO entry_reference!
                                {"booking_date": "2026-06-14", "transaction_amount": {"amount": "3.50", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Cafe Sol"}},
                                {"booking_date": "2026-06-14", "transaction_amount": {"amount": "3.50", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Cafe Sol"}},
                                # H4: Undated transaction -> MUST be skipped with warning, never dated today!
                                {"transaction_amount": {"amount": "12.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Undated Shop"}},
                                # M5: NaN amount -> skipped safely without crashing SQLite NOT NULL!
                                {"booking_date": "2026-06-14", "transaction_amount": {"amount": "NaN", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Broken Feed"}},
                                # H4: Pending transaction without entry_reference
                                {"booking_date": "2026-06-15", "status": "PDNG", "transaction_amount": {"amount": "45.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Hotel Pending"}},
                            ]
                        },
                    )
                # Step 2+: Pending tx booked under real entry_reference -> old pending row MUST be purged!
                return httpx.Response(
                    200,
                    json={
                        "transactions": [
                            {"booking_date": "2026-06-14", "transaction_amount": {"amount": "3.50", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Cafe Sol"}},
                            {"booking_date": "2026-06-14", "transaction_amount": {"amount": "3.50", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Cafe Sol"}},
                            {"entry_reference": "booked_hotel_1", "booking_date": "2026-06-15", "status": "BOOK", "transaction_amount": {"amount": "45.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Hotel Pending"}},
                        ]
                    },
                )
            if uid.startswith("u_vault"):
                return httpx.Response(
                    200,
                    json={
                        "transactions": [
                            {"entry_reference": "tx_vault_1", "booking_date": "2026-06-12", "transaction_amount": {"amount": "90.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Airlines Vault"}},
                        ]
                    },
                )
            return httpx.Response(200, json={"transactions": []})
        return httpx.Response(404)

    conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.get_institution("revolut_es")
    assert inst is not None

    # Step 1: Real GET /sessions shape populates all 4 accounts!
    res1 = await conn.sync(inst, repo, force=True)
    assert res1.status == "ok"
    assert res1.accounts_updated == 4
    assert any("Skipped 2 transaction(s)" in w for w in res1.warnings)
    # M8: Normalized nanosecond timestamp to canonical UTC Z
    inst_after1 = repo.get_institution("revolut_es")
    assert inst_after1 is not None and inst_after1["consent_expires_at"] == "2027-06-15T12:30:45Z"

    accts1 = {a["id"]: a for a in repo.list_accounts(active_only=True)}
    assert len(accts1) == 4
    main_id = next(aid for aid, a in accts1.items() if a["balance_local"] == 1500.0)
    twin_id = next(aid for aid, a in accts1.items() if a["balance_local"] == 400.0)
    vault_id = next(aid for aid, a in accts1.items() if a["balance_local"] == 750.0)
    card_id = next(aid for aid, a in accts1.items() if a["balance_local"] == -200.0)
    assert vault_id.startswith("revolut_es:revolut_es_ih_")  # H2: identification_hash base, not uid!

    # H4: Both identical €3.50 coffees persisted (no collision!)
    with repo.connect() as db:
        coffees = db.execute("SELECT external_tx_id FROM transactions WHERE account_id = ? AND merchant = 'Cafe Sol'", (main_id,)).fetchall()
        assert len(coffees) == 2

    # M4: Mark vault excluded from net worth -> MUST survive Step 2 re-sync!
    with repo.connect() as db:
        db.execute("UPDATE accounts SET include_in_net_worth = 0 WHERE id = ?", (vault_id,))

    # Step 2: 180-day UID rotation + rename + identical-name twin + card ITAV-only + empty twin balance + pending->booked!
    step["n"] = 2
    res2 = await conn.sync(inst, repo, force=True)
    assert res2.status == "ok"
    accts2 = {a["id"]: a for a in repo.list_accounts(active_only=True)}
    # H2 & H3: Exact same 4 IDs despite rotated UIDs, identical names, and renaming Main -> Renamed Main!
    assert set(accts2.keys()) == {main_id, twin_id, vault_id, card_id}
    assert accts2[main_id]["name"].startswith("Renamed Main")
    assert accts2[twin_id]["balance_local"] == pytest.approx(400.0)  # H5: empty balances preserved 400!
    assert accts2[card_id]["balance_local"] == pytest.approx(-200.0)  # H5: card ITAV-only preserved -200!
    assert accts2[vault_id]["include_in_net_worth"] is False  # M4: preserved across sync!
    assert any("available-limit" in w for w in res2.warnings)
    assert any("no balances" in w for w in res2.warnings)

    # H4: Pending hotel row purged cleanly once booked under entry_reference!
    with repo.connect() as db:
        hotel_rows = db.execute("SELECT tx_type, external_tx_id FROM transactions WHERE account_id = ? AND merchant = 'Hotel Pending'", (main_id,)).fetchall()
        assert [(r["tx_type"], r["external_tx_id"]) for r in hotel_rows] == [("spend", "booked_hotel_1")]

    # Step 3 (M2 + Row-Takeover Guard): u_twin_3 hits HTTP 429 (Retry-After: 60) while brand-new 3rd EUR pocket
    # opens on the same IBAN -> Third MUST get a brand-new ID, NEVER taking over Twin's bare row!
    twin_ext_before = accts2[twin_id]["external_id"]
    step["n"] = 3
    res3 = await conn.sync(inst, repo, force=True)
    assert res3.status == "ok"
    assert res3.accounts_updated == 2  # u_main_3 + u_third_3
    assert any("429" in w and "Retry-After: 60" in w for w in res3.warnings)
    active3 = {a["id"]: a for a in repo.list_accounts(active_only=True)}
    assert twin_id in active3 and vault_id in active3  # NOT deactivated on partial failure!
    assert active3[twin_id]["balance_local"] == pytest.approx(400.0)  # Twin NOT overwritten by Third (99.0)!
    assert active3[twin_id]["external_id"] == twin_ext_before
    third_id = next(aid for aid, a in active3.items() if a["balance_local"] == 99.0)
    assert third_id not in {main_id, twin_id, vault_id, card_id}

    # Step 3.5: Twin recovers from 429 -> Main, Twin, and Third all retain their own distinct IDs!
    step["n"] = 35
    res35 = await conn.sync(inst, repo, force=True)
    assert res35.status == "ok"
    active35 = {a["id"]: a for a in repo.list_accounts(active_only=True)}
    assert set(active35.keys()) == {main_id, twin_id, third_id}
    assert active35[twin_id]["balance_local"] == pytest.approx(400.0)
    assert active35[third_id]["balance_local"] == pytest.approx(99.0)

    # Step 4 (M3): Clean sync returns only u_main -> u_vault deactivated, yet historical spending STILL includes u_vault's tx!
    step["n"] = 4
    res4 = await conn.sync(inst, repo, force=True)
    assert res4.status == "ok"
    assert vault_id not in {a["id"] for a in repo.list_accounts(active_only=True)}
    spending_report = analyze_spending(repo, start_date="2026-06-01", end_date="2026-06-30", currency="EUR")
    merchants = {t["merchant"] for t in spending_report["transactions"]}
    assert "Airlines Vault" in merchants  # M3: Historical spending preserved after account deactivation!


# ── SimpleFIN Bridge Tests ─────────────────────────────────────────────────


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
    bal_ts = int(datetime(2026, 6, 15, tzinfo=UTC).timestamp())
    tx_ts = int(datetime(2026, 6, 10, tzinfo=UTC).timestamp())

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
        analyze_spending(repo, currency="CAD")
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
    expected_monthly_usd = (640.0 + 340.0 + 185.0 + 150.0) * DEMO_FX_USD_PER_EUR + (49.0 + 380.0 + 310.0)
    expected_total_spend_usd = round(6.0 * expected_monthly_usd + 480.0 + 45.0 * DEMO_FX_USD_PER_EUR, 2)
    assert res["summary"]["total_spend_usd"] == pytest.approx(expected_total_spend_usd)
    assert res["summary"]["total_income_usd"] == pytest.approx(57000.0)
    assert res["summary"]["internal_transfers_excluded_count"] == 2
    assert res["summary"]["internal_transfers_excluded_usd"] == pytest.approx(2280.0)
    assert res["summary"]["rental_cashflow_excluded_count"] == 6
    assert res["summary"]["rental_income_excluded_usd"] == pytest.approx(1383.0 + 1418.0 + 1348.0)
    assert res["summary"]["rental_expenses_excluded_usd"] == pytest.approx(3.0 * 1080.0)
    assert res["summary"]["recurring_monthly_usd"] == pytest.approx(expected_monthly_usd)
    assert res["summary"]["savings_rate_pct"] == pytest.approx(
        (57000.0 - expected_total_spend_usd) / 57000.0 * 100.0, abs=0.02
    )
    assert 6 <= len(res["monthly_trend"]) <= 7
    assert any(r["merchant"] == "Demo Cloud Hosting" and r["cadence"] == "monthly" for r in res["recurring_charges"])
    assert any(c["currency"] == "EUR" for c in res["by_currency"])
    assert any(c["currency"] == "USD" for c in res["by_currency"])

    # Including pending transactions adds the demo pending card authorization ($62.50)
    res_pending = analyze_spending(repo, currency="USD", include_pending=True)
    assert res_pending["summary"]["total_spend_usd"] == pytest.approx(expected_total_spend_usd + 62.5)

    empty_res = analyze_spending(repo, start_date="2020-01-01", end_date="2020-01-31")
    assert empty_res["summary"]["total_income_usd"] == 0.0
    assert empty_res["summary"]["savings_rate_pct"] is None


def test_spending_expanded_us_eu_builtin_fallback_rules(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "builtin_fallbacks.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "eu_b", "name": "EU Bank", "connector_type": "enable_banking", "country_group": "ES"})
    repo.upsert_account({"id": "chk_eu", "institution_id": "eu_b", "name": "EU Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "EUR"})

    cases = [
        ("tx_groc", "COMPRA TARJ. 4411 ALCAMPO MADRID", -78.0, "spend", "Groceries"),
        ("tx_uber_eats", "UBER EATS ORDER 9921", -24.5, "spend", "Dining"),
        ("tx_uber_ride", "UBER TRIP 8811", -18.0, "spend", "Transport"),
        ("tx_repsol_fuel", "REPSOL ESTACION 041", -62.0, "spend", "Transport"),
        ("tx_repsol_luz", "RECIBO REPSOL LUZ Y GAS", -95.0, "spend", "Utilities"),
        ("tx_iberdrola_ev", "IBERDROLA RECARGA PUBLICA", -19.0, "spend", "Transport"),
        ("tx_iberdrola_elec", "RECIBO IBERDROLA CLIENTES", -110.0, "spend", "Utilities"),
        ("tx_disney", "DISNEY+ MONTHLY PLAN", -11.99, "spend", "Subscriptions"),
        ("tx_mapfre", "RECIBO MAPFRE SEGUROS AUTO", -410.0, "spend", "Insurance"),
        ("tx_leroy", "COMPRA TARJ. LEROY MERLIN #12", -145.0, "spend", "Home Improvement"),
        ("tx_sanitas", "RECIBO SANITAS SALUD", -88.0, "spend", "Healthcare"),
        ("tx_decathlon", "DECATHLON BARCELONA", -54.0, "spend", "Fitness"),
        ("tx_aeat", "AGENCIA TRIBUTARIA AEAT MODELO", -320.0, "spend", "Taxes"),
        ("tx_fee", "COMISION MANTENIMIENTO CUENTA", -12.0, "spend", "Fees"),
        ("tx_delta_dental", "DELTA DENTAL INSURANCE", -64.0, "spend", "Healthcare"),
        ("tx_united_health", "UNITED HEALTHCARE PREMIUM", -310.0, "spend", "Healthcare"),
        ("tx_us_treasury", "UNITED STATES TREASURY TAX PAYMENT", -450.0, "spend", "Taxes"),
        ("tx_united_way", "UNITED WAY DONATION", -50.0, "spend", "Uncategorized"),
        ("tx_shell_gas", "SHELL GAS #1234", -55.0, "spend", "Transport"),
        ("tx_delta_air", "DELTA AIR LINES TICKET", -420.0, "spend", "Travel"),
        ("tx_united_air", "UNITED AIRLINES FLIGHT", -380.0, "spend", "Travel"),
        ("tx_enterprise_car", "ENTERPRISE RENT-A-CAR", -190.0, "spend", "Travel"),
        ("tx_hertz_car", "HERTZ RENT A CAR MADRID", -140.0, "spend", "Travel"),
        ("tx_sixt_es", "SIXT ALQUILER COCHE", -130.0, "spend", "Travel"),
        ("tx_uber_star_eats", "UBER *EATS HELP.UBER.COM", -29.0, "spend", "Dining"),
        ("tx_ubereats_joined", "UBEREATS.COM ORDER 77", -22.0, "spend", "Dining"),
        ("tx_valero_gas", "VALERO GAS #104", -48.0, "spend", "Transport"),
        ("tx_arco_ampm", "ARCO AMPM #204", -51.0, "spend", "Transport"),
        ("tx_hotel_arco", "HOTEL ARCO MADRID", -160.0, "spend", "Travel"),
        ("tx_costco_gas", "COSTCO GAS #412", -52.0, "spend", "Transport"),
        ("tx_repsol_elec", "REPSOL ELECTRICIDAD Y GAS S.L.U.", -108.0, "spend", "Utilities"),
        ("tx_repsol_comerc", "REPSOL COMERCIALIZADORA", -89.0, "spend", "Utilities"),
        ("tx_enel_spa", "ENEL SPA ROMA", -76.0, "spend", "Uncategorized"),
        ("tx_usaa_bank", "USAA BANK CHECKING", -35.0, "spend", "Uncategorized"),
        ("tx_usaa_ins", "USAA INSURANCE AUTO", -165.0, "spend", "Insurance"),
        ("tx_metro_tmo", "METRO BY T-MOBILE", -40.0, "spend", "Utilities"),
        ("tx_metro_pcs", "METRO PCS PAYMENT", -45.0, "spend", "Utilities"),
        ("tx_health_club", "CITY HEALTH CLUB", -65.0, "spend", "Fitness"),
        ("tx_unknown", "DEMO BIZUM FRIEND SPLIT", -45.0, "spend", "Uncategorized"),
        ("tx_nomina", "NOMINA EMPRESA DEMO", 4200.0, "income", "Salary"),
    ]
    for ext_id, merch, amt, ttype, _ in cases:
        repo.upsert_transaction(
            {
                "account_id": "chk_eu",
                "external_tx_id": ext_id,
                "booking_date": "2026-04-10",
                "amount_local": amt,
                "currency": "EUR",
                "merchant": merch,
                "tx_type": ttype,
                "source": "test",
            }
        )

    apply_categorization_and_dedup(repo)
    by_ext = {t["external_tx_id"]: t for t in repo.list_transactions()}
    for ext_id, _, _, _, expected_cat in cases:
        assert by_ext[ext_id]["category"] == expected_cat, f"Failed for {ext_id}: got {by_ext[ext_id]['category']}"


def test_spending_uncategorized_triage_server_filter_locks_and_preview(tmp_path: Path) -> None:
    from financial_planner.engines.spending import (
        BANKING_ACCOUNT_TYPES,
        BROKERAGE_PROTECTED_TX_TYPES,
        preview_category_rule,
        reset_rule_matched_transactions,
    )

    repo = LedgerRepository(tmp_path / "triage.db")
    repo.upsert_fx_rate("2026-01-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "eu_b", "name": "EU Bank", "connector_type": "enable_banking", "country_group": "ES"})
    repo.upsert_account({"id": "chk_eu", "institution_id": "eu_b", "name": "EU Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "EUR"})

    # Seed 10 recent categorized rows + 3 older uncategorized rows (test transaction_limit=5 truncation immunity!)
    for idx in range(10):
        repo.upsert_transaction(
            {
                "account_id": "chk_eu",
                "external_tx_id": f"cat_{idx}",
                "booking_date": f"2026-04-{20 - idx:02d}",
                "amount_local": -30.0,
                "currency": "EUR",
                "merchant": f"Mercadona #{idx}",
                "category": "Groceries",
                "tx_type": "spend",
                "source": "test",
            }
        )
    repo.upsert_transaction(
        {
            "account_id": "chk_eu",
            "external_tx_id": "uncat_art_1",
            "booking_date": "2026-04-01",
            "amount_local": -100.0,
            "currency": "EUR",
            "merchant": "COMPRA TARJ. 4921 Demo Artisan Workshop #412",
            "description": "COMPRA TARJ. 4921 Demo Artisan Workshop #412 MADRID",
            "category": "Uncategorized",
            "tx_type": "spend",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "chk_eu",
            "external_tx_id": "uncat_art_2",
            "booking_date": "2026-04-02",
            "amount_local": -80.0,
            "currency": "EUR",
            "merchant": "COMPRA TARJ. 4921 Demo Artisan Workshop #419",
            "description": "COMPRA TARJ. 4921 Demo Artisan Workshop #419 MADRID",
            "category": "Uncategorized",
            "tx_type": "spend",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "chk_eu",
            "external_tx_id": "uncat_bizum",
            "booking_date": "2026-04-03",
            "amount_local": -50.0,
            "currency": "EUR",
            "merchant": "Demo Bizum Friend Split",
            "description": "BIZUM ENVIADO A DEMO FRIEND",
            "category": "Uncategorized",
            "tx_type": "spend",
            "source": "test",
        }
    )

    # 1. With transaction_limit=5, older uncategorized rows are outside the recent slice,
    #    yet uncategorized_summary & uncategorized_groups cover ALL of them!
    report = analyze_spending(repo, currency="EUR", transaction_limit=5)
    assert len(report["transactions"]) == 5
    assert report["transactions_total_count"] == 13
    assert report["transactions_filtered_count"] == 13
    assert report["uncategorized_summary"]["tx_count"] == 3
    assert report["uncategorized_summary"]["group_count"] == 2
    assert report["uncategorized_summary"]["total_eur"] == pytest.approx(230.0)
    assert "Groceries" in report["available_categories"]
    assert "Home Improvement" in report["available_categories"]

    groups = report["uncategorized_groups"]
    assert len(groups) == 2
    assert groups[0]["display_name"] == "Demo Artisan Workshop"
    assert groups[0]["tx_count"] == 2
    assert groups[0]["total_eur"] == pytest.approx(180.0)
    assert groups[0]["suggested_pattern"] == "Demo Artisan Workshop"
    assert groups[1]["display_name"] == "Demo Bizum Friend Split"
    assert groups[1]["tx_count"] == 1

    # 2. Server-side category_filter='Uncategorized' surfaces older uncategorized rows WITHOUT altering KPIs!
    filtered = analyze_spending(repo, currency="EUR", transaction_limit=5, category_filter="Uncategorized")
    assert filtered["active_category_filter"] == "Uncategorized"
    assert filtered["transactions_filtered_count"] == 3
    assert len(filtered["transactions"]) == 3
    assert filtered["summary"]["total_spend_eur"] == pytest.approx(report["summary"]["total_spend_eur"])

    # 3. Preview pattern counts uncategorized, categorized, locked, and invalid regex cleanly
    prev_ok = preview_category_rule(repo, pattern="Demo Artisan Workshop")
    assert prev_ok["valid"] is True
    assert prev_ok["match_count"] == 2
    assert prev_ok["uncategorized_match_count"] == 2
    assert prev_ok["already_categorized_match_count"] == 0
    assert prev_ok["locked_match_count"] == 0
    assert len(prev_ok["sample_matches"]) == 2

    prev_bad = preview_category_rule(repo, pattern="[unclosed")
    assert prev_bad["valid"] is False
    assert prev_bad["error"] is not None

    # 4. Manual override lock survives apply_categorization_and_dedup and rule deletion!
    art_ids = groups[0]["tx_ids"]
    repo.categorize_transactions(
        [art_ids[0]],
        "Gifts & Donations",
        lock=True,
        banking_account_types=BANKING_ACCOUNT_TYPES,
        protected_tx_types=BROKERAGE_PROTECTED_TX_TYPES,
    )
    prev_after_lock = preview_category_rule(repo, pattern="Demo Artisan Workshop")
    assert prev_after_lock["match_count"] == 1
    assert prev_after_lock["locked_match_count"] == 1

    rule_id = repo.upsert_category_rule("Demo Artisan Workshop", "Home Improvement")
    apply_categorization_and_dedup(repo)
    tx_by_id = {int(t["id"]): t for t in repo.list_transactions()}
    assert tx_by_id[art_ids[0]]["category"] == "Gifts & Donations"  # Locked row preserved!
    assert tx_by_id[art_ids[1]]["category"] == "Home Improvement"   # Unlocked row categorized!

    # Deleting rule with recategorize resets ONLY unlocked match, preserving manual lock!
    deleted = repo.delete_category_rule(rule_id)
    assert deleted is not None
    reset_count = reset_rule_matched_transactions(
        repo,
        old_pattern=deleted["pattern"],
        old_category=deleted["category"],
        old_tx_type=deleted["tx_type"],
    )
    assert reset_count == 1
    tx_by_id_after = {int(t["id"]): t for t in repo.list_transactions()}
    assert tx_by_id_after[art_ids[0]]["category"] == "Gifts & Donations"
    assert tx_by_id_after[art_ids[1]]["category"] == "Uncategorized"


def test_spending_safe_suggested_patterns_redos_guard_reclamation_and_uncat_filter_reconciliation(
    tmp_path: Path,
) -> None:
    from financial_planner.engines.spending import (
        _build_group_suggested_pattern,
        compile_safe_category_regex,
        preview_category_rule,
        reset_rule_matched_transactions,
    )

    # 1. Suggested patterns MUST NOT emit short/stopword patterns like 'LA' or 'THE'
    pat_tienda = _build_group_suggested_pattern(
        [
            {"merchant": "LA 24H TIENDA", "description": "LA 24H TIENDA"},
            {"merchant": "LA 48H TIENDA", "description": "LA 48H TIENDA"},
        ],
        "LA 24H TIENDA",
    )
    assert pat_tienda.upper() != "LA"
    assert "TIENDA" in pat_tienda.upper()

    pat_short_only = _build_group_suggested_pattern(
        [
            {"merchant": "LA 24H", "description": "LA 24H"},
            {"merchant": "LA 48H", "description": "LA 48H"},
        ],
        "LA 24H",
    )
    assert pat_short_only == ""

    # 2. ReDoS nested quantifiers, atomic groups, backreferences, and huge bounded repeats rejected
    for unsafe_pat in ("(a+)+b", "(.+)+shop", "(?>(a+)+b)", r"(foo)\1", "a{1,500}"):
        with pytest.raises(ValueError):
            compile_safe_category_regex(unsafe_pat)

    repo = LedgerRepository(tmp_path / "safety_reclaim.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "eu_b", "name": "EU Bank", "connector_type": "enable_banking", "country_group": "ES"})
    repo.upsert_account({"id": "chk_eu", "institution_id": "eu_b", "name": "EU Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "EUR", "dedup_group": "g1", "is_dedup_primary": True})
    repo.upsert_account({"id": "chk_shadow", "institution_id": "eu_b", "name": "EU Shadow", "account_type": "checking", "tax_bucket": "cash", "currency": "EUR", "dedup_group": "g1", "is_dedup_primary": False})

    redos_preview = preview_category_rule(repo, pattern="(a+)+b")
    assert redos_preview["valid"] is False
    assert "Nested quantifiers" in str(redos_preview["error"])

    # 3. Rule deletion reclaims via lower-priority rule & built-in fallback while ignoring shadow account
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "merc_1", "booking_date": "2026-04-10", "amount_local": -80.0, "currency": "EUR", "merchant": "Mercadona #10", "category": "Uncategorized", "tx_type": "spend", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_shadow", "external_tx_id": "merc_shadow", "booking_date": "2026-04-10", "amount_local": -80.0, "currency": "EUR", "merchant": "Mercadona #10", "category": "Custom Override", "tx_type": "spend", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "inflow_uncat", "booking_date": "2026-04-11", "amount_local": 250.0, "currency": "EUR", "merchant": "Mystery Refund", "category": "Uncategorized", "tx_type": "income", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "outflow_uncat", "booking_date": "2026-04-12", "amount_local": -45.0, "currency": "EUR", "merchant": "Local Pottery", "category": "Uncategorized", "tx_type": "spend", "source": "test"})

    high_id = repo.upsert_category_rule("Mercadona", "Custom Override", priority=10)
    low_id = repo.upsert_category_rule("Mercadona #10", "Fresh Food", priority=50)
    apply_categorization_and_dedup(repo)
    by_ext = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert by_ext["merc_1"]["category"] == "Custom Override"

    # Deleting high-priority rule resets only primary row (NOT shadow!), then lower-priority rule reclaims it
    deleted_high = repo.delete_category_rule(high_id)
    assert deleted_high is not None
    reset_n = reset_rule_matched_transactions(repo, old_pattern=deleted_high["pattern"], old_category=deleted_high["category"])
    assert reset_n == 1  # Shadow row NOT counted or mutated!
    apply_categorization_and_dedup(repo)
    by_ext2 = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert by_ext2["merc_1"]["category"] == "Fresh Food"
    assert by_ext2["merc_shadow"]["category"] == "Custom Override"

    # Deleting lower-priority rule falls back cleanly to built-in Groceries
    deleted_low = repo.delete_category_rule(low_id)
    assert deleted_low is not None
    reset_rule_matched_transactions(repo, old_pattern=deleted_low["pattern"], old_category=deleted_low["category"])
    apply_categorization_and_dedup(repo)
    by_ext3 = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert by_ext3["merc_1"]["category"] == "Groceries"

    # 4. category_filter='Uncategorized' reconciles strictly with uncategorized_summary.tx_count (excludes positive inflows)
    uncat_report = analyze_spending(repo, currency="EUR", category_filter="Uncategorized")
    assert uncat_report["uncategorized_summary"]["tx_count"] == 1
    assert uncat_report["transactions_filtered_count"] == 1
    assert uncat_report["transactions"][0]["merchant"] == "Local Pottery"


def test_spending_pr16_review_regressions(tmp_path: Path) -> None:
    """Regressions covering hardened ReDoS AST checks, triage slash dates, higher-priority tx_type resets,
    paired transfer protection, custom transfer filtering, recurring badge cleanup, and Unicode casefolding."""
    from financial_planner.engines.spending import (
        _build_group_suggested_pattern,
        _normalize_triage_merchant,
        compile_safe_category_regex,
        preview_category_rule,
        reset_rule_matched_transactions,
    )

    # 1. All 4 ReDoS bypass classes rejected; legitimate patterns still accepted
    for unsafe_pat in (
        "(a|a)+b",
        "(.|.)+x",
        "(a|aa)+b",
        "(a?){22}a{22}",
        "([a-z]?[a-z])+!",
        ".*.*.*.*.*.*x",
        ".*?.*?.*?.*?.*?.*?x",
        "a+a+a+a+a+a+b",
        "a{0,100}a{0,100}a{0,100}b",
        ".+a.+a.+a.+a.+a.+x",
        "a+b?a+x",
        "(?:a+)(?:a+)b",
        "(?:a+){1}" * 8 + "b",
        "(?:a+)?" * 4 + "b",
        "a+aa+aa+aa+aa+aa+aa+aa+b",
        "[^x]+a" * 7 + "[^x]+b",
        "(?=.*a" * 8 + "x" + ")" * 8,
        "(?:aa|a)" * 22 + "b",
        "(a|" * 16 + "a)" + "(a|" * 16 + "a)" + "(a|" * 16 + "a)" + "(a|" * 16 + "a)" + "a?" * 8 + "b",
        ".*a.*a.*b",
        ".*(?=.*a.*b)",
        "a.{0,100}a.{0,100}a.{0,100}b",
        r"\s+ \s+ \s+ \s+b",
        "a?" * 14 + "b",
    ):
        with pytest.raises(ValueError):
            compile_safe_category_regex(unsafe_pat)

    for safe_pat in (
        r"estacion\s+de\s+servicio\s+repsol\s+madrid",
        r"demo[\s\-_/]+artisan[\s\-_/]+workshop[\s\-_/]+madrid",
        r"trader\s*joe'?s?",
        r"foo(?:bar|baz)?",
        r"a.{0,24}?b.{0,24}?c",
        r"a.{0,16}?b.{0,16}?c.{0,16}?d",
        r"mercadona|carrefour|whole\s+foods|alcampo",
        r"demo[\s\-_/]+artisan[\s\-_/]+workshop",
    ):
        assert compile_safe_category_regex(safe_pat) is not None

    # 2. _TRIAGE_PREFIX_RE must NOT split slash dates after bank prefixes
    for raw_desc, expected_display in (
        ("POS DEBIT 04/12 BOUTIQUE", "BOUTIQUE"),
        ("COMPRA TARJ. 12/04 BOUTIQUE", "BOUTIQUE"),
        ("ACH DEBIT 05/01 ACME", "ACME"),
    ):
        _, disp, clean = _normalize_triage_merchant(raw_desc, raw_desc)
        assert disp == expected_display
        pat = _build_group_suggested_pattern([{"merchant": raw_desc, "description": raw_desc}], clean)
        assert pat == rf"\b{expected_display}\b"

    repo = LedgerRepository(tmp_path / "pr16_review_reg.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "eu_b", "name": "EU Bank", "connector_type": "enable_banking", "country_group": "ES"})
    repo.upsert_account({"id": "chk_eu", "institution_id": "eu_b", "name": "EU Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "EUR"})
    repo.upsert_account({"id": "sav_eu", "institution_id": "eu_b", "name": "EU Savings", "account_type": "savings", "tax_bucket": "cash", "currency": "EUR"})

    # 3. Higher-priority rule with tx_type=None resets stale tx_type='transfer' back to 'spend'
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "biz_dinner", "booking_date": "2026-04-10", "amount_local": -45.0, "currency": "EUR", "merchant": "Bizum Friend Dinner", "category": "Uncategorized", "tx_type": "spend", "source": "test"})
    repo.upsert_category_rule("Bizum", "Transfer", tx_type="transfer", priority=100)
    apply_categorization_and_dedup(repo)
    row_after_low = next(t for t in repo.list_transactions() if t["external_tx_id"] == "biz_dinner")
    assert row_after_low["tx_type"] == "transfer"

    repo.upsert_category_rule("Bizum Friend Dinner", "Dining", tx_type=None, priority=10)
    apply_categorization_and_dedup(repo)
    row_after_high = next(t for t in repo.list_transactions() if t["external_tx_id"] == "biz_dinner")
    assert row_after_high["category"] == "Dining"
    assert row_after_high["tx_type"] == "spend"

    # 4. Custom transfer category remains filterable via category_filter
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "vg_ach", "booking_date": "2026-04-12", "amount_local": -500.0, "currency": "EUR", "merchant": "Vanguard ACH Wire", "category": "Uncategorized", "tx_type": "spend", "source": "test"})
    repo.upsert_category_rule("Vanguard ACH", "Brokerage Funding", tx_type="transfer", priority=50)
    report_bf = analyze_spending(
        repo,
        start_date=" 2026-04-01 ",
        end_date=" 2026-04-30 ",
        currency="EUR",
        category_filter="Brokerage Funding",
    )
    assert report_bf["transactions_filtered_count"] == 1
    assert report_bf["transactions"][0]["merchant"] == "Vanguard ACH Wire"
    assert report_bf["summary"]["total_spend_eur"] == pytest.approx(45.0)

    # Preview with unstripped ISO dates works cleanly
    prev_ws = preview_category_rule(repo, pattern="Vanguard", start_date=" 2026-04-01 ", end_date=" 2026-04-30 ")
    assert prev_ws["valid"] is True
    assert prev_ws["match_count"] == 1

    # 5. Paired internal transfer tx_type protected in apply_categorization_and_dedup & reset_rule_matched_transactions
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "pair_out", "booking_date": "2026-04-15", "amount_local": -200.0, "currency": "EUR", "merchant": "Wise FX Wire", "category": "Transfer", "tx_type": "fx_conversion", "source": "test"})
    repo.upsert_transaction({"account_id": "sav_eu", "external_tx_id": "pair_in", "booking_date": "2026-04-15", "amount_local": 200.0, "currency": "EUR", "merchant": "Wise FX Wire", "category": "Transfer", "tx_type": "fx_conversion", "source": "test"})
    apply_categorization_and_dedup(repo)
    pair_out = next(t for t in repo.list_transactions() if t["external_tx_id"] == "pair_out")
    assert pair_out["is_internal_transfer"] == 1
    assert pair_out["tx_type"] == "fx_conversion"

    # Rule with tx_type='spend' must NOT mutate paired internal transfer's tx_type
    repo.upsert_category_rule("Wise FX", "Transfer", tx_type="spend", priority=5)
    apply_categorization_and_dedup(repo)
    pair_out2 = next(t for t in repo.list_transactions() if t["external_tx_id"] == "pair_out")
    assert pair_out2["tx_type"] == "fx_conversion"
    reset_rule_matched_transactions(repo, old_pattern="Wise FX", old_category="Transfer", old_tx_type="fx_conversion")
    pair_out3 = next(t for t in repo.list_transactions() if t["external_tx_id"] == "pair_out")
    assert pair_out3["tx_type"] == "fx_conversion"

    # 6. Stale is_recurring cleared when tx leaves tx_type='spend'
    with repo.connect() as conn:
        conn.execute("UPDATE transactions SET is_recurring = 1 WHERE external_tx_id = 'vg_ach'")
    apply_categorization_and_dedup(repo)
    vg_row = next(t for t in repo.list_transactions() if t["external_tx_id"] == "vg_ach")
    assert vg_row["is_recurring"] == 0

    # 7. Unicode casefolding in save_category_rule + legacy v1 duplicate-case resilience
    id_cafe1, _ = repo.save_category_rule("café", "Dining", priority=25)
    id_cafe2, _ = repo.save_category_rule("CAFÉ", "Coffee Shops")
    assert id_cafe2 == id_cafe1
    cafe_rules = [r for r in repo.list_category_rules() if str(r["pattern"]).casefold() == "café"]
    assert len(cafe_rules) == 1
    assert cafe_rules[0]["priority"] == 25

    with repo.connect() as conn:
        c1 = conn.execute("INSERT INTO category_rules(pattern, category, priority, enabled) VALUES ('amazon', 'Shopping', 30, 1)")
        c2 = conn.execute("INSERT INTO category_rules(pattern, category, priority, enabled) VALUES ('AMAZON', 'OldCat', 40, 1)")
        legacy_id1, legacy_id2 = int(c1.lastrowid), int(c2.lastrowid)
    # Editing legacy_id1 keeping its pattern must NOT stall on legacy_id2
    edited_id, _ = repo.save_category_rule("amazon", "Online Retail", rule_id=legacy_id1)
    assert edited_id == legacy_id1
    # Upserting deduplicates legacy duplicate-case rows cleanly
    upserted_id, _ = repo.save_category_rule("Amazon", "Shopping")
    assert upserted_id == legacy_id1
    assert repo.get_category_rule(legacy_id2) is None

    # 8. Unlocking a manual transfer with tx_type=None restores baseline spend & clears property_id/is_recurring,
    #    while unlocking a positive credit-card refund preserves tx_type='spend'
    from financial_planner.engines.spending import BANKING_ACCOUNT_TYPES, BROKERAGE_PROTECTED_TX_TYPES

    repo.upsert_property({"id": "p_unlock", "name": "Demo Rental", "property_role": "self_managed_rental", "country": "ES", "currency": "EUR", "estimated_value": 250000.0})
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "sbux_x", "booking_date": "2026-04-18", "amount_local": -25.0, "currency": "EUR", "merchant": "Starbucks Coffee", "category": "Transfer", "category_locked": True, "tx_type": "transfer", "property_id": "p_unlock", "is_recurring": True, "source": "test"})
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "cc_refund", "booking_date": "2026-04-18", "amount_local": 85.0, "currency": "EUR", "merchant": "Boutique Refund", "category": "Shopping", "category_locked": True, "tx_type": "spend", "source": "test"})
    tx_map = {t["external_tx_id"]: int(t["id"]) for t in repo.list_transactions()}
    repo.categorize_transactions(
        [tx_map["sbux_x"], tx_map["cc_refund"]],
        category="Uncategorized",
        tx_type=None,
        lock=False,
        banking_account_types=BANKING_ACCOUNT_TYPES,
        protected_tx_types=BROKERAGE_PROTECTED_TX_TYPES,
    )
    apply_categorization_and_dedup(repo)
    after_unlock = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert after_unlock["sbux_x"]["tx_type"] == "spend"
    assert after_unlock["sbux_x"]["category"] == "Dining"
    assert after_unlock["sbux_x"]["property_id"] is None
    assert after_unlock["sbux_x"]["is_recurring"] == 0
    assert after_unlock["cc_refund"]["tx_type"] == "spend"

    # 9. Custom spend rule does NOT flip a positive refund row from 'income' to 'spend'
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "zara_buy", "booking_date": "2026-04-19", "amount_local": -100.0, "currency": "EUR", "merchant": "Zara Store", "category": "Uncategorized", "tx_type": "spend", "source": "test"})
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "zara_ref", "booking_date": "2026-04-19", "amount_local": 100.0, "currency": "EUR", "merchant": "Zara Store", "category": "Uncategorized", "tx_type": "income", "source": "test"})
    repo.upsert_category_rule("Zara Store", "Shopping", tx_type="spend", priority=15)
    apply_categorization_and_dedup(repo)
    zara_rows = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert zara_rows["zara_buy"]["tx_type"] == "spend"
    assert zara_rows["zara_ref"]["tx_type"] == "income"

    # 10. Lowercase 'uncategorized' in DB still gets built-in fallback, and uncompilable legacy rule surfaces warning
    repo.upsert_transaction({"account_id": "chk_eu", "external_tx_id": "lc_uncat", "booking_date": "2026-04-20", "amount_local": -15.0, "currency": "EUR", "merchant": "Starbucks Airport", "category": "uncategorized", "tx_type": "spend", "source": "test"})
    with repo.connect() as conn:
        conn.execute("INSERT INTO category_rules(pattern, category, priority, enabled) VALUES ('(a+)+b', 'Broken', 99, 1)")
    rep_warn = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30", currency="EUR")
    lc_row = next(t for t in repo.list_transactions() if t["external_tx_id"] == "lc_uncat")
    assert lc_row["category"] == "Dining"
    assert any("was skipped" in w for w in rep_warn["warnings"])

    # 11. Pre-commit ReDoS bypasses (wrapped sep groups, Unicode whitespace, unbounded*bounded) rejected,
    #     while benign hyphen-between-spaces and 4-segment .{0,16}? patterns pass
    from financial_planner.engines.spending import compile_safe_category_regex

    for redos_pat in (
        r"(\s+) (\s+) (\s+) (\s+) (\s+) (\s+)b",
        r"(?i:\s+) (?i:\s+) (?i:\s+) (?i:\s+) (?i:\s+) (?i:\s+)b",
        r"(?:\s+|x) (?:\s+|x) (?:\s+|x) (?:\s+|x) (?:\s+|x) (?:\s+|x)b",
        r"(\s+ )(\s+ )(\s+ )(\s+ )(\s+ )(\s+)b",
        "\\s+\x0c\\s+\x0c\\s+\x0c\\s+\x0c\\s+\x0c\\s+b",
        "\\s+\xa0\\s+\xa0\\s+\xa0\\s+\xa0\\s+\xa0\\s+b",
        "\\s+\u3000\\s+\u3000\\s+\u3000\\s+\u3000\\s+\u3000\\s+b",
        r".*a.{0,89}a.{0,89}b",
        r"a+aa{0,80}aa{0,80}b",
        "a+a" + "a?" * 13 + "b",
        ".*a" + "(?:a|aa)" * 12 + "b",
        "(?:a|aa)" * 12 + "a+ab",
        r"\s+" + " ?" * 12 + "b",
        r"\s+  {0,69}  {0,69}b",
        r"\s+ .{0,69} .{0,69}b",
        r"\s+ " + r"(?: |  )" * 12 + "b",
        "(?: ?)" * 12 + r" \s+b",
        r".* \s+b",
        r"\s+ .*b",
        r"\s+ (?= {0,69}  {0,69}b)c",
        r"\s+ (?! {0,69}  {0,69}b)c",
        r"\s+ (?=" + " ?" * 12 + "b)c",
        r"\s+ (?=" + r"(?: |  )" * 12 + "b)c",
        r"[\s\-_/]+-(?=-{0,69}--{0,69}b)c",
        r"\s+ ? ? ? ?a\s+ ? ? ? ?a\s+ ? ? ? ?b",
        r"\s+ ? ? ? ?-\s+ ? ? ? ?b",
    ):
        with pytest.raises(ValueError):
            compile_safe_category_regex(redos_pat)

    assert compile_safe_category_regex(r"amazon\s*-\s*prime").search("AMAZON - PRIME")
    assert compile_safe_category_regex(r"trader\s*joe'?s?").search("TRADER JOE'S")
    assert compile_safe_category_regex(r"ACME\s+CO.{0,16}?COFFEE.{0,16}?MADRID").search(
        "ACME CO #11 COFFEE #22 MADRID"
    )
    assert compile_safe_category_regex(r"ACME.{0,16}?COFFEE.{0,16}?MADRID.{0,16}?SHOP").search(
        "ACME #11 COFFEE #22 MADRID #33 SHOP"
    )

    # 12. reset_rule_matched_transactions preserves positive credit-card refunds (tx_type='spend')
    repo.upsert_transaction(
        {
            "account_id": "chk_eu",
            "external_tx_id": "cc_ref_reset",
            "booking_date": "2026-04-21",
            "amount_local": 60.0,
            "currency": "EUR",
            "merchant": "Refund Boutique",
            "category": "Shopping",
            "tx_type": "spend",
            "source": "test",
        }
    )
    reset_rule_matched_transactions(
        repo,
        old_pattern="Refund Boutique",
        old_category="Shopping",
        old_tx_type="spend",
    )
    ref_after = next(t for t in repo.list_transactions() if t["external_tx_id"] == "cc_ref_reset")
    assert ref_after["category"] == "Uncategorized"
    assert ref_after["tx_type"] == "spend"

    # 13. Paired checking <-> brokerage transfer leg flags can_categorize=False on brokerage leg
    repo.upsert_account(
        {
            "id": "brk_taxable",
            "institution_id": "eu_b",
            "name": "Demo Taxable Brokerage",
            "account_type": "taxable",
            "currency": "EUR",
            "active": True,
            "is_dedup_primary": True,
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "chk_eu",
            "external_tx_id": "brk_fund_out",
            "booking_date": "2026-04-22",
            "amount_local": -1000.0,
            "currency": "EUR",
            "merchant": "Broker Funding Transfer",
            "category": "Transfer",
            "tx_type": "transfer",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "brk_taxable",
            "external_tx_id": "brk_fund_in",
            "booking_date": "2026-04-22",
            "amount_local": 1000.0,
            "currency": "EUR",
            "merchant": "Broker Funding Transfer",
            "category": "Transfer",
            "tx_type": "deposit",
            "source": "test",
        }
    )
    rep_brk = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30", currency="EUR")
    brk_txs = [t for t in rep_brk["transactions"] if t["merchant"] == "Broker Funding Transfer"]
    chk_leg = next(t for t in brk_txs if t["account_id"] == "chk_eu")
    brk_leg = next(t for t in brk_txs if t["account_id"] == "brk_taxable")
    assert chk_leg["is_internal_transfer"] is True
    assert brk_leg["is_internal_transfer"] is True
    assert chk_leg["can_categorize"] is True
    assert brk_leg["can_categorize"] is False


async def test_enable_banking_pending_sweep_preserves_locked_pending_category(tmp_path: Path) -> None:
    """Manually locked pending Enable Banking rows retain their category on re-sync & settlement."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_pending_lock.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "eb-app-lock")
    secrets.set_secret("eu_lock_bank", "session_id", "sess-lock-1")
    repo.upsert_institution(
        {
            "id": "eu_lock_bank",
            "name": "Demo Lock Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )

    step = {"n": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-lock-1":
            return httpx.Response(
                200,
                json={
                    "access": {"valid_until": "2027-06-15T00:00:00Z"},
                    "accounts": ["u_chk"],
                    "accounts_data": [{"uid": "u_chk", "identification_hash": "ih_chk_lock"}],
                },
            )
        if p == "/accounts/u_chk/details":
            return httpx.Response(
                200,
                json={"account_id": {"iban": "ES1100000000000000001111"}, "currency": "EUR", "cash_account_type": "CACC", "name": "Checking"},
            )
        if p == "/accounts/u_chk/balances":
            return httpx.Response(
                200,
                json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "900.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
            )
        if p == "/accounts/u_chk/transactions":
            if step["n"] == 1:
                txs = [
                    {"entry_reference": "eb_pend_keep", "booking_date": "2026-06-15", "status": "PDNG", "transaction_amount": {"amount": "42.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Boutique Studio"}},
                    {"booking_date": "2026-06-15", "status": "PDNG", "transaction_amount": {"amount": "18.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Ephemeral Hold"}},
                ]
            elif step["n"] == 2:
                # Re-sync while still pending; ephemeral hold disappeared
                txs = [
                    {"entry_reference": "eb_pend_keep", "booking_date": "2026-06-15", "status": "PDNG", "transaction_amount": {"amount": "42.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Boutique Studio"}},
                ]
            else:
                # Pending settles to booked under the same entry_reference
                txs = [
                    {"entry_reference": "eb_pend_keep", "booking_date": "2026-06-15", "status": "BOOK", "transaction_amount": {"amount": "42.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Boutique Studio"}},
                ]
            return httpx.Response(200, json={"transactions": txs})
        return httpx.Response(404)

    conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.get_institution("eu_lock_bank")
    assert inst is not None

    # Step 1: initial sync brings in 2 pending rows
    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    txs1 = {t["merchant"]: t for t in repo.list_transactions()}
    assert set(txs1.keys()) == {"Boutique Studio", "Ephemeral Hold"}
    keep_id = int(txs1["Boutique Studio"]["id"])

    # User manually categorizes and locks the pending row
    from financial_planner.engines.spending import BANKING_ACCOUNT_TYPES, BROKERAGE_PROTECTED_TX_TYPES

    repo.categorize_transactions(
        [keep_id],
        category="Gifts & Charity",
        lock=True,
        banking_account_types=BANKING_ACCOUNT_TYPES,
        protected_tx_types=BROKERAGE_PROTECTED_TX_TYPES,
    )

    # Step 2: re-sync while still pending -> locked category preserved, stale hold purged
    step["n"] = 2
    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    txs2 = {t["merchant"]: t for t in repo.list_transactions()}
    assert list(txs2.keys()) == ["Boutique Studio"]
    assert txs2["Boutique Studio"]["category"] == "Gifts & Charity"
    assert bool(txs2["Boutique Studio"]["category_locked"]) is True
    assert txs2["Boutique Studio"]["tx_type"] == "pending"

    # Step 3: pending settles to BOOK -> tx_type advances to 'spend' AND locked category survives!
    step["n"] = 3
    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    txs3 = {t["merchant"]: t for t in repo.list_transactions()}
    assert txs3["Boutique Studio"]["tx_type"] == "spend"
    assert txs3["Boutique Studio"]["category"] == "Gifts & Charity"
    assert bool(txs3["Boutique Studio"]["category_locked"]) is True


async def test_enable_banking_truncated_pagination_does_not_sweep_pending_rows(tmp_path: Path) -> None:
    """When Enable Banking pagination stops early (cycle_detected), un-fetched pending holds must NOT be deleted."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_trunc_pend.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "eb-app-trunc")
    secrets.set_secret("eu_trunc_bank", "session_id", "sess-trunc-1")
    repo.upsert_institution(
        {
            "id": "eu_trunc_bank",
            "name": "Demo Trunc Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
        }
    )

    step = {"n": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-trunc-1":
            return httpx.Response(
                200,
                json={
                    "access": {"valid_until": "2027-06-15T00:00:00Z"},
                    "accounts": ["u_chk"],
                    "accounts_data": [{"uid": "u_chk", "identification_hash": "ih_chk_trunc"}],
                },
            )
        if p == "/accounts/u_chk/details":
            return httpx.Response(
                200,
                json={"account_id": {"iban": "ES2200000000000000002222"}, "currency": "EUR", "cash_account_type": "CACC", "name": "Checking"},
            )
        if p == "/accounts/u_chk/balances":
            return httpx.Response(
                200,
                json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "500.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
            )
        if p == "/accounts/u_chk/transactions":
            if step["n"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "transactions": [
                            {"entry_reference": "pend_page2", "booking_date": "2026-06-15", "status": "PDNG", "transaction_amount": {"amount": "33.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Deferred Pending"}},
                        ]
                    },
                )
            # Step 2: pagination loops on the same continuation_key without returning pend_page2
            return httpx.Response(
                200,
                json={
                    "transactions": [
                        {"entry_reference": "book_page1", "booking_date": "2026-06-15", "status": "BOOK", "transaction_amount": {"amount": "10.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Coffee Page 1"}},
                    ],
                    "continuation_key": "loop-key",
                },
            )
        return httpx.Response(404)

    conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.get_institution("eu_trunc_bank")
    assert inst is not None

    assert (await conn.sync(inst, repo, force=True)).status == "ok"
    assert any(t["merchant"] == "Deferred Pending" for t in repo.list_transactions())

    step["n"] = 2
    res2 = await conn.sync(inst, repo, force=True)
    assert res2.status == "ok"
    merchants = {t["merchant"] for t in repo.list_transactions()}
    assert "Coffee Page 1" in merchants
    # Deferred Pending MUST survive because pagination terminated early (cycle_detected)!
    assert "Deferred Pending" in merchants


async def test_enable_banking_extended_730d_lookback_uses_longest_strategy_and_scales_pagination(
    tmp_path: Path,
) -> None:
    """Extended 2-year (730d) lookback sends strategy=longest and scales pagination past 20 pages."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_ext_730.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "eb-app-730")
    secrets.set_secret("eu_ext_bank", "session_id", "sess-730-1")
    repo.upsert_institution(
        {
            "id": "eu_ext_bank",
            "name": "Demo Extended Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": '{"aspsp_name": "DemoBank", "aspsp_country": "ES", "tx_lookback_days": 730}',
        }
    )

    seen_tx_queries: list[dict[str, str]] = []
    total_pages = 25  # Exceeds default MAX_PAGINATION_PAGES (20)

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-730-1":
            return httpx.Response(
                200,
                json={
                    "access": {"valid_until": "2027-06-15T00:00:00Z"},
                    "accounts": ["u_chk"],
                    "accounts_data": [{"uid": "u_chk", "identification_hash": "ih_chk_730"}],
                },
            )
        if p == "/accounts/u_chk/details":
            return httpx.Response(
                200,
                json={"account_id": {"iban": "ES2200000000000000007300"}, "currency": "EUR", "cash_account_type": "CACC", "name": "Checking"},
            )
        if p == "/accounts/u_chk/balances":
            return httpx.Response(
                200,
                json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "1200.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
            )
        if p == "/accounts/u_chk/transactions":
            params = dict(request.url.params)
            seen_tx_queries.append(params)
            ck = params.get("continuation_key")
            page_idx = int(ck.split("_")[1]) if ck else 1
            next_ck = f"page_{page_idx + 1}" if page_idx < total_pages else None
            payload: dict[str, object] = {
                "transactions": [
                    {
                        "entry_reference": f"tx_p{page_idx}",
                        "booking_date": "2025-01-15",
                        "status": "BOOK",
                        "transaction_amount": {"amount": "12.50", "currency": "EUR"},
                        "credit_debit_indicator": "DBIT",
                        "creditor": {"name": f"Merchant Page {page_idx}"},
                    }
                ]
            }
            if next_ck:
                payload["continuation_key"] = next_ck
            return httpx.Response(200, json=payload)
        return httpx.Response(404)

    conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.get_institution("eu_ext_bank")
    assert inst is not None

    res = await conn.sync(inst, repo, force=True)
    assert res.status == "ok"
    assert res.transactions_added == total_pages
    assert not any("max pagination limit" in w.lower() for w in res.warnings)
    assert len(seen_tx_queries) == total_pages
    assert all(q.get("strategy") == "longest" for q in seen_tx_queries)
    expected_from = (date.today() - timedelta(days=730)).isoformat()
    assert all(q.get("date_from") == expected_from for q in seen_tx_queries)
    assert len(repo.list_transactions()) == total_pages


async def test_enable_banking_extended_lookback_422_and_400_step_down_fallback(tmp_path: Path) -> None:
    """HTTP 422/400 on first page of extended lookback steps down (730 -> 365 -> 90) with clear warnings."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_fallback.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "eb-app-fb")
    secrets.set_secret("eu_fb_bank", "session_id", "sess-fb-1")
    repo.upsert_institution(
        {
            "id": "eu_fb_bank",
            "name": "Demo Fallback Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": '{"aspsp_name": "DemoBank", "aspsp_country": "ES", "tx_lookback_days": 730}',
        }
    )

    from_730 = (date.today() - timedelta(days=730)).isoformat()
    from_365 = (date.today() - timedelta(days=365)).isoformat()
    from_90 = (date.today() - timedelta(days=90)).isoformat()

    mode = {"case": "fallback_to_365"}
    seen_calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-fb-1":
            return httpx.Response(
                200,
                json={
                    "access": {"valid_until": "2027-06-15T00:00:00Z"},
                    "accounts": ["u_chk"],
                    "accounts_data": [{"uid": "u_chk", "identification_hash": "ih_chk_fb"}],
                },
            )
        if p == "/accounts/u_chk/details":
            return httpx.Response(
                200,
                json={"account_id": {"iban": "ES2200000000000000004220"}, "currency": "EUR", "cash_account_type": "CACC", "name": "Checking"},
            )
        if p == "/accounts/u_chk/balances":
            return httpx.Response(
                200,
                json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "900.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
            )
        if p == "/accounts/u_chk/transactions":
            params = dict(request.url.params)
            seen_calls.append(params)
            df = params.get("date_from")
            if mode["case"] == "fallback_to_365":
                if df == from_730:
                    return httpx.Response(422, json={"error": "WRONG_TRANSACTIONS_PERIOD"})
                return httpx.Response(
                    200,
                    json={
                        "transactions": [
                            {"entry_reference": "tx_365", "booking_date": "2026-01-10", "status": "BOOK", "transaction_amount": {"amount": "40.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Year Merchant"}},
                        ]
                    },
                )
            if mode["case"] == "fallback_to_90":
                if df in {from_730, from_365}:
                    return httpx.Response(400 if df == from_730 else 422, json={"error": "WRONG_TRANSACTIONS_PERIOD"})
                return httpx.Response(
                    200,
                    json={
                        "transactions": [
                            {"entry_reference": "tx_90", "booking_date": "2026-05-10", "status": "BOOK", "transaction_amount": {"amount": "15.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Recent Merchant"}},
                        ]
                    },
                )
            if mode["case"] == "page2_422_no_fallback":
                if params.get("continuation_key") == "p2":
                    return httpx.Response(422, json={"error": "BAD_CURSOR"})
                return httpx.Response(
                    200,
                    json={
                        "transactions": [
                            {"entry_reference": "tx_p1", "booking_date": "2026-05-11", "status": "BOOK", "transaction_amount": {"amount": "5.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Page 1"}},
                        ],
                        "continuation_key": "p2",
                    },
                )
            if mode["case"] == "all_422_exhausted":
                return httpx.Response(422, json={"error": "WRONG_TRANSACTIONS_PERIOD"})
        return httpx.Response(404)

    conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.get_institution("eu_fb_bank")
    assert inst is not None

    # Case 1: 730d gets 422 -> steps down to 365d (still uses strategy=longest)
    res1 = await conn.sync(inst, repo, force=True)
    assert res1.status == "ok"
    assert res1.transactions_added == 1
    assert any("rejected 730-day lookback (HTTP 422); fell back to 365-day lookback" in w for w in res1.warnings)
    assert [(c.get("date_from"), c.get("strategy")) for c in seen_calls] == [
        (from_730, "longest"),
        (from_365, "longest"),
    ]

    # Case 1b: Re-syncing after 365d fallback remembers per-account backfill & 365d ceiling -> incremental sync, no repeat 730d/warning
    seen_calls.clear()
    inst_after_1 = repo.get_institution("eu_fb_bank")
    assert inst_after_1 is not None
    acct_id_1 = next(a["id"] for a in repo.list_accounts() if a["institution_id"] == "eu_fb_bank")
    assert inst_after_1["config"].get("eb_max_supported_lookback_days") == {acct_id_1: 365}
    res1b = await conn.sync(inst_after_1, repo, force=True)
    assert res1b.status == "ok"
    assert not any("rejected" in w.lower() or "fell back" in w.lower() for w in res1b.warnings)
    assert len(seen_calls) == 1
    assert seen_calls[0].get("strategy") is None
    assert seen_calls[0].get("date_from") != from_730

    # Reset remembered backfill/ceiling to test fresh-consent behavior for Cases 2-4
    repo.upsert_institution(
        {
            "id": "eu_fb_bank",
            "name": "Demo Fallback Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": '{"aspsp_name": "DemoBank", "aspsp_country": "ES", "tx_lookback_days": 730}',
        }
    )
    inst = repo.get_institution("eu_fb_bank")
    assert inst is not None

    # Case 2: 730d (400) & 365d (422) rejected -> steps down to 90d (omits strategy=longest)
    seen_calls.clear()
    mode["case"] = "fallback_to_90"
    res2 = await conn.sync(inst, repo, force=True)
    assert res2.status == "ok"
    assert res2.transactions_added == 1
    assert any("rejected 730-day lookback (HTTP 400); fell back to 90-day lookback" in w for w in res2.warnings)
    assert [(c.get("date_from"), c.get("strategy")) for c in seen_calls] == [
        (from_730, "longest"),
        (from_365, "longest"),
        (from_90, None),
    ]

    # Reset remembered state before Case 3
    repo.upsert_institution(
        {
            "id": "eu_fb_bank",
            "name": "Demo Fallback Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": '{"aspsp_name": "DemoBank", "aspsp_country": "ES", "tx_lookback_days": 730}',
        }
    )
    inst = repo.get_institution("eu_fb_bank")
    assert inst is not None

    # Case 3: HTTP 422 on page 2 must NOT retry shorter windows, must save page-1 booked tx, and emit no false max-pagination warning
    seen_calls.clear()
    mode["case"] = "page2_422_no_fallback"
    res3 = await conn.sync(inst, repo, force=True)
    assert res3.status == "ok"
    assert res3.transactions_added == 1  # Page 1 booked transaction preserved!
    assert any("HTTP 422" in w and "Transactions sync interrupted" in w and "saved 1 booked" in w for w in res3.warnings)
    assert not any("max pagination limit" in w.lower() for w in res3.warnings)
    assert len(seen_calls) == 2
    assert all(c.get("date_from") == from_730 for c in seen_calls)
    # Must NOT have marked account as backfilled since page 2 failed
    inst_after_3 = repo.get_institution("eu_fb_bank")
    assert inst_after_3 is not None
    assert "eb_backfilled_accounts" not in (inst_after_3.get("config") or {})

    # Case 4: HTTP 422 on ALL windows (730 -> 365 -> 90) must warn BOTH range rejection and failure, and preserve existing pending rows
    acct_id = next(a["id"] for a in repo.list_accounts() if a["institution_id"] == "eu_fb_bank")
    repo.upsert_transaction(
        {
            "account_id": acct_id,
            "external_tx_id": "pend_keep_me",
            "booking_date": "2026-06-14",
            "amount_local": -19.5,
            "currency": "EUR",
            "amount_usd": -22.43,
            "amount_eur": -19.5,
            "merchant": "Surviving Pending",
            "description": "Pending hold",
            "category": "Uncategorized",
            "tx_type": "pending",
            "source": "enable_banking",
        }
    )
    seen_calls.clear()
    mode["case"] = "all_422_exhausted"
    res4 = await conn.sync(inst, repo, force=True)
    assert res4.status == "ok"
    assert res4.transactions_added == 0
    assert any("rejected 730-day lookback (HTTP 422); shorter fallback window also failed" in w for w in res4.warnings)
    assert any("HTTP 422" in w and "Transactions sync failed" in w for w in res4.warnings)
    assert not any("max pagination limit" in w.lower() for w in res4.warnings)
    assert [(c.get("date_from"), c.get("strategy")) for c in seen_calls] == [
        (from_730, "longest"),
        (from_365, "longest"),
        (from_90, None),
    ]
    assert any(t["external_tx_id"] == "pend_keep_me" for t in repo.list_transactions())


async def test_enable_banking_strategy_retry_generic_400_and_503_fallback_warning(tmp_path: Path) -> None:
    """Strategy-parameter 400 retries same 730d window without strategy; generic 400 does not step down; 422->503 still warns range rejection."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_strat.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "eb-app-strat")
    secrets.set_secret("eu_strat_bank", "session_id", "sess-strat-1")
    repo.upsert_institution(
        {
            "id": "eu_strat_bank",
            "name": "Demo Strat Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": '{"aspsp_name": "DemoBank", "aspsp_country": "ES", "tx_lookback_days": 730}',
        }
    )

    from_730 = (date.today() - timedelta(days=730)).isoformat()
    from_365 = (date.today() - timedelta(days=365)).isoformat()
    mode = {"case": "strategy_rejected"}
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-strat-1":
            return httpx.Response(
                200,
                json={
                    "access": {"valid_until": "2027-06-15T00:00:00Z"},
                    "accounts": ["u_chk"],
                    "accounts_data": [{"uid": "u_chk", "identification_hash": "ih_chk_strat"}],
                },
            )
        if p == "/accounts/u_chk/details":
            return httpx.Response(
                200,
                json={"account_id": {"iban": "ES2200000000000000005555"}, "currency": "EUR", "cash_account_type": "CACC", "name": "Checking"},
            )
        if p == "/accounts/u_chk/balances":
            return httpx.Response(
                200,
                json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "400.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
            )
        if p == "/accounts/u_chk/transactions":
            params = dict(request.url.params)
            seen.append(params)
            if mode["case"] == "strategy_rejected":
                if params.get("strategy") == "longest":
                    return httpx.Response(400, json={"error": "INVALID_PARAMETER", "detail": "Unsupported strategy"})
                return httpx.Response(
                    200,
                    json={
                        "transactions": [
                            {"entry_reference": "tx_730_nostrat", "booking_date": "2025-02-01", "status": "BOOK", "transaction_amount": {"amount": "22.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Two Year Merchant"}},
                        ]
                    },
                )
            if mode["case"] == "generic_400":
                return httpx.Response(400, json={"error": "INVALID_ACCOUNT_UID"})
            if mode["case"] == "422_then_503":
                if params.get("date_from") == from_730:
                    return httpx.Response(422, json={"error": "WRONG_TRANSACTIONS_PERIOD"})
                return httpx.Response(503, json={"error": "UPSTREAM_UNAVAILABLE"})
        return httpx.Response(404)

    conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.get_institution("eu_strat_bank")
    assert inst is not None

    # 1. Strategy-only 400 retries same 730d window without strategy=longest and succeeds without range-rejection warning
    res1 = await conn.sync(inst, repo, force=True)
    assert res1.status == "ok"
    assert res1.transactions_added == 1
    assert not any("rejected 730-day lookback" in w for w in res1.warnings)
    assert [(c.get("date_from"), c.get("strategy")) for c in seen] == [
        (from_730, "longest"),
        (from_730, None),
    ]

    # Reset state for case 2 & 3
    repo.upsert_institution(
        {
            "id": "eu_strat_bank",
            "name": "Demo Strat Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": '{"aspsp_name": "DemoBank", "aspsp_country": "ES", "tx_lookback_days": 730}',
        }
    )
    inst = repo.get_institution("eu_strat_bank")
    assert inst is not None

    # 2. Generic non-period 400 fails immediately on first call without stepping down or emitting range warning
    seen.clear()
    mode["case"] = "generic_400"
    res2 = await conn.sync(inst, repo, force=True)
    assert res2.status == "ok"
    assert len(seen) == 1
    assert any("HTTP 400" in w for w in res2.warnings)
    assert not any("rejected 730-day lookback" in w for w in res2.warnings)

    # 3. 730d returns 422 WRONG_TRANSACTIONS_PERIOD, then 365d returns 503 -> BOTH warnings emitted
    seen.clear()
    mode["case"] = "422_then_503"
    res3 = await conn.sync(inst, repo, force=True)
    assert res3.status == "ok"
    assert [(c.get("date_from"), c.get("strategy")) for c in seen] == [
        (from_730, "longest"),
        (from_365, "longest"),
    ]
    assert any("rejected 730-day lookback (HTTP 422); shorter fallback window also failed" in w for w in res3.warnings)
    assert any("HTTP 503" in w for w in res3.warnings)


def test_enable_banking_lookback_helpers_bounds_and_attempts() -> None:
    """Verify pagination scaling upper cap, lookback fallback attempt ladder, and incremental overlap math."""
    from financial_planner.connectors.enable_banking import (
        _build_lookback_attempts,
        _compute_incremental_lookback_days,
        _effective_pagination_limit,
    )

    assert _effective_pagination_limit(30) == 20
    assert _effective_pagination_limit(90) == 20
    assert _effective_pagination_limit(180) == 40
    assert _effective_pagination_limit(365) == 82
    assert _effective_pagination_limit(730) == 100

    assert _build_lookback_attempts(30) == [30]
    assert _build_lookback_attempts(90) == [90]
    assert _build_lookback_attempts(180) == [180, 90]
    assert _build_lookback_attempts(365) == [365, 90]
    assert _build_lookback_attempts(730) == [730, 365, 90]

    today = date(2026, 12, 17)
    assert _compute_incremental_lookback_days("2026-12-16", today) == 15
    assert _compute_incremental_lookback_days("2026-12-17", today) == 14
    assert _compute_incremental_lookback_days("2026-08-01", today) == 90
    assert _compute_incremental_lookback_days(None, today) == 90

    from financial_planner.connectors.enable_banking import _classify_eb_tx_4xx_error

    assert _classify_eb_tx_4xx_error(httpx.Response(400, json={"detail": "Unsupported strategy for history query"})) == "strategy"
    assert _classify_eb_tx_4xx_error(httpx.Response(422, json={"error": "WRONG_TRANSACTIONS_PERIOD"})) == "period"
    assert _classify_eb_tx_4xx_error(httpx.Response(400, json={"error": "INVALID_ACCOUNT_UID"})) == "other"


async def test_enable_banking_mid_pagination_429_preserves_booked_only_and_isolates_sibling_ceiling(
    tmp_path: Path,
) -> None:
    """Mid-pagination HTTP 429 keeps page-1 booked txs, skips page-1 pending & DB pending sweep, and sibling account 90d cap does not poison account 1."""
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    repo = LedgerRepository(tmp_path / "eb_partial_429.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.15, "test")
    secrets = MemorySecretStore()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "eb-app-p429")
    secrets.set_secret("eu_p429", "session_id", "sess-p429-1")
    repo.upsert_institution(
        {
            "id": "eu_p429",
            "name": "Demo Multi-Account Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": '{"aspsp_name": "DemoBank", "aspsp_country": "ES", "tx_lookback_days": 730}',
        }
    )

    from_730 = (date.today() - timedelta(days=730)).isoformat()
    from_365 = (date.today() - timedelta(days=365)).isoformat()
    sync_round = {"n": 1}
    u1_dates: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/sessions/sess-p429-1":
            return httpx.Response(
                200,
                json={
                    "access": {"valid_until": "2027-06-15T00:00:00Z"},
                    "accounts": ["u_chk", "u_card"],
                    "accounts_data": [
                        {"uid": "u_chk", "identification_hash": "ih_chk_1"},
                        {"uid": "u_card", "identification_hash": "ih_card_2"},
                    ],
                },
            )
        if p == "/accounts/u_chk/details":
            return httpx.Response(
                200,
                json={"account_id": {"iban": "ES2200000000000000001111"}, "currency": "EUR", "cash_account_type": "CACC", "name": "Checking"},
            )
        if p == "/accounts/u_card/details":
            return httpx.Response(
                200,
                json={"account_id": {"iban": "ES2200000000000000002222"}, "currency": "EUR", "cash_account_type": "CARD", "name": "Credit Card"},
            )
        if p.endswith("/balances"):
            return httpx.Response(
                200,
                json={"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "500.00", "currency": "EUR"}, "credit_debit_indicator": "CRDT"}]},
            )
        if p == "/accounts/u_chk/transactions":
            params = dict(request.url.params)
            u1_dates.append(params.get("date_from", ""))
            if sync_round["n"] == 1:
                if params.get("continuation_key") == "p2":
                    return httpx.Response(429, headers={"Retry-After": "60"}, json={"error": "RATE_LIMITED"})
                return httpx.Response(
                    200,
                    json={
                        "transactions": [
                            {"entry_reference": "chk_book_p1", "booking_date": "2025-03-01", "status": "BOOK", "transaction_amount": {"amount": "50.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Booked Page 1"}},
                            {"entry_reference": "chk_pend_p1", "booking_date": "2026-06-15", "status": "PDNG", "transaction_amount": {"amount": "12.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Page 1 Pending"}},
                        ],
                        "continuation_key": "p2",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "transactions": [
                        {"entry_reference": "chk_book_p2", "booking_date": "2025-02-01", "status": "BOOK", "transaction_amount": {"amount": "25.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Booked Round 2"}},
                    ]
                },
            )
        if p == "/accounts/u_card/transactions":
            params = dict(request.url.params)
            if params.get("date_from") in {from_730, from_365}:
                return httpx.Response(422, json={"error": "WRONG_TRANSACTIONS_PERIOD"})
            return httpx.Response(
                200,
                json={
                    "transactions": [
                        {"entry_reference": "card_90", "booking_date": "2026-06-01", "status": "BOOK", "transaction_amount": {"amount": "18.00", "currency": "EUR"}, "credit_debit_indicator": "DBIT", "creditor": {"name": "Card Merchant"}},
                    ]
                },
            )
        return httpx.Response(404)

    conn = EnableBankingConnector(secrets, http_transport=httpx.MockTransport(handler))
    # Pre-seed Checking account with an existing DB pending row to verify it is NOT swept on page-2 429
    repo.upsert_account(
        {
            "id": "eu_p429:eu_p429_1111",
            "institution_id": "eu_p429",
            "external_id": "eu_p429_1111",
            "name": "Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 500.0,
            "balance_as_of": "2026-06-15",
            "active": True,
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "eu_p429:eu_p429_1111",
            "external_tx_id": "existing_db_pend",
            "booking_date": "2026-06-14",
            "amount_local": -9.0,
            "currency": "EUR",
            "amount_usd": -10.35,
            "amount_eur": -9.0,
            "merchant": "Existing DB Pending",
            "description": "Pending",
            "category": "Uncategorized",
            "tx_type": "pending",
            "source": "enable_banking",
        }
    )

    inst = repo.get_institution("eu_p429")
    assert inst is not None
    res1 = await conn.sync(inst, repo, force=True)
    assert res1.status == "ok"
    ext_ids = {t["external_tx_id"] for t in repo.list_transactions()}
    assert "chk_book_p1" in ext_ids  # Page-1 booked tx preserved
    assert "chk_pend_p1" not in ext_ids  # Page-1 pending tx NOT persisted on interrupted fetch
    assert "existing_db_pend" in ext_ids  # Pre-existing DB pending tx NOT swept
    assert "card_90" in ext_ids

    # Round 2: Checking MUST still retry full 730d (NOT poisoned by Credit Card's 90d ceiling!)
    sync_round["n"] = 2
    u1_dates.clear()
    inst2 = repo.get_institution("eu_p429")
    assert inst2 is not None
    assert "eu_p429:eu_p429_2222" in (inst2["config"].get("eb_max_supported_lookback_days") or {})
    assert "eu_p429:eu_p429_1111" not in (inst2["config"].get("eb_max_supported_lookback_days") or {})
    res2 = await conn.sync(inst2, repo, force=True)
    assert res2.status == "ok"
    assert u1_dates == [from_730]


async def test_enable_banking_backfill_state_resets_on_auth_edit_and_backup_roundtrip(tmp_path: Path) -> None:
    """Verify auth_flows & institutions reset backfill/cap state and backup full/connections_config handle both keys."""
    from financial_planner.main import create_server

    data_dir = tmp_path / "data"
    secrets = MemorySecretStore()
    priv_pem, _ = generate_ephemeral_rsa_keypair()
    secrets.set_secret("enable_banking", "private_key_pem", priv_pem)
    secrets.set_secret("enable_banking", "app_id", "eb-app-reset")

    captured_state: dict[str, str] = {}

    def auth_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/aspsps":
            return httpx.Response(200, json={"aspsps": [{"name": "DemoBank", "country": "ES", "maximum_consent_validity": 15552000}]})
        if request.url.path == "/auth":
            body = json.loads(request.content.decode("utf-8"))
            captured_state["state"] = str(body.get("state") or "")
            return httpx.Response(200, json={"url": "https://bank.example/sca"})
        if request.url.path == "/sessions":
            return httpx.Response(
                200,
                json={
                    "session_id": "fresh-sca-sess-1",
                    "access": {"valid_until": "2027-06-15T00:00:00Z"},
                    "accounts": [{"uid": "u1", "currency": "EUR", "cash_account_type": "CACC"}],
                },
            )
        return httpx.Response(404)

    mcp, runtime = create_server(
        data_dir=data_dir,
        demo=False,
        secret_store=secrets,
        connector_overrides=[EnableBankingConnector(secrets, http_transport=httpx.MockTransport(auth_handler))],
    )
    repo = runtime.repo

    repo.upsert_institution(
        {
            "id": "eu_reset_bank",
            "name": "Demo Reset Bank",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": False,
            "config_json": json.dumps(
                {
                    "aspsp_name": "DemoBank",
                    "aspsp_country": "ES",
                    "redirect_url": "https://callback.example/",
                    "tx_lookback_days": 730,
                    "eb_backfilled_accounts": {"eu_reset_bank:eu_reset_bank_1111": 365},
                    "eb_max_supported_lookback_days": {"eu_reset_bank:eu_reset_bank_1111": 365},
                }
            ),
        }
    )

    # 1. Full backup preserves both system keys; connections_config export strips both ledger-coupled keys
    tool_export = await mcp.get_tool("export_database_backup")
    tool_inspect = await mcp.get_tool("inspect_database_backup")
    assert tool_export is not None and tool_inspect is not None

    full_out = (await tool_export.run({"scope": "full"})).structured_content
    assert full_out is not None
    full_path = str(full_out["backup_path"])
    full_inspect = (await tool_inspect.run({"backup_path": full_path})).structured_content
    assert full_inspect is not None and full_inspect["status"] == "ok"

    cfg_out = (await tool_export.run({"scope": "connections_config"})).structured_content
    assert cfg_out is not None
    cfg_path = str(cfg_out["backup_path"])
    cfg_inspect = (await tool_inspect.run({"backup_path": cfg_path})).structured_content
    assert cfg_inspect is not None and cfg_inspect["status"] == "ok"

    # Import connections_config into a fresh server -> backfill/cap keys stripped cleanly
    fresh_dir = tmp_path / "fresh"
    mcp_fresh, runtime_fresh = create_server(data_dir=fresh_dir, demo=False, secret_store=MemorySecretStore())
    dst_zip = runtime_fresh.backups_dir / Path(cfg_path).name
    dst_zip.parent.mkdir(parents=True, exist_ok=True)
    dst_zip.write_bytes(Path(cfg_path).read_bytes())
    tool_import = await mcp_fresh.get_tool("import_database_backup")
    assert tool_import is not None
    imp_out = (
        await tool_import.run({"backup_path": str(dst_zip), "import_mode": "connections_only"})
    ).structured_content
    assert imp_out is not None and imp_out["status"] == "imported"
    imported_inst = runtime_fresh.repo.get_institution("eu_reset_bank")
    assert imported_inst is not None
    assert imported_inst["config"].get("tx_lookback_days") == 730
    assert "eb_backfilled_accounts" not in imported_inst["config"]
    assert "eb_max_supported_lookback_days" not in imported_inst["config"]

    # 2. app_add_institution changing tx_lookback_days clears eb_max_supported_lookback_days; updating session_id clears both
    tool_add = await mcp.get_tool("app_add_institution")
    assert tool_add is not None
    await tool_add.run(
        {
            "payload": {
                "mode": "update",
                "id": "eu_reset_bank",
                "name": "Demo Reset Bank",
                "connector_type": "enable_banking",
                "country_group": "ES",
                "config": {"tx_lookback_days": 365},
            }
        }
    )
    after_lb = repo.get_institution("eu_reset_bank")
    assert after_lb is not None
    assert "eb_max_supported_lookback_days" not in after_lb["config"]
    assert "eb_backfilled_accounts" in after_lb["config"]

    await tool_add.run(
        {
            "payload": {
                "mode": "update",
                "id": "eu_reset_bank",
                "name": "Demo Reset Bank",
                "connector_type": "enable_banking",
                "country_group": "ES",
                "config": {"session_id": "new-sess-999"},
            }
        }
    )
    after_sess = repo.get_institution("eu_reset_bank")
    assert after_sess is not None
    assert "eb_backfilled_accounts" not in after_sess["config"]
    assert "eb_max_supported_lookback_days" not in after_sess["config"]

    # 3. app_enable_banking_complete_auth clears both backfill & max-cap state on fresh SCA consent
    with repo.connect() as conn:
        cfg_now = dict((repo.get_institution("eu_reset_bank") or {}).get("config") or {})
        cfg_now["eb_backfilled_accounts"] = {"eu_reset_bank:eu_reset_bank_1111": 90}
        cfg_now["eb_max_supported_lookback_days"] = {"eu_reset_bank:eu_reset_bank_1111": 90}
        conn.execute("UPDATE institutions SET config_json = ? WHERE id = ?", (json.dumps(cfg_now), "eu_reset_bank"))

    tool_start = await mcp.get_tool("app_enable_banking_start_auth")
    tool_complete = await mcp.get_tool("app_enable_banking_complete_auth")
    assert tool_start is not None and tool_complete is not None
    await tool_start.run(
        {
            "institution_id": "eu_reset_bank",
            "aspsp_name": "DemoBank",
            "aspsp_country": "ES",
            "redirect_url": "https://callback.example/",
        }
    )
    assert captured_state.get("state")
    await tool_complete.run(
        {
            "institution_id": "eu_reset_bank",
            "callback_url_or_code": f"https://callback.example/?code=authcode123&state={captured_state['state']}",
        }
    )
    after_sca = repo.get_institution("eu_reset_bank")
    assert after_sca is not None
    assert "eb_backfilled_accounts" not in after_sca["config"]
    assert "eb_max_supported_lookback_days" not in after_sca["config"]


async def test_spending_property_id_tagging_via_rules_and_manual_override(tmp_path: Path) -> None:
    from financial_planner.main import create_server
    from financial_planner.secrets import MemorySecretStore

    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    repo = runtime.repo
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.10, "test")
    repo.upsert_property(
        {
            "id": "prop_oak",
            "name": "123 Oak St Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 250000.0,
        }
    )
    repo.upsert_institution({"id": "us_chk_bank", "name": "Demo US Bank", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account(
        {
            "id": "us_chk_1",
            "institution_id": "us_chk_bank",
            "name": "Demo Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 5000.0,
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "us_chk_1",
            "external_tx_id": "hoa_tx_1",
            "booking_date": "2026-06-05",
            "amount_local": -150.0,
            "currency": "USD",
            "merchant": "OAKRIDGE HOA DUES",
            "description": "ACH Debit Oakridge HOA",
            "category": "Uncategorized",
            "tx_type": "spend",
            "source": "manual",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "us_chk_1",
            "external_tx_id": "pm_draw_1",
            "booking_date": "2026-06-10",
            "amount_local": 1650.0,
            "currency": "USD",
            "merchant": "DEMO PM OWNER DRAW",
            "description": "ACH Credit Owner Draw",
            "category": "Uncategorized",
            "tx_type": "income",
            "source": "manual",
        }
    )

    # 1. Invalid property_id MUST raise validation error
    with pytest.raises(Exception, match="Property 'does_not_exist' not found"):
        await mcp.call_tool(
            "app_update_category_rule",
            {
                "pattern": "OAKRIDGE HOA",
                "category": "HOA",
                "tx_type": "property_expense",
                "property_id": "does_not_exist",
            },
        )

    # 2. Valid property_id on rule tags matching HOA debit cleanly
    res_rule = await mcp.call_tool(
        "app_update_category_rule",
        {
            "pattern": "OAKRIDGE HOA",
            "category": "HOA",
            "tx_type": "property_expense",
            "property_id": "prop_oak",
        },
    )
    assert res_rule.structured_content["status"] == "saved"

    # 3. Direct manual categorization tags PM owner draw with tx_type="rent" + property_id="prop_oak"
    txs = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert txs["hoa_tx_1"]["tx_type"] == "property_expense"
    assert txs["hoa_tx_1"]["property_id"] == "prop_oak"

    res_cat = await mcp.call_tool(
        "app_categorize_transactions",
        {
            "transaction_ids": [int(txs["pm_draw_1"]["id"])],
            "category": "Rental Income",
            "tx_type": "rent",
            "property_id": "prop_oak",
            "lock": True,
        },
    )
    assert res_cat.structured_content["property_id"] == "prop_oak"

    # 4. analyze_spending exposes available_properties and property_id on rules + transactions
    sp_res = await mcp.call_tool("app_get_dashboard_state", {"tab": "spending", "currency": "USD", "filters": {"window": "ALL"}})
    sp = sp_res.structured_content["spending"]
    assert any(p["id"] == "prop_oak" for p in sp["available_properties"])
    assert any(r["property_id"] == "prop_oak" for r in sp["category_rules"])
    tx_by_merch = {t["merchant"]: t for t in sp["transactions"]}
    assert tx_by_merch["OAKRIDGE HOA DUES"]["property_id"] == "prop_oak"
    assert tx_by_merch["DEMO PM OWNER DRAW"]["property_id"] == "prop_oak"

    # 5. Higher-priority rule with property_id=None clears stale property_id from lower-priority rule!
    await mcp.call_tool(
        "app_update_category_rule",
        {
            "pattern": "OAKRIDGE HOA DUES",
            "category": "Housing",
            "tx_type": "spend",
            "priority": 1,
        },
    )
    txs_after_override = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert txs_after_override["hoa_tx_1"]["category"] == "Housing"
    assert txs_after_override["hoa_tx_1"]["property_id"] is None

    # 6. app_categorize_transactions switching away from rent/property_expense clears property_id in DB & response
    res_clear = await mcp.call_tool(
        "app_categorize_transactions",
        {
            "transaction_ids": [int(txs["pm_draw_1"]["id"])],
            "category": "Salary",
            "tx_type": "income",
            "property_id": "prop_oak",
            "lock": True,
        },
    )
    assert res_clear.structured_content["property_id"] is None
    txs_after_clear = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert txs_after_clear["pm_draw_1"]["property_id"] is None

    # 7. Invalid property_id on app_categorize_transactions MUST be rejected
    with pytest.raises(Exception, match="not found"):
        await mcp.call_tool(
            "app_categorize_transactions",
            {
                "transaction_ids": [int(txs["pm_draw_1"]["id"])],
                "category": "Rental Income",
                "tx_type": "rent",
                "property_id": "nonexistent_prop",
                "lock": True,
            },
        )


def test_rental_property_cashflows_excluded_from_personal_burn_while_primary_residence_kept(
    tmp_path: Path,
) -> None:
    """Rental-linked property_expense & rent are excluded from personal burn/income while Primary Residence stays included and Real Estate reconciliation remains active."""
    from financial_planner.engines.real_estate import get_real_estate_summary

    repo = LedgerRepository(tmp_path / "rental_isolation.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {"id": "bank_us", "name": "Demo US Bank", "connector_type": "manual", "country_group": "US"}
    )
    repo.upsert_account(
        {
            "id": "chk_us",
            "institution_id": "bank_us",
            "name": "Demo US Checking",
            "account_type": "checking",
            "currency": "USD",
            "cash_balance_local": 20000.0,
        }
    )
    repo.upsert_property(
        {
            "id": "r_managed",
            "name": "Demo Managed Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 300000.0,
        }
    )
    repo.upsert_property(
        {
            "id": "r_self",
            "name": "Demo Self Rental",
            "property_role": "self_managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 250000.0,
        }
    )
    repo.upsert_property(
        {
            "id": "p_primary",
            "name": "Demo Primary Home",
            "property_role": "primary_residence",
            "country": "US",
            "currency": "USD",
            "estimated_value": 500000.0,
        }
    )
    repo.upsert_property_ledger_entry(
        {
            "property_id": "r_managed",
            "entry_type": "mortgage_payment",
            "entry_date": "2026-04-01",
            "period_month": "2026-04",
            "amount_total": 1800.0,
            "principal_amount": 500.0,
            "interest_amount": 1000.0,
            "escrow_amount": 300.0,
            "currency": "USD",
            "source": "mortgage_pdf",
        }
    )

    # Personal living spend + salary
    repo.upsert_transaction(
        {
            "account_id": "chk_us",
            "external_tx_id": "groc_1",
            "booking_date": "2026-04-05",
            "amount_local": -100.0,
            "currency": "USD",
            "merchant": "Whole Foods Market",
            "category": "Groceries",
            "tx_type": "spend",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "chk_us",
            "external_tx_id": "sal_1",
            "booking_date": "2026-04-01",
            "amount_local": 5000.0,
            "currency": "USD",
            "merchant": "Acme Payroll",
            "category": "Salary",
            "tx_type": "income",
            "source": "test",
        }
    )
    # Rental-linked mortgage outflow & rental inflow -> MUST be excluded from personal burn & income
    repo.upsert_transaction(
        {
            "account_id": "chk_us",
            "external_tx_id": "rental_mtg_1",
            "booking_date": "2026-04-02",
            "amount_local": -1800.0,
            "currency": "USD",
            "merchant": "Demo Mortgage Servicer ACH",
            "category": "Housing",
            "tx_type": "property_expense",
            "property_id": "r_managed",
            "category_locked": True,
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "chk_us",
            "external_tx_id": "rental_rent_1",
            "booking_date": "2026-04-03",
            "amount_local": 2400.0,
            "currency": "USD",
            "merchant": "Tenant Rent Deposit",
            "category": "Rental Income",
            "tx_type": "rent",
            "property_id": "r_self",
            "category_locked": True,
            "source": "test",
        }
    )
    # Primary-residence property_expense & unlinked property_expense -> MUST remain in personal living burn
    repo.upsert_transaction(
        {
            "account_id": "chk_us",
            "external_tx_id": "primary_mtg_1",
            "booking_date": "2026-04-04",
            "amount_local": -1500.0,
            "currency": "USD",
            "merchant": "Primary Home Mortgage",
            "category": "Housing",
            "tx_type": "property_expense",
            "property_id": "p_primary",
            "category_locked": True,
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "chk_us",
            "external_tx_id": "unlinked_prop_1",
            "booking_date": "2026-04-06",
            "amount_local": -200.0,
            "currency": "USD",
            "merchant": "Misc Home Repair",
            "category": "Home Improvement",
            "tx_type": "property_expense",
            "property_id": None,
            "category_locked": True,
            "source": "test",
        }
    )

    report = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30", currency="USD")
    s = report["summary"]
    assert s["total_spend_usd"] == pytest.approx(1800.0)  # 100 + 1500 + 200
    assert s["total_income_usd"] == pytest.approx(5000.0)
    assert s["rental_cashflow_excluded_count"] == 2
    assert s["rental_expenses_excluded_usd"] == pytest.approx(1800.0)
    assert s["rental_income_excluded_usd"] == pytest.approx(2400.0)
    assert s["rental_expenses_excluded_eur"] == pytest.approx(1800.0 / 1.10, abs=0.02)
    assert s["rental_income_excluded_eur"] == pytest.approx(2400.0 / 1.10, abs=0.02)
    # Rental transactions still appear in the transaction table with property_id
    tx_by_merch = {t["merchant"]: t for t in report["transactions"]}
    assert tx_by_merch["Demo Mortgage Servicer ACH"]["property_id"] == "r_managed"
    assert tx_by_merch["Tenant Rent Deposit"]["property_id"] == "r_self"

    # Real Estate bank reconciliation still consumes the rental-linked bank mortgage payment
    re_summary = get_real_estate_summary(repo, property_id="r_managed", period="ALL")
    managed_prop = re_summary["rentals"][0]
    assert managed_prop["bank_reconciliation"] is not None
    assert managed_prop["bank_reconciliation"]["bank_expense_outflows_usd"] == pytest.approx(1800.0)
    assert managed_prop["bank_reconciliation"]["reconciled"] is True

    # Deactivating/selling a rental property MUST still keep its historical cash flows out of personal burn
    # while hiding it from active available_properties
    repo.upsert_property(
        {
            "id": "r_managed",
            "name": "Demo Managed Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 300000.0,
            "active": False,
        }
    )
    report_after_sale = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30", currency="USD")
    assert report_after_sale["summary"]["total_spend_usd"] == pytest.approx(1800.0)
    assert report_after_sale["summary"]["rental_cashflow_excluded_count"] == 2
    assert all(p["id"] != "r_managed" for p in report_after_sale["available_properties"])


def test_cross_currency_fx_pairing_5d_window_vs_same_currency_3d_window(tmp_path: Path) -> None:
    """Cross-currency FX transfers pair within ±5 days (rejecting 6d), while same-currency stays ±3 days (rejecting 4d)."""
    repo = LedgerRepository(tmp_path / "fx_window.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {"id": "bank_us", "name": "Demo US Bank", "connector_type": "manual", "country_group": "US"}
    )
    repo.upsert_institution(
        {"id": "bank_eu", "name": "Demo EU Bank", "connector_type": "manual", "country_group": "ES"}
    )
    repo.upsert_account(
        {"id": "chk_us_1", "institution_id": "bank_us", "name": "US Bank A", "account_type": "checking", "currency": "USD"}
    )
    repo.upsert_account(
        {"id": "chk_us_2", "institution_id": "bank_us", "name": "US Bank B", "account_type": "checking", "currency": "USD"}
    )
    repo.upsert_account(
        {"id": "chk_eu_1", "institution_id": "bank_eu", "name": "EU Bank A", "account_type": "checking", "currency": "EUR"}
    )

    # 1. Cross-currency FX 5 days apart -> MUST pair
    repo.upsert_transaction(
        {"account_id": "chk_us_1", "external_tx_id": "fx5_out", "booking_date": "2026-04-01", "amount_local": -1100.0, "currency": "USD", "merchant": "To EUR", "source": "test"}
    )
    repo.upsert_transaction(
        {"account_id": "chk_eu_1", "external_tx_id": "fx5_in", "booking_date": "2026-04-06", "amount_local": 1000.0, "currency": "EUR", "merchant": "From USD", "source": "test"}
    )
    # 2. Cross-currency FX 6 days apart -> MUST NOT pair
    repo.upsert_transaction(
        {"account_id": "chk_us_1", "external_tx_id": "fx6_out", "booking_date": "2026-04-10", "amount_local": -550.0, "currency": "USD", "merchant": "To EUR", "source": "test"}
    )
    repo.upsert_transaction(
        {"account_id": "chk_eu_1", "external_tx_id": "fx6_in", "booking_date": "2026-04-16", "amount_local": 500.0, "currency": "EUR", "merchant": "From USD", "source": "test"}
    )
    # 3. Same-currency 4 days apart -> MUST NOT pair (stays strictly ±3 days)
    repo.upsert_transaction(
        {"account_id": "chk_us_1", "external_tx_id": "same4_out", "booking_date": "2026-04-20", "amount_local": -300.0, "currency": "USD", "merchant": "ACH Transfer", "source": "test"}
    )
    repo.upsert_transaction(
        {"account_id": "chk_us_2", "external_tx_id": "same4_in", "booking_date": "2026-04-24", "amount_local": 300.0, "currency": "USD", "merchant": "ACH Deposit", "source": "test"}
    )

    stats = apply_categorization_and_dedup(repo, start_date="2026-04-01", end_date="2026-04-30")
    assert stats["transfers_paired"] == 1
    txs = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert int(txs["fx5_out"]["is_internal_transfer"]) == 1
    assert int(txs["fx5_in"]["is_internal_transfer"]) == 1
    assert int(txs["fx6_out"]["is_internal_transfer"]) == 0
    assert int(txs["fx6_in"]["is_internal_transfer"]) == 0
    assert int(txs["same4_out"]["is_internal_transfer"]) == 0
    assert int(txs["same4_in"]["is_internal_transfer"]) == 0


def test_short_fx_phrase_suggested_pattern_in_triage(tmp_path: Path) -> None:
    """Compact FX labels ('To EUR', 'USD to EUR') get safe word-boundary auto-rule patterns while generic short stopwords ('To Co') stay empty."""
    import re

    repo = LedgerRepository(tmp_path / "fx_triage.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {"id": "bank_us", "name": "Demo US Bank", "connector_type": "manual", "country_group": "US"}
    )
    repo.upsert_account(
        {"id": "chk_us", "institution_id": "bank_us", "name": "US Bank", "account_type": "checking", "currency": "USD"}
    )
    repo.upsert_transaction(
        {"account_id": "chk_us", "external_tx_id": "fx_1", "booking_date": "2026-04-05", "amount_local": -1200.0, "currency": "USD", "merchant": "To EUR", "description": "To EUR", "source": "test"}
    )
    repo.upsert_transaction(
        {"account_id": "chk_us", "external_tx_id": "short_1", "booking_date": "2026-04-06", "amount_local": -40.0, "currency": "USD", "merchant": "To Co", "description": "To Co", "source": "test"}
    )

    report = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30", currency="USD")
    by_key = {g["group_key"]: g for g in report["uncategorized_groups"]}
    fx_pat = by_key["to eur"]["suggested_pattern"]
    assert fx_pat != ""
    compiled = re.compile(fx_pat, re.IGNORECASE)
    assert compiled.search("To EUR")
    assert compiled.search("To EUR To EUR")
    assert not compiled.search("Transfer into Europe")
    assert not compiled.search("tomato euro")
    assert by_key["to co"]["suggested_pattern"] == ""


def _make_rental_fx_repo(db_path: Path) -> LedgerRepository:
    """Build a USD + EUR checking ledger at a flat 1.10 EUR/USD rate with one self-managed rental."""
    repo = LedgerRepository(db_path)
    repo.upsert_fx_rate("2024-01-01", "EUR", "USD", 1.10, "test")
    for inst_id, country in (("bank_us", "US"), ("bank_eu", "ES")):
        repo.upsert_institution(
            {"id": inst_id, "name": f"Demo {country} Bank", "connector_type": "manual", "country_group": country}
        )
    for acc_id, inst_id, ccy in (("chk_us", "bank_us", "USD"), ("chk_eu", "bank_eu", "EUR")):
        repo.upsert_account(
            {"id": acc_id, "institution_id": inst_id, "name": f"Demo {ccy}", "account_type": "checking", "currency": ccy}
        )
    repo.upsert_property(
        {
            "id": "r_self",
            "name": "Demo Self Rental",
            "property_role": "self_managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 250000.0,
        }
    )
    return repo


def test_fx_pairing_prefers_3d_counterpart_over_closer_rate_in_extended_window(tmp_path: Path) -> None:
    """Weekly FX transfers keep their nearby counterpart even if a leg 5 days away has a closer implied rate."""
    repo = _make_rental_fx_repo(tmp_path / "fx_tiers.db")
    for account_id, ext_id, booked, amount, ccy in (
        ("chk_us", "out1", "2026-04-01", -1100.0, "USD"),
        ("chk_eu", "in1", "2026-04-03", 995.0, "EUR"),
        ("chk_us", "out2", "2026-04-08", -1095.0, "USD"),
        ("chk_eu", "in2", "2026-04-10", 990.0, "EUR"),
    ):
        repo.upsert_transaction(
            {
                "account_id": account_id,
                "external_tx_id": ext_id,
                "booking_date": booked,
                "amount_local": amount,
                "currency": ccy,
                "merchant": "Demo FX",
                "tx_type": "income" if amount > 0 else "spend",
                "source": "test",
            }
        )

    assert apply_categorization_and_dedup(repo)["transfers_paired"] == 2
    txs = repo.list_transactions()
    ext_by_id = {t["id"]: t["external_tx_id"] for t in txs}
    pairs = {t["external_tx_id"]: ext_by_id.get(t["transfer_pair_tx_id"]) for t in txs}
    assert pairs == {"out1": "in1", "in1": "out1", "out2": "in2", "in2": "out2"}


@pytest.mark.parametrize(
    ("tx_type", "amount"),
    [("property_expense", 150.0), ("rent", -150.0)],
)
def test_rental_reversals_do_not_stretch_personal_burn_window(
    tmp_path: Path, tx_type: str, amount: float
) -> None:
    """Rental refunds and returned rent are excluded too, so an old one never dilutes monthly burn on ALL."""
    repo = _make_rental_fx_repo(tmp_path / "rental_reversal.db")
    for month in ("01", "02", "03"):
        repo.upsert_transaction(
            {
                "account_id": "chk_us",
                "external_tx_id": f"groc_{month}",
                "booking_date": f"2026-{month}-15",
                "amount_local": -3000.0,
                "currency": "USD",
                "merchant": "Demo Grocer",
                "category": "Groceries",
                "tx_type": "spend",
                "source": "test",
            }
        )
    baseline = analyze_spending(repo)
    repo.upsert_transaction(
        {
            "account_id": "chk_us",
            "external_tx_id": "reversal",
            "booking_date": "2024-03-10",
            "amount_local": amount,
            "currency": "USD",
            "merchant": "Demo Rental Reversal",
            "category": "Housing",
            "tx_type": tx_type,
            "property_id": "r_self",
            "category_locked": True,
            "source": "test",
        }
    )

    report = analyze_spending(repo)
    assert report["months_covered"] == baseline["months_covered"]
    assert report["start_date"] == baseline["start_date"]
    assert report["monthly_trend"] == baseline["monthly_trend"]
    assert report["summary"]["monthly_burn_usd"] == baseline["summary"]["monthly_burn_usd"]
    assert report["summary"]["rental_cashflow_excluded_count"] == 1
    # Totals stay gross like Real Estate bank_reconciliation: reversals are never added to or netted from them
    assert report["summary"]["rental_expenses_excluded_usd"] == 0.0
    assert report["summary"]["rental_income_excluded_usd"] == 0.0

    flags = {t["merchant"]: t["is_rental_excluded"] for t in report["transactions"]}
    assert flags == {"Demo Rental Reversal": True, "Demo Grocer": False}


@pytest.mark.parametrize("label", ["USD -> EUR", "USD > EUR", "USD.EUR", "USD → EUR", "USD/EUR", "From USD to EUR"])
def test_fx_label_separators_get_suggested_pattern(label: str) -> None:
    """Arrow, dot, and slash FX labels get a word-boundary pattern that doesn't match longer words."""
    import re

    from financial_planner.engines.spending import _build_group_suggested_pattern

    pattern = _build_group_suggested_pattern([{"merchant": label, "description": ""}], label)
    assert pattern
    assert re.search(pattern, label, re.IGNORECASE)
    assert not re.search(pattern, "USDC EUROPE", re.IGNORECASE)


def test_uncategorized_groups_include_connection_and_account_sources(tmp_path: Path) -> None:
    """Uncategorized triage groups expose originating connection names, account display names, and combined sources."""
    repo = LedgerRepository(tmp_path / "triage_sources.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {"id": "bank_alpha", "name": "Demo Alpha Bank", "connector_type": "plaid", "country_group": "US"}
    )
    repo.upsert_institution(
        {"id": "bank_beta", "name": "Demo Beta Bank", "connector_type": "enable_banking", "country_group": "ES"}
    )
    repo.upsert_account(
        {
            "id": "chk_alpha",
            "institution_id": "bank_alpha",
            "name": "OFX Checking (...1111)",
            "account_type": "checking",
            "currency": "USD",
        }
    )
    repo.update_account_metadata("chk_alpha", display_name="Alpha Checking")
    repo.upsert_account(
        {
            "id": "chk_beta",
            "institution_id": "bank_beta",
            "name": "Demo Beta Bank",
            "account_type": "checking",
            "currency": "EUR",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "chk_alpha",
            "external_tx_id": "u_1",
            "booking_date": "2026-04-05",
            "amount_local": -45.0,
            "currency": "USD",
            "merchant": "Unknown Local Vendor",
            "description": "Unknown Local Vendor",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "chk_beta",
            "external_tx_id": "u_2",
            "booking_date": "2026-04-06",
            "amount_local": -60.0,
            "currency": "EUR",
            "merchant": "Unknown Local Vendor",
            "description": "Unknown Local Vendor",
            "source": "test",
        }
    )

    report = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30", currency="USD")
    grp = report["uncategorized_groups"][0]
    assert grp["accounts"] == ["Alpha Checking", "Demo Beta Bank"]
    assert grp["connections"] == ["Demo Alpha Bank", "Demo Beta Bank"]
    # When account name matches connection name ("Demo Beta Bank"), avoid redundant "Demo Beta Bank · Demo Beta Bank"
    assert grp["sources"] == ["Demo Alpha Bank · Alpha Checking", "Demo Beta Bank"]


def _seed_triage_accounts(tmp_path: Path, accounts: list[dict[str, str]]) -> LedgerRepository:
    """Seed one `Demo Bank` connection with `accounts`, each holding one uncategorized charge from one merchant."""
    repo = LedgerRepository(tmp_path / "triage_accounts.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {"id": "demo_bank", "name": "Demo Bank", "connector_type": "simplefin", "country_group": "US"}
    )
    for acc in accounts:
        repo.upsert_account(
            {"institution_id": "demo_bank", "account_type": "checking", "currency": "USD", **acc}
        )
        repo.upsert_transaction(
            {
                "account_id": acc["id"],
                "external_tx_id": f"tx_{acc['id']}",
                "booking_date": "2026-04-05",
                "amount_local": -25.0,
                "currency": "USD",
                "merchant": "Unknown Local Vendor",
                "description": "Unknown Local Vendor",
                "source": "test",
            }
        )
    return repo


def test_transaction_and_rule_preview_account_names_match_triage_nickname(tmp_path: Path) -> None:
    """Transaction rows and rule-preview samples use the nickname Triage shows, so searching for it finds them."""
    repo = _seed_triage_accounts(tmp_path, [{"id": "chk", "name": "OFX Checking (...1111)"}])
    repo.update_account_metadata("chk", display_name="Joint Checking")

    report = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30")
    preview = preview_category_rule(repo, pattern="Unknown Local Vendor")

    assert report["uncategorized_groups"][0]["accounts"] == ["Joint Checking"]
    assert [tx["account_name"] for tx in report["transactions"]] == ["Joint Checking"]
    assert [m["account_name"] for m in preview["sample_matches"]] == ["Joint Checking"]


def test_triage_sources_distinguish_same_named_accounts_like_accounts_tab(tmp_path: Path) -> None:
    """Same-named accounts at one connection stay separate sources, labelled exactly as the Accounts tab labels them."""
    repo = _seed_triage_accounts(
        tmp_path,
        [{"id": "demo_bank_sf_1111", "name": "Checking"}, {"id": "demo_bank_sf_2222", "name": "Checking"}],
    )

    report = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30")
    grp = report["uncategorized_groups"][0]

    assert grp["sources"] == ["Demo Bank · Checking (...1111)", "Demo Bank · Checking (...2222)"]
    overview = compute_accounts_overview(repo)
    overview_names = [a["effective_name"] for inst in overview["bank_institutions"] for a in inst["accounts"]]
    assert grp["accounts"] == sorted(overview_names)


def test_superseded_inactive_duplicate_does_not_add_suffix(tmp_path: Path) -> None:
    """A closed duplicate replaced by an active account is out of scope, so the active account keeps its plain name."""
    repo = _seed_triage_accounts(tmp_path, [{"id": "demo_bank_sf_1111", "name": "Checking", "dedup_group": "chk"}])
    repo.upsert_account(
        {
            "id": "demo_bank_sf_2222",
            "institution_id": "demo_bank",
            "name": "Checking",
            "account_type": "checking",
            "currency": "USD",
            "dedup_group": "chk",
            "active": False,
        }
    )
    report = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30")
    assert report["uncategorized_groups"][0]["sources"] == ["Demo Bank · Checking"]


@pytest.mark.parametrize(
    ("account_name", "expected_source"),
    [
        ("DEMO BANK", "DEMO BANK"),
        ("Demo Bank (EUR)", "Demo Bank (EUR)"),
        ("demo bank Checking", "demo bank Checking"),
        ("Demo Banking Plus", "Demo Bank · Demo Banking Plus"),
        ("My Demo Bank", "Demo Bank · My Demo Bank"),
    ],
)
def test_triage_source_omits_connection_already_leading_account_name(
    tmp_path: Path, account_name: str, expected_source: str
) -> None:
    """The connection prefix is dropped only when the account name already starts with it as whole words."""
    repo = _seed_triage_accounts(tmp_path, [{"id": "chk", "name": account_name}])
    report = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30")
    assert report["uncategorized_groups"][0]["sources"] == [expected_source]


@pytest.mark.parametrize(
    "corrupting_sql",
    ["UPDATE institutions SET name = '  '", "DELETE FROM institutions"],
    ids=["blank_name", "missing_row"],
)
def test_triage_source_falls_back_to_institution_id(tmp_path: Path, corrupting_sql: str) -> None:
    """A blank or missing institution row falls back to `institution_id` instead of failing the report."""
    repo = _seed_triage_accounts(tmp_path, [{"id": "chk", "name": "Checking"}])
    raw = sqlite3.connect(repo.db_path)  # foreign keys are off on a bare connection
    raw.execute(corrupting_sql)
    raw.commit()
    raw.close()

    grp = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30")["uncategorized_groups"][0]
    assert grp["connections"] == ["demo_bank"]
    assert grp["sources"] == ["demo_bank · Checking"]


async def test_sold_rental_can_still_be_linked_from_rules_and_transactions(tmp_path: Path) -> None:
    """Late bills and older history of a sold rental can be linked to it, so they stay out of personal burn."""
    from financial_planner.main import create_server

    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    repo = runtime.repo
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.10, "test")
    prop = {
        "id": "prop_oak",
        "name": "Demo Oak Rental",
        "property_role": "managed_rental",
        "country": "US",
        "currency": "USD",
    }
    repo.upsert_property(prop)
    repo.upsert_institution(
        {"id": "demo_bank", "name": "Demo Bank", "connector_type": "manual", "country_group": "US"}
    )
    repo.upsert_account(
        {"id": "chk", "institution_id": "demo_bank", "name": "Checking", "account_type": "checking", "currency": "USD"}
    )
    for ext_id, merchant, amount in (
        ("hoa", "OAKRIDGE HOA", -150.0),
        ("tax", "COUNTY TAX OFFICE", -900.0),
        ("living", "GROCER", -100.0),
    ):
        repo.upsert_transaction(
            {
                "account_id": "chk",
                "external_tx_id": ext_id,
                "booking_date": "2026-04-05",
                "amount_local": amount,
                "currency": "USD",
                "merchant": merchant,
                "category": "Uncategorized",
                "tx_type": "spend",
                "source": "test",
            }
        )
    rule = {"pattern": "OAKRIDGE HOA", "category": "HOA", "tx_type": "property_expense", "property_id": "prop_oak"}
    saved = (await mcp.call_tool("app_update_category_rule", rule)).structured_content
    repo.upsert_property({**prop, "active": False})

    # Editing the existing rule keeps the sold property linked
    await mcp.call_tool(
        "app_update_category_rule", {**rule, "rule_id": saved["rule_id"], "category": "HOA Dues"}
    )
    # A transaction that was never categorized before the sale can be linked afterwards
    tax_id = next(int(t["id"]) for t in repo.list_transactions() if t["external_tx_id"] == "tax")
    await mcp.call_tool(
        "app_categorize_transactions",
        {
            "transaction_ids": [tax_id],
            "category": "Property Tax",
            "tx_type": "property_expense",
            "property_id": "prop_oak",
        },
    )

    report = analyze_spending(repo, start_date="2026-04-01", end_date="2026-04-30")
    assert report["summary"]["total_spend_usd"] == pytest.approx(100.0)
    assert report["summary"]["rental_expenses_excluded_usd"] == pytest.approx(1050.0)
    assert [(r["category"], r["property_id"]) for r in report["category_rules"]] == [("HOA Dues", "prop_oak")]
    assert report["available_properties"] == []
    assert report["sold_properties"] == [
        {"id": "prop_oak", "name": "Demo Oak Rental", "property_role": "managed_rental"}
    ]
