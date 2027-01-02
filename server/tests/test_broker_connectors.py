"""Offline tests for ReadOnlyMcpClient and strictly read-only IBKR, Robinhood & Schwab connectors."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from factories import FakeMcpSession, make_mcp_factory

from financial_planner.connectors.asset_classification import (
    STANDARD_INVESTMENT_CATEGORIES,
    TICKER_ASSET_CATEGORIES,
    _CATEGORY_TICKERS,
    canonicalize_investment_category,
    extract_explicit_source_category,
    extract_generic_raw_asset_class,
    infer_asset_category,
    validate_investment_category_label,
)
from financial_planner.connectors.base import redact_secrets, validate_secure_endpoint_url
from financial_planner.connectors.ibkr import (
    IbkrFlexConnector,
    IbkrMcpConnector,
    _map_ibkr_account_type,
    parse_ibkr_flex_xml,
)
from financial_planner.connectors.market_data import (
    GOOGLE_EXCHANGE_SUFFIX_MAP,
    MIC_SUFFIX_MAP,
    MarketDataConnector,
    normalize_ticker_for_yahoo,
)
from financial_planner.connectors.mcp_readonly_client import (
    ReadOnlyMcpClient,
    ReadOnlyViolationError,
    _build_mcp_http_client,
    is_strictly_readonly_tool_name,
)
from financial_planner.connectors.plaid import PlaidConnector
from financial_planner.connectors.robinhood import RobinhoodMcpConnector
from financial_planner.connectors.schwab import SchwabApiConnector, SchwabMcpConnector, _map_schwab_asset_category
from financial_planner.connectors.simplefin import SimpleFinConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore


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
        session_factory=make_mcp_factory(session),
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
        "config": {"query_id": "999001", "base_url": "https://gdcdyn.interactivebrokers.com/Universal/servlet/FlexStatementService"},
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
                    "<Url>https://gdcdyn.interactivebrokers.com/Universal/servlet/FlexStatementService/GetStatement</Url>"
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
        assert request.url.host == "gdcdyn.interactivebrokers.com"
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

    # Narrowed <Url> statement host allowlist: reject localhost, evil subdomain, and query injection; allow api.ibkr.com
    for stmt_url, err_substr in [
        ("http://127.0.0.1:8080/GetStatement", "must use HTTPS"),
        ("https://127.0.0.1:8080/GetStatement", "not permitted"),
        ("https://evil.ibkr.com/GetStatement", "not permitted"),
        ("https://api.ibkr.com/GetStatement?x=1", "query parameters"),
    ]:
        def _bad_stmt_handler(request: httpx.Request, target: str = stmt_url) -> httpx.Response:
            assert request.url.host == "gdcdyn.interactivebrokers.com"
            return httpx.Response(
                200,
                text=f"<FlexStatementResponse><Status>Success</Status><ReferenceCode>REF777</ReferenceCode><Url>{target}</Url></FlexStatementResponse>",
            )

        bad_conn = IbkrFlexConnector(secrets, http_transport=httpx.MockTransport(_bad_stmt_handler), sleep_fn=no_sleep)
        bad_res = await bad_conn.sync(inst, repo)
        assert bad_res.status == "error" and err_substr in (bad_res.error or ""), (stmt_url, bad_res.error)

    def _allowed_api_ibkr_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/SendRequest"):
            return httpx.Response(
                200,
                text="<FlexStatementResponse><Status>Success</Status><ReferenceCode>REF778</ReferenceCode><Url>https://api.ibkr.com/GetStatement</Url></FlexStatementResponse>",
            )
        assert request.url.host == "api.ibkr.com"
        return httpx.Response(200, text=SAMPLE_IBKR_FLEX_XML)

    ok_redir_conn = IbkrFlexConnector(secrets, http_transport=httpx.MockTransport(_allowed_api_ibkr_handler), sleep_fn=no_sleep)
    ok_redir_res = await ok_redir_conn.sync(inst, repo)
    assert ok_redir_res.status == "ok"

    # backfill_history rejects unpinned base_url
    with pytest.raises(ValueError, match="not permitted"):
        await ok_redir_conn.backfill_history(
            {**inst, "config": {**inst["config"], "base_url": "https://attacker.example.invalid/flex"}},
            repo,
        )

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
    rh_res = await RobinhoodMcpConnector(secrets, session_factory=make_mcp_factory(rh_session)).sync(rh_inst, repo)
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
    rh_res2 = await RobinhoodMcpConnector(secrets, session_factory=make_mcp_factory(rh_session_after_sale)).sync(rh_inst, repo)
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
    ibkr_res = await IbkrMcpConnector(secrets, session_factory=make_mcp_factory(ibkr_session)).sync(ibkr_inst, repo)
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
        "config": {"api_base_url": "https://api.schwabapi.com"},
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
    schwab_holdings = repo.list_latest_holdings()
    assert len(schwab_holdings) == 1
    assert schwab_holdings[0]["normalized_ticker"] == "SCHG"
    assert schwab_holdings[0]["asset_category"] == "Growth"
    assert schwab_holdings[0]["raw_asset_class"] == "ETF"
    assert schwab_holdings[0]["source_category"] is None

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

    # Canonical well-known ticker mappings across all expanded categories
    assert infer_asset_category("SPY") == "S&P 500"
    assert infer_asset_category("VOO") == "S&P 500"
    assert infer_asset_category("IVV") == "S&P 500"
    assert infer_asset_category("SPYM") == "S&P 500"
    assert infer_asset_category("RSP") == "S&P 500"
    assert infer_asset_category("XLG") == "S&P 500"
    assert infer_asset_category("VFIAX") == "S&P 500"
    assert infer_asset_category("PREIX") == "S&P 500"
    assert infer_asset_category("PRUIX") == "S&P 500"

    assert infer_asset_category("VTI") == "US Equity"
    assert infer_asset_category("ITOT") == "US Equity"
    assert infer_asset_category("SCHB") == "US Equity"
    assert infer_asset_category("SCHD") == "US Equity"
    assert infer_asset_category("VYM") == "US Equity"
    assert infer_asset_category("VIG") == "US Equity"
    assert infer_asset_category("DIA") == "US Equity"
    assert infer_asset_category("VO") == "US Equity"
    assert infer_asset_category("IJH") == "US Equity"
    assert infer_asset_category("MDY") == "US Equity"
    assert infer_asset_category("VXF") == "US Equity"

    assert infer_asset_category("VUG") == "Growth"
    assert infer_asset_category("SCHG") == "Growth"
    assert infer_asset_category("SLYG") == "Growth"
    assert infer_asset_category("PRGFX") == "Growth"
    assert infer_asset_category("PRGIX") == "Growth"
    assert infer_asset_category("GVIP") == "Growth"

    assert infer_asset_category("VBR") == "Value"
    assert infer_asset_category("VLUE") == "Value"
    assert infer_asset_category("VALUE") == "Value"
    assert infer_asset_category("VTV") == "Value"

    assert infer_asset_category("VTWO") == "Small Cap"
    assert infer_asset_category("IWM") == "Small Cap"
    assert infer_asset_category("VB") == "Small Cap"

    assert infer_asset_category("QQQ") == "Tech"
    assert infer_asset_category("QQQM") == "Tech"
    assert infer_asset_category("VGT") == "Tech"
    assert infer_asset_category("XLK") == "Tech"

    assert infer_asset_category("XLE") == "Energy"
    assert infer_asset_category("VDE") == "Energy"

    assert infer_asset_category("BND") == "US Fixed Income"
    assert infer_asset_category("AGG") == "US Fixed Income"
    assert infer_asset_category("SHV") == "US Fixed Income"
    assert infer_asset_category("SGOV") == "US Fixed Income"
    assert infer_asset_category("SCYB") == "US Fixed Income"
    assert infer_asset_category("VBTLX") == "US Fixed Income"
    assert infer_asset_category("US_TREASURY") == "US Fixed Income"

    assert infer_asset_category("VGK") == "European Equity"
    assert infer_asset_category("IEUR") == "European Equity"
    assert infer_asset_category("EZU") == "European Equity"

    assert infer_asset_category("VEA") == "International Equity"
    assert infer_asset_category("VSS") == "International Equity"
    assert infer_asset_category("SPEM") == "International Equity"
    assert infer_asset_category("VTMGX") == "International Equity"
    assert infer_asset_category("PRLAX") == "International Equity"
    assert infer_asset_category("FPADX") == "International Equity"
    assert infer_asset_category("VXUS") == "International Equity"
    assert infer_asset_category("VT") == "International Equity"
    assert infer_asset_category("VWO") == "International Equity"

    assert infer_asset_category("VNQ") == "REIT"
    assert infer_asset_category("VNQI") == "REIT"
    assert infer_asset_category("VGSLX") == "REIT"
    assert infer_asset_category("VGSNX") == "REIT"
    assert infer_asset_category("SCHH") == "REIT"

    assert infer_asset_category("AOA") == "Multi-Asset"
    assert infer_asset_category("AOR") == "Multi-Asset"
    assert infer_asset_category("GDX") == "Multi-Asset"
    assert infer_asset_category("GLD") == "Multi-Asset"
    assert infer_asset_category("SLV") == "Multi-Asset"

    assert infer_asset_category("SWVXX") == "Cash"
    assert infer_asset_category("SPAXX") == "Cash"
    assert infer_asset_category("VMFXX") == "Cash"
    assert infer_asset_category("CASH:USD") == "Cash"

    # Zero overlapping tickers across categories & zero individual stocks in TICKER_ASSET_CATEGORIES
    all_listed = [t for tickers in _CATEGORY_TICKERS.values() for t in tickers]
    assert len(all_listed) == len(TICKER_ASSET_CATEGORIES)
    for single_stock in ("AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "BRK-B", "IBM", "PG"):
        assert single_stock not in TICKER_ASSET_CATEGORIES

    # Description keyword fallbacks for non-listed symbols (including Growth/Value before Small Cap)
    assert infer_asset_category("XBND", description="Demo Short Treasury Bond ETF") == "US Fixed Income"
    assert infer_asset_category("XREI", description="Demo Global Real Estate Index") == "REIT"
    assert infer_asset_category("XEUR", description="Demo MSCI Europe Leaders ETF") == "European Equity"
    assert infer_asset_category("XINT", description="Demo FTSE All Wo Ex-US Fund") == "International Equity"
    assert infer_asset_category("XNDX", description="Demo Nasdaq 100 Index Fund") == "Tech"
    assert infer_asset_category("XSEM", description="Demo Semiconductor ETF") == "Tech"
    assert infer_asset_category("XNRG", description="Demo Oil & Gas Energy ETF") == "Energy"
    assert infer_asset_category("XBAL", description="Demo Multi-Asset Balanced Fund") == "Multi-Asset"
    assert infer_asset_category("XGLD", raw_asset_class="ETF", description="DEMO GOLD UCITS ETF", currency="EUR") == "Multi-Asset"
    assert infer_asset_category("XETP2", raw_asset_class="STK", description="DEMO COMMODITY ETP") == "Multi-Asset"
    assert infer_asset_category("XSCG", description="Demo Small Cap Growth ETF") == "Growth"
    assert infer_asset_category("XSCV", description="Demo Small Cap Value ETF") == "Value"
    assert infer_asset_category("XSML", description="Demo Small Cap Blend ETF") == "Small Cap"
    assert infer_asset_category("XR2K", description="Demo Russell 2000 Index ETF") == "Small Cap"
    assert infer_asset_category("XSPX", description="Demo S&P 500 Index Trust") == "S&P 500"
    assert infer_asset_category("XTOT", description="Demo Total US Stock Market Fund") == "US Equity"
    assert infer_asset_category("XDIV", description="Demo High Dividend Equity ETF") == "US Equity"

    # Raw asset class & currency / individual stock fallbacks (US individual stocks default to US Equity)
    assert infer_asset_category("US912828", raw_asset_class="BOND") == "US Fixed Income"
    assert infer_asset_category("US912796", raw_asset_class="BILL") == "US Fixed Income"
    assert infer_asset_category("USD", raw_asset_class="CASH") == "Cash"
    assert infer_asset_category("EUR", raw_asset_class="CURRENCY") == "Cash"
    assert infer_asset_category("SWEEP1", raw_asset_class="Cash and Money Market") == "Cash"
    # Loop 1 Blocking #2: explicit CASH/CRYPTO classes & "MONEY FUND" descriptions never hijacked by Value/Treasury/Growth rules
    assert infer_asset_category("SWTXX", raw_asset_class="CASH", description="SCHWAB VALUE ADVANTAGE MONEY FUND") == "Cash"
    assert infer_asset_category("SNOXX", raw_asset_class="CASH_EQUIVALENT", description="SCHWAB TREASURY OBLIGATIONS MONEY FUND") == "Cash"
    assert infer_asset_category("SWTXX", description="SCHWAB VALUE ADVANTAGE MONEY FUND") == "Cash"
    assert infer_asset_category("SNOXX", description="SCHWAB TREASURY OBLIGATIONS MONEY FUND") == "Cash"
    assert infer_asset_category("ETH-USD", raw_asset_class="CRYPTOCURRENCY", description="ETHEREUM GROWTH TOKEN") == "Crypto"
    # Loop 1 Should-Fix #4: generic broker asset class strings in existing_category are re-inferred cleanly
    assert infer_asset_category("VOO", existing_category="Common Stock") == "S&P 500"
    assert infer_asset_category("AAPL", existing_category="Common Stock") == "US Equity"
    assert infer_asset_category("US912828", existing_category="Treasury") == "US Fixed Income"
    assert infer_asset_category("US912796", existing_category="Bill") == "US Fixed Income"
    assert infer_asset_category("US912999", existing_category="Debt") == "US Fixed Income"
    assert infer_asset_category("AAPL_OPT", existing_category="Derivative") == "Options"
    assert infer_asset_category("BTC-USD", existing_category="Cryptocurrency") == "Crypto"
    assert infer_asset_category("BTC-USD", existing_category="DIGITAL_ASSET") == "Crypto"
    assert infer_asset_category("BTC-USD", existing_category="digital asset") == "Crypto"
    assert infer_asset_category("BTC-USD", existing_category="crypto") == "Crypto"
    # Loop 1 Blocking #2: CASH/OPTIONS existing_category values normalize cleanly (never leak uppercase strings)
    assert infer_asset_category("SNVXX", existing_category="CASH") == "Cash"
    assert infer_asset_category("SNVXX", existing_category="cash") == "Cash"
    assert infer_asset_category("AAPL270115C250", existing_category="OPTIONS") == "Options"
    assert infer_asset_category("AAPL270115C250", existing_category="options") == "Options"
    # Loop 2 Should-Fix #2: multi-space generic asset classes collapse whitespace cleanly in infer & helper
    assert infer_asset_category("912828XY9", raw_asset_class="Fixed  Income") == "US Fixed Income"
    assert infer_asset_category("912828XY9", existing_category="Fixed  Income") == "US Fixed Income"
    assert infer_asset_category("SNVXX", raw_asset_class="Cash  and  Money  Market") == "Cash"
    assert infer_asset_category("SNVXX", existing_category="Cash  and  Money  Market") == "Cash"
    assert extract_generic_raw_asset_class("Fixed  Income") == "Fixed Income"
    assert extract_generic_raw_asset_class("  Cash  and   Money   Market ") == "Cash and Money Market"
    for non_generic in (None, "", "   ", "Uncategorized", "Emerging Markets", "__custom__", "Fixed\tIncome", "Fixed\nIncome"):
        assert extract_generic_raw_asset_class(non_generic) is None
    assert infer_asset_category("OPT:AAPL:2026-12-18:C:200", raw_asset_class="OPT") == "Options"
    # Loop 2 Blocking #1: synthetic/opaque tickers must NEVER default to US Equity on bare-ticker fallback
    assert infer_asset_category("PLAID_deadbeef", description="Opaque Private Note") == "Uncategorized"
    assert infer_asset_category("MANUAL:PRIVATE_NOTE", description="Private Hold") == "Uncategorized"
    assert infer_asset_category("TR-CUSTOM1", description="Custom Account Item") == "Uncategorized"
    assert infer_asset_category("TR-IBONDS", description="Treasury Ladder") == "US Fixed Income"
    assert infer_asset_category("PLAID_deadbeef", raw_asset_class="equity", description="Private Stock") == "US Equity"
    assert infer_asset_category("BRK B", raw_asset_class="STK", description="BERKSHIRE HATHAWAY CL B", currency="USD") == "US Equity"
    assert infer_asset_category("DEMOEU", raw_asset_class="STK", description="DEMO IBERIA SA", currency="EUR") == "European Equity"

    # PR #24 Comment #2: Foreign stock currency and exchange-suffix fallbacks (European vs other international vs USD)
    for eu_ccy in ("EUR", "GBP", "GBX", "CHF", "SEK", "NOK", "DKK", "PLN", "CZK", "HUF", "RON", "ISK"):
        assert infer_asset_category("EUROSTK", raw_asset_class="STK", description="DEMO CORP", currency=eu_ccy) == "European Equity"
    for eu_sym in ("BP.L", "NESN.SW", "VOLV.ST", "SAN.MC", "BME:SAN", "SAP.DE", "ASML.AS", "MC.PA", "ENI.MI", "EQNR.OL", "NOVO-B.CO", "NOKIA.HE"):
        assert infer_asset_category(eu_sym, raw_asset_class="STK", description="DEMO CORP", currency="USD") == "European Equity"
        assert infer_asset_category(eu_sym, description="DEMO CORP", currency="USD") == "European Equity"
    for intl_ccy in ("JPY", "CAD", "AUD", "NZD", "HKD", "SGD", "KRW", "BRL", "MXN"):
        assert infer_asset_category("INTLSTK", raw_asset_class="STK", description="DEMO CORP", currency=intl_ccy) == "International Equity"
    for intl_sym in ("RY.TO", "7203.T", "0700.HK", "BHP.AX", "AIR.NZ", "D05.SI", "005930.KS", "2330.TW", "VALE3.SA", "AMXB.MX", "RELIANCE.NS"):
        assert infer_asset_category(intl_sym, raw_asset_class="STK", description="DEMO CORP", currency="USD") == "International Equity"
        assert infer_asset_category(intl_sym, description="DEMO CORP", currency="USD") == "International Equity"
    # Unmapped foreign ETFs stay Uncategorized (fund guard runs before non-fund equity fallback)
    assert infer_asset_category("XUKETF.L", raw_asset_class="ETF", description="DEMO SPECIALTY ETF", currency="GBP") == "Uncategorized"
    assert infer_asset_category("XCAETF.TO", raw_asset_class="ETF", description="DEMO SPECIALTY ETF", currency="CAD") == "Uncategorized"
    # Blank/whitespace currency still falls back safely to USD -> US Equity
    assert infer_asset_category("AAPL", raw_asset_class="STK", currency="   ") == "US Equity"

    # Loop 1 & Loop 2 Should-Fix #1 & #4: US preferreds (1- and 2-letter series like BAC.PR.SS),
    # explicit US prefixes, & ambiguous .V/.T guards + Yahoo suffix preservation
    for us_pref_or_class in ("BAC.PR.L", "BAC.PR.SS", "BAC.PR", "WFC.PR.V", "BAC.PR.T", "MKC.V", "FOO.T", "NYSE:BAC.PR.L", "NYSE:BAC.PR.SS", "NYSE:MKC.V", "NASDAQ:FOO.V"):
        assert infer_asset_category(us_pref_or_class, raw_asset_class="STK", currency="USD") == "US Equity"
    assert infer_asset_category("FOO.V", raw_asset_class="STK", currency="CAD") == "International Equity"
    assert infer_asset_category("CVE:FOO.V", raw_asset_class="STK", currency="USD") == "International Equity"
    assert infer_asset_category("285A.T", raw_asset_class="STK", currency="USD") == "International Equity"
    assert infer_asset_category("CEZ.PR", raw_asset_class="STK", currency="CZK") == "European Equity"
    assert normalize_ticker_for_yahoo("VOLV.ST") == "VOLV.ST"
    assert normalize_ticker_for_yahoo("VOLV.B.ST") == "VOLV-B.ST"
    assert normalize_ticker_for_yahoo("RY.TO") == "RY.TO"
    assert normalize_ticker_for_yahoo("7203.T") == "7203.T"
    assert normalize_ticker_for_yahoo("285A.T") == "285A.T"
    assert normalize_ticker_for_yahoo("0700.HK") == "0700.HK"
    assert normalize_ticker_for_yahoo("005930.KS") == "005930.KS"
    assert normalize_ticker_for_yahoo("FOO.T") == "FOO-T"
    assert normalize_ticker_for_yahoo("BAC.PR.L") == "BAC-PR-L"
    assert normalize_ticker_for_yahoo("BAC.PR.SS") == "BAC-PR-SS"
    assert normalize_ticker_for_yahoo("BAC.PR") == "BAC.PR"
    assert normalize_ticker_for_yahoo("NYSE:BAC.PR") == "BAC-PR"
    assert normalize_ticker_for_yahoo("XNYS:BAC.PR") == "BAC-PR"
    assert normalize_ticker_for_yahoo("BAC.PR:xnys") == "BAC-PR"
    assert normalize_ticker_for_yahoo("WFC.PR.V") == "WFC-PR-V"
    assert normalize_ticker_for_yahoo("BAC.PR.T") == "BAC-PR-T"
    assert normalize_ticker_for_yahoo("NYSE:BAC.PR.L") == "BAC-PR-L"
    assert normalize_ticker_for_yahoo("NYSE:BAC.PR.SS") == "BAC-PR-SS"
    assert normalize_ticker_for_yahoo("NYSE:MKC.V") == "MKC-V"
    assert normalize_ticker_for_yahoo("BRK.B") == "BRK-B"
    # Combined ISO 10383 MIC + Yahoo suffix idempotency & equity classification parity
    assert normalize_ticker_for_yahoo("XNYS:BAC.PR.L") == "BAC-PR-L"
    assert normalize_ticker_for_yahoo("BAC.PR.L:xnys") == "BAC-PR-L"
    assert normalize_ticker_for_yahoo("XPAR:AI") == "AI.PA"
    assert normalize_ticker_for_yahoo("XMAD:SAN") == "SAN.MC"
    assert normalize_ticker_for_yahoo("SAP:xfra") == "SAP.F"
    assert normalize_ticker_for_yahoo("SAP.F") == "SAP.F"
    assert normalize_ticker_for_yahoo("BMW:xstu") == "BMW.SG"
    assert normalize_ticker_for_yahoo("BMW.SG") == "BMW.SG"
    assert normalize_ticker_for_yahoo("ALPHA:xath") == "ALPHA.AT"
    assert normalize_ticker_for_yahoo("ALPHA.AT") == "ALPHA.AT"
    assert normalize_ticker_for_yahoo("CEZ:xpra") == "CEZ.PR"
    assert normalize_ticker_for_yahoo("XPRA:CEZ") == "CEZ.PR"
    assert normalize_ticker_for_yahoo("CEZ.PR") == "CEZ.PR"
    # Strict idempotency over every MIC_SUFFIX_MAP and GOOGLE_EXCHANGE_SUFFIX_MAP output
    for code, expected_sfx in {**MIC_SUFFIX_MAP, **GOOGLE_EXCHANGE_SUFFIX_MAP}.items():
        base_sym = "7203" if expected_sfx == ".T" else "DEMO"
        once = normalize_ticker_for_yahoo(f"{base_sym}:{code.lower()}")
        assert once == f"{base_sym}{expected_sfx}", (code, once)
        assert normalize_ticker_for_yahoo(once) == once, (code, once)
    assert infer_asset_category("BATS:xlon", raw_asset_class="STK", currency="USD") == "European Equity"
    assert infer_asset_category("BATS:LON", raw_asset_class="STK", currency="USD") == "European Equity"
    assert infer_asset_category("LON:BATS", raw_asset_class="STK", currency="USD") == "European Equity"
    assert infer_asset_category("SAP:xfra", raw_asset_class="STK", currency="USD") == "European Equity"
    assert infer_asset_category("BMW:xstu", raw_asset_class="STK", currency="USD") == "European Equity"
    assert infer_asset_category("ALPHA:xath", raw_asset_class="STK", currency="USD") == "European Equity"
    assert infer_asset_category("CEZ:xpra", raw_asset_class="STK", currency="USD") == "European Equity"
    assert infer_asset_category("XNYS:MKC.V", raw_asset_class="STK", currency="USD") == "US Equity"
    assert infer_asset_category("MKC.V:xnys", raw_asset_class="STK", currency="USD") == "US Equity"
    assert infer_asset_category("ZPX:xnas", raw_asset_class="STK", currency="EUR") == "US Equity"
    assert infer_asset_category("NYSE:DEMO", raw_asset_class="STK", currency="EUR") == "US Equity"
    assert infer_asset_category("FOO:xtsx", raw_asset_class="STK", currency="USD") == "International Equity"

    # extract_explicit_source_category keeps explicit labels and drops generic/invalid placeholders
    assert extract_explicit_source_category("  Emerging   Markets ") == "Emerging Markets"
    assert extract_explicit_source_category("S&P 500") == "S&P 500"
    assert extract_explicit_source_category("Crypto - Core") == "Crypto - Core"
    for ignored in (
        None,
        "",
        "   ",
        "Uncategorized",
        "uncategorized",
        "Equity",
        "ETF",
        "STK",
        "Fixed Income",
        "Cash",
        "CASH",
        "Options",
        "OPTIONS",
        "Crypto",
        "Cryptocurrency",
        "Cash and Money Market",
        "__custom__",
        "__auto__",
        "Bad\nLabel",
        "A" * 81,
    ):
        assert extract_explicit_source_category(ignored) is None

    # Single-stock corporate names containing broad fund words must stay US Equity under STK/omitted class
    assert infer_asset_category("IBM", raw_asset_class="STK", description="INTERNATIONAL BUSINESS MACHINES") == "US Equity"
    assert infer_asset_category("IBM", description="INTERNATIONAL BUSINESS MACHINES") == "US Equity"
    assert infer_asset_category("PG", raw_asset_class="STK", description="PROCTER & GAMBLE CO") == "US Equity"
    assert infer_asset_category("AAPL", raw_asset_class="STK", description="APPLE INC") == "US Equity"
    assert infer_asset_category("NTRS", raw_asset_class="STK", description="NORTHERN TRUST CORP") == "US Equity"
    assert infer_asset_category("EQR", raw_asset_class="STK", description="EQUITY RESIDENTIAL") == "US Equity"
    assert infer_asset_category("BLK", raw_asset_class="STK", description="BLACKROCK INC") == "US Equity"
    assert infer_asset_category("STT", raw_asset_class="STK", description="STATE STREET CORP") == "US Equity"
    assert infer_asset_category("SPGI", raw_asset_class="STK", description="S&P GLOBAL INC") == "US Equity"
    assert infer_asset_category("SCHW", raw_asset_class="STK", description="CHARLES SCHWAB CORP") == "US Equity"
    assert infer_asset_category("MAR", raw_asset_class="STK", description="MARRIOTT INTERNATIONAL INC") == "US Equity"
    assert infer_asset_category("NDAQ", raw_asset_class="STK", description="NASDAQ INC") == "US Equity"
    assert infer_asset_category("EWCZ", raw_asset_class="STK", description="EUROPEAN WAX CENTER INC") == "US Equity"
    assert infer_asset_category("DUK", raw_asset_class="STK", description="DUKE ENERGY CORP") == "US Equity"
    assert infer_asset_category("MU", raw_asset_class="STK", description="MICRON TECHNOLOGY INC") == "US Equity"
    assert infer_asset_category("GOLD", raw_asset_class="STK", description="BARRICK GOLD CORP") == "US Equity"
    # Nasdaq/Robinhood-style "Common/Ordinary/American Depositary Shares" names are not fund context
    assert (
        infer_asset_category("GOLD", raw_asset_class="STK", description="Barrick Gold Corporation Common Shares")
        == "US Equity"
    )
    assert (
        infer_asset_category("PAAS", raw_asset_class="STK", description="Pan American Silver Corp. Common Shares")
        == "US Equity"
    )
    assert (
        infer_asset_category(
            "TSM",
            raw_asset_class="STK",
            description="Taiwan Semiconductor Manufacturing Company Ltd. American Depositary Shares",
        )
        == "US Equity"
    )
    assert (
        infer_asset_category("TRP", raw_asset_class="STK", description="TC Energy Corporation Common Shares")
        == "US Equity"
    )
    assert infer_asset_category("IGT", description="International Game Technology PLC Ordinary Shares") == "US Equity"
    # Explicit ETF/FUND raw_asset_class still resolves broad keywords without needing "ETF" in description
    assert infer_asset_category("XINT2", raw_asset_class="ETF", description="DEMO INTERNATIONAL") == "International Equity"

    # Unmapped ETFs / mutual funds / CEFs / index funds / ETPs must fall back to Uncategorized (never US Equity),
    # even when a broker reports raw_asset_class="STK" or omits raw_asset_class.
    assert infer_asset_category("ARKK", raw_asset_class="ETF", description="ARK INNOVATION ETF") == "Uncategorized"
    assert infer_asset_category("ARKK", raw_asset_class="STK", description="ARK INNOVATION ETF") == "Uncategorized"
    assert infer_asset_category("ARKK", description="ARK INNOVATION ETF") == "Uncategorized"
    assert infer_asset_category("ARKK", raw_asset_class="STK", existing_category="ETF") == "Uncategorized"
    assert infer_asset_category("IBIT", raw_asset_class="STK", description="ISHARES BITCOIN TRUST") == "Uncategorized"
    assert infer_asset_category("XCEF", raw_asset_class="STK", description="DEMO CLOSED-END FUND") == "Uncategorized"
    assert infer_asset_category("XUIT", raw_asset_class="STK", description="DEMO UNIT TRUST") == "Uncategorized"
    assert infer_asset_category("XINV", raw_asset_class="STK", description="DEMO INVESTMENT TRUST") == "Uncategorized"
    assert infer_asset_category("XETP3", raw_asset_class="ETP", description="DEMO INTERNATIONAL") == "International Equity"
    assert infer_asset_category("XETP4", raw_asset_class="STK", description="DEMO INTERNATIONAL ETP") == "International Equity"
    assert infer_asset_category("XETP5", raw_asset_class="STK", description="DEMO INTERNATIONAL ETPS") == "International Equity"
    assert infer_asset_category("XETP6", raw_asset_class="STK", description="DEMO EUROPEAN EXCHANGE-TRADED PRODUCT") == "European Equity"
    assert infer_asset_category("VOO", existing_category="ETP") == "S&P 500"
    assert infer_asset_category("XETN2", raw_asset_class="STK", existing_category="ETN") == "Uncategorized"
    assert infer_asset_category("XCEF2", raw_asset_class="STK", existing_category="CLOSED-END FUND") == "Uncategorized"
    assert infer_asset_category("VOO", existing_category="CLOSED-END FUND") == "S&P 500"
    assert infer_asset_category("XUCIT", raw_asset_class="ETF", description="DEMO INNOVATION UCITS ETF", currency="EUR") == "Uncategorized"
    assert infer_asset_category("XIDX", raw_asset_class="STK", description="DEMO EXTENDED INDEX FUND") == "Uncategorized"
    assert infer_asset_category("XMF", raw_asset_class="STK", description="DEMO SPECIAL MUTUAL FUND") == "Uncategorized"
    assert infer_asset_category("XETN", raw_asset_class="STK", description="DEMO VOLATILITY ETN") == "Uncategorized"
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


def test_canonicalize_and_validate_investment_category_labels() -> None:
    assert "US Equity" in STANDARD_INVESTMENT_CATEGORIES
    assert "Small Cap" in STANDARD_INVESTMENT_CATEGORIES
    assert "Multi-Asset" in STANDARD_INVESTMENT_CATEGORIES

    assert canonicalize_investment_category("  us   fixed   income  ") == "US Fixed Income"
    assert canonicalize_investment_category("international equity") == "International Equity"
    assert canonicalize_investment_category("multi-asset") == "Multi-Asset"
    assert canonicalize_investment_category("Custom Core") == "Custom Core"
    # known_categories takes precedence over STANDARD_INVESTMENT_CATEGORIES
    assert canonicalize_investment_category("US Fixed Income", known_categories=("US fixed income",)) == "US fixed income"

    assert validate_investment_category_label("  tech  ") == "Tech"
    assert validate_investment_category_label("  Core   Sleeve ") == "Core Sleeve"
    assert validate_investment_category_label("uncategorized", allow_uncategorized=True) == "Uncategorized"

    for bad in ("", "   ", "A" * 81, "Bad\nCat", "Bad\tCat", "__custom__", "__auto__", "Uncategorized", "uncategorized"):
        with pytest.raises(ValueError):
            validate_investment_category_label(bad)
    with pytest.raises(ValueError):
        validate_investment_category_label(123)  # type: ignore[arg-type]


async def test_schwab_plaid_and_simplefin_multi_asset_classification(tmp_path: Path) -> None:
    # 1. Schwab helper delegates cleanly without hardcoded "S&P 500"
    assert _map_schwab_asset_category("ETF", ticker="SCHG", description="Schwab Growth") == "Growth"
    assert _map_schwab_asset_category("ETF", ticker="QQQ", description="Invesco QQQ Trust") == "Tech"
    assert _map_schwab_asset_category("ETF", ticker="VBR", description="Vanguard Small-Cap Value") == "Value"
    assert _map_schwab_asset_category("ETF", ticker="ARKK", description="ARK Innovation ETF") == "Uncategorized"
    assert _map_schwab_asset_category("EQUITY", ticker="PG", description="PROCTER & GAMBLE CO") == "US Equity"
    assert _map_schwab_asset_category("FIXED_INCOME", ticker="912828XY9") == "US Fixed Income"
    assert _map_schwab_asset_category("CASH_EQUIVALENT", ticker="SWVXX") == "Cash"
    assert _map_schwab_asset_category("OPTION", ticker="AAPL 261218C200") == "Options"

    # 2. Plaid investments sync classifies holdings via infer_asset_category
    plaid_repo = LedgerRepository(tmp_path / "plaid_cats.db")
    plaid_secrets = MemorySecretStore()
    plaid_secrets.set_secret("plaid", "client_id", "plaid_cid_12345")
    plaid_secrets.set_secret("plaid", "secret", "plaid_sec_12345")
    plaid_secrets.set_secret("plaid_inv", "access_token", "access-sandbox-demo-12345")
    plaid_inst = {
        "id": "plaid_inv",
        "name": "Demo Plaid Broker",
        "connector_type": "plaid",
        "country_group": "US",
        "config_json": {"environment": "sandbox"},
    }
    plaid_repo.upsert_institution(plaid_inst)
    saved_plaid_inst = plaid_repo.get_institution("plaid_inv")
    assert saved_plaid_inst is not None

    def plaid_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/accounts/get":
            return httpx.Response(
                200,
                json={
                    "accounts": [
                        {
                            "account_id": "acc_inv_1",
                            "name": "Brokerage",
                            "type": "investment",
                            "subtype": "brokerage",
                            "balances": {"current": 15000.0, "iso_currency_code": "USD"},
                        }
                    ]
                },
            )
        if req.url.path == "/transactions/sync":
            return httpx.Response(200, json={"added": [], "modified": [], "removed": [], "next_cursor": "c1", "has_more": False})
        if req.url.path == "/investments/holdings/get":
            return httpx.Response(
                200,
                json={
                    "securities": [
                        {"security_id": "s1", "ticker_symbol": "QQQ", "name": "Invesco QQQ Trust", "type": "etf"},
                        {"security_id": "s2", "ticker_symbol": "BND", "name": "Vanguard Total Bond", "type": "fixed income"},
                        {"security_id": "s3", "ticker_symbol": "PG", "name": "Procter & Gamble", "type": "equity"},
                        {"security_id": "s4", "ticker_symbol": "ARKK", "name": "ARK Innovation ETF", "type": "etf"},
                        {"security_id": "s5", "ticker_symbol": None, "name": "Opaque Private Note", "type": None},
                    ],
                    "holdings": [
                        {"account_id": "acc_inv_1", "security_id": "s1", "quantity": 10, "institution_price": 500, "institution_value": 5000},
                        {"account_id": "acc_inv_1", "security_id": "s2", "quantity": 50, "institution_price": 75, "institution_value": 3750},
                        {"account_id": "acc_inv_1", "security_id": "s3", "quantity": 20, "institution_price": 170, "institution_value": 3400},
                        {"account_id": "acc_inv_1", "security_id": "s4", "quantity": 10, "institution_price": 60, "institution_value": 600},
                        {"account_id": "acc_inv_1", "security_id": "s5", "quantity": 1, "institution_price": 1000, "institution_value": 1000},
                    ],
                },
            )
        return httpx.Response(404)

    p_res = await PlaidConnector(plaid_secrets, http_transport=httpx.MockTransport(plaid_handler)).sync(saved_plaid_inst, plaid_repo)
    assert p_res.status == "ok", p_res.error
    p_rows = {h["normalized_ticker"]: h for h in plaid_repo.list_latest_holdings()}
    p_by_t = {k: v["asset_category"] for k, v in p_rows.items()}
    assert p_by_t["QQQ"] == "Tech"
    assert p_by_t["BND"] == "US Fixed Income"
    assert p_by_t["PG"] == "US Equity"
    assert p_by_t["ARKK"] == "Uncategorized"
    assert p_rows["QQQ"]["raw_asset_class"] == "ETF"
    assert p_rows["BND"]["raw_asset_class"] == "FIXED INCOME"
    assert p_rows["PG"]["raw_asset_class"] == "EQUITY"
    assert p_rows["ARKK"]["raw_asset_class"] == "ETF"
    opaque_cat = next(v for k, v in p_by_t.items() if k.startswith("PLAID_"))
    assert opaque_cat == "Uncategorized"

    # 3. SimpleFIN sync classifies holdings via infer_asset_category and persists raw_asset_class
    sf_repo = LedgerRepository(tmp_path / "sf_cats.db")
    sf_secrets = MemorySecretStore()
    sf_secrets.set_secret("sf_inv", "access_url", "https://user:pass@bridge.example.invalid/simplefin")
    sf_inst = {
        "id": "sf_inv",
        "name": "Demo SimpleFIN Broker",
        "connector_type": "simplefin",
        "country_group": "US",
        "config": {},
    }
    sf_repo.upsert_institution(sf_inst)

    def sf_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/accounts"):
            return httpx.Response(
                200,
                json={
                    "errors": [],
                    "accounts": [
                        {
                            "id": "sf_acct_1",
                            "name": "Demo Brokerage",
                            "currency": "USD",
                            "balance": "1000.00",
                            "balance-date": 1796000000,
                            "holdings": [
                                {"symbol": "VOO", "description": "Vanguard S&P 500 ETF", "shares": "10", "market_value": "5500.00", "asset_class": "etf"},
                                {"symbol": "VLUE", "description": "iShares MSCI USA Value Factor ETF", "shares": "20", "market_value": "2200.00"},
                                {"symbol": "XLE", "description": "Energy Select Sector SPDR", "shares": "15", "market_value": "1350.00"},
                                {"symbol": "912828XY9", "description": "DEMO NOTE 2029", "shares": "10", "market_value": "1000.00", "type": "bond"},
                            ],
                            "transactions": [],
                        }
                    ],
                },
            )
        return httpx.Response(404)

    sf_res = await SimpleFinConnector(sf_secrets, http_transport=httpx.MockTransport(sf_handler)).sync(sf_inst, sf_repo)
    assert sf_res.status == "ok"
    sf_rows = {h["normalized_ticker"]: h for h in sf_repo.list_latest_holdings()}
    assert {k: v["asset_category"] for k, v in sf_rows.items()} == {
        "VOO": "S&P 500",
        "VLUE": "Value",
        "XLE": "Energy",
        "912828XY9": "US Fixed Income",
    }
    assert sf_rows["VOO"]["raw_asset_class"] == "ETF"
    assert sf_rows["912828XY9"]["raw_asset_class"] == "BOND"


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
    assert by_norm["QQQ"]["asset_category"] == "Tech"
    assert by_norm["VOO"]["asset_category"] == "S&P 500"
    assert by_norm["BRK-B"]["asset_category"] == "US Equity"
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
                {"accountId": "U777", "symbol": "VEA", "asset_class": "STK", "position": 100, "mktPrice": 50.0, "mktValue": 5000.0},
                {"accountId": "U777", "symbol": "BRK B", "asset_class": "STK", "description": "BERKSHIRE HATHAWAY CL B", "position": 2, "mktPrice": 460.0, "mktValue": 920.0},
                {"accountId": "U777", "symbol": "EMX", "asset_category": "Emerging Markets", "position": 10, "mktPrice": 40.0, "mktValue": 400.0},
                {"accountId": "U777", "symbol": "BP.L", "asset_class": "STK", "currency": "GBP", "position": 50, "mktPrice": 4.5, "mktValue": 225.0},
                {"accountId": "U777", "symbol": "SNVXX", "asset_category": "CASH", "position": 100, "mktPrice": 1.0, "mktValue": 100.0},
                {"accountId": "U777", "symbol": "912828XY9", "asset_category": "Fixed  Income", "position": 10, "mktPrice": 100.0, "mktValue": 1000.0},
                {"accountId": "U777", "symbol": "MSFT", "asset_category": "__custom__", "position": 1, "mktPrice": 420.0, "mktValue": 420.0},
            ],
        },
    )
    res = await IbkrMcpConnector(secrets, session_factory=make_mcp_factory(mcp_session)).sync(inst, repo)
    assert res.status == "ok"
    saved_acct = repo.list_accounts()[0]
    assert saved_acct["account_type"] == "roth_ira"
    assert saved_acct["tax_bucket"] == "tax_free"
    saved_holdings = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert saved_holdings["VEA"]["asset_category"] == "International Equity"
    assert saved_holdings["VEA"]["raw_asset_class"] == "STK"
    assert saved_holdings["BRK-B"]["asset_category"] == "US Equity"
    assert saved_holdings["EMX"]["asset_category"] == "Emerging Markets"
    assert saved_holdings["EMX"]["source_category"] == "Emerging Markets"
    assert saved_holdings["BP.L"]["asset_category"] == "European Equity"
    assert saved_holdings["BP.L"]["raw_asset_class"] == "STK"
    assert saved_holdings["SNVXX"]["asset_category"] == "Cash"
    assert saved_holdings["SNVXX"]["raw_asset_class"] == "CASH"
    assert saved_holdings["SNVXX"]["source_category"] is None
    assert saved_holdings["912828XY9"]["asset_category"] == "US Fixed Income"
    assert saved_holdings["912828XY9"]["raw_asset_class"] == "FIXED INCOME"
    assert saved_holdings["912828XY9"]["source_category"] is None
    assert saved_holdings["MSFT"]["asset_category"] == "US Equity"
    assert saved_holdings["MSFT"]["raw_asset_class"] is None
    assert saved_holdings["MSFT"]["source_category"] is None


async def test_prague_xpra_idempotency_across_market_data_and_ticker_category_overrides(
    tmp_path: Path,
) -> None:
    """CEZ:xpra -> CEZ.PR stays idempotent across MarketDataConnector.sync and ticker_categories CRUD."""
    repo = LedgerRepository(tmp_path / "xpra.db")
    repo.upsert_fx_rate("2026-12-06", "EUR", "USD", 1.10, "test")
    repo.upsert_fx_rate("2026-12-06", "CZK", "USD", 0.043, "test")
    repo.upsert_institution(
        {"id": "demo_eu", "name": "Demo EU Broker", "connector_type": "browser_fallback", "country_group": "EU"}
    )
    repo.upsert_account(
        {
            "id": "demo_eu_tax",
            "institution_id": "demo_eu",
            "name": "Demo EU Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "CZK",
            "balance_local": 0.0,
        }
    )
    norm_cez = normalize_ticker_for_yahoo("CEZ:xpra")
    assert norm_cez == "CEZ.PR"
    repo.upsert_holding(
        {
            "account_id": "demo_eu_tax",
            "as_of_date": "2026-12-05",
            "ticker": "CEZ:xpra",
            "normalized_ticker": norm_cez,
            "name": "DEMO PRAGUE UTILITY AS",
            "asset_category": infer_asset_category("CEZ:xpra", raw_asset_class="STK", currency="CZK"),
            "raw_asset_class": "STK",
            "source_category": None,
            "currency": "CZK",
            "quantity": 10.0,
            "cost_basis_local": 8500.0,
            "market_price_local": 900.0,
            "market_value_local": 9000.0,
            "market_value_usd": 387.0,
            "market_value_eur": 351.82,
            "source": "csv_statement",
        }
    )
    # Option contracts overridden to a custom category ("Hedging") — across OPT, Plaid DERIVATIVE,
    # and legacy pre-v5 OPT: rows with raw_asset_class=None — must still skip Yahoo quoting
    # and carry forward contract market_value_local rather than quantity * per-share price.
    repo.set_ticker_category("DEMOOPT2612C100", "Hedging")
    repo.set_ticker_category("PLAIDOPT2612P50", "Hedging")
    repo.set_ticker_category("OPT:AAPL:2026-12-18:C:250", "Hedging")
    for opt_row in (
        {
            "account_id": "demo_eu_tax",
            "as_of_date": "2026-12-05",
            "ticker": "DEMOOPT2612C100",
            "normalized_ticker": "DEMOOPT2612C100",
            "name": "DEMO CALL OPTION",
            "asset_category": "Options",
            "raw_asset_class": "OPT",
            "source_category": None,
            "currency": "CZK",
            "quantity": 2.0,
            "cost_basis_local": 800.0,
            "market_price_local": 5.0,
            "market_value_local": 1000.0,
            "market_value_usd": 43.0,
            "market_value_eur": 39.09,
            "source": "csv_statement",
        },
        {
            "account_id": "demo_eu_tax",
            "as_of_date": "2026-12-05",
            "ticker": "PLAIDOPT2612P50",
            "normalized_ticker": "PLAIDOPT2612P50",
            "name": "DEMO PLAID DERIVATIVE",
            "asset_category": "Options",
            "raw_asset_class": "DERIVATIVE",
            "source_category": None,
            "currency": "CZK",
            "quantity": 3.0,
            "cost_basis_local": 1200.0,
            "market_price_local": 4.0,
            "market_value_local": 1500.0,
            "market_value_usd": 64.5,
            "market_value_eur": 58.64,
            "source": "plaid",
        },
        {
            "account_id": "demo_eu_tax",
            "as_of_date": "2026-12-05",
            "ticker": "OPT:AAPL:2026-12-18:C:250",
            "normalized_ticker": "OPT:AAPL:2026-12-18:C:250",
            "name": "DEMO LEGACY OPT PREFIX",
            "asset_category": "Options",
            "raw_asset_class": None,
            "source_category": None,
            "currency": "CZK",
            "quantity": 4.0,
            "cost_basis_local": 1600.0,
            "market_price_local": 5.0,
            "market_value_local": 2000.0,
            "market_value_usd": 86.0,
            "market_value_eur": 78.18,
            "source": "robinhood_mcp",
        },
    ):
        repo.upsert_holding(opt_row)

    queried_symbols: list[str] = []

    def fake_fetcher(sym: str) -> float | None:
        queried_symbols.append(sym)
        if sym == "EURUSD=X":
            return 1.10
        if sym == "CZKUSD=X":
            return 0.043
        if sym == "CEZ.PR":
            return 950.0
        return None

    md = MarketDataConnector(benchmarks=[], price_fetcher=fake_fetcher)
    await md.sync({"id": "market_data_global", "connector_type": "market_data"}, repo, force=True)
    assert "CEZ.PR" in queried_symbols
    assert "CEZ-PR" not in queried_symbols
    assert "DEMOOPT2612C100" not in queried_symbols
    assert "PLAIDOPT2612P50" not in queried_symbols
    assert "OPT:AAPL:2026-12-18:C:250" not in queried_symbols
    latest_by_t = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    latest = latest_by_t["CEZ.PR"]
    assert latest["market_price_local"] == 950.0
    assert latest["market_value_local"] == 9500.0
    assert latest["asset_category"] == "European Equity"
    assert latest_by_t["DEMOOPT2612C100"]["asset_category"] == "Hedging"
    assert latest_by_t["DEMOOPT2612C100"]["market_value_local"] == 1000.0
    assert latest_by_t["PLAIDOPT2612P50"]["asset_category"] == "Hedging"
    assert latest_by_t["PLAIDOPT2612P50"]["market_value_local"] == 1500.0
    assert latest_by_t["OPT:AAPL:2026-12-18:C:250"]["asset_category"] == "Hedging"
    assert latest_by_t["OPT:AAPL:2026-12-18:C:250"]["market_value_local"] == 2000.0

    # Setting override via CEZ:xpra and updating via CEZ.PR must hit the same key & holding without splitting
    res_set = repo.set_ticker_category("CEZ:xpra", "Core EU")
    assert res_set["normalized_ticker"] == "CEZ.PR"
    assert res_set["holdings_updated"] == 1
    res_upd = repo.set_ticker_category("CEZ.PR", "Utilities EU")
    assert res_upd["normalized_ticker"] == "CEZ.PR"
    assert res_upd["holdings_updated"] == 1
    assert sorted(row["normalized_ticker"] for row in repo.list_ticker_categories()) == [
        "CEZ.PR",
        "DEMOOPT2612C100",
        "OPT:AAPL:2026-12-18:C:250",
        "PLAIDOPT2612P50",
    ]

    # Reset-to-Auto via CEZ:xpra must find the holding and restore European Equity (CZK + STK)
    res_del = repo.delete_ticker_category("CEZ:xpra", reclassify=True)
    assert res_del["deleted"] is True
    assert res_del["normalized_ticker"] == "CEZ.PR"
    assert res_del["new_category"] == "European Equity"
    assert res_del["holdings_updated"] == 1
    after_del = next(h for h in repo.list_latest_holdings() if h["normalized_ticker"] == "CEZ.PR")
    assert after_del["asset_category"] == "European Equity"
