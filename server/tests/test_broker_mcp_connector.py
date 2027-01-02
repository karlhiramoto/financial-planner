"""Shared read-only broker MCP connector and broker snapshot module (Phase 4a refactor).

Pins the class-level and runtime contract `IbkrMcpConnector` / `SchwabMcpConnector` declare on
`ReadOnlyBrokerMcpConnector` (allowlisted strictly read-only tools, tool preference order,
default vs. configured/whitespace endpoints, `broker_prefix`, exact health and `needs_consent`
messages, no-session-opened guard, source tag, and redacted errors), and verifies via both runtime
object identity and AST import checks that `ibkr`, `schwab`, and `robinhood` import
`broker_snapshot` directly while `broker_mcp` and `broker_snapshot` stay free of concrete broker
imports.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from factories import FakeMcpSession, make_institution, make_mcp_factory

from financial_planner.connectors import broker_snapshot, ibkr, robinhood, schwab
from financial_planner.connectors.broker_mcp import ReadOnlyBrokerMcpConnector
from financial_planner.connectors.ibkr import IBKR_MCP_DEFAULT_URL, IbkrMcpConnector
from financial_planner.connectors.mcp_readonly_client import is_strictly_readonly_tool_name
from financial_planner.connectors.schwab import SchwabMcpConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.secrets import MemorySecretStore

CONNECTORS_DIR = Path(broker_snapshot.__file__).resolve().parent
SCHWAB_PILOT_URL = "https://mcp.schwabapi.com/mcp"
IBKR_CUSTOM_URL = "https://mcp.ibkr.com/v1/api/mcp"
VALID_TOKEN_JSON = json.dumps({"access_token": "synthetic-token"})

IBKR_READY_MSG = "IBKR Official MCP ready (strict read-only allowlist)."
IBKR_NOT_READY_MSG = "Store OAuth token JSON in OS Keyring."
IBKR_NEEDS_CONSENT_MSG = "IBKR Official MCP requires 'oauth_token_json' (with access_token) in OS Keyring."

SCHWAB_READY_MSG = "Schwab Official MCP ready (strict read-only allowlist)."
SCHWAB_NOT_READY_MSG = (
    "Configure config.mcp_url (Schwab MCP pilot endpoint) and store 'oauth_token_json' in OS Keyring, or use 'schwab_api'."
)
SCHWAB_NEEDS_CONSENT_MSG = (
    "Schwab Official MCP requires config.mcp_url and 'oauth_token_json' in OS Keyring. "
    "Use 'schwab_api' (Schwab Individual Developer API) if you do not yet have Schwab MCP pilot access."
)

SNAPSHOT_HELPER_NAMES = frozenset(
    {"persist_broker_snapshot", "_persist_broker_snapshot", "extract_list", "_extract_list"}
)


def _store_token(secrets: MemorySecretStore, inst_id: str, raw_value: str = VALID_TOKEN_JSON) -> None:
    secrets.set_secret(inst_id, "oauth_token_json", raw_value)


def _find_forbidden_connector_imports(source: str, forbidden: frozenset[str]) -> list[str]:
    """Return any imports targeting `forbidden` connector module names (top-level or local)."""
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if forbidden.intersection(alias.name.split(".")):
                    violations.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            mod_parts = mod.split(".") if mod else []
            imported_names = [alias.name for alias in node.names]
            if forbidden.intersection(mod_parts) or (
                (not mod or mod_parts[-1] == "connectors") and forbidden.intersection(imported_names)
            ):
                dots = "." * node.level
                violations.append(f"from {dots}{mod} import {', '.join(imported_names)}")
    return violations


def _imported_names_from_connector(path: Path, connector_module: str) -> set[str]:
    """Return original symbol names imported from `.<connector_module>` or `...connectors.<connector_module>`."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            mod_parts = mod.split(".") if mod else []
            if (node.level == 1 and mod == connector_module) or (
                len(mod_parts) >= 2 and mod_parts[-2] == "connectors" and mod_parts[-1] == connector_module
            ):
                names.update(alias.name for alias in node.names)
    return names


@pytest.mark.parametrize(
    ("module", "attr_name", "expected_obj"),
    [
        pytest.param(ibkr, "_persist_broker_snapshot", broker_snapshot.persist_broker_snapshot, id="ibkr-persist"),
        pytest.param(schwab, "_persist_broker_snapshot", broker_snapshot.persist_broker_snapshot, id="schwab-persist"),
        pytest.param(
            robinhood, "_persist_broker_snapshot", broker_snapshot.persist_broker_snapshot, id="robinhood-persist"
        ),
        pytest.param(ibkr, "_extract_list", broker_snapshot.extract_list, id="ibkr-extract"),
        pytest.param(robinhood, "_extract_list", broker_snapshot.extract_list, id="robinhood-extract"),
    ],
)
def test_broker_modules_share_one_snapshot_implementation(
    module: ModuleType, attr_name: str, expected_obj: Any
) -> None:
    assert getattr(module, attr_name) is expected_obj


@pytest.mark.parametrize(
    ("filename", "expected_snapshot_names", "forbid_ibkr_snapshot_import"),
    [
        pytest.param("ibkr.py", frozenset({"persist_broker_snapshot", "extract_list"}), False, id="ibkr"),
        pytest.param("schwab.py", frozenset({"persist_broker_snapshot"}), True, id="schwab"),
        pytest.param("robinhood.py", frozenset({"persist_broker_snapshot", "extract_list"}), True, id="robinhood"),
    ],
)
def test_broker_modules_import_snapshot_helpers_directly_from_broker_snapshot(
    filename: str,
    expected_snapshot_names: frozenset[str],
    forbid_ibkr_snapshot_import: bool,
) -> None:
    source_path = CONNECTORS_DIR / filename
    snapshot_imports = _imported_names_from_connector(source_path, "broker_snapshot")
    assert expected_snapshot_names <= snapshot_imports, (
        f"{filename} must import {sorted(expected_snapshot_names)} directly from .broker_snapshot"
    )
    if forbid_ibkr_snapshot_import:
        ibkr_imports = _imported_names_from_connector(source_path, "ibkr")
        assert SNAPSHOT_HELPER_NAMES.isdisjoint(ibkr_imports), (
            f"{filename} must not import snapshot helpers via .ibkr (found {sorted(SNAPSHOT_HELPER_NAMES & ibkr_imports)})"
        )


@pytest.mark.parametrize(
    ("filename", "forbidden_modules"),
    [
        pytest.param("broker_mcp.py", frozenset({"ibkr", "schwab", "robinhood"}), id="broker-mcp"),
        pytest.param(
            "broker_snapshot.py", frozenset({"ibkr", "schwab", "robinhood", "broker_mcp"}), id="broker-snapshot"
        ),
    ],
)
def test_shared_broker_modules_do_not_import_concrete_brokers(
    filename: str, forbidden_modules: frozenset[str]
) -> None:
    source = (CONNECTORS_DIR / filename).read_text(encoding="utf-8")
    violations = _find_forbidden_connector_imports(source, forbidden_modules)
    assert violations == [], f"{filename} must stay free of concrete broker imports, found: {violations}"


@pytest.mark.parametrize(
    "bad_source",
    [
        pytest.param("from .ibkr import IbkrMcpConnector\n", id="relative-from-module"),
        pytest.param("from . import schwab\n", id="relative-import-sibling"),
        pytest.param("import financial_planner.connectors.robinhood\n", id="absolute-import"),
        pytest.param("from financial_planner.connectors import ibkr\n", id="absolute-from-connectors"),
        pytest.param("from ..connectors.schwab import SchwabMcpConnector\n", id="parent-relative-import"),
        pytest.param(
            "def lazy() -> object:\n    from .ibkr import IBKR_MCP_DEFAULT_URL\n    return IBKR_MCP_DEFAULT_URL\n",
            id="lazy-local-import",
        ),
    ],
)
def test_forbidden_connector_import_ast_guard_catches_regressions(bad_source: str) -> None:
    forbidden = frozenset({"ibkr", "schwab", "robinhood"})
    assert _find_forbidden_connector_imports(bad_source, forbidden), f"AST guard missed: {bad_source!r}"


@pytest.mark.parametrize(
    ("payload", "keys", "expected"),
    [
        pytest.param([{"a": 1}, "skip", 3, {"b": 2}], (), [{"a": 1}, {"b": 2}], id="list-filters-non-dicts"),
        pytest.param(
            {"accounts": [{"a": 1}], "data": [{"b": 2}]},
            ("accounts", "data"),
            [{"a": 1}],
            id="first-matching-key-wins",
        ),
        pytest.param(
            {"accounts": [{"a": 1}], "data": [{"b": 2}]},
            ("data", "accounts"),
            [{"b": 2}],
            id="reversed-key-order-wins",
        ),
        pytest.param(
            {"accounts": "not-a-list", "data": [{"c": 3}, None]},
            ("accounts", "data"),
            [{"c": 3}],
            id="non-list-earlier-key-falls-through",
        ),
        pytest.param(
            {"accounts": [], "data": [{"c": 3}]},
            ("accounts", "data"),
            [],
            id="empty-list-earlier-key-short-circuits",
        ),
        pytest.param({"accounts": "not-a-list"}, ("accounts",), [], id="single-non-list-key"),
        pytest.param(None, ("accounts",), [], id="none-payload"),
    ],
)
def test_extract_list_keeps_only_dict_rows_from_first_matching_key(
    payload: Any, keys: tuple[str, ...], expected: list[dict[str, Any]]
) -> None:
    assert broker_snapshot.extract_list(payload, *keys) == expected


@pytest.mark.parametrize(
    ("cls", "connector_type", "broker_prefix", "allowlist", "default_url"),
    [
        pytest.param(
            IbkrMcpConnector,
            "ibkr_mcp",
            "IBKR",
            ibkr.IBKR_READONLY_ALLOWLIST,
            IBKR_MCP_DEFAULT_URL,
            id="ibkr",
        ),
        pytest.param(
            SchwabMcpConnector,
            "schwab_mcp",
            "Schwab",
            schwab.SCHWAB_READONLY_ALLOWLIST,
            None,
            id="schwab",
        ),
    ],
)
def test_broker_mcp_connectors_declare_their_contract(
    cls: type[ReadOnlyBrokerMcpConnector],
    connector_type: str,
    broker_prefix: str,
    allowlist: frozenset[str],
    default_url: str | None,
) -> None:
    assert issubclass(cls, ReadOnlyBrokerMcpConnector)
    assert cls.connector_type == connector_type
    assert cls.broker_prefix == broker_prefix
    assert cls.allowed_tools is allowlist
    assert cls.default_mcp_url == default_url
    # Every allowlisted tool must pass the strict read-only gate, and every candidate must be allowlisted.
    assert all(is_strictly_readonly_tool_name(tool) for tool in cls.allowed_tools)
    for candidates in (cls.account_tools, cls.position_tools, cls.balance_tools, cls.transaction_tools):
        assert set(candidates) <= cls.allowed_tools


@pytest.mark.parametrize(
    ("cls", "has_token", "config", "expected_ok", "expected_has_creds", "expected_message"),
    [
        pytest.param(IbkrMcpConnector, False, {}, False, False, IBKR_NOT_READY_MSG, id="ibkr-missing-token"),
        pytest.param(IbkrMcpConnector, True, {}, True, True, IBKR_READY_MSG, id="ibkr-ready-default-url"),
        pytest.param(
            IbkrMcpConnector,
            True,
            {"mcp_url": "   "},
            True,
            True,
            IBKR_READY_MSG,
            id="ibkr-ready-whitespace-url-fallback",
        ),
        pytest.param(
            IbkrMcpConnector,
            True,
            {"mcp_url": None},
            True,
            True,
            IBKR_READY_MSG,
            id="ibkr-ready-none-url-fallback",
        ),
        pytest.param(SchwabMcpConnector, True, {}, False, True, SCHWAB_NOT_READY_MSG, id="schwab-missing-url"),
        pytest.param(
            SchwabMcpConnector,
            True,
            {"mcp_url": "   "},
            False,
            True,
            SCHWAB_NOT_READY_MSG,
            id="schwab-whitespace-url",
        ),
        pytest.param(
            SchwabMcpConnector,
            True,
            {"mcp_url": None},
            False,
            True,
            SCHWAB_NOT_READY_MSG,
            id="schwab-none-url",
        ),
        pytest.param(
            SchwabMcpConnector,
            False,
            {"mcp_url": SCHWAB_PILOT_URL},
            False,
            False,
            SCHWAB_NOT_READY_MSG,
            id="schwab-missing-token-with-url",
        ),
        pytest.param(
            SchwabMcpConnector,
            True,
            {"mcp_url": SCHWAB_PILOT_URL},
            True,
            True,
            SCHWAB_READY_MSG,
            id="schwab-ready",
        ),
    ],
)
async def test_health_messages_for_each_broker(
    ledger_repo: LedgerRepository,
    memory_secrets: MemorySecretStore,
    cls: type[ReadOnlyBrokerMcpConnector],
    has_token: bool,
    config: dict[str, Any],
    expected_ok: bool,
    expected_has_creds: bool,
    expected_message: str,
) -> None:
    inst = make_institution(ledger_repo, "broker1", connector_type=cls.connector_type, config=config)
    if has_token:
        _store_token(memory_secrets, "broker1")

    status = await cls(memory_secrets).check_health(inst)

    assert (status.ok, status.has_credentials) == (expected_ok, expected_has_creds)
    assert status.message == expected_message


@pytest.mark.parametrize(
    ("cls", "token_raw", "config", "expected_warning"),
    [
        pytest.param(IbkrMcpConnector, None, {}, IBKR_NEEDS_CONSENT_MSG, id="ibkr-missing-token"),
        pytest.param(
            IbkrMcpConnector,
            json.dumps({"access_token": "   "}),
            {},
            IBKR_NEEDS_CONSENT_MSG,
            id="ibkr-blank-access-token",
        ),
        pytest.param(SchwabMcpConnector, VALID_TOKEN_JSON, {}, SCHWAB_NEEDS_CONSENT_MSG, id="schwab-missing-url"),
        pytest.param(
            SchwabMcpConnector,
            VALID_TOKEN_JSON,
            {"mcp_url": "   "},
            SCHWAB_NEEDS_CONSENT_MSG,
            id="schwab-whitespace-url",
        ),
        pytest.param(
            SchwabMcpConnector,
            VALID_TOKEN_JSON,
            {"mcp_url": None},
            SCHWAB_NEEDS_CONSENT_MSG,
            id="schwab-none-url",
        ),
        pytest.param(
            SchwabMcpConnector,
            None,
            {"mcp_url": SCHWAB_PILOT_URL},
            SCHWAB_NEEDS_CONSENT_MSG,
            id="schwab-missing-token-with-url",
        ),
        pytest.param(
            SchwabMcpConnector,
            json.dumps({"access_token": "   "}),
            {"mcp_url": SCHWAB_PILOT_URL},
            SCHWAB_NEEDS_CONSENT_MSG,
            id="schwab-blank-access-token-with-url",
        ),
    ],
)
async def test_sync_without_token_or_endpoint_needs_consent(
    ledger_repo: LedgerRepository,
    memory_secrets: MemorySecretStore,
    cls: type[ReadOnlyBrokerMcpConnector],
    token_raw: str | None,
    config: dict[str, Any],
    expected_warning: str,
) -> None:
    inst = make_institution(ledger_repo, "broker1", connector_type=cls.connector_type, config=config)
    if token_raw is not None:
        _store_token(memory_secrets, "broker1", token_raw)
    seen_urls: list[str] = []
    session = FakeMcpSession(tools=[])

    res = await cls(
        memory_secrets,
        session_factory=make_mcp_factory(session, seen_urls=seen_urls),
    ).sync(inst, ledger_repo)

    assert res.status == "needs_consent"
    assert res.warnings == [expected_warning]
    assert seen_urls == []
    assert session.calls == []


@pytest.mark.parametrize(
    ("cls", "config", "expected_url", "expected_prefix"),
    [
        pytest.param(IbkrMcpConnector, {}, IBKR_MCP_DEFAULT_URL, "IBKR", id="ibkr-default-url"),
        pytest.param(
            IbkrMcpConnector,
            {"mcp_url": "   "},
            IBKR_MCP_DEFAULT_URL,
            "IBKR",
            id="ibkr-whitespace-url-falls-back-to-default",
        ),
        pytest.param(
            IbkrMcpConnector,
            {"mcp_url": None},
            IBKR_MCP_DEFAULT_URL,
            "IBKR",
            id="ibkr-none-url-falls-back-to-default",
        ),
        pytest.param(
            IbkrMcpConnector,
            {"mcp_url": f"  {IBKR_CUSTOM_URL}  "},
            IBKR_CUSTOM_URL,
            "IBKR",
            id="ibkr-custom-url-trimmed",
        ),
        pytest.param(
            SchwabMcpConnector,
            {"mcp_url": f"  {SCHWAB_PILOT_URL}  "},
            SCHWAB_PILOT_URL,
            "Schwab",
            id="schwab-configured-url-trimmed",
        ),
    ],
)
async def test_sync_uses_configured_or_default_endpoint_and_tags_source(
    ledger_repo: LedgerRepository,
    memory_secrets: MemorySecretStore,
    cls: type[ReadOnlyBrokerMcpConnector],
    config: dict[str, Any],
    expected_url: str,
    expected_prefix: str,
) -> None:
    inst = make_institution(ledger_repo, "broker1", connector_type=cls.connector_type, config=config)
    _store_token(memory_secrets, "broker1")
    session = FakeMcpSession(
        tools=["get_accounts", "get_positions", "get_transactions"],
        responses={
            # Omit `alias`/`name` so fallback account name and transaction ID exercise `broker_prefix`.
            "get_accounts": [{"accountId": "A1", "cash": 100.0}],
            "get_positions": [{"accountId": "A1", "symbol": "VTI", "position": 2, "mktPrice": 50.0, "mktValue": 100.0}],
            "get_transactions": [
                {"id": "tx1", "accountId": "A1", "symbol": "VTI", "type": "buy", "amount": -100.0, "date": "2026-01-15"}
            ],
        },
    )
    seen_urls: list[str] = []

    res = await cls(
        memory_secrets,
        session_factory=make_mcp_factory(session, seen_urls=seen_urls),
    ).sync(inst, ledger_repo)

    assert res.status == "ok"
    assert seen_urls == [expected_url]
    accounts = [a for a in ledger_repo.list_accounts() if a["institution_id"] == "broker1"]
    assert [a["name"] for a in accounts] == [f"{expected_prefix} A1"]
    holdings = [h for h in ledger_repo.list_latest_holdings() if h["institution_id"] == "broker1"]
    assert [(h["normalized_ticker"], h["source"]) for h in holdings] == [("VTI", cls.connector_type)]
    txs = ledger_repo.list_transactions(account_ids=[accounts[0]["id"]])
    assert [(t["external_tx_id"], t["source"]) for t in txs] == [(f"{expected_prefix.lower()}_tx1", cls.connector_type)]


@pytest.mark.parametrize(
    ("cls", "config", "advertised_tools", "expected_calls"),
    [
        pytest.param(
            IbkrMcpConnector,
            {},
            [
                "get_accounts",
                "get_portfolio_accounts",
                "get_positions",
                "get_portfolio_positions",
                "get_cash_balances",
                "get_ledger",
                "get_account_balances",
                "get_transactions",
                "get_trades",
            ],
            ["get_portfolio_accounts", "get_portfolio_positions", "get_account_balances", "get_trades"],
            id="ibkr-top-priority-all-candidates",
        ),
        pytest.param(
            IbkrMcpConnector,
            {},
            ["get_accounts", "get_positions", "get_cash_balances", "get_ledger", "get_transactions"],
            ["get_accounts", "get_positions", "get_ledger", "get_transactions"],
            id="ibkr-second-tier-balance-fallback",
        ),
        pytest.param(
            SchwabMcpConnector,
            {"mcp_url": SCHWAB_PILOT_URL},
            [
                "get_accounts",
                "get_portfolio_positions",
                "get_positions",
                "get_account_balances",
                "get_order_history",
                "get_transactions",
            ],
            ["get_accounts", "get_positions", "get_account_balances", "get_transactions"],
            id="schwab-top-priority-all-candidates",
        ),
        pytest.param(
            SchwabMcpConnector,
            {"mcp_url": SCHWAB_PILOT_URL},
            ["get_accounts", "get_portfolio_positions", "get_order_history"],
            ["get_accounts", "get_portfolio_positions", "get_order_history"],
            id="schwab-fallback-candidates",
        ),
    ],
)
async def test_broker_mcp_tool_preference_order(
    ledger_repo: LedgerRepository,
    memory_secrets: MemorySecretStore,
    cls: type[ReadOnlyBrokerMcpConnector],
    config: dict[str, Any],
    advertised_tools: list[str],
    expected_calls: list[str],
) -> None:
    inst = make_institution(ledger_repo, "broker1", connector_type=cls.connector_type, config=config)
    _store_token(memory_secrets, "broker1")
    acct_tool = expected_calls[0]
    session = FakeMcpSession(
        tools=advertised_tools,
        responses={acct_tool: [{"accountId": "U1", "alias": "Synthetic", "cash": 0.0}]},
    )

    res = await cls(memory_secrets, session_factory=make_mcp_factory(session)).sync(inst, ledger_repo)

    assert res.status == "ok"
    assert [name for name, _ in session.calls] == expected_calls


async def test_sync_errors_are_redacted_not_raised(
    ledger_repo: LedgerRepository, memory_secrets: MemorySecretStore
) -> None:
    inst = make_institution(ledger_repo, "ibkr1", connector_type="ibkr_mcp", config={})
    _store_token(memory_secrets, "ibkr1")

    def _boom(name: str, args: dict[str, Any]) -> Any:
        del name, args
        raise RuntimeError(
            "upstream failed (Authorization: Bearer super-secret-tok, "
            "https://user:pass@broker.example.test/mcp?access_token=tok999)"
        )

    session = FakeMcpSession(tools=["get_accounts"], handler=_boom)
    res = await IbkrMcpConnector(memory_secrets, session_factory=make_mcp_factory(session)).sync(inst, ledger_repo)

    assert res.status == "error"
    assert res.error is not None
    assert "RuntimeError: upstream failed" in res.error
    assert "super-secret-tok" not in res.error
    assert "user:pass" not in res.error
    assert "tok999" not in res.error
    assert "[REDACTED]" in res.error
