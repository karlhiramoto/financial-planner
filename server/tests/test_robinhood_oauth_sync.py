"""Offline tests for Robinhood Official MCP OAuth 2.1 PKCE + DCR, refresh, and real tool sync."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from financial_planner.connectors.mcp_readonly_client import (
    ReadOnlyMcpClient,
    ReadOnlyViolationError,
    is_strictly_readonly_tool_name,
)

if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup
from financial_planner.connectors.robinhood import (
    ROBINHOOD_DEFAULT_AUTHORIZATION_ENDPOINT,
    ROBINHOOD_DEFAULT_ISSUER,
    ROBINHOOD_DEFAULT_REDIRECT_URI,
    ROBINHOOD_DEFAULT_REGISTRATION_ENDPOINT,
    ROBINHOOD_DEFAULT_TOKEN_ENDPOINT,
    ROBINHOOD_MCP_DEFAULT_URL,
    ROBINHOOD_READONLY_ALLOWLIST,
    RobinhoodMcpConnector,
    discover_robinhood_oauth_metadata,
    parse_robinhood_callback,
    validate_robinhood_mcp_url,
    validate_robinhood_oauth_url,
    validate_robinhood_redirect_uri,
)
from financial_planner.connectors.market_data import MarketDataConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.net_worth import compute_net_worth_summary
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore


class FakeSchemaMcpSession:
    """In-memory MCP session supporting tool inputSchemas and inspecting calls."""

    def __init__(
        self,
        tool_defs: list[tuple[str, dict[str, Any]]],
        handler: Any,
    ) -> None:
        self._tool_defs = tool_defs
        self._handler = handler
        self.called: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> list[str]:
        return [name for name, _ in self._tool_defs]

    async def list_tool_definitions(self) -> list[tuple[str, dict[str, Any]]]:
        return list(self._tool_defs)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = dict(arguments or {})
        self.called.append((name, args))
        return self._handler(name, args)


def _make_schema_factory(session: FakeSchemaMcpSession, *, seen_headers: list[dict[str, str]] | None = None):
    @asynccontextmanager
    async def factory(url: str, headers: dict[str, str]) -> AsyncIterator[FakeSchemaMcpSession]:
        del url
        if seen_headers is not None:
            seen_headers.append(dict(headers))
        yield session

    return factory


def _make_robinhood_oauth_transport(
    *,
    registered_clients: list[dict[str, Any]] | None = None,
    token_requests: list[dict[str, str]] | None = None,
    token_status_sequence: list[int] | None = None,
    issued_access_token: str = "rh-access-token-synthetic-1",
    issued_refresh_token: str = "rh-refresh-token-synthetic-1",
    expires_in: int = 3600,
    hijack_token_host: str | None = None,
) -> httpx.MockTransport:
    call_idx = {"token": 0, "dcr": 0}
    status_seq = list(token_status_sequence or [200])

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/.well-known/oauth-protected-resource/mcp/trading"):
            return httpx.Response(
                200,
                json={
                    "authorization_servers": [ROBINHOOD_MCP_DEFAULT_URL],
                    "bearer_methods_supported": ["header"],
                    "resource": ROBINHOOD_MCP_DEFAULT_URL,
                    "scopes_supported": ["internal"],
                },
            )
        if url.endswith("/.well-known/oauth-authorization-server/mcp/trading"):
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": ROBINHOOD_DEFAULT_AUTHORIZATION_ENDPOINT,
                    "authorization_response_iss_parameter_supported": True,
                    "code_challenge_methods_supported": ["S256"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "issuer": ROBINHOOD_DEFAULT_ISSUER,
                    "registration_endpoint": ROBINHOOD_DEFAULT_REGISTRATION_ENDPOINT,
                    "response_types_supported": ["code"],
                    "scopes_supported": ["internal"],
                    "token_endpoint": hijack_token_host or ROBINHOOD_DEFAULT_TOKEN_ENDPOINT,
                    "token_endpoint_auth_methods_supported": ["none"],
                },
            )
        if url == ROBINHOOD_DEFAULT_REGISTRATION_ENDPOINT and request.method == "POST":
            call_idx["dcr"] += 1
            body = json.loads(request.content.decode("utf-8"))
            if registered_clients is not None:
                registered_clients.append(body)
            return httpx.Response(
                201,
                json={
                    "client_id": f"rh-dcr-client-{call_idx['dcr']}",
                    "redirect_uris": body.get("redirect_uris", []),
                    "token_endpoint_auth_method": "none",
                },
            )
        if url == ROBINHOOD_DEFAULT_TOKEN_ENDPOINT and request.method == "POST":
            form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
            if token_requests is not None:
                token_requests.append(form)
            idx = min(call_idx["token"], len(status_seq) - 1)
            call_idx["token"] += 1
            status = status_seq[idx]
            if status != 200:
                return httpx.Response(status, json={"error": "server_error" if status >= 500 else "invalid_grant"})
            return httpx.Response(
                200,
                json={
                    "access_token": issued_access_token,
                    "refresh_token": issued_refresh_token,
                    "token_type": "Bearer",
                    "scope": "internal",
                    "expires_in": expires_in,
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


# ── 1. Allowlist & Host-Pinning Security Invariants ─────────────────────────


def test_robinhood_allowlist_and_mutating_tools_security() -> None:
    # Every allowlisted Robinhood tool MUST pass strict read-only verification
    for tool_name in ROBINHOOD_READONLY_ALLOWLIST:
        assert is_strictly_readonly_tool_name(tool_name), f"Allowlisted tool '{tool_name}' failed readonly check"

    # Every documented Robinhood write/order/review/exercise/mutation tool MUST be denied
    forbidden_tools = [
        "place_equity_order",
        "review_equity_order",
        "cancel_equity_order",
        "place_option_order",
        "review_option_order",
        "cancel_option_order",
        "exercise_option",
        "cancel_option_exercise",
        "place_crypto_order",
        "preview_crypto_order",
        "cancel_crypto_order",
        "place_advanced_order",
        "review_advanced_order",
        "cancel_advanced_order",
        "decline_trade_approval",
        "create_watchlist",
        "update_watchlist",
        "add_to_watchlist",
        "create_alert",
        "delete_alert",
        "set_legend_chart_settings",
    ]
    for bad in forbidden_tools:
        assert bad not in ROBINHOOD_READONLY_ALLOWLIST
        assert not is_strictly_readonly_tool_name(bad), f"Mutating tool '{bad}' was not blocked"


async def test_robinhood_host_pinning_and_redirect_validation() -> None:
    assert validate_robinhood_mcp_url(None) == ROBINHOOD_MCP_DEFAULT_URL
    assert validate_robinhood_redirect_uri(None) == ROBINHOOD_DEFAULT_REDIRECT_URI
    assert validate_robinhood_redirect_uri("http://127.0.0.1:9001/cb") == "http://127.0.0.1:9001/cb"
    assert validate_robinhood_redirect_uri("http://[::1]:9002/cb") == "http://[::1]:9002/cb"

    with pytest.raises(ValueError, match="not permitted"):
        validate_robinhood_mcp_url("https://evil.example.com/mcp/trading")
    with pytest.raises(ValueError, match="not permitted"):
        validate_robinhood_oauth_url("https://evil.example.com/oauth2/token/")
    with pytest.raises(ValueError, match="loopback HTTP"):
        validate_robinhood_redirect_uri("https://attacker.example.com/callback")
    with pytest.raises(ValueError, match="explicit port"):
        validate_robinhood_redirect_uri("http://localhost/callback")
    with pytest.raises(ValueError, match="query parameters"):
        validate_robinhood_redirect_uri("http://localhost:8766/callback?x=1")

    # Hijacked discovery document pointing token_endpoint off-host MUST raise ValueError (never silently fall back)
    hijacked_transport = _make_robinhood_oauth_transport(hijack_token_host="https://evil.example.com/steal-token")
    with pytest.raises(ValueError, match="not permitted"):
        await discover_robinhood_oauth_metadata(ROBINHOOD_MCP_DEFAULT_URL, http_transport=hijacked_transport)

    # Callback parser rejects bare codes, missing state, duplicate params, and OAuth errors
    with pytest.raises(ValueError, match="full redirect URL"):
        parse_robinhood_callback("bare-auth-code-only")
    with pytest.raises(ValueError, match="state"):
        parse_robinhood_callback("http://localhost:8766/callback?code=abc123")
    with pytest.raises(ValueError, match="access_denied"):
        parse_robinhood_callback("http://localhost:8766/callback?error=access_denied&error_description=User+cancelled")

    code, state, iss = parse_robinhood_callback(
        "http://localhost:8766/callback?code=code_1&state=state_1&iss=https%3A%2F%2Fagent.robinhood.com%2Fmcp%2Ftrading"
    )
    assert (code, state, iss) == ("code_1", "state_1", ROBINHOOD_DEFAULT_ISSUER)


# ── 2. Full Official Robinhood MCP Tool Sync (Equities, Tax Lots, Crypto, Options, Banking, CC) ──


async def test_robinhood_official_tools_sync_and_net_worth_accuracy(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "rh_full.db")
    secrets = MemorySecretStore()
    secrets.set_secret(
        "rh_us",
        "oauth_token_json",
        json.dumps(
            {
                "access_token": "rh-valid-tok",
                "refresh_token": "rh-ref-tok",
                "expires_at": time.time() + 3600,
                "client_id": "rh-client-1",
            }
        ),
    )
    inst = {
        "id": "rh_us",
        "name": "Robinhood US",
        "connector_type": "robinhood_mcp",
        "country_group": "US",
        "config": {},
    }
    repo.upsert_institution(inst)

    tool_defs = [
        ("get_accounts", {"type": "object", "properties": {}}),
        ("get_portfolio", {"type": "object", "required": ["account_number"], "properties": {"account_number": {"type": "string"}}}),
        ("get_equity_positions", {"type": "object", "required": ["account_number"], "properties": {"account_number": {"type": "string"}}}),
        ("get_equity_tax_lots", {"type": "object", "required": ["symbol"], "properties": {"symbol": {"type": "string"}}}),
        ("get_crypto_positions", {"type": "object", "properties": {}}),
        ("get_crypto_tax_lots", {"type": "object", "required": ["symbol"], "properties": {"symbol": {"type": "string"}}}),
        ("get_option_positions", {"type": "object", "properties": {}}),
        ("get_equity_orders", {"type": "object", "properties": {}}),
        ("get_crypto_orders", {"type": "object", "properties": {}}),
        ("get_bank_accounts", {"type": "object", "properties": {}}),
        ("get_banking_transactions", {"type": "object", "required": ["account_id"], "properties": {"account_id": {"type": "string"}}}),
        ("get_credit_card_account", {"type": "object", "properties": {}}),
        ("get_credit_transactions", {"type": "object", "properties": {}}),
        # Mutating tools MUST never be discovered or invoked
        ("place_equity_order", {"type": "object", "properties": {}}),
        ("review_equity_order", {"type": "object", "properties": {}}),
        ("exercise_option", {"type": "object", "properties": {}}),
    ]

    def mcp_handler(name: str, args: dict[str, Any]) -> Any:
        if name == "get_accounts":
            return {
                "accounts": [
                    {"account_number": "5RH10001", "brokerage_account_type": "individual", "cash": 1000.0},
                    {"account_number": "5RH20002", "brokerage_account_type": "ira_roth", "cash": 250.0},
                    {"account_number": "5RH30003", "brokerage_account_type": "individual", "name": "MCP Agentic Account", "cash": 0.0},
                ]
            }
        if name == "get_portfolio":
            # Include high portfolio_value/equity alongside cash to prove equity is NOT double-counted as cash
            if args.get("account_number") == "5RH10001":
                return {"account_number": "5RH10001", "cash": 1000.0, "equity": 50000.0, "buying_power": 25000.0}
            return {"account_number": args.get("account_number"), "cash": 0.0, "equity": 0.0}
        if name == "get_equity_positions":
            if args.get("account_number") == "5RH10001":
                return {
                    "positions": [
                        {
                            "account_number": "5RH10001",
                            "symbol": "VTI",
                            "quantity": 10.0,
                            "average_buy_price": 250.0,
                            "market_price": 300.0,
                            "market_value": 3000.0,
                        }
                    ]
                }
            if args.get("account_number") == "5RH20002":
                return {
                    "positions": [
                        {
                            "account_number": "5RH20002",
                            "symbol": "SCHD",
                            "quantity": 20.0,
                            "average_buy_price": 75.0,
                            "market_price": 80.0,
                            "market_value": 1600.0,
                        }
                    ]
                }
            return {"positions": []}
        if name == "get_equity_tax_lots":
            if args.get("symbol") == "VTI":
                return {
                    "tax_lots": [
                        {"account_number": "5RH10001", "symbol": "VTI", "acquired_date": "2024-03-10", "quantity": 10.0, "cost_basis": 2500.0}
                    ]
                }
            return {"tax_lots": []}
        if name == "get_crypto_positions":
            return {
                "positions": [
                    {"account_number": "5RH10001", "currency_code": "BTC", "quantity": 0.05, "market_price": 80000.0, "market_value": 4000.0, "cost_basis": 3000.0}
                ]
            }
        if name == "get_crypto_tax_lots":
            return {
                "tax_lots": [
                    {"account_number": "5RH10001", "currency_code": "BTC", "acquired_date": "2025-01-15", "quantity": 0.05, "cost_basis": 3000.0}
                ]
            }
        if name == "get_option_positions":
            return {
                "positions": [
                    {
                        "account_number": "5RH10001",
                        "chain_symbol": "AAPL",
                        "expiration_date": "2027-01-15",
                        "option_type": "call",
                        "strike_price": 250.0,
                        "quantity": 1.0,
                        "mark_price": 5.0,
                        "market_value": 500.0,
                        "cost_basis": 400.0,
                    }
                ]
            }
        if name == "get_equity_orders":
            return {
                "orders": [
                    {"id": "ord-filled-1", "account_number": "5RH10001", "symbol": "VTI", "side": "buy", "state": "filled", "cumulative_quantity": 2, "average_price": 280.0, "executed_at": "2026-10-01T15:00:00Z"},
                    {"id": "ord-canceled-2", "account_number": "5RH10001", "symbol": "TSLA", "side": "buy", "state": "canceled", "quantity": 5, "price": 200.0, "created_at": "2026-10-02T15:00:00Z"},
                ]
            }
        if name == "get_crypto_orders":
            return {
                "orders": [
                    {"id": "cord-1", "account_number": "5RH10001", "currency_pair": "BTC-USD", "side": "buy", "state": "filled", "executed_notional": 1000.0, "executed_at": "2026-10-03T12:00:00Z"}
                ]
            }
        if name == "get_bank_accounts":
            return {"accounts": [{"account_id": "chk_9901", "account_type": "checking", "name": "Robinhood Checking", "current_balance": 2000.0}]}
        if name == "get_banking_transactions":
            return {"transactions": [{"id": "btx-1", "account_id": "chk_9901", "date": "2026-11-10", "amount": 55.0, "direction": "debit", "merchant": "Coffee Shop", "category": "Dining"}]}
        if name == "get_credit_card_account":
            # Include large available_credit to verify ONLY current_balance (owed) is recorded as negative debt
            return {"account_id": "gold_1", "name": "Robinhood Gold Card", "current_balance": 450.0, "available_credit": 19550.0}
        if name == "get_credit_transactions":
            return {"transactions": [{"id": "cctx-1", "account_id": "gold_1", "date": "2026-11-12", "amount": 120.0, "type": "purchase", "merchant": "Grocery Market", "category": "Groceries"}]}
        raise AssertionError(f"Unexpected tool called: {name}")

    session = FakeSchemaMcpSession(tool_defs, mcp_handler)
    res = await RobinhoodMcpConnector(secrets, session_factory=_make_schema_factory(session)).sync(inst, repo)
    assert res.status == "ok"
    assert res.accounts_updated == 5  # Individual + Roth IRA + MCP + Checking + Credit Card
    assert res.holdings_updated == 4  # VTI + SCHD + BTC-USD + AAPL call option
    assert res.transactions_added == 4  # 1 filled equity order (canceled skipped!) + 1 crypto + 1 bank + 1 cc
    assert any("Agentic Account" in w for w in res.warnings)
    assert not any("Funded Robinhood Agentic" in w for w in res.warnings)

    # Verify mutating tools were NEVER called
    called_names = {c[0] for c in session.called}
    assert "place_equity_order" not in called_names
    assert "review_equity_order" not in called_names
    assert "exercise_option" not in called_names

    # Verify raw account numbers are masked in display names
    accts = {a["external_id"]: a for a in repo.list_accounts()}
    assert "5RH10001" not in accts["5RH10001"]["name"]
    assert "...0001" in accts["5RH10001"]["name"]
    assert accts["5RH20002"]["tax_bucket"] == "tax_free"
    assert accts["cc_gold_1"]["account_type"] == "credit_card"
    assert accts["cc_gold_1"]["balance_local"] == -450.0  # Owed balance, NOT available_credit!

    # Verify tax lots persisted for both equities and crypto
    open_lots = repo.list_open_tax_lots()
    lot_tickers = sorted(lot["normalized_ticker"] for lot in open_lots)
    assert lot_tickers == ["BTC-USD", "VTI"]

    # Verify canceled order was skipped and bank/cc spending signs are negative
    txs = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert "robinhood_ord-canceled-2" not in txs
    assert txs["robinhood_ord-filled-1"]["amount_local"] == -560.0
    assert txs["robinhood_bank_btx-1"]["amount_local"] == -55.0
    assert txs["robinhood_cc_cctx-1"]["amount_local"] == -120.0

    # Verify exact Net Worth math (zero double-counting!):
    # Brokerage: VTI ($3,000) + SCHD ($1,600) + BTC-USD ($4,000) + AAPL option ($500) + cash ($1,000 + $250 + $0) = $10,350
    # Cash: Checking ($2,000) - Credit Card debt ($450) = $1,550
    # Total Net Worth = $11,900
    nw = compute_net_worth_summary(repo, currency="USD")
    assert nw["totals"]["brokers_usd"] == pytest.approx(10350.0, abs=0.01)
    assert nw["totals"]["cash_usd"] == pytest.approx(1550.0, abs=0.01)

    by_ticker = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert by_ticker["VTI"]["asset_category"] == "US Equity"
    assert by_ticker["SCHD"]["asset_category"] == "US Equity"
    assert nw["totals"]["total_debt_usd"] == pytest.approx(450.0, abs=0.01)
    assert nw["totals"]["total_usd"] == pytest.approx(11900.0, abs=0.01)

    # Refreshable token must NOT set consent_expires_at (no false "Consent Expired" badge on 1h access tokens)
    updated_inst = repo.get_institution("rh_us")
    assert updated_inst is not None
    assert updated_inst["consent_expires_at"] is None


async def test_robinhood_optional_banking_failure_does_not_break_brokerage_sync(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "rh_partial.db")
    secrets = MemorySecretStore()
    secrets.set_secret("rh_us", "oauth_token_json", json.dumps({"access_token": "tok-1"}))
    inst = {"id": "rh_us", "name": "Robinhood", "connector_type": "robinhood_mcp", "country_group": "US", "config": {}}
    repo.upsert_institution(inst)

    tool_defs = [
        ("get_accounts", {}),
        ("get_equity_positions", {}),
        ("get_credit_card_account", {}),
        ("get_bank_accounts", {}),
    ]

    def handler(name: str, args: dict[str, Any]) -> Any:
        del args
        if name == "get_accounts":
            return {"accounts": [{"account_number": "5RH99999", "brokerage_account_type": "individual", "cash": 50.0}]}
        if name == "get_equity_positions":
            return {"positions": [{"account_number": "5RH99999", "symbol": "VOO", "quantity": 2, "market_value": 1000.0}]}
        if name in {"get_credit_card_account", "get_bank_accounts"}:
            raise RuntimeError("Feature not enabled for this user")
        return {}

    session = FakeSchemaMcpSession(tool_defs, handler)
    res = await RobinhoodMcpConnector(secrets, session_factory=_make_schema_factory(session)).sync(inst, repo)
    assert res.status == "ok"
    assert res.holdings_updated == 1
    assert any("get_credit_card_account" in w for w in res.warnings)
    assert any("get_bank_accounts" in w for w in res.warnings)


# ── 3. Proactive Refresh, ExceptionGroup 401 Retry, and Revoked Refresh ─────


async def test_robinhood_token_refresh_and_401_exception_group_retry(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "rh_refresh.db")
    secrets = MemorySecretStore()
    inst = {"id": "rh_us", "name": "Robinhood", "connector_type": "robinhood_mcp", "country_group": "US", "config": {}}
    repo.upsert_institution(inst)

    # Case A: Proactive refresh when expires_at is in the past
    secrets.set_secret(
        "rh_us",
        "oauth_token_json",
        json.dumps(
            {
                "access_token": "expired-access",
                "refresh_token": "valid-refresh-1",
                "expires_at": time.time() - 120,
                "client_id": "rh-client-99",
            }
        ),
    )
    token_reqs: list[dict[str, str]] = []
    seen_headers: list[dict[str, str]] = []
    transport = _make_robinhood_oauth_transport(
        token_requests=token_reqs,
        issued_access_token="refreshed-access-2",
        issued_refresh_token="rotated-refresh-2",
    )
    session = FakeSchemaMcpSession(
        [("get_accounts", {})],
        lambda n, a: {"accounts": [{"account_number": "5RH12345", "cash": 10.0}]},
    )
    conn = RobinhoodMcpConnector(
        secrets,
        session_factory=_make_schema_factory(session, seen_headers=seen_headers),
        http_transport=transport,
    )
    res = await conn.sync(inst, repo)
    assert res.status == "ok"
    assert len(token_reqs) == 1
    assert token_reqs[0]["grant_type"] == "refresh_token"
    assert token_reqs[0]["refresh_token"] == "valid-refresh-1"
    assert seen_headers[0]["Authorization"] == "Bearer refreshed-access-2"
    saved = json.loads(secrets.get_secret("rh_us", "oauth_token_json") or "{}")
    assert saved["access_token"] == "refreshed-access-2"
    assert saved["refresh_token"] == "rotated-refresh-2"

    # Case B: HTTP 401 wrapped inside ExceptionGroup triggers single force-refresh retry
    attempts = {"n": 0}
    retry_headers: list[dict[str, str]] = []

    @asynccontextmanager
    async def flaky_401_factory(url: str, headers: dict[str, str]) -> AsyncIterator[FakeSchemaMcpSession]:
        del url
        retry_headers.append(dict(headers))
        attempts["n"] += 1
        if attempts["n"] == 1:
            req = httpx.Request("POST", ROBINHOOD_MCP_DEFAULT_URL)
            resp = httpx.Response(401, request=req)
            raise ExceptionGroup("mcp stream error", [httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)])
        yield session

    retry_transport = _make_robinhood_oauth_transport(
        issued_access_token="recovered-access-3",
        issued_refresh_token="rotated-refresh-3",
    )
    conn2 = RobinhoodMcpConnector(secrets, session_factory=flaky_401_factory, http_transport=retry_transport)
    res2 = await conn2.sync(inst, repo)
    assert res2.status == "ok"
    assert attempts["n"] == 2
    assert retry_headers[0]["Authorization"] == "Bearer refreshed-access-2"
    assert retry_headers[1]["Authorization"] == "Bearer recovered-access-3"

    # Case C: Revoked refresh token (HTTP 400 invalid_grant) returns clean needs_consent
    secrets.set_secret(
        "rh_us",
        "oauth_token_json",
        json.dumps({"access_token": "expired", "refresh_token": "revoked-ref", "expires_at": time.time() - 10}),
    )
    revoked_transport = _make_robinhood_oauth_transport(token_status_sequence=[400])
    conn3 = RobinhoodMcpConnector(secrets, session_factory=_make_schema_factory(session), http_transport=revoked_transport)
    res3 = await conn3.sync(inst, repo)
    assert res3.status == "needs_consent"
    assert "re-authorize" in (res3.error or "").lower()


# ── 4. Server App-Only Tools: app_robinhood_start_auth & app_robinhood_complete_auth ──


async def test_server_robinhood_oauth_start_complete_and_security_guards(tmp_path: Path) -> None:
    dcr_calls: list[dict[str, Any]] = []
    token_reqs: list[dict[str, str]] = []
    # First token exchange returns retryable 503; second succeeds (proves two-phase lease retryability!)
    transport = _make_robinhood_oauth_transport(
        registered_clients=dcr_calls,
        token_requests=token_reqs,
        token_status_sequence=[503, 200],
        issued_access_token="rh-live-access-secret",
        issued_refresh_token="rh-live-refresh-secret",
    )
    secrets = MemorySecretStore()
    rh_override = RobinhoodMcpConnector(secrets, http_transport=transport)
    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=secrets,
        connector_overrides=[rh_override],
    )

    tools = {t.name: t for t in await mcp.list_tools()}
    assert "app_robinhood_start_auth" in tools
    assert "app_robinhood_complete_auth" in tools

    add_inst = await mcp.get_tool("app_add_institution")
    start_auth = await mcp.get_tool("app_robinhood_start_auth")
    complete_auth = await mcp.get_tool("app_robinhood_complete_auth")

    # Add Robinhood institution (rejects untrusted mcp_url host eagerly at save time)
    with pytest.raises(ValueError, match="not permitted"):
        add_inst.fn(
            {
                "mode": "create",
                "id": "robinhood_us",
                "name": "Robinhood",
                "connector_type": "robinhood_mcp",
                "country_group": "US",
                "require_vpn_match": True,
                "config": {"mcp_url": "https://evil.example.com/mcp/trading"},
            }
        )

    add_inst.fn(
        {
            "mode": "create",
            "id": "robinhood_us",
            "name": "Robinhood US",
            "connector_type": "robinhood_mcp",
            "country_group": "US",
            "require_vpn_match": True,
            "config": {},
        }
    )

    # Step 1: Start OAuth -> runs RFC 9728/8414 discovery + RFC 7591 DCR + builds PKCE S256 URL
    start_res = await start_auth.fn(institution_id="robinhood_us", redirect_url="http://localhost:8766/callback")
    assert start_res["institution_id"] == "robinhood_us"
    assert start_res["registered_new_client"] is True
    assert start_res["redirect_uri"] == "http://localhost:8766/callback"
    assert "code_verifier" not in start_res
    assert len(dcr_calls) == 1
    assert dcr_calls[0]["token_endpoint_auth_method"] == "none"

    parsed_auth = urlparse(start_res["auth_url"])
    assert parsed_auth.hostname == "robinhood.com"
    q = parse_qs(parsed_auth.query)
    assert q["response_type"] == ["code"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["client_id"] == ["rh-dcr-client-1"]
    assert q["resource"] == [ROBINHOOD_MCP_DEFAULT_URL]
    state = q["state"][0]
    challenge = q["code_challenge"][0]

    # Rejects CSRF state mismatch, missing required RFC 9207 iss, and issuer mismatch
    with pytest.raises(ValueError, match="state"):
        await complete_auth.fn(
            institution_id="robinhood_us",
            callback_url="http://localhost:8766/callback?code=c1&state=wrong-state",
        )
    with pytest.raises(ValueError, match="missing required 'iss'"):
        await complete_auth.fn(
            institution_id="robinhood_us",
            callback_url=f"http://localhost:8766/callback?code=c1&state={state}",
        )
    with pytest.raises(ValueError, match="issuer"):
        await complete_auth.fn(
            institution_id="robinhood_us",
            callback_url=f"http://localhost:8766/callback?code=c1&state={state}&iss=https%3A%2F%2Fevil.example.com",
        )

    valid_cb = (
        f"http://localhost:8766/callback?code=rh-auth-code-1&state={state}"
        f"&iss=https%3A%2F%2Fagent.robinhood.com%2Fmcp%2Ftrading"
    )

    # First exchange fails with retryable 503 -> lease released so retry succeeds!
    with pytest.raises(ValueError, match="HTTP 503"):
        await complete_auth.fn(institution_id="robinhood_us", callback_url=valid_cb)

    # Retry succeeds, stores tokens in OS Keyring, never returns tokens in tool output
    comp_res = await complete_auth.fn(institution_id="robinhood_us", callback_url=valid_cb)
    assert comp_res["status"] == "authorized"
    assert comp_res["has_credentials"] is True
    assert comp_res["has_refresh_token"] is True
    assert "access_token" not in comp_res
    assert "refresh_token" not in comp_res
    assert "rh-live-access-secret" not in json.dumps(comp_res)

    # Verify PKCE verifier sent to token endpoint matches the S256 code_challenge from Step 1!
    sent_verifier = token_reqs[-1]["code_verifier"]
    computed_challenge = base64.urlsafe_b64encode(hashlib.sha256(sent_verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert computed_challenge == challenge

    # Verify replay of the same callback is rejected after completion
    with pytest.raises(ValueError, match="No active Robinhood OAuth session"):
        await complete_auth.fn(institution_id="robinhood_us", callback_url=valid_cb)

    # Verify secrets persisted cleanly in OS Keyring
    stored_bundle = json.loads(secrets.get_secret("robinhood_us", "oauth_token_json") or "{}")
    assert stored_bundle["access_token"] == "rh-live-access-secret"
    assert stored_bundle["refresh_token"] == "rh-live-refresh-secret"
    assert stored_bundle["client_id"] == "rh-dcr-client-1"
    assert secrets.get_secret("robinhood_us", "client_id") == "rh-dcr-client-1"

    # Re-authorizing with SAME redirect_uri reuses registered client_id without redundant DCR
    start_res2 = await start_auth.fn(institution_id="robinhood_us", redirect_url="http://localhost:8766/callback")
    assert start_res2["registered_new_client"] is False
    assert len(dcr_calls) == 1

    # Changing redirect_uri triggers fresh RFC 7591 DCR registration
    start_res3 = await start_auth.fn(institution_id="robinhood_us", redirect_url="http://localhost:8777/callback")
    assert start_res3["registered_new_client"] is True
    assert len(dcr_calls) == 2

    # Deleting institution clears pending Robinhood OAuth session
    del_inst = await mcp.get_tool("app_delete_institution")
    del_inst.fn(institution_id="robinhood_us", delete_credentials=True)
    assert runtime.secrets.has_secret("robinhood_us", "oauth_token_json") is False
    assert (False, "robinhood_us") not in runtime._pending_rh_auth


async def test_readonly_mcp_client_blocks_robinhood_mutating_calls_directly() -> None:
    session = FakeSchemaMcpSession(
        [("get_accounts", {}), ("place_equity_order", {}), ("review_equity_order", {}), ("exercise_option", {}), ("decline_trade_approval", {})],
        lambda n, a: {},
    )
    async with ReadOnlyMcpClient(
        endpoint_url=ROBINHOOD_MCP_DEFAULT_URL,
        allowed_tools=ROBINHOOD_READONLY_ALLOWLIST,
        access_token="tok",
        session_factory=_make_schema_factory(session),
    ) as client:
        discovered = await client.discover_readonly_tools()
        assert discovered == ["get_accounts"]
        for forbidden in ("place_equity_order", "review_equity_order", "exercise_option", "decline_trade_approval"):
            with pytest.raises(ReadOnlyViolationError):
                await client.call_readonly_tool(forbidden)


async def test_robinhood_per_account_attribution_options_market_data_and_entitlement_isolation(tmp_path: Path) -> None:
    """Regression suite for Blocking #1, #2, #4 and Should-Fix #1-#8, #10."""
    repo = LedgerRepository(tmp_path / "rh_regressions.db")
    secrets = MemorySecretStore()
    secrets.set_secret("rh_us", "oauth_token_json", json.dumps({"access_token": "tok-live", "expires_at": time.time() + 1800}))
    inst = {"id": "rh_us", "name": "Robinhood", "connector_type": "robinhood_mcp", "country_group": "US", "config": {}}
    repo.upsert_institution(inst)

    tool_defs = [
        ("get_accounts", {}),
        ("get_portfolio", {"required": ["account_number"], "properties": {"account_number": {"type": "string"}}}),
        ("get_equity_positions", {"required": ["account_number"], "properties": {"account_number": {"type": "string"}}}),
        ("get_option_positions", {"required": ["account_number"], "properties": {"account_number": {"type": "string"}}}),
        ("get_equity_tax_lots", {"required": ["account_number", "symbol"], "properties": {"account_number": {"type": "string"}, "symbol": {"type": "string"}}}),
        ("get_dividends", {"required": ["account_number"], "properties": {"account_number": {"type": "string"}}}),
        ("get_bank_accounts", {}),
        ("get_banking_transactions", {"required": ["account_id"], "properties": {"account_id": {"type": "string"}}}),
        ("get_credit_card_account", {}),
    ]

    tax_lot_queries: list[tuple[str, str]] = []

    def handler(name: str, args: dict[str, Any]) -> Any:
        if name == "get_accounts":
            return {
                "accounts": [
                    {"account_number": "ACC_TAX", "brokerage_account_type": "individual", "is_agentic": "false"},
                    {"account_number": "ACC_ROTH", "brokerage_account_type": "ira_roth", "is_agentic": "0"},
                ]
            }
        if name == "get_portfolio":
            # Deliberately omit account_number in response!
            if args["account_number"] == "ACC_TAX":
                return {"settled_cash": 400.0, "unsettled_cash": 999.0}
            return {"cash": {"amount": 0.0}}
        if name == "get_equity_positions":
            # Deliberately omit account_number in response!
            if args["account_number"] == "ACC_TAX":
                return {"positions": [{"symbol": "VOO", "quantity": 5.0, "market_price": 500.0, "market_value": 2500.0}]}
            return {"positions": [{"symbol": "VOO", "quantity": 2.0, "market_price": 500.0, "market_value": 1000.0}]}
        if name == "get_option_positions":
            if args["account_number"] != "ACC_TAX":
                return {"positions": []}
            # Robinhood API schema: `type` is long/short while `option_type` is call/put!
            return {
                "positions": [
                    {
                        "type": "short",
                        "option_type": "call",
                        "chain_symbol": "MSFT",
                        "expiration_date": "2027-06-18",
                        "strike_price": 500.0,
                        "quantity": 1.0,
                        "mark_price": 4.0,
                        "market_value": 400.0,  # unsigned positive -> must become -400.0!
                    },
                    {
                        "type": "long",
                        "option_type": "put",
                        "chain_symbol": "MSFT",
                        "expiration_date": "2027-06-18",
                        "strike_price": 500.0,
                        "quantity": 1.0,
                        "mark_price": 6.0,
                        "market_value": 600.0,
                    },
                ]
            }
        if name == "get_equity_tax_lots":
            tax_lot_queries.append((args["account_number"], args["symbol"]))
            return {"tax_lots": []}
        if name == "get_dividends":
            if args["account_number"] == "ACC_ROTH":
                return {"dividends": [{"id": "div-1", "symbol": "VOO", "amount": 25.5, "paid_at": "2026-10-20", "description": "Quarterly VOO Distribution"}]}
            return {"dividends": []}
        if name == "get_bank_accounts":
            # Single-dict response (not wrapped in a list!)
            return {"account_id": "99887766", "account_type": "checking", "name": "Checking 99887766", "current_balance": 750.0}
        if name == "get_banking_transactions":
            return {"transactions": [{"id": "b1", "date": "2026-11-11", "amount": 30.0, "direction": "debit", "merchant": "Transit"}]}
        if name == "get_credit_card_account":
            # Bare "unauthorized" entitlement error MUST NOT abort brokerage sync as needs_consent!
            raise RuntimeError("User is unauthorized for Robinhood Gold Card")
        return {}

    session = FakeSchemaMcpSession(tool_defs, handler)
    res = await RobinhoodMcpConnector(secrets, session_factory=_make_schema_factory(session)).sync(inst, repo)
    assert res.status == "ok"
    assert not any("Agentic" in w for w in res.warnings)  # "false"/"0" must NOT trigger warning
    assert any("get_credit_card_account" in w for w in res.warnings)

    # Multi-account cash & holdings attribution stayed cleanly separated
    accts = {a["external_id"]: a for a in repo.list_accounts()}
    assert accts["ACC_TAX"]["balance_local"] == 400.0  # settled_cash prioritized over unsettled_cash
    assert accts["ACC_ROTH"]["balance_local"] == 0.0   # {"amount": 0.0} parsed cleanly
    assert "99887766" not in accts["bank_99887766"]["name"]  # raw bank digits masked
    assert accts["bank_99887766"]["balance_local"] == 750.0

    # Dividends preserved description even when qty == 0 and attributed to Roth IRA
    txs = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert txs["robinhood_div-1"]["tx_type"] == "dividend"
    assert txs["robinhood_div-1"]["description"] == "Quarterly VOO Distribution"
    assert txs["robinhood_div-1"]["account_id"] == "rh_us_acc_roth"
    assert "robinhood_bank_b1" in txs  # single-dict get_bank_accounts still queried get_banking_transactions

    # Tax lot queries hit ONLY actual held (account, symbol) pairs (2 calls, not Cartesian)
    assert sorted(tax_lot_queries) == [("ACC_ROTH", "VOO"), ("ACC_TAX", "VOO")]

    # Call & Put options kept distinct tickers, short call is negative liability, per-contract price stored
    holdings = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings()}
    assert holdings[("rh_us_acc_tax", "VOO")]["market_value_local"] == 2500.0
    assert holdings[("rh_us_acc_roth", "VOO")]["market_value_local"] == 1000.0
    short_call = holdings[("rh_us_acc_tax", "OPT:MSFT:2027-06-18:C:500")]
    long_put = holdings[("rh_us_acc_tax", "OPT:MSFT:2027-06-18:P:500")]
    assert short_call["quantity"] == -1.0
    assert short_call["market_value_local"] == -400.0
    assert short_call["market_price_local"] == 400.0
    assert long_put["quantity"] == 1.0
    assert long_put["market_value_local"] == 600.0
    assert long_put["market_price_local"] == 600.0

    # Next daily MarketDataConnector sync MUST NOT wipe option values 100x or send OPT: to Yahoo!
    queried_yahoo_syms: list[str] = []

    def fake_price_fetcher(sym: str) -> float | None:
        queried_yahoo_syms.append(sym)
        if sym == "VOO":
            return 510.0
        if sym == "EURUSD=X":
            return 1.10
        return None

    md_res = await MarketDataConnector(
        benchmarks=[],
        price_fetcher=fake_price_fetcher,
        benchmark_fetcher=lambda s: [],
    ).sync({"id": "market_data_global"}, repo)
    assert md_res.status == "ok"
    assert not any("OPT:" in s or "MSFT" in s for s in queried_yahoo_syms)
    after_md = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings()}
    assert after_md[("rh_us_acc_tax", "OPT:MSFT:2027-06-18:C:500")]["market_value_local"] == -400.0
    assert after_md[("rh_us_acc_tax", "OPT:MSFT:2027-06-18:P:500")]["market_value_local"] == 600.0

    # Non-refreshable token sets consent_expires_at on institution row
    inst_row = repo.get_institution("rh_us")
    assert inst_row is not None and inst_row["consent_expires_at"] is not None


async def test_robinhood_zero_tools_error_and_refresh_without_expires_in(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "rh_edge.db")
    secrets = MemorySecretStore()
    inst = {"id": "rh_us", "name": "Robinhood", "connector_type": "robinhood_mcp", "country_group": "US", "config": {}}
    repo.upsert_institution(inst)

    # Zero allowlisted tools discovered -> status="error" (not silent ok)
    secrets.set_secret("rh_us", "oauth_token_json", json.dumps({"access_token": "tok-1"}))
    empty_session = FakeSchemaMcpSession([("place_equity_order", {})], lambda n, a: {})
    res_empty = await RobinhoodMcpConnector(secrets, session_factory=_make_schema_factory(empty_session)).sync(inst, repo)
    assert res_empty.status == "error"
    assert "zero allowlisted" in (res_empty.error or "").lower()

    # Refresh response omitting expires_in pops stale expires_at
    secrets.set_secret(
        "rh_us",
        "oauth_token_json",
        json.dumps({"access_token": "old", "refresh_token": "ref-1", "expires_at": time.time() - 60}),
    )

    def no_exp_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == ROBINHOOD_DEFAULT_TOKEN_ENDPOINT:
            return httpx.Response(200, json={"access_token": "new-no-exp", "refresh_token": "ref-2"})
        return httpx.Response(404)

    ok_session = FakeSchemaMcpSession([("get_accounts", {})], lambda n, a: {"accounts": []})
    res_ref = await RobinhoodMcpConnector(
        secrets,
        session_factory=_make_schema_factory(ok_session),
        http_transport=httpx.MockTransport(no_exp_handler),
    ).sync(inst, repo)
    assert res_ref.status == "ok"
    saved = json.loads(secrets.get_secret("rh_us", "oauth_token_json") or "{}")
    assert saved["access_token"] == "new-no-exp"
    assert "expires_at" not in saved


async def test_robinhood_mode_switch_isolation_and_permanent_400_lease_commit(tmp_path: Path) -> None:
    """Regression suite for Blocking #3 (Live/Demo mode switch across await) and non-retryable 400 lease commit."""
    secrets = MemorySecretStore()
    live_transport = _make_robinhood_oauth_transport(
        token_status_sequence=[400, 200],
        issued_access_token="demo-only-token",
        issued_refresh_token="demo-only-refresh",
    )
    rh_override = RobinhoodMcpConnector(secrets, http_transport=live_transport)
    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=MemorySecretStore(),
        connector_overrides=[rh_override],
    )
    # Enter demo mode via activate_demo_mode so live_secrets and _demo_secrets are distinct stores
    runtime.activate_demo_mode(reset=True)
    assert runtime.live_secrets is not runtime._demo_secrets
    add_inst = await mcp.get_tool("app_add_institution")
    start_auth = await mcp.get_tool("app_robinhood_start_auth")
    complete_auth = await mcp.get_tool("app_robinhood_complete_auth")

    add_inst.fn(
        {
            "mode": "create",
            "id": "rh_demo",
            "name": "Demo Robinhood",
            "connector_type": "robinhood_mcp",
            "country_group": "US",
            "config": {},
        }
    )

    # Permanent 400 error commits/invalidates lease so replaying the code fails immediately
    s1 = await start_auth.fn(institution_id="rh_demo")
    st1 = parse_qs(urlparse(s1["auth_url"]).query)["state"][0]
    cb1 = f"http://localhost:8766/callback?code=bad&state={st1}&iss=https%3A%2F%2Fagent.robinhood.com%2Fmcp%2Ftrading"
    with pytest.raises(ValueError, match="HTTP 400"):
        await complete_auth.fn(institution_id="rh_demo", callback_url=cb1)
    with pytest.raises(ValueError, match="No active Robinhood OAuth session"):
        await complete_auth.fn(institution_id="rh_demo", callback_url=cb1)

    # Switching from Demo -> Live while complete_auth is awaiting token exchange MUST NOT write Demo token into Live keyring!
    s2 = await start_auth.fn(institution_id="rh_demo")
    st2 = parse_qs(urlparse(s2["auth_url"]).query)["state"][0]
    cb2 = f"http://localhost:8766/callback?code=ok&state={st2}&iss=https%3A%2F%2Fagent.robinhood.com%2Fmcp%2Ftrading"

    orig_handler = live_transport.handler

    def switching_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == ROBINHOOD_DEFAULT_TOKEN_ENDPOINT:
            runtime.activate_live_mode()
        return orig_handler(request)

    rh_override._http_transport = httpx.MockTransport(switching_handler)
    comp = await complete_auth.fn(institution_id="rh_demo", callback_url=cb2)
    assert comp["status"] == "authorized"
    assert runtime.demo is False
    # Live secret store MUST remain completely untouched!
    assert runtime.live_secrets.has_secret("rh_demo", "oauth_token_json") is False
    assert runtime._demo_secrets.has_secret("rh_demo", "oauth_token_json") is True
    assert (True, "rh_demo") not in runtime._pending_rh_auth


async def test_robinhood_equity_asset_category_classification_regression(tmp_path: Path) -> None:
    """Robinhood equity positions infer index/asset categories from ticker & description instead of stamping Single Stock."""
    repo = LedgerRepository(tmp_path / "rh_categories.db")
    secrets = MemorySecretStore()
    secrets.set_secret(
        "rh_cat",
        "oauth_token_json",
        json.dumps({"access_token": "rh-cat-token", "expires_at": time.time() + 3600}),
    )
    inst = {
        "id": "rh_cat",
        "name": "Robinhood US",
        "connector_type": "robinhood_mcp",
        "country_group": "US",
        "config": {},
    }
    repo.upsert_institution(inst)

    tool_defs = [
        ("get_accounts", {"type": "object", "properties": {}}),
        ("get_equity_positions", {"type": "object", "properties": {}}),
        ("get_crypto_positions", {"type": "object", "properties": {}}),
        ("get_option_positions", {"type": "object", "properties": {}}),
    ]

    def mcp_handler(name: str, args: dict[str, Any]) -> Any:
        del args
        if name == "get_accounts":
            return {"accounts": [{"account_number": "5RH90001", "brokerage_account_type": "individual", "cash": 100.0}]}
        if name == "get_equity_positions":
            return {
                "positions": [
                    {"account_number": "5RH90001", "symbol": "VOO", "quantity": 5, "market_price": 550.0, "market_value": 2750.0},
                    {"account_number": "5RH90001", "symbol": "QQQ", "quantity": 4, "market_price": 500.0, "market_value": 2000.0, "asset_category": "ETF"},
                    {"account_number": "5RH90001", "symbol": "BND", "quantity": 10, "market_price": 75.0, "market_value": 750.0},
                    {"account_number": "5RH90001", "symbol": "VEA", "quantity": 20, "market_price": 50.0, "market_value": 1000.0},
                    {"account_number": "5RH90001", "symbol": "VNQ", "quantity": 10, "market_price": 90.0, "market_value": 900.0},
                    {"account_number": "5RH90001", "symbol": "IBM", "description": "INTERNATIONAL BUSINESS MACHINES", "quantity": 2, "market_price": 220.0, "market_value": 440.0},
                    {"account_number": "5RH90001", "symbol": "PG", "description": "PROCTER & GAMBLE CO", "quantity": 3, "market_price": 170.0, "market_value": 510.0},
                    {"account_number": "5RH90001", "symbol": "ARKK", "description": "ARK INNOVATION ETF", "quantity": 5, "market_price": 60.0, "market_value": 300.0},
                    {"account_number": "5RH90001", "symbol": "VXF", "asset_class": "ETF", "description": "VANGUARD EXTENDED MARKET ETF", "quantity": 4, "market_price": 190.0, "market_value": 760.0},
                    {"account_number": "5RH90001", "symbol": "AAPL", "asset_category": "Custom Tech", "quantity": 3, "market_price": 230.0, "market_value": 690.0},
                    {"account_number": "5RH90001", "symbol": "MSFT", "asset_category": "__custom__", "quantity": 2, "market_price": 420.0, "market_value": 840.0},
                    {"account_number": "5RH90001", "symbol": "SNVXX", "asset_category": "Cash  and  Money  Market", "quantity": 100, "market_price": 1.0, "market_value": 100.0},
                    {"account_number": "5RH90001", "symbol": "912828XY9", "asset_category": "Fixed  Income", "quantity": 10, "market_price": 100.0, "market_value": 1000.0},
                ]
            }
        if name == "get_crypto_positions":
            return {
                "positions": [
                    {"account_number": "5RH90001", "symbol": "BTC", "name": "Bitcoin", "quantity": 0.1, "market_price": 80000.0, "market_value": 8000.0},
                ]
            }
        if name == "get_option_positions":
            return {
                "positions": [
                    {
                        "account_number": "5RH90001",
                        "occ_symbol": "AAPL270115C00250000",
                        "chain_symbol": "AAPL",
                        "option_type": "call",
                        "type": "long",
                        "quantity": 1.0,
                        "mark_price": 5.0,
                        "market_value": 500.0,
                    }
                ]
            }
        return {}

    session = FakeSchemaMcpSession(tool_defs, mcp_handler)
    res = await RobinhoodMcpConnector(secrets, session_factory=_make_schema_factory(session)).sync(inst, repo)
    assert res.status == "ok"

    rows_by_ticker = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    by_ticker = {k: v["asset_category"] for k, v in rows_by_ticker.items()}
    assert by_ticker == {
        "VOO": "S&P 500",
        "QQQ": "Tech",
        "BND": "US Fixed Income",
        "VEA": "International Equity",
        "VNQ": "REIT",
        "IBM": "US Equity",
        "PG": "US Equity",
        "ARKK": "Uncategorized",
        "VXF": "US Equity",
        "AAPL": "Custom Tech",
        "MSFT": "US Equity",
        "SNVXX": "Cash",
        "912828XY9": "US Fixed Income",
        "BTC-USD": "Crypto",
        "AAPL270115C00250000": "Options",
    }
    assert rows_by_ticker["BTC-USD"]["raw_asset_class"] == "CRYPTO"
    assert rows_by_ticker["BTC-USD"]["source_category"] is None
    assert rows_by_ticker["AAPL270115C00250000"]["raw_asset_class"] == "OPT"
    assert rows_by_ticker["AAPL"]["source_category"] == "Custom Tech"
    assert rows_by_ticker["VXF"]["raw_asset_class"] == "ETF"
    assert rows_by_ticker["MSFT"]["raw_asset_class"] == "STK"
    assert rows_by_ticker["MSFT"]["source_category"] is None
    assert rows_by_ticker["SNVXX"]["raw_asset_class"] == "CASH AND MONEY MARKET"
    assert rows_by_ticker["SNVXX"]["source_category"] is None
    assert rows_by_ticker["912828XY9"]["raw_asset_class"] == "FIXED INCOME"
    assert rows_by_ticker["912828XY9"]["source_category"] is None

    # PR #24 Comments #3 & #4: Override Robinhood BTC-USD, OCC option, and Custom Tech -> Reset-to-Auto restores exact class!
    repo.set_ticker_category("BTC-USD", "Crypto - Core")
    repo.set_ticker_category("AAPL270115C00250000", "Tech")
    repo.set_ticker_category("AAPL", "Growth")
    assert repo.delete_ticker_category("BTC-USD", reclassify=True)["new_category"] == "Crypto"
    assert repo.delete_ticker_category("AAPL270115C00250000", reclassify=True)["new_category"] == "Options"
    assert repo.delete_ticker_category("AAPL", reclassify=True)["new_category"] == "Custom Tech"

    # Auto-Categorize keeps all 12 holdings intact
    reclass = repo.reclassify_unlocked_holdings()
    assert reclass["updated_count"] == 0


async def test_robinhood_data_envelope_rhs_account_number_and_zero_accounts_warning(tmp_path: Path) -> None:
    """Verify `{"data": ..., "guide": ...}` envelopes, empty inputSchema multi-account queries, rhs_account_number, and 0-account warning."""
    repo = LedgerRepository(tmp_path / "ledger.db")
    secrets = MemorySecretStore()
    secrets.set_secret(
        "robinhood",
        "oauth_token_json",
        json.dumps({"access_token": "rh_tok_env", "expires_at": time.time() + 3600}),
    )
    inst = {
        "id": "robinhood",
        "name": "Robinhood US",
        "connector_type": "robinhood_mcp",
        "country_group": "US",
        "config": {},
    }
    repo.upsert_institution(inst)

    tool_defs = [
        ("get_accounts", {}),
        ("get_portfolio", {}),
        ("get_equity_positions", {}),
        ("get_crypto_positions", {"type": "object", "required": ["rhs_account_number"], "properties": {"rhs_account_number": {"type": "string"}}}),
        ("get_bank_accounts", {}),
        ("get_credit_card_account", {}),
    ]

    def mcp_handler(name: str, args: dict[str, Any]) -> Any:
        if name == "get_accounts":
            return {
                "data": {
                    "accounts": [
                        {
                            "account_number": "5RH11111",
                            "rhs_account_number": "900111111",
                            "brokerage_account_type": "individual",
                            "is_default": True,
                        },
                        {
                            "account_number": "5RH22222",
                            "rhs_account_number": "900222222",
                            "brokerage_account_type": "trust_revocable",
                            "is_default": False,
                        },
                    ]
                },
                "guide": "Account list",
            }
        if name == "get_portfolio":
            acct = args.get("account_number")
            if acct == "5RH11111":
                return {"data": {"cash": "125.50", "total_value": "125.50"}, "guide": "Portfolio"}
            if acct == "5RH22222":
                return {"data": {"cash": "350.00", "total_value": "3350.00"}, "guide": "Portfolio"}
            return {"data": {"cash": "0.00"}, "guide": "Portfolio"}
        if name == "get_equity_positions":
            if args.get("account_number") == "5RH22222":
                return {
                    "data": {
                        "positions": [
                            {"symbol": "VOO", "quantity": "5", "market_price": "600.00", "market_value": "3000.00"}
                        ]
                    },
                    "guide": "Positions",
                }
            return {"data": {"positions": []}, "guide": "Positions"}
        if name == "get_crypto_positions":
            if args.get("rhs_account_number") == "900111111":
                return {
                    "data": {
                        "results": [
                            {"currency_code": "ETH", "quantity": "1.5", "market_price": "2000.0", "market_value": "3000.0"}
                        ]
                    },
                    "guide": "Crypto",
                }
            return {"data": {"results": []}, "guide": "Crypto"}
        if name == "get_bank_accounts":
            return {"data": {"bank_accounts": []}, "guide": "No bank accounts"}
        if name == "get_credit_card_account":
            return {"data": {"credit_account": None}, "guide": "No credit card"}
        return {}

    session = FakeSchemaMcpSession(tool_defs, mcp_handler)
    res = await RobinhoodMcpConnector(secrets, session_factory=_make_schema_factory(session)).sync(inst, repo)
    assert res.status == "ok"
    assert res.accounts_updated == 2
    assert res.holdings_updated == 2

    accts = {a["external_id"]: a for a in repo.list_accounts() if a["institution_id"] == "robinhood"}
    assert set(accts.keys()) == {"5RH11111", "5RH22222"}
    assert accts["5RH11111"]["balance_local"] == pytest.approx(125.50)
    assert accts["5RH22222"]["balance_local"] == pytest.approx(350.00)

    holdings = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings()}
    assert ("robinhood_5rh22222", "VOO") in holdings
    assert ("robinhood_5rh11111", "ETH-USD") in holdings

    # Verify 0-account response emits a clear warning instead of silent ok
    empty_session = FakeSchemaMcpSession(
        [("get_accounts", {}), ("get_portfolio", {})],
        lambda name, args: {"data": {"accounts": []}} if name == "get_accounts" else {"data": {}},
    )
    empty_res = await RobinhoodMcpConnector(secrets, session_factory=_make_schema_factory(empty_session)).sync(inst, repo)
    assert empty_res.status == "ok"
    assert empty_res.accounts_updated == 0
    assert any("0 accounts" in w for w in empty_res.warnings)


def test_robinhood_tag_account_on_items_filters_only_other_known_accounts() -> None:
    """Per-account loops drop rows for *other known* accounts, re-key rhs aliases, and keep unrecognised IDs."""
    tag = RobinhoodMcpConnector._tag_account_on_items
    items = [
        {"symbol": "OWN", "account_number": "5RH11111"},
        {"symbol": "OTHER", "account_number": "5RH22222"},
        {"symbol": "OTHER_ALIAS", "account_number": "900222222"},
        {"symbol": "ALIAS", "account_number": "900111111"},
        {"symbol": "UUID", "account_id": "00000000-aaaa-bbbb-cccc-000000000001"},
        {"symbol": "UNTAGGED"},
        {"symbol": "OTHER_RHS_KEY", "rhs_account_number": "900222222"},
        {"symbol": "OWN_RHS_KEY", "rhs_account_number": "900111111"},
    ]
    out = tag(
        items,
        "5RH11111",
        known_accts={"5RH11111", "5RH22222"},
        aliases={"900111111": "5RH11111", "900222222": "5RH22222"},
    )
    by_sym = {o["symbol"]: o for o in out}
    assert set(by_sym) == {"OWN", "ALIAS", "UUID", "UNTAGGED", "OWN_RHS_KEY"}
    assert by_sym["ALIAS"]["account_number"] == "5RH11111"
    assert by_sym["OWN_RHS_KEY"]["account_number"] == "5RH11111"
    assert by_sym["UUID"]["account_id"] == "00000000-aaaa-bbbb-cccc-000000000001"
    assert "account_number" not in by_sym["UUID"]
    assert by_sym["UNTAGGED"]["account_number"] == "5RH11111"

    # Without a known-account set nothing is dropped (pre-existing behaviour for callers that cannot tell).
    assert len(tag(items, "5RH11111")) == len(items)


async def test_robinhood_review_followups_rhs_lots_uuid_aliases_credit_account_and_default_params(tmp_path: Path) -> None:
    """rhs_account_number tax lots, empty-schema crypto via rhs, UUID aliases, singular credit_account, bank/cc params."""
    repo = LedgerRepository(tmp_path / "ledger.db")
    secrets = MemorySecretStore()
    secrets.set_secret(
        "robinhood",
        "oauth_token_json",
        json.dumps({"access_token": "rh_tok_followup", "expires_at": time.time() + 3600}),
    )
    inst = {
        "id": "robinhood",
        "name": "Robinhood US",
        "connector_type": "robinhood_mcp",
        "country_group": "US",
        "config": {},
    }
    repo.upsert_institution(inst)

    uuid_1 = "00000000-0000-4000-8000-000000000001"
    uuid_2 = "00000000-0000-4000-8000-000000000002"
    tool_defs = [
        ("get_accounts", {}),
        ("get_portfolio", {}),
        ("get_crypto_positions", {}),  # empty inputSchema: must still be queried per rhs_account_number
        (
            "get_crypto_tax_lots",
            {
                "type": "object",
                "required": ["rhs_account_number", "symbol"],
                "properties": {"rhs_account_number": {"type": "string"}, "symbol": {"type": "string"}},
            },
        ),
        ("get_bank_accounts", {}),
        ("get_banking_transactions", {}),  # no properties at all: default_param -> account_id
        ("get_credit_card_account", {}),
        ("get_credit_transactions", {"type": "object", "properties": {"card_id": {"type": "string"}}}),
    ]

    def mcp_handler(name: str, args: dict[str, Any]) -> Any:
        if name == "get_accounts":
            return {
                "data": {
                    "accounts": [
                        {"account_number": "5RH11111", "rhs_account_number": "900111111", "id": uuid_1},
                        {"account_number": "5RH22222", "rhs_account_number": "900222222", "id": uuid_2},
                    ]
                },
                "guide": "Account list",
            }
        if name == "get_portfolio":
            # Portfolio rows identify the account only by its internal UUID
            if args.get("account_number") == "5RH11111":
                return {"data": {"account_id": uuid_1, "cash": "10.00"}}
            return {"data": {"account_id": uuid_2, "cash": "20.00"}}
        if name == "get_crypto_positions":
            # Server ignores the per-account parameter and returns a global list keyed by rhs_account_number
            return {
                "data": {
                    "results": [
                        {"rhs_account_number": "900111111", "currency_code": "ETH", "quantity": "1.5", "market_price": "2000", "market_value": "3000"},
                        {"rhs_account_number": "900222222", "currency_code": "BTC", "quantity": "0.1", "market_price": "50000", "market_value": "5000"},
                    ]
                }
            }
        if name == "get_crypto_tax_lots":
            sym = args["symbol"]
            return {
                "data": {
                    "tax_lots": [
                        {"rhs_account_number": args["rhs_account_number"], "currency_code": sym, "quantity": "0.1" if sym == "BTC" else "1.5", "cost_basis": "100", "acquired_date": "2025-01-01"}
                    ]
                }
            }
        if name == "get_bank_accounts":
            return {"data": {"bank_accounts": [{"account_id": "chk_1", "account_type": "checking", "current_balance": "500.00"}]}}
        if name == "get_banking_transactions":
            return {"data": {"transactions": [{"id": "btx-9", "account_id": "chk_1", "date": "2026-11-10", "amount": 5.0, "direction": "debit"}]}}
        if name == "get_credit_card_account":
            return {"data": {"credit_account": {"id": "gold_9", "current_balance": "250.00", "available_credit": "9750.00"}}, "guide": "Gold Card"}
        if name == "get_credit_transactions":
            return {"data": {"transactions": []}}
        raise AssertionError(f"Unexpected tool called: {name}")

    session = FakeSchemaMcpSession(tool_defs, mcp_handler)
    res = await RobinhoodMcpConnector(secrets, session_factory=_make_schema_factory(session)).sync(inst, repo)
    assert res.status == "ok"

    calls: dict[str, list[dict[str, Any]]] = {}
    for tool, args in session.called:
        calls.setdefault(tool, []).append(args)
    # Empty-schema crypto positions are queried per rhs_account_number (prefer_rhs path)
    assert sorted(a["rhs_account_number"] for a in calls["get_crypto_positions"]) == ["900111111", "900222222"]
    # Crypto tax lots are queried with the rhs number, never the canonical brokerage number
    assert sorted((a["rhs_account_number"], a["symbol"]) for a in calls["get_crypto_tax_lots"]) == [
        ("900111111", "ETH"),
        ("900222222", "BTC"),
    ]
    # Banking/credit tools without account params in `required` use account_id / the declared card_id property
    assert calls["get_banking_transactions"] == [{"account_id": "chk_1"}]
    assert calls["get_credit_transactions"] == [{"card_id": "gold_9"}]

    accts = {a["external_id"]: a for a in repo.list_accounts() if a["institution_id"] == "robinhood"}
    # UUID-tagged portfolio rows map to the canonical account (no phantom UUID account, cash not dropped)
    assert set(accts) == {"5RH11111", "5RH22222", "bank_chk_1", "cc_gold_9"}
    assert accts["5RH11111"]["balance_local"] == pytest.approx(10.00)
    assert accts["5RH22222"]["balance_local"] == pytest.approx(20.00)
    # Singular `credit_account` dict is recorded as negative owed balance
    assert accts["cc_gold_9"]["balance_local"] == pytest.approx(-250.00)

    # Global crypto list is not double-counted across the per-account loop
    holdings = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings()}
    crypto = {k: v for k, v in holdings.items() if k[1] in {"ETH-USD", "BTC-USD"}}
    assert set(crypto) == {("robinhood_5rh11111", "ETH-USD"), ("robinhood_5rh22222", "BTC-USD")}
    assert crypto[("robinhood_5rh11111", "ETH-USD")]["quantity"] == pytest.approx(1.5)
    assert crypto[("robinhood_5rh22222", "BTC-USD")]["quantity"] == pytest.approx(0.1)

    # Lots returned with rhs_account_number are re-keyed to the canonical accounts
    lots = {(lot["account_id"], lot["normalized_ticker"]) for lot in repo.list_open_tax_lots()}
    assert lots == {("robinhood_5rh11111", "ETH-USD"), ("robinhood_5rh22222", "BTC-USD")}
