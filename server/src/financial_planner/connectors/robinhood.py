"""Strictly Read-Only Robinhood Official MCP Connector (`robinhood_mcp`).

Connects strictly on demand to Robinhood's official remote MCP endpoint
(`https://agent.robinhood.com/mcp/trading`) using OAuth 2.1 PKCE tokens from OS Keyring
and enforces the Double Read-Only Gate via `ReadOnlyMcpClient`.

Safety invariant (`design/03-connectors-and-sync.md#3.3`):
Never creates, funds, or places orders through a Robinhood Agentic Account.
"""

from __future__ import annotations

from typing import Any

from ..db.repository import LedgerRepository
from ..secrets import SecretStore
from .base import HealthStatus, SyncResult, redact_secrets
from .ibkr import _extract_list, _persist_broker_snapshot, normalize_generic_broker_mcp_payload
from .mcp_readonly_client import ReadOnlyMcpClient, SessionFactory, load_oauth_token_json

ROBINHOOD_MCP_DEFAULT_URL = "https://agent.robinhood.com/mcp/trading"

ROBINHOOD_READONLY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "get_accounts",
        "get_account",
        "get_portfolio",
        "get_balances",
        "get_positions",
        "get_holdings",
        "get_crypto_holdings",
        "get_order_history",
        "get_orders",
        "get_dividends",
        "get_transfers",
        "get_transactions",
    }
)


class RobinhoodMcpConnector:
    """Strictly read-only Robinhood Official Remote MCP connector."""

    connector_type = "robinhood_mcp"

    def __init__(
        self,
        secrets: SecretStore,
        *,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self.secrets = secrets
        self._session_factory = session_factory

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        inst_id = institution["id"]
        has_tok = self.secrets.has_secret(inst_id, "oauth_token_json")
        return HealthStatus(
            institution_id=inst_id,
            ok=has_tok,
            has_credentials=has_tok,
            message=(
                "Robinhood Official MCP ready (strict read-only allowlist; keep Agentic Account unfunded)."
                if has_tok
                else "Store OAuth 2.1 'oauth_token_json' in OS Keyring."
            ),
        )

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        del force
        inst_id = institution["id"]
        token_data = load_oauth_token_json(self.secrets, inst_id)
        access_token = str((token_data or {}).get("access_token") or "").strip()
        if not access_token:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                warnings=[
                    "Robinhood Official MCP requires 'oauth_token_json' (with access_token) in OS Keyring. "
                    "Safety reminder: keep Robinhood Agentic Account unfunded/disabled."
                ],
            )

        cfg = institution.get("config") or {}
        endpoint = str(cfg.get("mcp_url") or ROBINHOOD_MCP_DEFAULT_URL)
        warnings: list[str] = []

        try:
            async with ReadOnlyMcpClient(
                endpoint_url=endpoint,
                allowed_tools=ROBINHOOD_READONLY_ALLOWLIST,
                access_token=access_token,
                session_factory=self._session_factory,
            ) as client:
                await client.discover_readonly_tools()
                available = client.discovered_normalized_tools
                acct_tool = next((t for t in ("get_accounts", "get_account", "get_portfolio") if t in available), None)
                pos_tool = next((t for t in ("get_positions", "get_holdings") if t in available), None)
                bal_tool = next((t for t in ("get_balances",) if t in available), None)
                tx_tool = next((t for t in ("get_transactions", "get_dividends", "get_order_history") if t in available), None)

                raw_accounts = await client.call_readonly_tool(acct_tool) if acct_tool else []
                raw_positions = await client.call_readonly_tool(pos_tool) if pos_tool else []
                raw_balances = await client.call_readonly_tool(bal_tool) if bal_tool else {}
                raw_txs = await client.call_readonly_tool(tx_tool) if tx_tool else []

                if "get_crypto_holdings" in available:
                    crypto_payload = await client.call_readonly_tool("get_crypto_holdings")
                    raw_positions = [
                        *_extract_list(raw_positions, "positions", "holdings", "data", "items"),
                        *_extract_list(crypto_payload, "holdings", "positions", "data", "items"),
                    ]

            # Safety advisory if an Agentic Account is present in discovered accounts
            acct_text = str(raw_accounts).lower()
            if "agentic" in acct_text:
                warnings.append(
                    "Robinhood Agentic Account detected; Financial Planner enforces strictly read-only "
                    "sync and recommends keeping Agentic Accounts unfunded."
                )

            parsed = normalize_generic_broker_mcp_payload(
                broker_prefix="Robinhood",
                raw_accounts=raw_accounts,
                raw_positions=raw_positions,
                raw_balances=raw_balances,
                raw_transactions=raw_txs,
            )
            return _persist_broker_snapshot(
                repo,
                inst_id=inst_id,
                source_tag="robinhood_mcp",
                parsed=parsed,
                extra_warnings=warnings,
            )
        except Exception as exc:  # noqa: BLE001
            return SyncResult(
                institution_id=inst_id,
                status="error",
                error=redact_secrets(f"{type(exc).__name__}: {exc}"),
            )
