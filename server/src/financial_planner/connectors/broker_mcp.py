"""Shared on-demand, strictly read-only broker MCP connector (`ibkr_mcp`, `schwab_mcp`).

`ReadOnlyBrokerMcpConnector` holds the sync flow every official broker MCP connector shares:
load the OAuth bundle from the OS Keyring, open `ReadOnlyMcpClient` on demand with the broker's
read-only tool allowlist, call the first discovered tool from each candidate list (accounts,
positions, balances, transactions), normalize the payloads, and persist them through
`persist_broker_snapshot`. Subclasses only declare class attributes (allowlist, tool candidates,
default endpoint, user-facing messages) and the payload normalizer. This module must not import
`ibkr.py` or `schwab.py`, which import it.
"""

from __future__ import annotations

from typing import Any, ClassVar, Protocol

from ..db.repository import LedgerRepository
from ..secrets import SecretStore
from .base import HealthStatus, SyncResult, redact_secrets
from .broker_snapshot import persist_broker_snapshot
from .mcp_readonly_client import ReadOnlyMcpClient, SessionFactory, load_oauth_token_json


class BrokerMcpNormalizer(Protocol):
    """Static contract for broker MCP payload normalizers."""

    def __call__(
        self,
        *,
        broker_prefix: str,
        raw_accounts: Any,
        raw_positions: Any,
        raw_balances: Any = None,
        raw_transactions: Any = None,
    ) -> dict[str, Any]: ...


class ReadOnlyBrokerMcpConnector:
    """Base for official broker MCP connectors; subclasses set the class attributes below."""

    connector_type: str
    broker_prefix: ClassVar[str]
    allowed_tools: ClassVar[frozenset[str]]
    # `None` means `config.mcp_url` is required (no public default endpoint).
    default_mcp_url: ClassVar[str | None] = None
    allowed_host_suffixes: ClassVar[tuple[str, ...] | None] = None
    account_tools: ClassVar[tuple[str, ...]]
    position_tools: ClassVar[tuple[str, ...]]
    balance_tools: ClassVar[tuple[str, ...]]
    transaction_tools: ClassVar[tuple[str, ...]]
    ready_message: ClassVar[str]
    not_ready_message: ClassVar[str]
    needs_consent_warning: ClassVar[str]
    normalize_payload: ClassVar[BrokerMcpNormalizer]

    def __init__(
        self,
        secrets: SecretStore,
        *,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self.secrets = secrets
        self._session_factory = session_factory

    def _endpoint(self, institution: dict[str, Any]) -> str:
        cfg = institution.get("config") or {}
        configured = str(cfg.get("mcp_url") or "").strip()
        return configured or (self.default_mcp_url or "").strip()

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        inst_id = institution["id"]
        has_tok = self.secrets.has_secret(inst_id, "oauth_token_json")
        ok = has_tok and bool(self._endpoint(institution))
        return HealthStatus(
            institution_id=inst_id,
            ok=ok,
            has_credentials=has_tok,
            message=self.ready_message if ok else self.not_ready_message,
        )

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        del force
        inst_id = institution["id"]
        endpoint = self._endpoint(institution)
        token_data = load_oauth_token_json(self.secrets, inst_id)
        access_token = str((token_data or {}).get("access_token") or "").strip()
        if not endpoint or not access_token:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                warnings=[self.needs_consent_warning],
            )

        try:
            async with ReadOnlyMcpClient(
                endpoint_url=endpoint,
                allowed_tools=self.allowed_tools,
                access_token=access_token,
                session_factory=self._session_factory,
                allowed_host_suffixes=self.allowed_host_suffixes,
            ) as client:
                await client.discover_readonly_tools()
                available = client.discovered_normalized_tools

                def _first_available(candidates: tuple[str, ...]) -> str | None:
                    return next((t for t in candidates if t in available), None)

                acct_tool = _first_available(self.account_tools)
                pos_tool = _first_available(self.position_tools)
                bal_tool = _first_available(self.balance_tools)
                tx_tool = _first_available(self.transaction_tools)

                raw_accounts = await client.call_readonly_tool(acct_tool) if acct_tool else []
                raw_positions = await client.call_readonly_tool(pos_tool) if pos_tool else []
                raw_balances = await client.call_readonly_tool(bal_tool) if bal_tool else {}
                raw_txs = await client.call_readonly_tool(tx_tool) if tx_tool else []

            parsed = type(self).normalize_payload(
                broker_prefix=self.broker_prefix,
                raw_accounts=raw_accounts,
                raw_positions=raw_positions,
                raw_balances=raw_balances,
                raw_transactions=raw_txs,
            )
            return persist_broker_snapshot(repo, inst_id=inst_id, source_tag=self.connector_type, parsed=parsed)
        except Exception as exc:  # noqa: BLE001
            return SyncResult(
                institution_id=inst_id,
                status="error",
                error=redact_secrets(f"{type(exc).__name__}: {exc}"),
            )
