"""Shared read-only broker MCP connector and broker snapshot module (Phase 4a refactor).

Pins the class-level contract `IbkrMcpConnector` / `SchwabMcpConnector` declare on
`ReadOnlyBrokerMcpConnector` (endpoints, tool preference order, user-facing messages, source tag),
and that `ibkr`, `schwab` and `robinhood` share one `broker_snapshot` implementation instead of
importing private helpers from `ibkr.py`.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from factories import FakeMcpSession

from financial_planner.connectors import broker_snapshot, ibkr, robinhood, schwab
from financial_planner.connectors.broker_mcp import ReadOnlyBrokerMcpConnector
from financial_planner.connectors.ibkr import IBKR_MCP_DEFAULT_URL, IbkrMcpConnector
from financial_planner.connectors.schwab import SchwabMcpConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.secrets import MemorySecretStore

SCHWAB_PILOT_URL = "https://schwab-mcp.example.test/mcp"


def _recording_factory(session: FakeMcpSession, urls: list[str]) -> Any:
    @asynccontextmanager
    async def _factory(url: str, headers: dict[str, str]) -> AsyncIterator[FakeMcpSession]:
        del headers
        urls.append(url)
        yield session

    return _factory


def _store_token(secrets: MemorySecretStore, inst_id: str) -> None:
    secrets.set_secret(inst_id, "oauth_token_json", json.dumps({"access_token": "synthetic-token"}))


def _inst(inst_id: str, connector_type: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": inst_id,
        "name": f"Synthetic {connector_type}",
        "connector_type": connector_type,
        "country_group": "US",
        "config": config or {},
    }


def test_broker_modules_share_one_snapshot_implementation() -> None:
    assert ibkr._persist_broker_snapshot is broker_snapshot.persist_broker_snapshot
    assert schwab._persist_broker_snapshot is broker_snapshot.persist_broker_snapshot
    assert robinhood._persist_broker_snapshot is broker_snapshot.persist_broker_snapshot
    assert ibkr._extract_list is broker_snapshot.extract_list
    assert robinhood._extract_list is broker_snapshot.extract_list


def test_extract_list_keeps_only_dict_rows_from_first_matching_key() -> None:
    rows = [{"a": 1}, "skip", 3, {"b": 2}]
    assert broker_snapshot.extract_list(rows) == [{"a": 1}, {"b": 2}]
    assert broker_snapshot.extract_list({"missing": rows, "data": [{"c": 3}, None]}, "accounts", "data") == [{"c": 3}]
    assert broker_snapshot.extract_list({"accounts": "not-a-list"}, "accounts") == []
    assert broker_snapshot.extract_list(None, "accounts") == []


def test_broker_mcp_connectors_declare_their_contract() -> None:
    assert issubclass(IbkrMcpConnector, ReadOnlyBrokerMcpConnector)
    assert issubclass(SchwabMcpConnector, ReadOnlyBrokerMcpConnector)
    assert IbkrMcpConnector.connector_type == "ibkr_mcp"
    assert SchwabMcpConnector.connector_type == "schwab_mcp"
    assert IbkrMcpConnector.allowed_tools is ibkr.IBKR_READONLY_ALLOWLIST
    assert SchwabMcpConnector.allowed_tools is schwab.SCHWAB_READONLY_ALLOWLIST
    assert IbkrMcpConnector.default_mcp_url == IBKR_MCP_DEFAULT_URL
    assert SchwabMcpConnector.default_mcp_url is None
    # Every candidate tool must be inside the read-only allowlist.
    for cls in (IbkrMcpConnector, SchwabMcpConnector):
        for candidates in (cls.account_tools, cls.position_tools, cls.balance_tools, cls.transaction_tools):
            assert set(candidates) <= cls.allowed_tools


async def test_health_messages_for_each_broker() -> None:
    secrets = MemorySecretStore()
    ibkr_conn = IbkrMcpConnector(secrets)
    schwab_conn = SchwabMcpConnector(secrets)

    ibkr_missing = await ibkr_conn.check_health(_inst("ibkr1", "ibkr_mcp"))
    assert (ibkr_missing.ok, ibkr_missing.has_credentials) == (False, False)
    assert ibkr_missing.message == "Store OAuth token JSON in OS Keyring."

    _store_token(secrets, "ibkr1")
    ibkr_ready = await ibkr_conn.check_health(_inst("ibkr1", "ibkr_mcp"))
    assert (ibkr_ready.ok, ibkr_ready.has_credentials) == (True, True)
    assert ibkr_ready.message == "IBKR Official MCP ready (strict read-only allowlist)."

    # Schwab needs both a token and the pilot endpoint.
    _store_token(secrets, "sw1")
    sw_no_url = await schwab_conn.check_health(_inst("sw1", "schwab_mcp"))
    assert (sw_no_url.ok, sw_no_url.has_credentials) == (False, True)
    assert sw_no_url.message.startswith("Configure config.mcp_url (Schwab MCP pilot endpoint)")
    sw_ready = await schwab_conn.check_health(_inst("sw1", "schwab_mcp", {"mcp_url": SCHWAB_PILOT_URL}))
    assert (sw_ready.ok, sw_ready.has_credentials) == (True, True)
    assert sw_ready.message == "Schwab Official MCP ready (strict read-only allowlist)."


async def test_sync_without_token_or_endpoint_needs_consent(tmp_path: Any) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    secrets = MemorySecretStore()

    ibkr_res = await IbkrMcpConnector(secrets).sync(_inst("ibkr1", "ibkr_mcp"), repo)
    assert ibkr_res.status == "needs_consent"
    assert ibkr_res.warnings == [IbkrMcpConnector.needs_consent_warning]

    _store_token(secrets, "sw1")
    sw_res = await SchwabMcpConnector(secrets).sync(_inst("sw1", "schwab_mcp"), repo)
    assert sw_res.status == "needs_consent"
    assert sw_res.warnings == [SchwabMcpConnector.needs_consent_warning]
    assert "schwab_api" in sw_res.warnings[0]


@pytest.mark.parametrize(
    ("cls", "config", "expected_url"),
    [
        (IbkrMcpConnector, {}, IBKR_MCP_DEFAULT_URL),
        (IbkrMcpConnector, {"mcp_url": SCHWAB_PILOT_URL}, SCHWAB_PILOT_URL),
        (SchwabMcpConnector, {"mcp_url": SCHWAB_PILOT_URL}, SCHWAB_PILOT_URL),
    ],
)
async def test_sync_uses_configured_or_default_endpoint_and_tags_source(
    tmp_path: Any, cls: type[ReadOnlyBrokerMcpConnector], config: dict[str, Any], expected_url: str
) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    secrets = MemorySecretStore()
    inst = _inst("broker1", cls.connector_type, config)
    repo.upsert_institution(inst)
    _store_token(secrets, "broker1")
    session = FakeMcpSession(
        tools=["get_accounts", "get_positions"],
        responses={
            "get_accounts": [{"accountId": "A1", "alias": "Synthetic Brokerage", "cash": 100.0}],
            "get_positions": [{"accountId": "A1", "symbol": "VTI", "position": 2, "mktPrice": 50.0, "mktValue": 100.0}],
        },
    )
    urls: list[str] = []

    res = await cls(secrets, session_factory=_recording_factory(session, urls)).sync(inst, repo)

    assert res.status == "ok"
    assert urls == [expected_url]
    holdings = [h for h in repo.list_latest_holdings() if h["institution_id"] == "broker1"]
    assert [(h["normalized_ticker"], h["source"]) for h in holdings] == [("VTI", cls.connector_type)]


async def test_ibkr_prefers_portfolio_tools_over_generic_names(tmp_path: Any) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    secrets = MemorySecretStore()
    inst = _inst("ibkr1", "ibkr_mcp")
    repo.upsert_institution(inst)
    _store_token(secrets, "ibkr1")
    session = FakeMcpSession(
        tools=["get_accounts", "get_portfolio_accounts", "get_positions", "get_portfolio_positions", "get_ledger"],
        responses={"get_portfolio_accounts": [{"accountId": "U1", "alias": "Synthetic", "cash": 0.0}]},
    )

    res = await IbkrMcpConnector(secrets, session_factory=_recording_factory(session, [])).sync(inst, repo)

    assert res.status == "ok"
    assert [name for name, _ in session.calls] == ["get_portfolio_accounts", "get_portfolio_positions", "get_ledger"]


async def test_sync_errors_are_redacted_not_raised(tmp_path: Any) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    secrets = MemorySecretStore()
    inst = _inst("ibkr1", "ibkr_mcp")
    _store_token(secrets, "ibkr1")

    def _boom(name: str, args: dict[str, Any]) -> Any:
        raise RuntimeError("upstream failed")

    session = FakeMcpSession(tools=["get_accounts"], handler=_boom)
    res = await IbkrMcpConnector(secrets, session_factory=_recording_factory(session, [])).sync(inst, repo)

    assert res.status == "error"
    assert res.error is not None and "upstream failed" in res.error
