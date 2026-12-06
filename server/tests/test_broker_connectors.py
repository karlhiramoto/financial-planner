"""Offline tests for ReadOnlyMcpClient and strictly read-only IBKR, Robinhood & Schwab connectors."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from financial_planner.connectors.asset_classification import infer_asset_category
from financial_planner.connectors.base import redact_secrets, validate_secure_endpoint_url
from financial_planner.connectors.ibkr import (
    IbkrFlexConnector,
    IbkrMcpConnector,
    _map_ibkr_account_type,
    parse_ibkr_flex_xml,
)
from financial_planner.connectors.mcp_readonly_client import (
    McpSessionProtocol,
    ReadOnlyMcpClient,
    ReadOnlyViolationError,
    _build_mcp_http_client,
    is_strictly_readonly_tool_name,
)
from financial_planner.connectors.robinhood import RobinhoodMcpConnector
from financial_planner.connectors.schwab import SchwabApiConnector, SchwabMcpConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore


class FakeMcpSession:
    """In-memory mock MCP session for strictly offline broker MCP testing."""

    def __init__(self, tools: list[str], responses: dict[str, Any]) -> None:
        self._tools = tools
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> list[str]:
        return list(self._tools)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        self.calls.append((name, arguments or {}))
        return self._responses.get(name, {})


def _make_factory(session: FakeMcpSession):
    @asynccontextmanager
    async def _factory(url: str, headers: dict[str, str]) -> AsyncIterator[McpSessionProtocol]:
        del url, headers
        yield session

    return _factory


# ── 1. ReadOnlyMcpClient Double Read-Only Gate Tests ──────────────────────


async def test_readonly_mcp_client_filters_write_tools_and_blocks_violations() -> None:
    session = FakeMcpSession(
        tools=[
            "getAccounts",
            "getPositions",
            "get_order_history",
            "place_order",
            "submitLimitOrder",
            "cancel_order",
            "draft_order",
            "initiate_transfer",
            "buy_stock",
            "initiate_pis_payment",
            "update_account",
            "updateAccount",
            "get_and_update_account",
        ],
        responses={
            "getAccounts": {"accounts": [{"account_id": "U100", "cash_balance": 2500.0}]},
        },
    )

    # Even if a misconfigured caller accidentally listed `place_order` or `update_account`, gate 2 MUST strip them!
    unsafe_allowlist = frozenset(
        {"get_accounts", "get_positions", "get_order_history", "place_order", "update_account"}
    )
    async with ReadOnlyMcpClient(
        endpoint_url="https://broker.example.invalid/mcp",
        allowed_tools=unsafe_allowlist,
        access_token="synthetic-test-token",
        session_factory=_make_factory(session),
    ) as client:
        permitted = await client.discover_readonly_tools()
        assert set(permitted) == {"getAccounts", "getPositions", "get_order_history"}
        assert "place_order" not in client.allowed_tools
        assert "update_account" not in client.allowed_tools

        # Allowed camelCase read tool works via normalized snake_case lookup
        data = await client.call_readonly_tool("get_accounts")
        assert data["accounts"][0]["account_id"] == "U100"
        assert session.calls[-1][0] == "getAccounts"

        # Blocking checks
        for forbidden in (
            "place_order",
            "submitLimitOrder",
            "cancel_order",
            "buy_stock",
            "update_account",
            "updateAccount",
            "get_and_update_account",
            "unknown_read_tool",
        ):
            with pytest.raises(ReadOnlyViolationError):
                await client.call_readonly_tool(forbidden)

        # Forbidden trading argument on an otherwise allowed read tool is also blocked
        with pytest.raises(ReadOnlyViolationError):
            await client.call_readonly_tool("get_positions", {"side": "buy"})
        with pytest.raises(ReadOnlyViolationError):
            await client.call_readonly_tool("get_positions", {"action": "buyToOpen"})

    assert is_strictly_readonly_tool_name("get_order_history") is True
    assert is_strictly_readonly_tool_name("place_limit_order") is False
    assert is_strictly_readonly_tool_name("initiate_pis") is False
    assert is_strictly_readonly_tool_name("update_account") is False
    assert is_strictly_readonly_tool_name("get_and_update_account") is False
    assert is_strictly_readonly_tool_name("update_order") is False

    # URL validation blocks spoofed localhost domains, userinfo tricks, and plaintext HTTP
    for bad_url in (
        "http://localhost.attacker.com/mcp",
        "http://localhost@attacker.com/mcp",
        "http://127.0.0.1.attacker.com/mcp",
        "https://user:pass@broker.example.invalid/mcp",
        "http://broker.example.invalid/mcp",
        "https://",
    ):
        with pytest.raises(ValueError):
            validate_secure_endpoint_url(bad_url)

    # Live MCP SDK compatibility check (B1 regression: httpx2.Timeout + 2-tuple TransportStreams)
    mcp_http = _build_mcp_http_client({"Authorization": "Bearer synthetic-tok"})
    assert isinstance(mcp_http.timeout.connect, (int, float))
    assert "Timeout" in repr(mcp_http.timeout)
    await mcp_http.aclose()


def test_redact_secrets_strips_basic_auth_and_json_secrets() -> None:
    raw = 'Header Authorization: Basic dXNlcjpwYXNz and {"client_secret": "s3cr3t", "access_token": "tok123"}'
    redacted = redact_secrets(raw)
    assert redacted is not None
    assert "dXNlcjpwYXNz" not in redacted
    assert "s3cr3t" not in redacted
    assert "tok123" not in redacted


# ── 2. IBKR Flex XML Connector & Polling Tests ────────────────────────────


SAMPLE_IBKR_FLEX_XML = """<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse queryName="Portfolio" type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U0001234" toDate="20261126">
      <AccountInformation accountId="U0001234" acctAlias="Synthetic Taxable" currency="USD" accountType="Individual" />
      <CashReport>
        <CashReportCurrency currency="BASE_SUMMARY" endingCash="3450.50" />
      </CashReport>
      <OpenPositions>
        <OpenPosition accountId="U0001234" symbol="VOO" description="Vanguard S&amp;P 500" assetCategory="STK" currency="USD" position="100" markPrice="560.0" positionValue="56000.0" costBasisMoney="48000.0" reportDate="20261126" levelOfDetail="SUMMARY" />
        <OpenPosition accountId="U0001234" symbol="VOO" description="Vanguard S&amp;P 500" assetCategory="STK" currency="USD" position="60" markPrice="560.0" positionValue="33600.0" costBasisMoney="27000.0" openDateTime="20240115;093000" reportDate="20261126" levelOfDetail="LOT" />
        <OpenPosition accountId="U0001234" symbol="VOO" description="Vanguard S&amp;P 500" assetCategory="STK" currency="USD" position="40" markPrice="560.0" positionValue="22400.0" costBasisMoney="21000.0" openDateTime="20250610;101500" reportDate="20261126" levelOfDetail="LOT" />
      </OpenPositions>
      <Trades>
        <Trade accountId="U0001234" tradeID="TR9001" symbol="VOO" buySell="BUY" quantity="40" tradePrice="525.0" netCash="-21000.0" currency="USD" tradeDate="20250610" />
      </Trades>
      <CashTransactions>
        <CashTransaction accountId="U0001234" transactionID="CT8001" symbol="VOO" type="Dividends" amount="215.40" currency="USD" dateTime="20260930" description="VOO Cash Dividend" />
        <CashTransaction accountId="U0001234" transactionID="CT8002" type="Deposits/Withdrawals" amount="5000.00" currency="USD" dateTime="20260801" description="ACH Deposit" />
        <CashTransaction accountId="U0001234" transactionID="CT8003" type="Deposits/Withdrawals" amount="-1500.00" currency="USD" dateTime="20261015" description="ACH Withdrawal" />
      </CashTransactions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""


async def test_ibkr_flex_polling_parsing_and_secret_redaction(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ibkr.db")
    secrets = MemorySecretStore()
    secrets.set_secret("my_ibkr", "token", "SUPER_SECRET_FLEX_TOKEN_XYZ")

    inst = {
        "id": "my_ibkr",
        "name": "Synthetic IBKR",
        "connector_type": "ibkr_flex",
        "country_group": "US",
        "config": {"query_id": "999001", "base_url": "https://flex.example.invalid"},
    }
    repo.upsert_institution(inst)

    poll_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        assert request.method == "GET"
        if request.url.path.endswith("/SendRequest"):
            return httpx.Response(
                200,
                text=(
                    "<FlexStatementResponse><Status>Success</Status>"
                    "<ReferenceCode>REF777</ReferenceCode>"
                    "<Url>https://flex.example.invalid/GetStatement</Url>"
                    "</FlexStatementResponse>"
                ),
            )
        poll_calls += 1
        if poll_calls == 1:
            return httpx.Response(
                200,
                text="<FlexStatementResponse><Status>Warn</Status><ErrorCode>1019</ErrorCode><ErrorMessage>Statement generation in progress</ErrorMessage></FlexStatementResponse>",
            )
        return httpx.Response(200, text=SAMPLE_IBKR_FLEX_XML)

    async def no_sleep(_: float) -> None:
        return None

    connector = IbkrFlexConnector(secrets, http_transport=httpx.MockTransport(handler), sleep_fn=no_sleep)
    res = await connector.sync(inst, repo)
    assert res.status == "ok"
    assert poll_calls == 2
    assert res.accounts_updated == 1
    assert res.holdings_updated == 1  # SUMMARY row used; not double-counted with 2 LOT rows!
    assert res.transactions_added == 4

    tx_by_id = {t["external_tx_id"]: t for t in repo.list_transactions()}
    assert tx_by_id["ibkr_cash_CT8002"]["tx_type"] == "deposit"
    assert tx_by_id["ibkr_cash_CT8002"]["amount_local"] == 5000.0
    assert tx_by_id["ibkr_cash_CT8003"]["tx_type"] == "withdrawal"
    assert tx_by_id["ibkr_cash_CT8003"]["amount_local"] == -1500.0

    holdings = repo.list_latest_holdings()
    assert len(holdings) == 1
    assert holdings[0]["normalized_ticker"] == "VOO"
    assert holdings[0]["quantity"] == 100.0
    assert holdings[0]["market_value_usd"] == 56000.0

    lots = repo.list_open_tax_lots()
    assert len(lots) == 2
    assert sum(lot["quantity"] for lot in lots) == 100.0

    # Re-sync is idempotent and does NOT duplicate open tax lots
    poll_calls = 1
    res2 = await connector.sync(inst, repo)
    assert res2.status == "ok"
    assert len(repo.list_open_tax_lots()) == 2

    # XXE / DOCTYPE rejected defensively even past 2KB leading whitespace
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_ibkr_flex_xml((" " * 3000) + "<!DOCTYPE foo [<!ENTITY xxe 'bad'>]><FlexQueryResponse/>")

    # Cross-origin <Url> redirect in SendRequest MUST be blocked before sending Flex token
    def hijack_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "flex.example.invalid"
        return httpx.Response(
            200,
            text=(
                "<FlexStatementResponse><Status>Success</Status>"
                "<ReferenceCode>REF777</ReferenceCode>"
                "<Url>https://evil.example.invalid/steal</Url>"
                "</FlexStatementResponse>"
            ),
        )

    hijack_conn = IbkrFlexConnector(secrets, http_transport=httpx.MockTransport(hijack_handler), sleep_fn=no_sleep)
    hijack_res = await hijack_conn.sync(inst, repo)
    assert hijack_res.status == "error"
    assert "not permitted" in (hijack_res.error or "")

    # Token in query string is redacted on HTTP failure
    def fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=request)

    fail_conn = IbkrFlexConnector(secrets, http_transport=httpx.MockTransport(fail_handler), sleep_fn=no_sleep)
    fail_res = await fail_conn.sync(inst, repo)
    assert fail_res.status == "error"
    assert fail_res.error is not None
    assert "SUPER_SECRET_FLEX_TOKEN_XYZ" not in fail_res.error


# ── 3. IBKR MCP, Robinhood MCP & Schwab MCP Tests ─────────────────────────


async def test_broker_mcp_connectors_sync_readonly(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "mcp_brokers.db")
    secrets = MemorySecretStore()

    # Robinhood MCP with Agentic Account warning + mixed list/dict crypto merge
    secrets.set_secret("my_rh", "oauth_token_json", json.dumps({"access_token": "rh-tok-123"}))
    rh_inst = {"id": "my_rh", "name": "Synthetic Robinhood", "connector_type": "robinhood_mcp", "country_group": "US", "config": {}}
    repo.upsert_institution(rh_inst)

    rh_session = FakeMcpSession(
        tools=["get_accounts", "get_positions", "get_crypto_holdings", "place_order", "create_agentic_order"],
        responses={
            "get_accounts": {"accounts": [{"account_id": "RH1", "name": "Individual (Agentic off)", "cash_balance": 500.0}]},
            "get_positions": [{"account_id": "RH1", "symbol": "QQQ", "quantity": 10, "market_price": 500.0, "market_value": 5000.0}],
            "get_crypto_holdings": {"holdings": [{"account_id": "RH1", "symbol": "BTC-USD", "quantity": 0.1, "market_price": 80000.0, "market_value": 8000.0}]},
        },
    )
    rh_res = await RobinhoodMcpConnector(secrets, session_factory=_make_factory(rh_session)).sync(rh_inst, repo)
    assert rh_res.status == "ok"
    assert rh_res.holdings_updated == 2
    assert any("Agentic Account" in w for w in rh_res.warnings)

    # Re-sync after selling BTC-USD removes stale holding on the same date (S7 regression)
    rh_session_after_sale = FakeMcpSession(
        tools=["get_accounts", "get_positions"],
        responses={
            "get_accounts": {"accounts": [{"account_id": "RH1", "name": "Individual", "cash_balance": 8500.0}]},
            "get_positions": [{"account_id": "RH1", "symbol": "QQQ", "quantity": 10, "market_price": 500.0, "market_value": 5000.0}],
        },
    )
    rh_res2 = await RobinhoodMcpConnector(secrets, session_factory=_make_factory(rh_session_after_sale)).sync(rh_inst, repo)
    assert rh_res2.status == "ok"
    rh_holdings = [h["normalized_ticker"] for h in repo.list_latest_holdings() if h["institution_id"] == "my_rh"]
    assert rh_holdings == ["QQQ"]

    # IBKR MCP
    secrets.set_secret("my_ibkr_mcp", "oauth_token_json", json.dumps({"access_token": "ibkr-tok"}))
    ibkr_inst = {"id": "my_ibkr_mcp", "name": "Synthetic IBKR MCP", "connector_type": "ibkr_mcp", "country_group": "US", "config": {}}
    repo.upsert_institution(ibkr_inst)
    ibkr_session = FakeMcpSession(
        tools=["getPortfolioAccounts", "getPortfolioPositions", "placeOrder"],
        responses={
            "getPortfolioAccounts": [{"accountId": "U99", "alias": "IBKR Main", "cash": 1200.0}],
            "getPortfolioPositions": [{"accountId": "U99", "symbol": "VEA", "position": 200, "mktPrice": 50.0, "mktValue": 10000.0}],
        },
    )
    ibkr_res = await IbkrMcpConnector(secrets, session_factory=_make_factory(ibkr_session)).sync(ibkr_inst, repo)
    assert ibkr_res.status == "ok"
    assert ibkr_res.holdings_updated == 1

    # Schwab MCP without configured pilot mcp_url -> graceful needs_consent
    secrets.set_secret("my_schwab_mcp", "oauth_token_json", json.dumps({"access_token": "sw-tok"}))
    sw_inst = {"id": "my_schwab_mcp", "name": "Synthetic Schwab MCP", "connector_type": "schwab_mcp", "country_group": "US", "config": {}}
    repo.upsert_institution(sw_inst)
    sw_res = await SchwabMcpConnector(secrets).sync(sw_inst, repo)
    assert sw_res.status == "needs_consent"


# ── 4. Schwab Individual Dev API (GET-only + Token Refresh) Tests ─────────


async def test_schwab_api_refreshes_token_and_uses_strictly_get_for_trader_endpoints(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "schwab.db")
    secrets = MemorySecretStore()
    secrets.set_secret("my_schwab", "client_id", "test-client-id")
    secrets.set_secret("my_schwab", "client_secret", "test-client-secret")
    secrets.set_secret(
        "my_schwab",
        "oauth_token_json",
        json.dumps({"access_token": "expired-token", "refresh_token": "ref-tok-1", "expires_at": time.time() - 100}),
    )

    inst = {
        "id": "my_schwab",
        "name": "Synthetic Schwab",
        "connector_type": "schwab_api",
        "country_group": "US",
        "config": {"api_base_url": "https://schwab.example.invalid"},
    }
    repo.upsert_institution(inst)

    seen_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, request.url.path))
        if request.url.path == "/v1/oauth/token":
            assert request.method == "POST"
            return httpx.Response(
                200,
                json={"access_token": "fresh-access-token", "refresh_token": "ref-tok-2", "expires_in": 1800},
            )
        # Every non-OAuth call MUST be strictly GET and NEVER hit /orders
        assert request.method == "GET"
        assert "/orders" not in request.url.path
        assert request.headers.get("Authorization") == "Bearer fresh-access-token"

        if request.url.path == "/trader/v1/accounts":
            return httpx.Response(
                200,
                json=[
                    {
                        "securitiesAccount": {
                            "type": "ROTH_IRA",
                            "accountNumber": "99887766",
                            "currentBalances": {"cashBalance": 1800.0},
                            "positions": [
                                {
                                    "longQuantity": 150.0,
                                    "shortQuantity": 0.0,
                                    "averagePrice": 20.0,
                                    "marketValue": 4500.0,
                                    "instrument": {"symbol": "SCHG", "description": "Schwab Growth", "assetType": "ETF"},
                                }
                            ],
                        }
                    }
                ],
            )
        if request.url.path == "/trader/v1/accounts/accountNumbers":
            return httpx.Response(200, json=[{"accountNumber": "99887766", "hashValue": "HASH_ABC"}])
        if request.url.path == "/trader/v1/accounts/HASH_ABC/transactions":
            return httpx.Response(
                200,
                json=[
                    {
                        "activityId": 55501,
                        "type": "DIVIDEND_OR_INTEREST",
                        "tradeDate": "2026-10-15T00:00:00+0000",
                        "netAmount": 85.25,
                        "description": "SCHG Dividend",
                        "transferItems": [{"instrument": {"symbol": "SCHG"}}],
                    }
                ],
            )
        return httpx.Response(404)

    connector = SchwabApiConnector(secrets, http_transport=httpx.MockTransport(handler))
    res = await connector.sync(inst, repo)
    assert res.status == "ok"
    assert res.accounts_updated == 1
    assert res.holdings_updated == 1
    assert res.transactions_added == 1

    # Refreshed token persisted cleanly without leaking client_secret into oauth_token_json
    saved_raw = secrets.get_secret("my_schwab", "oauth_token_json")
    assert saved_raw is not None
    saved_tok = json.loads(saved_raw)
    assert saved_tok["access_token"] == "fresh-access-token"
    assert saved_tok["refresh_token"] == "ref-tok-2"
    assert "client_secret" not in saved_tok

    accts = repo.list_accounts()
    assert len(accts) == 1
    assert accts[0]["tax_bucket"] == "tax_free"
    assert "7766" in accts[0]["name"]
    assert "99887766" not in accts[0]["name"]  # Account number masked in display name

    # Embedded client_secret migrates cleanly & invalid_grant returns needs_consent (S6 regression)
    secrets2 = MemorySecretStore()
    secrets2.set_secret(
        "my_schwab",
        "oauth_token_json",
        json.dumps({
            "access_token": "stale",
            "refresh_token": "revoked-ref",
            "client_id": "embedded-cid",
            "client_secret": "embedded-csec",
            "expires_at": time.time() - 50,
        }),
    )

    def revoke_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"}, request=request)

    rev_res = await SchwabApiConnector(secrets2, http_transport=httpx.MockTransport(revoke_handler)).sync(inst, repo)
    assert rev_res.status == "needs_consent"
    assert secrets2.get_secret("my_schwab", "client_secret") == "embedded-csec"


def test_server_orchestrator_registers_all_phase2_broker_connectors(tmp_path: Path) -> None:
    _, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    registered = set(runtime.orchestrator.connectors.keys())
    assert {"market_data", "ibkr_flex", "ibkr_mcp", "robinhood_mcp", "schwab_api", "schwab_mcp"} <= registered


def test_infer_asset_category_tickers_keywords_fallbacks_and_generic_rejection() -> None:
    # Explicit non-generic category is preserved verbatim
    assert infer_asset_category("VOO", existing_category="Custom Core") == "Custom Core"
    # Generic placeholder categories are rejected and re-inferred
    for generic in ("Uncategorized", "Equity", "ETF", "STK", "Stock", "FUND"):
        assert infer_asset_category("VOO", existing_category=generic) == "S&P 500"

    # Canonical well-known ticker mappings
    assert infer_asset_category("SPY") == "S&P 500"
    assert infer_asset_category("VTI") == "S&P 500"
    assert infer_asset_category("SLYG") == "S&P 500"
    assert infer_asset_category("QQQ") == "Growth"
    assert infer_asset_category("SCHG") == "Growth"
    assert infer_asset_category("VGT") == "Growth"
    assert infer_asset_category("BND") == "US Fixed Income"
    assert infer_asset_category("SGOV") == "US Fixed Income"
    assert infer_asset_category("VBTLX") == "US Fixed Income"
    assert infer_asset_category("VGK") == "European Equity"
    assert infer_asset_category("IEUR") == "European Equity"
    assert infer_asset_category("VEA") == "International Equity"
    assert infer_asset_category("VXUS") == "International Equity"
    assert infer_asset_category("VT") == "International Equity"
    assert infer_asset_category("VNQ") == "REIT"
    assert infer_asset_category("SCHH") == "REIT"
    assert infer_asset_category("CASH:USD") == "Cash"

    # Description keyword fallbacks for non-listed symbols
    assert infer_asset_category("XBND", description="Demo Short Treasury Bond ETF") == "US Fixed Income"
    assert infer_asset_category("XREI", description="Demo Global Real Estate Index") == "REIT"
    assert infer_asset_category("XEUR", description="Demo MSCI Europe Leaders ETF") == "European Equity"
    assert infer_asset_category("XINT", description="Demo FTSE All Wo Ex-US Fund") == "International Equity"
    assert infer_asset_category("XGRO", description="Demo Nasdaq 100 Growth Fund") == "Growth"
    assert infer_asset_category("XSPX", description="Demo S&P 500 Index Trust") == "S&P 500"

    # Raw asset class & currency / individual stock fallbacks
    assert infer_asset_category("US912828", raw_asset_class="BOND") == "US Fixed Income"
    assert infer_asset_category("US912796", raw_asset_class="BILL") == "US Fixed Income"
    assert infer_asset_category("USD", raw_asset_class="CASH") == "Cash"
    assert infer_asset_category("OPT:AAPL:2026-12-18:C:200", raw_asset_class="OPT") == "Options"
    assert infer_asset_category("BRK B", raw_asset_class="STK", description="BERKSHIRE HATHAWAY CL B", currency="USD") == "Single Stock"
    assert infer_asset_category("DEMOEU", raw_asset_class="STK", description="DEMO IBERIA SA", currency="EUR") == "European Equity"

    # Single-stock corporate names containing broad fund words must stay Single Stock under STK/omitted class
    assert infer_asset_category("IBM", raw_asset_class="STK", description="INTERNATIONAL BUSINESS MACHINES") == "Single Stock"
    assert infer_asset_category("IBM", description="INTERNATIONAL BUSINESS MACHINES") == "Single Stock"
    assert infer_asset_category("PG", raw_asset_class="STK", description="PROCTER & GAMBLE CO") == "Single Stock"
    assert infer_asset_category("AAPL", raw_asset_class="STK", description="APPLE INC") == "Single Stock"
    assert infer_asset_category("NTRS", raw_asset_class="STK", description="NORTHERN TRUST CORP") == "Single Stock"
    assert infer_asset_category("EQR", raw_asset_class="STK", description="EQUITY RESIDENTIAL") == "Single Stock"
    assert infer_asset_category("BLK", raw_asset_class="STK", description="BLACKROCK INC") == "Single Stock"
    assert infer_asset_category("STT", raw_asset_class="STK", description="STATE STREET CORP") == "Single Stock"
    assert infer_asset_category("SPGI", raw_asset_class="STK", description="S&P GLOBAL INC") == "Single Stock"
    assert infer_asset_category("SCHW", raw_asset_class="STK", description="CHARLES SCHWAB CORP") == "Single Stock"
    assert infer_asset_category("MAR", raw_asset_class="STK", description="MARRIOTT INTERNATIONAL INC") == "Single Stock"
    assert infer_asset_category("NDAQ", raw_asset_class="STK", description="NASDAQ INC") == "Single Stock"
    assert infer_asset_category("EWCZ", raw_asset_class="STK", description="EUROPEAN WAX CENTER INC") == "Single Stock"
    # Explicit ETF/FUND raw_asset_class still resolves broad keywords without needing "ETF" in description
    assert infer_asset_category("XINT2", raw_asset_class="ETF", description="DEMO INTERNATIONAL") == "International Equity"

    # Unmapped ETFs / mutual funds / CEFs / index funds / ETPs must fall back to Uncategorized (never Single Stock),
    # even when a broker reports raw_asset_class="STK" or omits raw_asset_class.
    assert infer_asset_category("VXF", raw_asset_class="ETF", description="VANGUARD EXTENDED MARKET ETF") == "Uncategorized"
    assert infer_asset_category("ARKK", raw_asset_class="ETF", description="ARK INNOVATION ETF") == "Uncategorized"
    assert infer_asset_category("ARKK", raw_asset_class="STK", description="ARK INNOVATION ETF") == "Uncategorized"
    assert infer_asset_category("ARKK", description="ARK INNOVATION ETF") == "Uncategorized"
    assert infer_asset_category("ARKK", raw_asset_class="STK", existing_category="ETF") == "Uncategorized"
    assert infer_asset_category("GLD", raw_asset_class="STK", description="SPDR GOLD SHARES") == "Uncategorized"
    assert infer_asset_category("SLV", raw_asset_class="STK", description="ISHARES SILVER TRUST") == "Uncategorized"
    assert infer_asset_category("IBIT", raw_asset_class="STK", description="ISHARES BITCOIN TRUST") == "Uncategorized"
    assert infer_asset_category("XLE", raw_asset_class="STK", description="ENERGY SELECT SECTOR SPDR FUND") == "Uncategorized"
    assert infer_asset_category("XCEF", raw_asset_class="STK", description="DEMO CLOSED-END FUND") == "Uncategorized"
    assert infer_asset_category("XUIT", raw_asset_class="STK", description="DEMO UNIT TRUST") == "Uncategorized"
    assert infer_asset_category("XINV", raw_asset_class="STK", description="DEMO INVESTMENT TRUST") == "Uncategorized"
    assert infer_asset_category("XETP2", raw_asset_class="STK", description="DEMO COMMODITY ETP") == "Uncategorized"
    assert infer_asset_category("XETP3", raw_asset_class="ETP", description="DEMO INTERNATIONAL") == "International Equity"
    assert infer_asset_category("XETP4", raw_asset_class="STK", description="DEMO INTERNATIONAL ETP") == "International Equity"
    assert infer_asset_category("XETP5", raw_asset_class="STK", description="DEMO INTERNATIONAL ETPS") == "International Equity"
    assert infer_asset_category("XETP6", raw_asset_class="STK", description="DEMO EUROPEAN EXCHANGE-TRADED PRODUCT") == "European Equity"
    assert infer_asset_category("VOO", existing_category="ETP") == "S&P 500"
    assert infer_asset_category("XETN2", raw_asset_class="STK", existing_category="ETN") == "Uncategorized"
    assert infer_asset_category("XCEF2", raw_asset_class="STK", existing_category="CLOSED-END FUND") == "Uncategorized"
    assert infer_asset_category("VOO", existing_category="CLOSED-END FUND") == "S&P 500"
    assert infer_asset_category("XGLD", raw_asset_class="ETF", description="DEMO GOLD UCITS ETF", currency="EUR") == "Uncategorized"
    assert infer_asset_category("XIDX", raw_asset_class="STK", description="DEMO EXTENDED INDEX FUND") == "Uncategorized"
    assert infer_asset_category("XMF", raw_asset_class="STK", description="DEMO SPECIAL MUTUAL FUND") == "Uncategorized"
    assert infer_asset_category("XETN", raw_asset_class="STK", description="DEMO COMMODITY ETN") == "Uncategorized"
    assert infer_asset_category("XETP", raw_asset_class="STK", description="DEMO EXCHANGE TRADED PRODUCT") == "Uncategorized"
    for fund_cls in (
        "ETF",
        "ETN",
        "ETNS",
        "ETP",
        "ETPS",
        "FUND",
        "MUTUAL_FUND",
        "MUTUAL FUND",
        "MUTUALFUND",
        "CEF",
        "CLOSED_END_FUND",
        "CLOSED-END FUND",
        "ETFS & CLOSED-END FUNDS",
        "INDEX_FUND",
        "INDEX",
        "UNIT_TRUST",
    ):
        assert infer_asset_category("XUNM", raw_asset_class=fund_cls, description="DEMO SPECIALTY VEHICLE") == "Uncategorized"


async def test_ibkr_flex_and_mcp_acct_alias_types_and_multi_asset_classification(tmp_path: Path) -> None:
    # Word-boundary & compact uppercase/camelCase account-type detection across accountType + acctAlias
    assert _map_ibkr_account_type("Individual", "Roth IRA") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("Individual", "Roth") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("Individual", "Roth Account") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("Individual", "RothIRA") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("ROTHIRA") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("IRAROTH") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("Individual", "ROTH401K") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("Individual", "401k Roth") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("Roth", "David Smith Brokerage") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("Roth IRA", "Taxable Alias") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("Traditional IRA", "Roth Conversion Target") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("RETIREMENT", "Taxable Savings") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Taxable", "Traditional IRA") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Individual Taxable", "Roth IRA") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Joint Taxable", "Rollover IRA") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Taxable Margin", "Solo 401(k)") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Non-Taxable", "Roth IRA") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("Individual", "Traditional IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "Trad IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "My IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "IBKR IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "Personal IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "IRA - IBKR") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "IRA Account") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "IRA Contributory") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "Inherited IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "Beneficiary IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "Conduit IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "Individual IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "Rollover IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "SEP IRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "403(b) Plan") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "457(b) Plan") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("TRADITIONALIRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("ROLLOVERIRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("SEPIRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("SIMPLEIRA") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("IRARollover") == ("traditional_ira", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "Solo 401(k)") == ("401k", "tax_deferred")
    assert _map_ibkr_account_type("Individual", "Solo401k") == ("401k", "tax_deferred")
    assert _map_ibkr_account_type("SOLO401K") == ("401k", "tax_deferred")
    assert _map_ibkr_account_type("IB-LLC", "Roth IRA") == ("roth_ira", "tax_free")
    assert _map_ibkr_account_type("", "Rollover IRA") == ("traditional_ira", "tax_deferred")
    # Strict free-text alias guards: never match bare "Ira", bare surname "Roth", or bare "Retirement"
    assert _map_ibkr_account_type("Individual", "Ira Smith Brokerage") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Individual", "David Roth Brokerage") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Trust", "Roth Family Trust") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Individual", "Roth Conversion Funding") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Individual", "Retirement Savings Taxable") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Joint", "Ira Smith Joint") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Trust", "Early Retirement Trust") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Individual", "Miranda Trust") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Individual", "Broth Holding") == ("taxable", "taxable")
    assert _map_ibkr_account_type("Individual", "Rothschild Family") == ("taxable", "taxable")

    multi_flex_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <FlexQueryResponse queryName="MultiAcct" type="AF">
      <FlexStatements count="2">
        <FlexStatement accountId="U1000001" toDate="20261205">
          <AccountInformation accountId="U1000001" acctAlias="Roth IRA" currency="USD" accountType="Individual" />
          <CashReport><CashReportCurrency currency="BASE_SUMMARY" endingCash="500.00" /></CashReport>
          <OpenPositions>
            <OpenPosition accountId="U1000001" symbol="BND" description="Vanguard Total Bond Market ETF" assetCategory="STK" currency="USD" position="100" markPrice="74.0" positionValue="7400.0" costBasisMoney="7200.0" reportDate="20261205" levelOfDetail="SUMMARY" />
            <OpenPosition accountId="U1000001" symbol="VEA" description="Vanguard FTSE Developed Markets" assetCategory="STK" currency="USD" position="50" markPrice="52.0" positionValue="2600.0" costBasisMoney="2400.0" reportDate="20261205" levelOfDetail="SUMMARY" />
            <OpenPosition accountId="U1000001" symbol="VGK" description="Vanguard FTSE Europe ETF" assetCategory="STK" currency="USD" position="40" markPrice="68.0" positionValue="2720.0" costBasisMoney="2500.0" reportDate="20261205" levelOfDetail="SUMMARY" />
            <OpenPosition accountId="U1000001" symbol="VNQ" description="Vanguard Real Estate ETF" assetCategory="STK" currency="USD" position="20" markPrice="90.0" positionValue="1800.0" costBasisMoney="1700.0" reportDate="20261205" levelOfDetail="SUMMARY" />
            <OpenPosition accountId="U1000001" symbol="QQQ" description="Invesco QQQ Trust" assetCategory="STK" currency="USD" position="10" markPrice="520.0" positionValue="5200.0" costBasisMoney="4500.0" reportDate="20261205" levelOfDetail="SUMMARY" />
            <OpenPosition accountId="U1000001" symbol="VOO" description="Vanguard S&amp;P 500 ETF" assetCategory="STK" currency="USD" position="15" markPrice="560.0" positionValue="8400.0" costBasisMoney="7000.0" reportDate="20261205" levelOfDetail="SUMMARY" />
            <OpenPosition accountId="U1000001" symbol="BRK B" description="BERKSHIRE HATHAWAY INC-CL B" assetCategory="STK" currency="USD" position="5" markPrice="460.0" positionValue="2300.0" costBasisMoney="2000.0" reportDate="20261205" levelOfDetail="SUMMARY" />
            <OpenPosition accountId="U1000001" symbol="ARKK" description="ARK INNOVATION ETF" assetCategory="STK" currency="USD" position="10" markPrice="60.0" positionValue="600.0" costBasisMoney="550.0" reportDate="20261205" levelOfDetail="SUMMARY" />
          </OpenPositions>
        </FlexStatement>
        <FlexStatement accountId="U1000002" toDate="20261205">
          <AccountInformation accountId="U1000002" acctAlias="Solo 401(k)" currency="USD" accountType="Individual" />
          <CashReport><CashReportCurrency currency="BASE_SUMMARY" endingCash="1200.00" /></CashReport>
          <OpenPositions />
        </FlexStatement>
      </FlexStatements>
    </FlexQueryResponse>
    """
    parsed = parse_ibkr_flex_xml(multi_flex_xml)
    accts_by_ext = {a["external_id"]: a for a in parsed["accounts"]}
    assert accts_by_ext["U1000001"]["account_type"] == "roth_ira"
    assert accts_by_ext["U1000001"]["tax_bucket"] == "tax_free"
    assert accts_by_ext["U1000002"]["account_type"] == "401k"
    assert accts_by_ext["U1000002"]["tax_bucket"] == "tax_deferred"

    by_norm = {h["normalized_ticker"]: h for h in parsed["holdings"]}
    assert by_norm["BND"]["asset_category"] == "US Fixed Income"
    assert by_norm["VEA"]["asset_category"] == "International Equity"
    assert by_norm["VGK"]["asset_category"] == "European Equity"
    assert by_norm["VNQ"]["asset_category"] == "REIT"
    assert by_norm["QQQ"]["asset_category"] == "Growth"
    assert by_norm["VOO"]["asset_category"] == "S&P 500"
    assert by_norm["BRK-B"]["asset_category"] == "Single Stock"
    assert by_norm["ARKK"]["asset_category"] == "Uncategorized"

    # IBKR MCP connector uses alias for account type and infers holding categories
    repo = LedgerRepository(tmp_path / "ibkr_mcp_alias.db")
    secrets = MemorySecretStore()
    secrets.set_secret("ibkr_mcp_demo", "oauth_token_json", json.dumps({"access_token": "tok-demo"}))
    inst = {"id": "ibkr_mcp_demo", "name": "Synthetic IBKR MCP", "connector_type": "ibkr_mcp", "country_group": "US", "config": {}}
    repo.upsert_institution(inst)
    mcp_session = FakeMcpSession(
        tools=["getPortfolioAccounts", "getPortfolioPositions"],
        responses={
            "getPortfolioAccounts": [{"accountId": "U777", "type": "Individual", "alias": "Roth IRA", "cash": 350.0}],
            "getPortfolioPositions": [
                {"accountId": "U777", "symbol": "VEA", "position": 100, "mktPrice": 50.0, "mktValue": 5000.0},
                {"accountId": "U777", "symbol": "BRK B", "description": "BERKSHIRE HATHAWAY CL B", "position": 2, "mktPrice": 460.0, "mktValue": 920.0},
            ],
        },
    )
    res = await IbkrMcpConnector(secrets, session_factory=_make_factory(mcp_session)).sync(inst, repo)
    assert res.status == "ok"
    saved_acct = repo.list_accounts()[0]
    assert saved_acct["account_type"] == "roth_ira"
    assert saved_acct["tax_bucket"] == "tax_free"
    saved_holdings = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert saved_holdings["VEA"]["asset_category"] == "International Equity"
    assert saved_holdings["BRK-B"]["asset_category"] == "Single Stock"
