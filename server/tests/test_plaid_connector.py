"""Offline tests for the strictly read-only Plaid connector, Hosted Link flow, and MCP tools.

All HTTP traffic is intercepted via `httpx.MockTransport` — zero live network calls.
Uses exclusively anonymized synthetic test credentials and fixture data.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from financial_planner.connectors.plaid import (
    SHARED_PLAID_SECRET_ID,
    PlaidConnector,
    PlaidLinkCompletionError,
    _plaid_post,
    exchange_plaid_public_token,
    get_shared_plaid_status,
    poll_plaid_hosted_link,
    resolve_plaid_credentials,
    start_plaid_hosted_link,
    validate_plaid_api_base,
    validate_plaid_environment,
    validate_plaid_hosted_link_url,
    validate_plaid_public_token,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.net_worth import compute_net_worth_summary
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore

SYNTH_CLIENT_ID = "plaid_test_client_id_012345"
SYNTH_PROD_SECRET = "plaid_test_prod_secret_987654"
SYNTH_SANDBOX_SECRET = "plaid_test_sbox_secret_456789"
SYNTH_ACCESS_TOKEN = "access-production-synth-00000001"
SYNTH_PUBLIC_TOKEN = "public-production-synth-00000002"
SYNTH_SANDBOX_PUB = "public-sandbox-synth-00000003"


def _json_response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


def test_plaid_validators_host_pinning_and_readonly_endpoint_allowlist() -> None:
    assert validate_plaid_environment(None) == "production"
    assert validate_plaid_environment("sandbox") == "sandbox"
    with pytest.raises(ValueError, match="retired"):
        validate_plaid_environment("development")
    with pytest.raises(ValueError, match="Unsupported Plaid environment"):
        validate_plaid_environment("staging")

    assert validate_plaid_api_base(None, environment="production") == "https://production.plaid.com"
    assert validate_plaid_api_base(None, environment="sandbox") == "https://sandbox.plaid.com"
    assert validate_plaid_api_base("https://production.plaid.com/", environment="production") == "https://production.plaid.com"
    with pytest.raises(ValueError, match="not permitted"):
        validate_plaid_api_base("https://evil.example.com", environment="production")
    # Environment-to-host pinning: cannot send production creds to sandbox or vice versa
    with pytest.raises(ValueError, match="not permitted"):
        validate_plaid_api_base("https://sandbox.plaid.com", environment="production")
    with pytest.raises(ValueError, match="not permitted"):
        validate_plaid_api_base("https://production.plaid.com", environment="sandbox")
    # Path/query/fragment injection MUST be rejected so endpoint allowlisting cannot be bypassed
    for bad_url in (
        "https://production.plaid.com/transfer/create",
        "https://production.plaid.com/transfer/create#",
        "https://production.plaid.com/transfer/create?x=1",
        "https://production.plaid.com/?foo=bar",
        "https://production.plaid.com/#frag",
    ):
        with pytest.raises(ValueError, match="bare origin"):
            validate_plaid_api_base(bad_url, environment="production")
    with pytest.raises(ValueError, match="HTTPS"):
        validate_plaid_api_base("http://production.plaid.com", environment="production")

    assert validate_plaid_hosted_link_url("https://hosted.plaid.com/link/abc123") == "https://hosted.plaid.com/link/abc123"
    with pytest.raises(ValueError, match="not permitted"):
        validate_plaid_hosted_link_url("https://evil.example.com/link/abc123")
    with pytest.raises(ValueError, match="HTTPS"):
        validate_plaid_hosted_link_url("http://hosted.plaid.com/link/abc123")

    assert validate_plaid_public_token(SYNTH_PUBLIC_TOKEN) == SYNTH_PUBLIC_TOKEN
    with pytest.raises(ValueError, match="Invalid Plaid public_token"):
        validate_plaid_public_token("public-development-legacy-123456")


@pytest.mark.asyncio
async def test_plaid_endpoint_allowlist_blocks_transfer_and_payment_routes() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: _json_response({}))) as client:
        for forbidden_path in (
            "/transfer/create",
            "/transfer/authorization/create",
            "/payment_initiation/payment/create",
            "/bank_transfer/create",
            "/item/remove",
        ):
            with pytest.raises(ValueError, match="read-only guard blocked"):
                await _plaid_post(client, "https://production.plaid.com", forbidden_path, {})


def test_shared_plaid_credential_resolution_and_overrides() -> None:
    secrets = MemorySecretStore()
    assert get_shared_plaid_status(secrets) == {
        "has_client_id": False,
        "has_secret": False,
        "has_sandbox_secret": False,
        "client_id_valid": False,
        "secret_valid": False,
        "sandbox_secret_valid": False,
        "production_ready": False,
        "sandbox_ready": False,
        "ready": False,
    }

    # Sandbox-only keys MUST NOT claim production readiness (`ready: False`, `sandbox_ready: True`)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "sandbox_secret", SYNTH_SANDBOX_SECRET)
    sbox_only = get_shared_plaid_status(secrets)
    assert sbox_only["ready"] is False
    assert sbox_only["production_ready"] is False
    assert sbox_only["sandbox_ready"] is True
    assert sbox_only["sandbox_secret_valid"] is True
    assert sbox_only["secret_valid"] is False

    # Invalid production secret alongside valid sandbox secret MUST keep secret_valid=False and ready=False
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", "bad secret with spaces")
    invalid_prod = get_shared_plaid_status(secrets)
    assert invalid_prod["has_secret"] is True
    assert invalid_prod["secret_valid"] is False
    assert invalid_prod["ready"] is False
    assert invalid_prod["sandbox_ready"] is True

    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)
    secrets.set_secret("chase_us", "access_token", SYNTH_ACCESS_TOKEN)

    status = get_shared_plaid_status(secrets)
    assert status["ready"] is True
    assert status["production_ready"] is True
    assert status["sandbox_ready"] is True
    assert status["has_client_id"] is True
    assert status["has_secret"] is True
    assert status["has_sandbox_secret"] is True

    # Production uses shared production secret; sandbox prefers sandbox_secret
    assert resolve_plaid_credentials(secrets, "chase_us", {"environment": "production"}) == (
        SYNTH_CLIENT_ID,
        SYNTH_PROD_SECRET,
        SYNTH_ACCESS_TOKEN,
    )
    assert resolve_plaid_credentials(secrets, "chase_us", {"environment": "sandbox"}) == (
        SYNTH_CLIENT_ID,
        SYNTH_SANDBOX_SECRET,
        SYNTH_ACCESS_TOKEN,
    )

    # Per-institution override takes precedence over shared secrets
    secrets.set_secret("chase_us", "secret", "override_secret_value_11")
    assert resolve_plaid_credentials(secrets, "chase_us", {"environment": "production"})[1] == "override_secret_value_11"


@pytest.mark.asyncio
async def test_plaid_hosted_link_start_optional_products_fallback_and_update_mode() -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "production.plaid.com"
        assert req.url.path == "/link/token/create"
        body = json.loads(req.content.decode("utf-8"))
        seen_bodies.append(body)
        if "optional_products" in body:
            return _json_response(
                {"error_type": "INVALID_INPUT", "error_code": "INVALID_PRODUCT", "error_message": "investments not enabled"},
                status_code=400,
            )
        return _json_response(
            {
                "link_token": "link-production-synth-lt-01",
                "hosted_link_url": "https://hosted.plaid.com/link/synth-session-01",
                "expiration": "2026-12-03T22:00:00Z",
            }
        )

    transport = httpx.MockTransport(handler)
    res = await start_plaid_hosted_link(
        SYNTH_CLIENT_ID,
        SYNTH_PROD_SECRET,
        institution_id="chase_us",
        environment="production",
        http_transport=transport,
    )
    assert res["optional_products_skipped"] is True
    assert res["update_mode"] is False
    assert res["hosted_link_url"] == "https://hosted.plaid.com/link/synth-session-01"
    assert len(seen_bodies) == 2
    assert seen_bodies[0]["optional_products"] == ["investments", "liabilities"]
    assert "optional_products" not in seen_bodies[1]
    assert seen_bodies[1]["products"] == ["transactions"]
    assert "hosted_link" in seen_bodies[1]

    # Update Mode MUST pass `access_token` and omit `products` / `optional_products`
    seen_bodies.clear()
    upd = await start_plaid_hosted_link(
        SYNTH_CLIENT_ID,
        SYNTH_PROD_SECRET,
        institution_id="chase_us",
        environment="production",
        access_token=SYNTH_ACCESS_TOKEN,
        http_transport=transport,
    )
    assert upd["update_mode"] is True
    assert len(seen_bodies) == 1
    assert seen_bodies[0]["access_token"] == SYNTH_ACCESS_TOKEN
    assert "products" not in seen_bodies[0]
    assert "optional_products" not in seen_bodies[0]


@pytest.mark.asyncio
async def test_plaid_hosted_link_poll_states_and_secret_scrubbing() -> None:
    # 1. Empty link_sessions -> retryable pending error
    with pytest.raises(PlaidLinkCompletionError) as exc_info:
        await poll_plaid_hosted_link(
            SYNTH_CLIENT_ID,
            SYNTH_PROD_SECRET,
            "link-production-lt-01",
            http_transport=httpx.MockTransport(lambda req: _json_response({"link_sessions": []})),
        )
    assert exc_info.value.retryable is True
    assert "not finished yet" in str(exc_info.value).lower()

    # 2. Update Mode: abandoned (exit object present) MUST NOT be treated as completed
    abandoned_resp = {
        "link_sessions": [
            {
                "finished_at": "2026-12-03T21:40:00Z",
                "exit": {"error": None, "metadata": {"status": "requires_credentials"}},
            }
        ]
    }
    with pytest.raises(PlaidLinkCompletionError) as exc_abandoned:
        await poll_plaid_hosted_link(
            SYNTH_CLIENT_ID,
            SYNTH_PROD_SECRET,
            "link-production-lt-01",
            update_mode=True,
            http_transport=httpx.MockTransport(lambda req: _json_response(abandoned_resp)),
        )
    assert exc_abandoned.value.retryable is True
    assert "requires_credentials" in str(exc_abandoned.value)

    # 3. Update Mode: finished_at present and exit is None -> succeeded
    ok_upd = await poll_plaid_hosted_link(
        SYNTH_CLIENT_ID,
        SYNTH_PROD_SECRET,
        "link-production-lt-01",
        update_mode=True,
        http_transport=httpx.MockTransport(
            lambda req: _json_response({"link_sessions": [{"finished_at": "2026-12-03T21:42:00Z", "exit": None}]})
        ),
    )
    assert ok_upd == {"status": "updated"}

    # 4. New Link mode: extracts public_token and bank metadata from item_add_results
    ready_resp = {
        "link_sessions": [
            {
                "finished_at": "2026-12-03T21:43:00Z",
                "exit": None,
                "results": {
                    "item_add_results": [
                        {
                            "public_token": SYNTH_PUBLIC_TOKEN,
                            "institution": {"institution_id": "ins_56", "name": "Demo US Bank"},
                            "accounts": [{"account_id": "acc_1"}, {"account_id": "acc_2"}],
                        }
                    ]
                },
            }
        ]
    }
    polled = await poll_plaid_hosted_link(
        SYNTH_CLIENT_ID,
        SYNTH_PROD_SECRET,
        "link-production-lt-01",
        update_mode=False,
        http_transport=httpx.MockTransport(lambda req: _json_response(ready_resp)),
    )
    assert polled["public_token"] == SYNTH_PUBLIC_TOKEN
    assert polled["plaid_institution_name"] == "Demo US Bank"
    assert polled["accounts_count"] == 2

    # 5. Exchange error MUST scrub secrets
    def failing_exchange(req: httpx.Request) -> httpx.Response:
        return _json_response(
            {
                "error_type": "INVALID_INPUT",
                "error_code": "INVALID_PUBLIC_TOKEN",
                "error_message": f"bad token {SYNTH_PUBLIC_TOKEN} for {SYNTH_PROD_SECRET}",
            },
            status_code=400,
        )

    with pytest.raises(PlaidLinkCompletionError) as exc_exch:
        await exchange_plaid_public_token(
            SYNTH_CLIENT_ID,
            SYNTH_PROD_SECRET,
            SYNTH_PUBLIC_TOKEN,
            http_transport=httpx.MockTransport(failing_exchange),
        )
    assert exc_exch.value.retryable is False
    assert SYNTH_PUBLIC_TOKEN not in str(exc_exch.value)
    assert SYNTH_PROD_SECRET not in str(exc_exch.value)


@pytest.mark.asyncio
async def test_plaid_sync_accounts_signs_cursor_mutation_retry_and_holdings_no_double_count(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "plaid.db")
    repo.upsert_fx_rate("2026-12-03", "EUR", "USD", 1.10, "test")
    inst_id = "demo_plaid_us"
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Demo Plaid US",
            "connector_type": "plaid",
            "country_group": "US",
            "require_vpn_match": True,
            "config_json": json.dumps({"environment": "production"}),
        }
    )

    secrets = MemorySecretStore()
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)
    secrets.set_secret(inst_id, "access_token", SYNTH_ACCESS_TOKEN)

    sync_call_count = 0
    mutation_triggered = False

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal sync_call_count, mutation_triggered
        body = json.loads(req.content.decode("utf-8"))
        assert body["client_id"] == SYNTH_CLIENT_ID
        assert body["secret"] == SYNTH_PROD_SECRET
        assert body["access_token"] == SYNTH_ACCESS_TOKEN

        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "plaid_chk_001",
                            "name": "Everyday Checking 99887766",
                            "mask": "7766",
                            "type": "depository",
                            "subtype": "checking",
                            "balances": {"current": 4200.50, "available": 4100.00, "iso_currency_code": "USD"},
                        },
                        {
                            "account_id": "plaid_cc_002",
                            "name": "Rewards Card",
                            "mask": "4411",
                            "type": "credit",
                            "subtype": "credit card",
                            "balances": {"current": 650.25, "available": 9349.75, "limit": 10000.0, "iso_currency_code": "USD"},
                        },
                        {
                            "account_id": "plaid_inv_003",
                            "name": "Brokerage",
                            "mask": "3300",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 10500.00, "iso_currency_code": "USD"},
                        },
                    ]
                }
            )

        if req.url.path == "/transactions/sync":
            sync_call_count += 1
            cursor = body.get("cursor", "")
            # Simulate mutation during pagination on page 2 of first attempt
            if not cursor:
                return _json_response(
                    {
                        "added": [
                            {
                                "transaction_id": "tx_pending_1",
                                "account_id": "plaid_cc_002",
                                "date": "2026-12-02",
                                "amount": 42.50,  # Plaid positive = outflow (spend)
                                "pending": True,
                                "merchant_name": "Coffee Roasters",
                                "name": "COFFEE ROASTERS 12345678",
                                "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                                "iso_currency_code": "USD",
                            },
                            {
                                "transaction_id": "tx_payroll_1",
                                "account_id": "plaid_chk_001",
                                "date": "2026-12-01",
                                "amount": -3500.00,  # Plaid negative = inflow (income)
                                "pending": False,
                                "merchant_name": "Employer Payroll",
                                "name": "DIRECT DEPOSIT PAYROLL",
                                "personal_finance_category": {"primary": "INCOME"},
                                "iso_currency_code": "USD",
                            },
                        ],
                        "modified": [],
                        "removed": [],
                        "next_cursor": "cur_page_1",
                        "has_more": True,
                    }
                )
            if cursor == "cur_page_1" and not mutation_triggered:
                mutation_triggered = True
                return _json_response(
                    {
                        "error_type": "TRANSACTIONS_ERROR",
                        "error_code": "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION",
                        "error_message": "Restart from initial cursor",
                    },
                    status_code=400,
                )
            return _json_response(
                {
                    "added": [
                        {
                            "transaction_id": "tx_posted_1",
                            "pending_transaction_id": "tx_pending_1",
                            "account_id": "plaid_cc_002",
                            "date": "2026-12-03",
                            "amount": 42.50,
                            "pending": False,
                            "merchant_name": "Coffee Roasters",
                            "name": "COFFEE ROASTERS",
                            "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
                            "iso_currency_code": "USD",
                        }
                    ],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "cur_final_1",
                    "has_more": False,
                }
            )

        if req.url.path == "/investments/holdings/get":
            return _json_response(
                {
                    "securities": [
                        {"security_id": "sec_voo", "ticker_symbol": "VOO", "name": "Vanguard S&P 500", "type": "etf", "is_cash_equivalent": False},
                        {"security_id": "sec_usd", "ticker_symbol": "CUR:USD", "name": "US Dollar", "type": "cash", "is_cash_equivalent": True},
                    ],
                    "holdings": [
                        {
                            "account_id": "plaid_inv_003",
                            "security_id": "sec_voo",
                            "quantity": 20.0,
                            "institution_price": 500.0,
                            "institution_value": 10000.0,
                            "cost_basis": 8000.0,
                            "iso_currency_code": "USD",
                        },
                        {
                            "account_id": "plaid_inv_003",
                            "security_id": "sec_usd",
                            "quantity": 500.0,
                            "institution_price": 1.0,
                            "institution_value": 500.0,
                            "cost_basis": 500.0,
                            "iso_currency_code": "USD",
                        },
                    ],
                }
            )
        raise AssertionError(f"Unexpected path: {req.url.path}")

    connector = PlaidConnector(secrets, http_transport=httpx.MockTransport(handler))
    inst = repo.get_institution(inst_id)
    assert inst is not None
    health = await connector.check_health(inst)
    assert health.ok is True

    res = await connector.sync(inst, repo)
    assert res.status == "ok"
    assert res.accounts_updated == 3
    assert res.holdings_updated == 1  # non-cash VOO only; CUR:USD rolled into account cash balance
    assert mutation_triggered is True
    assert sync_call_count == 4  # page1 -> page2(mutation) -> restart page1 -> page2(ok)

    # Verify cursor persisted in config_json
    refreshed_inst = repo.get_institution(inst_id)
    assert refreshed_inst is not None
    assert refreshed_inst["config"]["transactions_cursor"] == "cur_final_1"

    # Verify account types, masked digits, and balance sign conventions
    accts = {a["account_type"]: a for a in repo.list_accounts(active_only=True)}
    assert accts["checking"]["balance_local"] == pytest.approx(4200.50)
    assert "99887766" not in accts["checking"]["name"]
    assert accts["credit_card"]["balance_local"] == pytest.approx(-650.25)
    # Brokerage account cash is 500.00 (not 10500.00!), so Net Worth NEVER double-counts holdings!
    assert accts["taxable"]["balance_local"] == pytest.approx(500.00)

    nw = compute_net_worth_summary(repo, currency="USD")
    # Expected: Brokers = 10000 (VOO) + 500 (cash) = 10500; Cash = 4200.50 - 650.25 (CC) = 3550.25; Total = 14050.25
    assert nw["totals"]["brokers_usd"] == pytest.approx(10500.00)
    assert nw["totals"]["cash_usd"] == pytest.approx(3550.25)
    assert nw["totals"]["total_debt_usd"] == pytest.approx(650.25)
    assert nw["totals"]["total_usd"] == pytest.approx(14050.25)

    # Verify transactions sign inversion + superseded pending tx removal
    txs = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert "tx_pending_1" not in txs  # superseded by posted tx_posted_1
    assert txs["tx_posted_1"]["amount_local"] == pytest.approx(-42.50)
    assert txs["tx_posted_1"]["tx_type"] == "spend"
    assert txs["tx_posted_1"]["category"] == "Food And Drink"
    assert txs["tx_payroll_1"]["amount_local"] == pytest.approx(3500.00)
    assert txs["tx_payroll_1"]["tx_type"] == "income"

    # Second sync: test `removed` tx deletion + stale account deactivation + `ITEM_LOGIN_REQUIRED`
    def second_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "plaid_chk_001",
                            "name": "Everyday Checking",
                            "mask": "7766",
                            "type": "depository",
                            "subtype": "checking",
                            "balances": {"current": 4300.00, "iso_currency_code": "USD"},
                        },
                        {
                            "account_id": "plaid_cc_002",
                            "name": "Rewards Card",
                            "mask": "4411",
                            "type": "credit",
                            "subtype": "credit card",
                            "balances": {"current": None, "available": 9500.00, "iso_currency_code": "USD"},
                        },
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            assert body["cursor"] == "cur_final_1"
            return _json_response(
                {
                    "added": [],
                    "modified": [],
                    "removed": [{"transaction_id": "tx_posted_1"}],
                    "next_cursor": "cur_final_2",
                    "has_more": False,
                }
            )
        raise AssertionError(f"Unexpected path: {req.url.path}")

    connector2 = PlaidConnector(secrets, http_transport=httpx.MockTransport(second_handler))
    res2 = await connector2.sync(refreshed_inst, repo)
    assert res2.status == "ok"
    assert any("skipped 'available' credit limit" in w for w in res2.warnings)
    # Missing credit card current balance preserves prior -650.25 instead of using 9500 available limit!
    active_accts = {a["account_type"]: a for a in repo.list_accounts(active_only=True)}
    assert "taxable" not in active_accts  # deactivated when removed from /accounts/get
    assert active_accts["credit_card"]["balance_local"] == pytest.approx(-650.25)
    assert "tx_posted_1" not in {t["external_tx_id"] for t in repo.list_transactions()}

    # Third sync: ITEM_LOGIN_REQUIRED -> status="needs_consent"
    def expired_handler(req: httpx.Request) -> httpx.Response:
        return _json_response(
            {"error_type": "ITEM_ERROR", "error_code": "ITEM_LOGIN_REQUIRED", "error_message": "login expired"},
            status_code=400,
        )

    connector3 = PlaidConnector(secrets, http_transport=httpx.MockTransport(expired_handler))
    res3 = await connector3.sync(repo.get_institution(inst_id) or {}, repo)
    assert res3.status == "needs_consent"
    assert "Update Mode" in (res3.error or "")


@pytest.mark.asyncio
async def test_mcp_plaid_hosted_link_update_mode_manual_token_and_shared_slug_guards(tmp_path: Path) -> None:
    secrets = MemorySecretStore()
    poll_attempts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal poll_attempts
        body = json.loads(req.content.decode("utf-8"))
        if req.url.path == "/link/token/create":
            is_upd = "access_token" in body
            return _json_response(
                {
                    "link_token": "link-production-upd-01" if is_upd else "link-production-new-01",
                    "hosted_link_url": (
                        "https://hosted.plaid.com/link/upd-session-01"
                        if is_upd
                        else "https://hosted.plaid.com/link/new-session-01"
                    ),
                    "expiration": "2026-12-03T23:00:00Z",
                }
            )
        if req.url.path == "/link/token/get":
            poll_attempts += 1
            if body["link_token"] == "link-production-new-01":
                if poll_attempts == 1:
                    return _json_response({"link_sessions": []})  # unfinished on first click -> retryable!
                return _json_response(
                    {
                        "link_sessions": [
                            {
                                "finished_at": "2026-12-03T22:05:00Z",
                                "exit": None,
                                "results": {
                                    "item_add_results": [
                                        {
                                            "public_token": SYNTH_PUBLIC_TOKEN,
                                            "institution": {"institution_id": "ins_1", "name": "Chase"},
                                            "accounts": [{"account_id": "a1"}],
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                )
            return _json_response({"link_sessions": [{"finished_at": "2026-12-03T22:10:00Z", "exit": None}]})
        if req.url.path == "/item/public_token/exchange":
            tok = body["public_token"]
            if tok == SYNTH_SANDBOX_PUB:
                return _json_response({"access_token": "access-sandbox-manual-01", "item_id": "item_sbox_01"})
            return _json_response({"access_token": SYNTH_ACCESS_TOKEN, "item_id": "item_prod_01"})
        raise AssertionError(f"Unexpected path: {req.url.path}")

    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=secrets,
        connector_overrides=[PlaidConnector(secrets, http_transport=httpx.MockTransport(handler))],
    )

    # 1. Reserved slug 'plaid' is blocked for new institutions
    with pytest.raises(Exception, match="reserved for shared OS Keyring"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "mode": "create",
                    "id": "plaid",
                    "name": "Plaid Shared",
                    "connector_type": "plaid",
                    "country_group": "US",
                }
            },
        )

    # 2. Create per-bank Plaid institution + store shared keys via app_store_credential
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "mode": "create",
                "id": "chase_us",
                "name": "Chase US",
                "connector_type": "plaid",
                "country_group": "US",
                "require_vpn_match": True,
                "config": {"environment": "production"},
            }
        },
    )
    await mcp.call_tool(
        "app_store_credential",
        {"connector_id": SHARED_PLAID_SECRET_ID, "field": "client_id", "value": SYNTH_CLIENT_ID},
    )
    await mcp.call_tool(
        "app_store_credential",
        {"connector_id": SHARED_PLAID_SECRET_ID, "field": "secret", "value": SYNTH_PROD_SECRET},
    )

    state_before = (await mcp.call_tool("app_get_dashboard_state", {"tab": "connections"})).structured_content
    assert state_before["connections"]["shared_plaid"]["ready"] is True
    chase_row = next(i for i in state_before["connections"]["institutions"] if i["id"] == "chase_us")
    assert chase_row["has_credentials"] is False

    # 3. Start Hosted Link -> first complete fails retryably (unfinished) -> second succeeds!
    start_res = (
        await mcp.call_tool(
            "app_plaid_start_link",
            {"institution_id": "chase_us", "environment": "production", "update_mode": False},
        )
    ).structured_content
    assert start_res["hosted_link_url"] == "https://hosted.plaid.com/link/new-session-01"
    assert "link_token" not in start_res  # never leaked to UI!

    with pytest.raises(Exception, match="not finished yet"):
        await mcp.call_tool("app_plaid_complete_link", {"institution_id": "chase_us"})

    complete_res = (await mcp.call_tool("app_plaid_complete_link", {"institution_id": "chase_us"})).structured_content
    assert complete_res["status"] == "linked"
    assert complete_res["plaid_institution_name"] == "Chase"
    assert complete_res["accounts_linked"] == 1
    assert "access_token" not in complete_res
    assert secrets.get_secret("chase_us", "access_token") == SYNTH_ACCESS_TOKEN

    # 4. Update Mode repairs existing login without overwriting access_token
    runtime.repo.update_institution_sync_state("chase_us", status="needs_consent", error="ITEM_LOGIN_REQUIRED")
    upd_start = (
        await mcp.call_tool(
            "app_plaid_start_link",
            {"institution_id": "chase_us", "environment": "production", "update_mode": True},
        )
    ).structured_content
    assert upd_start["update_mode"] is True
    assert upd_start["hosted_link_url"] == "https://hosted.plaid.com/link/upd-session-01"

    upd_done = (await mcp.call_tool("app_plaid_complete_link", {"institution_id": "chase_us"})).structured_content
    assert upd_done["status"] == "updated"
    assert upd_done["update_mode"] is True
    assert secrets.get_secret("chase_us", "access_token") == SYNTH_ACCESS_TOKEN
    refreshed = runtime.repo.get_institution("chase_us")
    assert refreshed is not None
    assert refreshed["last_sync_status"] is None

    # 5. Optional manual public_token exchange works directly and clears old cursor when Item changes
    with runtime.repo.connect() as conn:
        cfg = dict(refreshed["config"])
        cfg["transactions_cursor"] = "old_cursor_xyz"
        conn.execute("UPDATE institutions SET config_json = ? WHERE id = ?", (json.dumps(cfg), "chase_us"))

    manual_res = (
        await mcp.call_tool(
            "app_plaid_complete_link",
            {"institution_id": "chase_us", "public_token": SYNTH_SANDBOX_PUB},
        )
    ).structured_content
    assert manual_res["status"] == "linked"
    assert secrets.get_secret("chase_us", "access_token") == "access-sandbox-manual-01"
    after_manual = runtime.repo.get_institution("chase_us")
    assert after_manual is not None
    assert after_manual["config"]["environment"] == "sandbox"
    assert "transactions_cursor" not in after_manual["config"]

    # 6. Shared slug 'plaid' delete protection when other Plaid institutions exist
    runtime.repo.upsert_institution(
        {
            "id": "plaid",
            "name": "Legacy Shared Row",
            "connector_type": "plaid",
            "country_group": "US",
        }
    )
    with pytest.raises(Exception, match="Cannot delete shared 'plaid'"):
        await mcp.call_tool("app_delete_institution", {"institution_id": "plaid", "delete_credentials": True})


@pytest.mark.asyncio
async def test_plaid_holdings_mixed_dates_liquidation_transient_failure_and_truncated_cursor(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "plaid_edge.db")
    repo.upsert_fx_rate("2026-12-03", "EUR", "USD", 1.10, "test")
    repo.upsert_fx_rate("2026-12-03", "CAD", "USD", 0.72, "test")
    inst_id = "ca_inv_plaid"
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Canadian Broker (Plaid)",
            "connector_type": "plaid",
            "country_group": "CA",
            "config_json": json.dumps({"environment": "production", "plaid_item_id": "item_ca_1"}),
        }
    )
    secrets = MemorySecretStore()
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)
    secrets.set_secret(inst_id, "access_token", SYNTH_ACCESS_TOKEN)

    # 1. Mixed `institution_price_as_of` dates + cross-currency (USD ETF inside CAD TFSA) + truncated has_more=True cursor
    def run1_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "tfsa_1",
                            "name": "My TFSA",
                            "type": "investment",
                            "subtype": "tfsa",
                            # Total CAD value: 1000 CAD (VOO worth 720 USD = 1000 CAD) + 500 CAD (XEQT) + 200 CAD cash = 1700 CAD
                            "balances": {"current": 1700.0, "iso_currency_code": "CAD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            # Truncated response: has_more=True without next_cursor -> MUST NOT persist cursor!
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": "", "has_more": True})
        if req.url.path == "/investments/holdings/get":
            return _json_response(
                {
                    "securities": [
                        {"security_id": "s_voo", "ticker_symbol": "VOO", "name": "VOO ETF", "type": "etf", "iso_currency_code": "USD"},
                        {"security_id": "s_xeqt", "ticker_symbol": "XEQT", "name": "XEQT ETF", "type": "etf", "iso_currency_code": "CAD"},
                    ],
                    "holdings": [
                        {
                            "account_id": "tfsa_1",
                            "security_id": "s_voo",
                            "quantity": 2.0,
                            "institution_price": 360.0,
                            "institution_value": 720.0,  # USD -> 1000 CAD at 0.72
                            "institution_price_as_of": "2026-12-03",
                            "iso_currency_code": "USD",
                        },
                        {
                            "account_id": "tfsa_1",
                            "security_id": "s_xeqt",
                            "quantity": 10.0,
                            "institution_price": 50.0,
                            "institution_value": 500.0,  # CAD -> 360 USD
                            "institution_price_as_of": "2026-12-01",  # older date!
                            "iso_currency_code": "CAD",
                        },
                    ],
                }
            )
        raise AssertionError(req.url.path)

    conn1 = PlaidConnector(secrets, http_transport=httpx.MockTransport(run1_handler))
    res1 = await conn1.sync(repo.get_institution(inst_id) or {}, repo)
    assert res1.status == "ok"
    assert res1.holdings_updated == 2
    # Cursor MUST NOT be persisted when pagination ended with has_more=True
    assert "transactions_cursor" not in (repo.get_institution(inst_id) or {})["config"]

    # Both holdings MUST be visible in list_latest_holdings (unified as_of_today date, not dropped by MAX(as_of_date))
    latest_h = {h["normalized_ticker"]: h for h in repo.list_latest_holdings(primary_only=False)}
    assert set(latest_h.keys()) == {"VOO", "XEQT"}
    acct1 = repo.list_accounts(active_only=True)[0]
    assert acct1["tax_bucket"] == "tax_free"  # Canadian TFSA mapped to tax_free
    assert acct1["balance_local"] == pytest.approx(200.0, abs=0.05)  # residual CAD cash = 1700 - 1000 - 500 = 200 CAD
    nw1 = compute_net_worth_summary(repo, currency="USD")
    # 720 USD (VOO) + 360 USD (XEQT) + 144 USD (200 CAD cash) = 1224 USD (zero double-counting!)
    assert nw1["totals"]["brokers_usd"] == pytest.approx(1224.0, abs=0.1)

    # 2. Transient `/investments/holdings/get` HTTP 500 MUST preserve prior cash balance (200 CAD), not overwrite with 1700 CAD!
    def run2_transient_fail(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "tfsa_1",
                            "name": "My TFSA",
                            "type": "investment",
                            "subtype": "tfsa",
                            "balances": {"current": 1700.0, "iso_currency_code": "CAD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": "c2", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            return _json_response({"error_code": "INTERNAL_SERVER_ERROR", "error_message": "boom"}, status_code=500)
        raise AssertionError(req.url.path)

    res2 = await PlaidConnector(secrets, http_transport=httpx.MockTransport(run2_transient_fail)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res2.status == "ok"
    assert repo.list_accounts(active_only=True)[0]["balance_local"] == pytest.approx(200.0, abs=0.05)
    assert compute_net_worth_summary(repo, currency="USD")["totals"]["brokers_usd"] == pytest.approx(1224.0, abs=0.1)

    # 3. Same-day sale of XEQT -> stale XEQT ticker deleted; then full liquidation to 1700 CAD cash -> CASH:ZERO prevents double-counting!
    def run3_liquidated(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "tfsa_1",
                            "name": "My TFSA",
                            "type": "investment",
                            "subtype": "tfsa",
                            "balances": {"current": 1700.0, "iso_currency_code": "CAD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": "c3", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            return _json_response(
                {
                    "securities": [{"security_id": "s_cad", "ticker_symbol": "CUR:CAD", "name": "CAD", "type": "cash", "is_cash_equivalent": True}],
                    "holdings": [
                        {
                            "account_id": "tfsa_1",
                            "security_id": "s_cad",
                            "quantity": 1700.0,
                            "institution_price": 1.0,
                            "institution_value": 1700.0,
                            "iso_currency_code": "CAD",
                        }
                    ],
                }
            )
        raise AssertionError(req.url.path)

    res3 = await PlaidConnector(secrets, http_transport=httpx.MockTransport(run3_liquidated)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res3.status == "ok"
    assert repo.list_latest_holdings(primary_only=False) == []  # CASH:ZERO has quantity 0 -> filtered out!
    assert repo.list_accounts(active_only=True)[0]["balance_local"] == pytest.approx(1700.0, abs=0.05)
    assert compute_net_worth_summary(repo, currency="USD")["totals"]["brokers_usd"] == pytest.approx(1224.0, abs=0.1)

    # Run 4: after full liquidation, a later transient /investments/holdings/get 500 MUST NOT freeze
    # the cash balance at 1700.0 just because an older historical date still had non-zero holdings!
    def run4_after_liquidation_500(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "tfsa_1",
                            "name": "Wealthsimple TFSA",
                            "type": "investment",
                            "subtype": "tfsa",
                            "balances": {"current": 2100.0, "iso_currency_code": "CAD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": "cur_4", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            return _json_response({"error_code": "INTERNAL_SERVER_ERROR", "error_message": "transient"}, status_code=500)
        raise AssertionError(req.url.path)

    res4 = await PlaidConnector(secrets, http_transport=httpx.MockTransport(run4_after_liquidation_500)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res4.status == "ok"
    assert repo.list_accounts(active_only=True)[0]["balance_local"] == pytest.approx(2100.0, abs=0.05)


@pytest.mark.asyncio
async def test_plaid_start_link_does_not_mutate_config_prematurely_and_poll_guards(tmp_path: Path) -> None:
    secrets = MemorySecretStore()
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "sandbox_secret", SYNTH_SANDBOX_SECRET)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/link/token/create":
            return _json_response(
                {
                    "link_token": "link-sandbox-abandoned-01",
                    "hosted_link_url": "https://hosted.plaid.com/link/abandoned-01",
                    "expiration": "2026-12-03T23:00:00Z",
                }
            )
        raise AssertionError(req.url.path)

    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=secrets,
        connector_overrides=[PlaidConnector(secrets, http_transport=httpx.MockTransport(handler))],
    )
    runtime.repo.upsert_institution(
        {
            "id": "prod_bank",
            "name": "Prod Bank",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps({"environment": "production", "transactions_cursor": "cur_keep"}),
        }
    )
    secrets.set_secret("prod_bank", "access_token", SYNTH_ACCESS_TOKEN)

    # Update Mode in mismatched environment ('sandbox' vs linked 'production') MUST fail before calling Plaid
    with pytest.raises(Exception, match="currently linked in 'production'"):
        await mcp.call_tool(
            "app_plaid_start_link",
            {"institution_id": "prod_bank", "environment": "sandbox", "update_mode": True},
        )

    # Starting a new-link in 'sandbox' and abandoning it MUST NOT overwrite existing 'production' config or cursor!
    await mcp.call_tool(
        "app_plaid_start_link",
        {"institution_id": "prod_bank", "environment": "sandbox", "update_mode": False},
    )
    unchanged = runtime.repo.get_institution("prod_bank")
    assert unchanged is not None
    assert unchanged["config"]["environment"] == "production"
    assert unchanged["config"]["transactions_cursor"] == "cur_keep"

    # poll_plaid_hosted_link guards against on_success.metadata.institution=null and legacy on_exit / EXIT events
    null_inst_resp = {
        "link_sessions": [
            {
                "finished_at": "2026-12-03T22:00:00Z",
                "on_success": {"public_token": SYNTH_PUBLIC_TOKEN, "metadata": {"institution": None}},
            }
        ]
    }
    polled = await poll_plaid_hosted_link(
        SYNTH_CLIENT_ID,
        SYNTH_PROD_SECRET,
        "link-production-lt-02",
        http_transport=httpx.MockTransport(lambda req: _json_response(null_inst_resp)),
    )
    assert polled["public_token"] == SYNTH_PUBLIC_TOKEN
    assert polled["plaid_institution_name"] is None

    # Update mode with legacy on_exit or EXIT event without HANDOFF must fail retryably
    for bad_upd_session in (
        {"finished_at": "2026-12-03T22:00:00Z", "on_exit": {"status": "requires_oauth"}},
        {
            "finished_at": "2026-12-03T22:00:00Z",
            "exit": None,
            "events": [{"event_name": "OPEN"}, {"event_name": "EXIT"}],
        },
    ):
        with pytest.raises(PlaidLinkCompletionError) as exc_u:
            await poll_plaid_hosted_link(
                SYNTH_CLIENT_ID,
                SYNTH_PROD_SECRET,
                "link-production-lt-03",
                update_mode=True,
                http_transport=httpx.MockTransport(
                    lambda req, sess=bad_upd_session: _json_response({"link_sessions": [sess]})
                ),
            )
        assert exc_u.value.retryable is True


@pytest.mark.asyncio
async def test_plaid_preserves_manual_category_lock_when_pending_transaction_posts(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    repo.upsert_fx_rate("2026-12-02", "EUR", "USD", 1.10, "test")
    secrets = MemorySecretStore()
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)
    inst_id = "plaid_lock_bank"
    secrets.set_secret(inst_id, "access_token", SYNTH_ACCESS_TOKEN)
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Lock Test Bank",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps({"environment": "production"}),
        }
    )

    acct_payload = {
        "accounts": [
            {
                "account_id": "plaid_chk_lock",
                "name": "Checking",
                "mask": "1111",
                "type": "depository",
                "subtype": "checking",
                "balances": {"current": 1000.0, "iso_currency_code": "USD"},
            }
        ]
    }

    # Sync 1: import a pending transaction
    def sync1_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(acct_payload)
        if req.url.path == "/transactions/sync":
            return _json_response(
                {
                    "added": [
                        {
                            "transaction_id": "tx_pend_lock",
                            "account_id": "plaid_chk_lock",
                            "amount": 58.0,
                            "iso_currency_code": "USD",
                            "date": "2026-12-01",
                            "merchant_name": "Corner Bistro",
                            "name": "CORNER BISTRO NYC",
                            "pending": True,
                            "personal_finance_category": {"primary": "GENERAL_MERCHANDISE"},
                        }
                    ],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "cur_lock_1",
                    "has_more": False,
                }
            )
        raise AssertionError(req.url.path)

    res1 = await PlaidConnector(secrets, http_transport=httpx.MockTransport(sync1_handler)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res1.status == "ok"
    pend_rows = repo.list_transactions()
    assert len(pend_rows) == 1
    pend_tx_db_id = int(pend_rows[0]["id"])
    assert pend_rows[0]["tx_type"] == "pending"

    # User manually categorizes and locks the pending transaction as "Dining"
    repo.categorize_transactions(
        [pend_tx_db_id],
        "Dining",
        lock=True,
        banking_account_types={"checking", "savings", "credit_card", "cash", "other"},
        protected_tx_types={"buy", "sell", "dividend", "interest"},
    )
    locked_row = repo.list_transactions()[0]
    assert locked_row["category"] == "Dining"
    assert int(locked_row["category_locked"]) == 1
    assert locked_row["tx_type"] == "pending"

    # Sync 2: pending transaction posts as a new transaction_id referencing pending_transaction_id
    def sync2_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(acct_payload)
        if req.url.path == "/transactions/sync":
            return _json_response(
                {
                    "added": [
                        {
                            "transaction_id": "tx_post_lock",
                            "pending_transaction_id": "tx_pend_lock",
                            "account_id": "plaid_chk_lock",
                            "amount": 58.0,
                            "iso_currency_code": "USD",
                            "date": "2026-12-02",
                            "merchant_name": "Corner Bistro",
                            "name": "CORNER BISTRO NYC",
                            "pending": False,
                            "personal_finance_category": {"primary": "GENERAL_MERCHANDISE"},
                        }
                    ],
                    "modified": [],
                    "removed": [{"transaction_id": "tx_pend_lock"}],
                    "next_cursor": "cur_lock_2",
                    "has_more": False,
                }
            )
        raise AssertionError(req.url.path)

    res2 = await PlaidConnector(secrets, http_transport=httpx.MockTransport(sync2_handler)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res2.status == "ok"

    posted_rows = repo.list_transactions()
    assert len(posted_rows) == 1
    posted = posted_rows[0]
    assert posted["external_tx_id"] == "tx_post_lock"
    assert posted["tx_type"] == "spend"  # promoted from pending to spend!
    assert posted["category"] == "Dining"  # manual override preserved!
    assert int(posted["category_locked"]) == 1  # lock preserved!

    # Even if a conflicting regex rule exists and categorization runs, the carried-over lock protects it!
    from financial_planner.engines.spending import apply_categorization_and_dedup

    repo.upsert_category_rule("Corner Bistro", "Shopping")
    apply_categorization_and_dedup(repo)
    after_rules = repo.list_transactions()[0]
    assert after_rules["category"] == "Dining"
    assert int(after_rules["category_locked"]) == 1


@pytest.mark.asyncio
async def test_plaid_env_switch_clears_stale_state_and_blocks_mismatched_token_sync(tmp_path: Path) -> None:
    secrets = MemorySecretStore()
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "sandbox_secret", SYNTH_SANDBOX_SECRET)
    http_called = False

    def fail_if_called(req: httpx.Request) -> httpx.Response:
        nonlocal http_called
        http_called = True
        raise AssertionError(f"Must not send mismatched-env token over HTTP: {req.url}")

    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=secrets,
        connector_overrides=[PlaidConnector(secrets, http_transport=httpx.MockTransport(fail_if_called))],
    )
    runtime.repo.upsert_institution(
        {
            "id": "switch_bank",
            "name": "Switch Bank",
            "connector_type": "plaid",
            "country_group": "US",
            "last_synced_at": "2026-12-05T10:00:00Z",
            "last_sync_status": "ok",
            "config_json": json.dumps(
                {
                    "environment": "sandbox",
                    "api_base_url": "https://sandbox.plaid.com",
                    "transactions_cursor": "cur_sbox_1",
                    "plaid_item_id": "item_sbox_1",
                    "plaid_institution_name": "First Platypus Bank",
                }
            ),
        }
    )
    secrets.set_secret("switch_bank", "access_token", "access-sandbox-synth-0001")
    runtime.store_pending_plaid_auth(
        "switch_bank",
        link_token="link-sandbox-old",
        environment="sandbox",
        api_base="https://sandbox.plaid.com",
        country_codes=["US"],
        update_mode=False,
        demo=False,
    )

    # Edit institution from sandbox -> production via app_add_institution
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "mode": "update",
                "id": "switch_bank",
                "name": "Switch Bank",
                "connector_type": "plaid",
                "country_group": "US",
                "config": {"environment": "production"},
            }
        },
    )

    inst = runtime.repo.get_institution("switch_bank")
    assert inst is not None
    assert inst["config"]["environment"] == "production"
    assert "api_base_url" not in inst["config"]
    assert "transactions_cursor" not in inst["config"]
    assert "plaid_item_id" not in inst["config"]
    assert "plaid_institution_name" not in inst["config"]
    assert inst["last_synced_at"] is None
    assert inst["last_sync_status"] is None

    # Connections status must report has_credentials=False for mismatched sandbox token in production
    conn_res = await mcp.call_tool("get_connections_status", {})
    inst_row = next(i for i in conn_res.structured_content["institutions"] if i["id"] == "switch_bank")
    assert inst_row["has_credentials"] is False
    assert inst_row["is_fresh_24h"] is False

    # Connector check_health and sync must reject mismatched sandbox token BEFORE any HTTP call
    connector = PlaidConnector(secrets, http_transport=httpx.MockTransport(fail_if_called))
    health = await connector.check_health(inst)
    assert health.ok is False
    assert health.has_credentials is False
    sync_res = await connector.sync(inst, runtime.repo)
    assert sync_res.status == "needs_consent"
    assert http_called is False

    # Retired access-development-... tokens must also be rejected in both production and sandbox (zero HTTP calls)
    secrets.set_secret("switch_bank", "access_token", "access-development-legacy-0001")
    dev_health = await connector.check_health(inst)
    assert dev_health.ok is False
    assert dev_health.has_credentials is False
    dev_sync = await connector.sync(inst, runtime.repo)
    assert dev_sync.status == "needs_consent"
    assert http_called is False

    # Legacy corrupted 'development' row can also be edited back to 'production' cleanly
    runtime.repo.upsert_institution(
        {
            "id": "legacy_dev_bank",
            "name": "Legacy Dev Bank",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps({"environment": "development", "api_base_url": "https://development.plaid.com"}),
        }
    )
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "mode": "update",
                "id": "legacy_dev_bank",
                "name": "Legacy Dev Bank",
                "connector_type": "plaid",
                "country_group": "US",
                "config": {"environment": "production"},
            }
        },
    )
    fixed = runtime.repo.get_institution("legacy_dev_bank")
    assert fixed is not None and fixed["config"]["environment"] == "production"


@pytest.mark.asyncio
async def test_plaid_removed_tx_unpairs_transfer_covers_inactive_acct_and_concurrency_guard(tmp_path: Path) -> None:
    from financial_planner.engines.spending import apply_categorization_and_dedup

    repo = LedgerRepository(tmp_path / "plaid_transfers.db")
    repo.upsert_fx_rate("2026-12-03", "EUR", "USD", 1.10, "test")
    secrets = MemorySecretStore()
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)

    inst_id = "plaid_xfer_bank"
    secrets.set_secret(inst_id, "access_token", SYNTH_ACCESS_TOKEN)
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Plaid Xfer Bank",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps({"environment": "production"}),
        }
    )
    repo.upsert_institution(
        {
            "id": "other_bank",
            "name": "Other Bank",
            "connector_type": "manual",
            "country_group": "US",
        }
    )
    repo.upsert_account(
        {
            "id": "other_bank:chk",
            "institution_id": "other_bank",
            "name": "Other Checking",
            "account_type": "checking",
            "currency": "USD",
            "balance_local": 5000.0,
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "other_bank:chk",
            "external_tx_id": "other_leg_1",
            "booking_date": "2026-12-02",
            "amount_local": 500.0,
            "currency": "USD",
            "amount_usd": 500.0,
            "amount_eur": 454.55,
            "merchant": "Transfer From Plaid",
            "description": "ACH In",
            "category": "Uncategorized",
            "tx_type": "income",
            "source": "manual",
        }
    )

    # Sync 1: two accounts (checking + savings), checking has -500 transfer leg AND self-referential pending_transaction_id
    def sync1(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "chk_1",
                            "name": "Checking",
                            "type": "depository",
                            "subtype": "checking",
                            "balances": {"current": 2000.0, "iso_currency_code": "USD"},
                        },
                        {
                            "account_id": "sav_2",
                            "name": "Savings",
                            "type": "depository",
                            "subtype": "savings",
                            "balances": {"current": 1000.0, "iso_currency_code": "USD"},
                        },
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response(
                {
                    "added": [
                        {
                            "transaction_id": "tx_xfer_leg",
                            "account_id": "chk_1",
                            "amount": 500.0,
                            "iso_currency_code": "USD",
                            "date": "2026-12-02",
                            "merchant_name": "Transfer To Other",
                            "name": "ACH OUT",
                            "pending": False,
                        },
                        {
                            "transaction_id": "tx_self_pend",
                            "pending_transaction_id": "tx_self_pend",
                            "account_id": "chk_1",
                            "amount": 15.0,
                            "iso_currency_code": "USD",
                            "date": "2026-12-02",
                            "merchant_name": "Coffee",
                            "name": "Coffee",
                            "pending": False,
                        },
                        {
                            "transaction_id": "tx_on_closed_sav",
                            "account_id": "sav_2",
                            "amount": 25.0,
                            "iso_currency_code": "USD",
                            "date": "2026-12-01",
                            "merchant_name": "Savings Fee",
                            "name": "Savings Fee",
                            "pending": False,
                        },
                    ],
                    "modified": [],
                    "removed": [],
                    "next_cursor": "cur_xf_1",
                    "has_more": False,
                }
            )
        raise AssertionError(req.url.path)

    res1 = await PlaidConnector(secrets, http_transport=httpx.MockTransport(sync1)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res1.status == "ok"
    assert "tx_self_pend" in {t["external_tx_id"] for t in repo.list_transactions()}

    # Pair internal transfer between chk_1 (-500) and other_bank:chk (+500)
    dedup = apply_categorization_and_dedup(repo)
    assert dedup["transfers_paired"] >= 1
    other_leg = next(t for t in repo.list_transactions() if t["external_tx_id"] == "other_leg_1")
    assert int(other_leg["is_internal_transfer"]) == 1
    assert other_leg["transfer_pair_tx_id"] is not None

    # Sync 2: sav_2 disappears (deactivated) while BOTH tx_xfer_leg AND tx_on_closed_sav are removed
    def sync2(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "chk_1",
                            "name": "Checking",
                            "type": "depository",
                            "subtype": "checking",
                            "balances": {"current": 2500.0, "iso_currency_code": "USD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response(
                {
                    "added": [],
                    "modified": [],
                    "removed": [
                        {"transaction_id": "tx_xfer_leg"},
                        {"transaction_id": "tx_on_closed_sav"},
                    ],
                    "next_cursor": "cur_xf_2",
                    "has_more": False,
                }
            )
        raise AssertionError(req.url.path)

    res2 = await PlaidConnector(secrets, http_transport=httpx.MockTransport(sync2)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res2.status == "ok"
    ext_ids = {t["external_tx_id"] for t in repo.list_transactions()}
    assert "tx_xfer_leg" not in ext_ids
    assert "tx_on_closed_sav" not in ext_ids  # removed even though sav_2 was deactivated!
    surviving_other = next(t for t in repo.list_transactions() if t["external_tx_id"] == "other_leg_1")
    assert int(surviving_other["is_internal_transfer"]) == 0  # un-paired cleanly!
    assert surviving_other["transfer_pair_tx_id"] is None

    # Sync 3: concurrent re-link from empty expected_item_id -> 'item_new_2' mid-sync MUST discard stale commit
    def sync3_raced(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            # Simulate concurrent re-link writing plaid_item_id + rotating access_token while sync is in-flight
            with repo.immediate_transaction() as conn:
                conn.execute(
                    "UPDATE institutions SET config_json = ? WHERE id = ?",
                    (json.dumps({"environment": "production", "plaid_item_id": "item_new_2"}), inst_id),
                )
            secrets.set_secret(inst_id, "access_token", "access-production-synth-rotated")
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "chk_1",
                            "name": "Stale Balance",
                            "type": "depository",
                            "subtype": "checking",
                            "balances": {"current": 99999.0, "iso_currency_code": "USD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response(
                {"added": [], "modified": [], "removed": [], "next_cursor": "cur_stale", "has_more": False}
            )
        raise AssertionError(req.url.path)

    res3 = await PlaidConnector(secrets, http_transport=httpx.MockTransport(sync3_raced)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res3.status == "error"
    assert "discarded stale sync results" in (res3.error or "")
    inst_after = repo.get_institution(inst_id)
    assert inst_after is not None and "transactions_cursor" not in inst_after["config"]


@pytest.mark.asyncio
async def test_plaid_stalled_cursor_breaks_early_and_lease_releases_on_credential_error(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "plaid_stalled.db")
    secrets = MemorySecretStore()
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)
    inst_id = "stalled_bank"
    secrets.set_secret(inst_id, "access_token", SYNTH_ACCESS_TOKEN)
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Stalled Bank",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps({"environment": "production", "transactions_cursor": "cur_same"}),
        }
    )
    sync_calls = 0

    def stalled_handler(req: httpx.Request) -> httpx.Response:
        nonlocal sync_calls
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "a1",
                            "name": "Checking",
                            "type": "depository",
                            "subtype": "checking",
                            "balances": {"current": 100.0, "iso_currency_code": "USD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            sync_calls += 1
            return _json_response(
                {"added": [], "modified": [], "removed": [], "next_cursor": "cur_same", "has_more": True}
            )
        raise AssertionError(req.url.path)

    res = await PlaidConnector(secrets, http_transport=httpx.MockTransport(stalled_handler)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res.status == "ok"
    assert sync_calls == 1  # broke immediately instead of looping 50 times!
    assert any("without advancing next_cursor" in w for w in res.warnings)

    # Verify app_plaid_complete_link releases lease if secret store throws during resolve_plaid_credentials
    class FlakySecrets(MemorySecretStore):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next = False

        def get_secret(self, connector_id: str, field: str) -> str | None:
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("transient keyring failure")
            return super().get_secret(connector_id, field)

    flaky = FlakySecrets()
    flaky.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    flaky.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)
    mcp, runtime = create_server(
        data_dir=tmp_path / "srv",
        demo=False,
        secret_store=flaky,
        connector_overrides=[
            PlaidConnector(
                flaky,
                http_transport=httpx.MockTransport(
                    lambda req: _json_response(
                        {
                            "link_sessions": [
                                {
                                    "finished_at": "2026-12-05T10:00:00Z",
                                    "exit": None,
                                    "results": {"item_add_results": [{"public_token": SYNTH_PUBLIC_TOKEN}]},
                                }
                            ]
                        }
                        if req.url.path == "/link/token/get"
                        else {"access_token": SYNTH_ACCESS_TOKEN, "item_id": "item_recovered"}
                    )
                ),
            )
        ],
    )
    runtime.repo.upsert_institution(
        {
            "id": "flaky_bank",
            "name": "Flaky Bank",
            "connector_type": "plaid",
            "country_group": "US",
            "config_json": json.dumps({"environment": "production"}),
        }
    )
    runtime.store_pending_plaid_auth(
        "flaky_bank",
        link_token="link-production-flaky",
        environment="production",
        api_base="https://production.plaid.com",
        country_codes=["US"],
        update_mode=False,
        demo=False,
    )
    flaky.fail_next = True
    with pytest.raises(Exception, match="transient keyring failure"):
        await mcp.call_tool("app_plaid_complete_link", {"institution_id": "flaky_bank"})

    # Lease must have been released so immediate retry succeeds!
    ok_res = await mcp.call_tool("app_plaid_complete_link", {"institution_id": "flaky_bank"})
    assert ok_res.structured_content["status"] == "linked"


@pytest.mark.asyncio
async def test_plaid_foreign_stock_currency_and_raw_asset_class_reset_to_auto(tmp_path: Path) -> None:
    """PR #24 Comments #2 & #4: Plaid CAD equity -> International Equity & bond CUSIP Reset-to-Auto via raw_asset_class."""
    repo = LedgerRepository(tmp_path / "plaid_v5.db")
    repo.upsert_fx_rate("2026-12-06", "CAD", "USD", 0.72, "test")
    repo.upsert_fx_rate("2026-12-06", "EUR", "USD", 1.10, "test")
    secrets = MemorySecretStore()
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_SANDBOX_SECRET)
    inst_id = "plaid_ca_inv"
    secrets.set_secret(inst_id, "access_token", "access-sandbox-demo-99999")
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Demo CA Broker",
            "connector_type": "plaid",
            "country_group": "CA",
            "config_json": json.dumps({"environment": "sandbox"}),
        }
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "ca_acct_1",
                            "name": "Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 5000.0, "iso_currency_code": "CAD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": "c1", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            return _json_response(
                {
                    "securities": [
                        {"security_id": "s_ry", "ticker_symbol": "RY.TO", "name": "Royal Bank of Canada", "type": "equity", "iso_currency_code": "CAD"},
                        {"security_id": "s_bond", "ticker_symbol": "912828XY9", "name": "DEMO NOTE 2029", "type": "fixed income", "iso_currency_code": "USD"},
                    ],
                    "holdings": [
                        {"account_id": "ca_acct_1", "security_id": "s_ry", "quantity": 10, "institution_price": 150.0, "institution_value": 1500.0, "iso_currency_code": "CAD"},
                        {"account_id": "ca_acct_1", "security_id": "s_bond", "quantity": 10, "institution_price": 100.0, "institution_value": 1000.0, "iso_currency_code": "USD"},
                    ],
                }
            )
        raise AssertionError(req.url.path)

    res = await PlaidConnector(secrets, http_transport=httpx.MockTransport(handler)).sync(
        repo.get_institution(inst_id) or {}, repo
    )
    assert res.status == "ok", res.error
    rows = {h["ticker"]: h for h in repo.list_latest_holdings()}
    assert rows["RY.TO"]["asset_category"] == "International Equity"
    assert rows["RY.TO"]["raw_asset_class"] == "EQUITY"
    assert rows["912828XY9"]["asset_category"] == "US Fixed Income"
    assert rows["912828XY9"]["raw_asset_class"] == "FIXED INCOME"

    repo.set_ticker_category("912828XY9", "Short Duration")
    assert repo.delete_ticker_category("912828XY9", reclassify=True)["new_category"] == "US Fixed Income"


@pytest.mark.asyncio
async def test_plaid_unpriced_no_residual_cash_double_count_and_market_data_sale_cleanup(tmp_path: Path) -> None:
    """Unpriced Plaid holdings preserve inferred residual cash and reconcile by the exact priced delta (same-sync, cross-sync, & cross-currency) without double-counting, while same-day sales clean up 'market_data'-tagged rows."""
    from datetime import datetime, timezone

    from financial_planner.connectors.base import SyncOrchestrator
    from financial_planner.connectors.market_data import MarketDataConnector
    from financial_planner.engines.net_worth import compute_net_worth_summary
    from financial_planner.profile import load_profile

    repo = LedgerRepository(tmp_path / "plaid_unpriced.db")
    profile = load_profile(tmp_path)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")
    secrets = MemorySecretStore()
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "client_id", SYNTH_CLIENT_ID)
    secrets.set_secret(SHARED_PLAID_SECRET_ID, "secret", SYNTH_PROD_SECRET)
    inst_id = "plaid_inv"
    secrets.set_secret(inst_id, "access_token", SYNTH_ACCESS_TOKEN)
    repo.upsert_institution(
        {
            "id": "market_data_global",
            "name": "Market Data",
            "connector_type": "market_data",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
        }
    )
    repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Plaid Broker",
            "connector_type": "plaid",
            "country_group": "US",
            "require_vpn_match": False,
            "config_json": json.dumps({"environment": "production"}),
        }
    )

    stage = {"step": 1}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "p_inv_1",
                            "name": "Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 2500.0, "iso_currency_code": "USD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": f"c{stage['step']}", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            if stage["step"] == 1:
                # Two unpriced holdings, NO cash-equivalent security -> residual cash inferred then reconciled to $0 after market_data prices VTI+VXUS
                return _json_response(
                    {
                        "securities": [
                            {"security_id": "s_vti", "ticker_symbol": "VTI", "name": "Vanguard Total", "type": "etf", "iso_currency_code": "USD"},
                            {"security_id": "s_vxus", "ticker_symbol": "VXUS", "name": "Vanguard Intl", "type": "etf", "iso_currency_code": "USD"},
                        ],
                        "holdings": [
                            {"account_id": "p_inv_1", "security_id": "s_vti", "quantity": 5, "institution_price": 0.0, "institution_value": 0.0, "iso_currency_code": "USD"},
                            {"account_id": "p_inv_1", "security_id": "s_vxus", "quantity": 10, "institution_price": 0.0, "institution_value": 0.0, "iso_currency_code": "USD"},
                        ],
                    }
                )
            if stage["step"] == 2:
                # Partial same-day sale: VXUS sold, only VTI remains
                return _json_response(
                    {
                        "securities": [
                            {"security_id": "s_vti", "ticker_symbol": "VTI", "name": "Vanguard Total", "type": "etf", "iso_currency_code": "USD"},
                        ],
                        "holdings": [
                            {"account_id": "p_inv_1", "security_id": "s_vti", "quantity": 5, "institution_price": 300.0, "institution_value": 1500.0, "iso_currency_code": "USD"},
                        ],
                    }
                )
            # Step 3: Full same-day liquidation to cash (0 non-cash holdings)
            return _json_response(
                {
                    "securities": [
                        {"security_id": "s_usd", "ticker_symbol": "CUR:USD", "name": "US Dollar", "type": "cash", "is_cash_equivalent": True, "iso_currency_code": "USD"},
                    ],
                    "holdings": [
                        {"account_id": "p_inv_1", "security_id": "s_usd", "quantity": 2500, "institution_price": 1.0, "institution_value": 2500.0, "iso_currency_code": "USD"},
                    ],
                }
            )
        raise AssertionError(req.url.path)

    plaid_conn = PlaidConnector(secrets, http_transport=httpx.MockTransport(handler))
    md_conn = MarketDataConnector(
        benchmarks=["^GSPC"],
        price_fetcher=lambda s: {"VTI": 300.0, "VXUS": 100.0, "EURUSD=X": 1.10}.get(s),
        benchmark_fetcher=lambda _: [],
    )
    orch = SyncOrchestrator(repo, profile, connectors={"plaid": plaid_conn, "market_data": md_conn})

    # Step 1: Sync + auto-unblock -> balance_local must be 0.0 (not 2500.0!) so Net Worth == $2,500 (not $5,000!)
    res1 = await orch.run_sync(institution_ids=[inst_id], force=True)
    assert res1["overall_status"] == "ok"
    acct = repo.list_accounts()[0]
    assert acct["balance_local"] == pytest.approx(0.0)
    nw1 = compute_net_worth_summary(repo)
    assert nw1["totals"]["brokers_usd"] == pytest.approx(2500.0, abs=0.05)

    # Step 2: Same-day partial sale of 'market_data'-retagged VXUS must delete VXUS (no ghost!)
    stage["step"] = 2
    res2 = await plaid_conn.sync(repo.get_institution(inst_id) or {}, repo, force=True)
    assert res2.status == "ok"
    assert {h["normalized_ticker"] for h in repo.list_latest_holdings()} == {"VTI"}

    # Step 3: Same-day full liquidation of 'market_data'-retagged VTI must leave zero open non-cash positions
    stage["step"] = 3
    res3 = await plaid_conn.sync(repo.get_institution(inst_id) or {}, repo, force=True)
    assert res3.status == "ok"
    assert repo.list_latest_holdings() == []

    # Step 4 (Loop 2 regression): worthless $0.00 option alongside priced equity + uninvested cash MUST preserve residual cash!
    def opt_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "p_inv_1",
                            "name": "Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 3500.0, "iso_currency_code": "USD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": "c4", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            return _json_response(
                {
                    "securities": [
                        {"security_id": "s_vti", "ticker_symbol": "VTI", "name": "Vanguard Total", "type": "etf", "iso_currency_code": "USD"},
                        {"security_id": "s_opt", "ticker_symbol": "AAPL260116C00200000", "name": "AAPL Jan Call", "type": "derivative", "iso_currency_code": "USD"},
                    ],
                    "holdings": [
                        {"account_id": "p_inv_1", "security_id": "s_vti", "quantity": 10, "institution_price": 300.0, "institution_value": 3000.0, "iso_currency_code": "USD"},
                        {"account_id": "p_inv_1", "security_id": "s_opt", "quantity": 1, "institution_price": 0.0, "institution_value": 0.0, "iso_currency_code": "USD"},
                    ],
                }
            )
        raise AssertionError(req.url.path)

    res4 = await PlaidConnector(secrets, http_transport=httpx.MockTransport(opt_handler)).sync(
        repo.get_institution(inst_id) or {}, repo, force=True
    )
    assert res4.status == "ok"
    assert repo.list_accounts()[0]["balance_local"] == pytest.approx(500.0)

    # Step 5 (PR #36 review regression): Plaid account with $10,000 total ($2,000 real cash + $8,000 unpriced VTI/VXUS)
    # preserves the $2,000 uninvested cash after market_data prices VTI+VXUS (zero double-count AND zero lost cash!)
    def cash_plus_unpriced_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "p_inv_1",
                            "name": "Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 10000.0, "iso_currency_code": "USD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": "c5", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            return _json_response(
                {
                    "securities": [
                        {"security_id": "s_vti", "ticker_symbol": "VTI", "name": "Vanguard Total", "type": "etf", "iso_currency_code": "USD"},
                        {"security_id": "s_vxus", "ticker_symbol": "VXUS", "name": "Vanguard Intl", "type": "etf", "iso_currency_code": "USD"},
                    ],
                    "holdings": [
                        {"account_id": "p_inv_1", "security_id": "s_vti", "quantity": 20, "institution_price": 0.0, "institution_value": 0.0, "iso_currency_code": "USD"},
                        {"account_id": "p_inv_1", "security_id": "s_vxus", "quantity": 20, "institution_price": 0.0, "institution_value": 0.0, "iso_currency_code": "USD"},
                    ],
                }
            )
        raise AssertionError(req.url.path)

    orch5 = SyncOrchestrator(
        repo,
        profile,
        connectors={
            "plaid": PlaidConnector(secrets, http_transport=httpx.MockTransport(cash_plus_unpriced_handler)),
            "market_data": md_conn,
        },
    )
    res5 = await orch5.run_sync(institution_ids=[inst_id], force=True)
    assert res5["overall_status"] == "ok"
    # VTI (20*300 = 6000) + VXUS (20*100 = 2000) = 8000 -> residual cash reconciled from 10000 down to 2000!
    assert repo.list_accounts()[0]["balance_local"] == pytest.approx(2000.0)
    assert compute_net_worth_summary(repo)["totals"]["brokers_usd"] == pytest.approx(10000.0, abs=0.05)

    # Step 6 (PR #36 review regression): Tickerless PLAID_<hash> unpriced holding with NO prior price keeps full $10,000
    # in residual cash (never wiped to $0!), and once a prior price exists ($8,000), offline fallback lowers cash to $2,000!
    def tickerless_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "p_inv_1",
                            "name": "Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 10000.0, "iso_currency_code": "USD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": "c6", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            return _json_response(
                {
                    "securities": [
                        {"security_id": "sec_private_fund", "name": "Private Target Date Fund", "type": "mutual fund", "iso_currency_code": "USD"},
                    ],
                    "holdings": [
                        {"account_id": "p_inv_1", "security_id": "sec_private_fund", "quantity": 100, "institution_price": 0.0, "institution_value": 0.0, "iso_currency_code": "USD"},
                    ],
                }
            )
        raise AssertionError(req.url.path)

    orch6 = SyncOrchestrator(
        repo,
        profile,
        connectors={
            "plaid": PlaidConnector(secrets, http_transport=httpx.MockTransport(tickerless_handler)),
            "market_data": md_conn,
        },
    )
    res6 = await orch6.run_sync(institution_ids=[inst_id], force=True)
    assert res6["overall_status"] == "ok"
    assert repo.list_accounts()[0]["balance_local"] == pytest.approx(10000.0)
    assert compute_net_worth_summary(repo)["totals"]["brokers_usd"] == pytest.approx(10000.0, abs=0.05)

    # Seed prior price ($80/share -> $8,000) for that PLAID_<hash> holding on yesterday -> offline fallback prices it at $8,000 and lowers cash to $2,000!
    plaid_holding = repo.list_latest_holdings()[0]
    assert plaid_holding["normalized_ticker"].startswith("PLAID_")
    repo.upsert_holding(
        {
            **plaid_holding,
            "as_of_date": "2026-01-01",
            "market_price_local": 80.0,
            "market_value_local": 8000.0,
            "market_value_usd": 8000.0,
            "market_value_eur": 7272.73,
        }
    )
    res7 = await orch6.run_sync(institution_ids=[inst_id], force=True)
    assert res7["overall_status"] == "ok"
    assert repo.list_accounts()[0]["balance_local"] == pytest.approx(2000.0)
    assert compute_net_worth_summary(repo)["totals"]["brokers_usd"] == pytest.approx(10000.0, abs=0.05)

    # Step 7 (Cross-sync regression): Plaid sync while market_data_global is disabled -> later separate
    # sync_sources(institution_ids=["market_data_global"], force=True) MUST reconcile residual cash ($10k -> $2k)
    # via persisted `pending_residual_cash_reconcile`, and a third market_data_global sync MUST NOT subtract again!
    cross_repo = LedgerRepository(tmp_path / "plaid_cross_sync.db")
    cross_repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")
    cross_repo.upsert_institution(
        {
            "id": "market_data_global",
            "name": "Market Data",
            "connector_type": "market_data",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "enabled": False,
        }
    )
    cross_repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Plaid Broker",
            "connector_type": "plaid",
            "country_group": "US",
            "require_vpn_match": False,
            "config_json": json.dumps({"environment": "production"}),
        }
    )
    cross_orch = SyncOrchestrator(
        cross_repo,
        profile,
        connectors={
            "plaid": PlaidConnector(secrets, http_transport=httpx.MockTransport(cash_plus_unpriced_handler)),
            "market_data": md_conn,
        },
    )
    r_off = await cross_orch.run_sync(institution_ids=[inst_id], force=True)
    assert r_off["overall_status"] == "ok"
    assert cross_repo.list_accounts()[0]["balance_local"] == pytest.approx(10000.0)
    assert compute_net_worth_summary(cross_repo)["totals"]["brokers_usd"] == pytest.approx(10000.0, abs=0.05)

    # Now enable market_data_global and run ONLY market_data_global in a separate sync_sources call!
    with cross_repo.connect() as conn:
        conn.execute("UPDATE institutions SET enabled = 1 WHERE id = 'market_data_global'")
    r_md1 = await cross_orch.run_sync(institution_ids=["market_data_global"], force=True)
    assert r_md1["overall_status"] == "ok"
    assert cross_repo.list_accounts()[0]["balance_local"] == pytest.approx(2000.0)
    assert compute_net_worth_summary(cross_repo)["totals"]["brokers_usd"] == pytest.approx(10000.0, abs=0.05)

    # Third sync of market_data_global must be 100% idempotent (must NOT subtract $8,000 a second time!)
    r_md2 = await cross_orch.run_sync(institution_ids=["market_data_global"], force=True)
    assert r_md2["overall_status"] == "ok"
    assert cross_repo.list_accounts()[0]["balance_local"] == pytest.approx(2000.0)
    assert compute_net_worth_summary(cross_repo)["totals"]["brokers_usd"] == pytest.approx(10000.0, abs=0.05)

    # Step 8 (Cross-currency CAD account holding unpriced USD VTI): resolve_unpriced_holdings fetches CADUSD=X
    # and reconciles residual cash in CAD accurately!
    cad_repo = LedgerRepository(tmp_path / "plaid_cad_cross.db")
    cad_repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")
    cad_repo.upsert_institution(
        {
            "id": "market_data_global",
            "name": "Market Data",
            "connector_type": "market_data",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
        }
    )
    # Mark market_data_global fresh so targeted resolve_unpriced_holdings path runs!
    cad_repo.update_institution_sync_state(
        "market_data_global",
        status="ok",
        synced_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    cad_repo.upsert_institution(
        {
            "id": inst_id,
            "name": "Plaid CA Broker",
            "connector_type": "plaid",
            "country_group": "US",
            "require_vpn_match": False,
            "config_json": json.dumps({"environment": "production"}),
        }
    )

    def cad_usd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return _json_response(
                {
                    "accounts": [
                        {
                            "account_id": "p_ca_1",
                            "name": "CAD Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 5000.0, "iso_currency_code": "CAD"},
                        }
                    ]
                }
            )
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": "c_ca", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            return _json_response(
                {
                    "securities": [
                        {"security_id": "s_vti", "ticker_symbol": "VTI", "name": "Vanguard Total", "type": "etf", "iso_currency_code": "USD"},
                    ],
                    "holdings": [
                        {"account_id": "p_ca_1", "security_id": "s_vti", "quantity": 10, "institution_price": 0.0, "institution_value": 0.0, "iso_currency_code": "USD"},
                    ],
                }
            )
        raise AssertionError(req.url.path)

    # 1 CAD = 0.75 USD -> 10 VTI @ 300 USD = 3,000 USD = 4,000 CAD -> residual cash = 5,000 - 4,000 = 1,000 CAD!
    cad_fx_calls: list[str] = []
    md_cad = MarketDataConnector(
        benchmarks=[],
        price_fetcher=lambda s: cad_fx_calls.append(s) or {"VTI": 300.0, "CADUSD=X": 0.75, "EURUSD=X": 1.10}.get(s),
    )
    cad_orch = SyncOrchestrator(
        cad_repo,
        profile,
        connectors={
            "plaid": PlaidConnector(secrets, http_transport=httpx.MockTransport(cad_usd_handler)),
            "market_data": md_cad,
        },
    )
    r_cad = await cad_orch.run_sync(institution_ids=[inst_id], force=True)
    assert r_cad["overall_status"] == "ok"
    assert "CADUSD=X" in cad_fx_calls
    assert cad_repo.list_accounts()[0]["balance_local"] == pytest.approx(1000.0)
    # 1,000 CAD (750 USD) + 3,000 USD VTI = 3,750 USD (exact 5,000 CAD * 0.75!)
    assert compute_net_worth_summary(cad_repo)["totals"]["brokers_usd"] == pytest.approx(3750.0, abs=0.05)

    # Step 9 (Follow-Up Loop 2 regression A): Plaid sync while offline (balance=$10k, VTI unpriced) ->
    # subsequent Plaid re-sync where Plaid itself prices VTI ($9k) + fresh cash ($7k) MUST NOT clobber
    # fresh $7k balance with stale pre-seeded ($10k - $9k = $1k)!
    clobber_repo = LedgerRepository(tmp_path / "plaid_no_clobber.db")
    clobber_repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")
    clobber_repo.upsert_institution(
        {"id": "market_data_global", "name": "Market Data", "connector_type": "market_data", "country_group": "GLOBAL", "enabled": False}
    )
    clobber_repo.upsert_institution(
        {"id": inst_id, "name": "Plaid Broker", "connector_type": "plaid", "country_group": "US", "require_vpn_match": False, "config_json": json.dumps({"environment": "production"})}
    )
    clobber_step = {"n": 1}

    def clobber_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            bal = 10000.0 if clobber_step["n"] == 1 else 16000.0
            return _json_response({"accounts": [{"account_id": "p_cl_1", "name": "Brokerage", "type": "investment", "subtype": "brokerage", "balances": {"current": bal, "iso_currency_code": "USD"}}]})
        if req.url.path == "/transactions/sync":
            return _json_response({"added": [], "modified": [], "removed": [], "next_cursor": f"cl{clobber_step['n']}", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            if clobber_step["n"] == 1:
                return _json_response({
                    "securities": [{"security_id": "s_vti", "ticker_symbol": "VTI", "name": "Vanguard Total", "type": "etf", "iso_currency_code": "USD"}],
                    "holdings": [{"account_id": "p_cl_1", "security_id": "s_vti", "quantity": 20, "institution_price": 0.0, "institution_value": 0.0, "iso_currency_code": "USD"}],
                })
            return _json_response({
                "securities": [{"security_id": "s_vti", "ticker_symbol": "VTI", "name": "Vanguard Total", "type": "etf", "iso_currency_code": "USD"}],
                "holdings": [{"account_id": "p_cl_1", "security_id": "s_vti", "quantity": 20, "institution_price": 450.0, "institution_value": 9000.0, "iso_currency_code": "USD"}],
            })
        raise AssertionError(req.url.path)

    clobber_orch = SyncOrchestrator(
        clobber_repo,
        profile,
        connectors={"plaid": PlaidConnector(secrets, http_transport=httpx.MockTransport(clobber_handler)), "market_data": md_conn},
    )
    assert (await clobber_orch.run_sync(institution_ids=[inst_id], force=True))["overall_status"] == "ok"
    assert clobber_repo.list_accounts()[0]["balance_local"] == pytest.approx(10000.0)
    clobber_step["n"] = 2
    assert (await clobber_orch.run_sync(institution_ids=[inst_id], force=True))["overall_status"] == "ok"
    # Fresh Plaid cash balance ($16,000 - $9,000 = $7,000) MUST remain $7,000 (NOT clobbered to $1,000)!
    assert clobber_repo.list_accounts()[0]["balance_local"] == pytest.approx(7000.0)
    assert compute_net_worth_summary(clobber_repo)["totals"]["brokers_usd"] == pytest.approx(16000.0, abs=0.05)

    # Step 10 (Follow-Up Loop 2 regression B): Cross-day partial pricing carry-forward!
    # Day 1 (yesterday): Plaid offline writes VTI + VXUS unpriced ($10k residual).
    # Day 2 (today): market_data prices VTI ($6k) only (VXUS fails & carries forward to today).
    # Day 2b: market_data now prices VXUS ($2k) -> MUST still reconcile residual $4k -> $2k (zero double-count)!
    from datetime import timedelta

    yesterday_str = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    xday_repo = LedgerRepository(tmp_path / "plaid_xday.db")
    xday_repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")
    xday_repo.upsert_institution({"id": "market_data_global", "name": "Market Data", "connector_type": "market_data", "country_group": "GLOBAL"})
    xday_repo.upsert_institution(
        {"id": inst_id, "name": "Plaid Broker", "connector_type": "plaid", "country_group": "US", "require_vpn_match": False, "config_json": json.dumps({"environment": "production"})}
    )
    # Seed Day 1 Plaid state (as if Plaid ran yesterday while market_data was offline)
    xday_repo.upsert_account({"id": "plaid_xday_1", "institution_id": inst_id, "name": "Brokerage", "account_type": "taxable", "currency": "USD", "balance_local": 10000.0})
    for tk, qty in (("VTI", 20.0), ("VXUS", 20.0)):
        xday_repo.upsert_holding(
            {
                "account_id": "plaid_xday_1", "as_of_date": yesterday_str, "ticker": tk, "normalized_ticker": tk,
                "asset_category": "US Equity", "currency": "USD", "quantity": qty,
                "market_price_local": 0.0, "market_value_local": 0.0, "market_value_usd": 0.0, "market_value_eur": 0.0, "source": "plaid",
            }
        )
    with xday_repo.connect() as conn:
        conn.execute(
            "UPDATE institutions SET config_json = ? WHERE id = ?",
            (json.dumps({"environment": "production", "pending_residual_cash_reconcile": {"plaid_xday_1": {"as_of_date": yesterday_str, "tickers": ["VTI", "VXUS"]}}}), inst_id),
        )
    # Run 1 (today): Yahoo prices ONLY VTI ($300 -> $6,000), VXUS returns None (carries forward to today_str!)
    md_vti_only = MarketDataConnector(benchmarks=[], price_fetcher=lambda s: {"VTI": 300.0, "EURUSD=X": 1.10}.get(s))
    xday_orch1 = SyncOrchestrator(xday_repo, profile, connectors={"market_data": md_vti_only})
    assert (await xday_orch1.run_sync(institution_ids=["market_data_global"], force=True))["overall_status"] == "ok"
    assert xday_repo.list_accounts()[0]["balance_local"] == pytest.approx(4000.0)
    # Run 2 (today): Yahoo now returns VXUS ($100 -> $2,000) -> residual cash MUST drop $4,000 -> $2,000!
    md_both = MarketDataConnector(benchmarks=[], price_fetcher=lambda s: {"VTI": 300.0, "VXUS": 100.0, "EURUSD=X": 1.10}.get(s))
    xday_orch2 = SyncOrchestrator(xday_repo, profile, connectors={"market_data": md_both})
    assert (await xday_orch2.run_sync(institution_ids=["market_data_global"], force=True))["overall_status"] == "ok"
    assert xday_repo.list_accounts()[0]["balance_local"] == pytest.approx(2000.0)
    assert compute_net_worth_summary(xday_repo)["totals"]["brokers_usd"] == pytest.approx(10000.0, abs=0.05)

