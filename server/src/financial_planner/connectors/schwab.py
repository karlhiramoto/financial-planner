"""Strictly Read-Only Charles Schwab Connectors (`schwab_api` & `schwab_mcp`).

- Mode A (`schwab_api`): Schwab Individual Developer API using OAuth 2.0 PKCE tokens in OS Keyring.
  Strictly HTTP `GET`-only against `/trader/v1/accounts*` (zero order placement endpoints exist).
- Mode B (`schwab_mcp`): Pluggable official Schwab MCP Server (Nov 2026 pilot rollout)
  accessed on demand through `ReadOnlyMcpClient` with a strict read-only tool allowlist.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from datetime import datetime, timedelta, UTC
from typing import Any

import httpx

from ..db.repository import LedgerRepository, utc_now_iso
from ..secrets import SecretStore
from ..util.numbers import safe_float as _safe_float
from .asset_classification import infer_asset_category
from .base import HealthStatus, SyncResult, redact_secrets, validate_pinned_endpoint_url
from .broker_mcp import ReadOnlyBrokerMcpConnector
from .broker_snapshot import persist_broker_snapshot as _persist_broker_snapshot
from .ibkr import normalize_generic_broker_mcp_payload
from .market_data import normalize_ticker_for_yahoo
from .mcp_readonly_client import load_oauth_token_json
from .oauth import compute_expires_at, token_needs_refresh

SCHWAB_API_BASE = "https://api.schwabapi.com"
SCHWAB_OAUTH_TOKEN_URL = f"{SCHWAB_API_BASE}/v1/oauth/token"
SCHWAB_API_ALLOWED_HOSTS: tuple[str, ...] = ("api.schwabapi.com", ".schwabapi.com", ".schwab.com")
SCHWAB_MCP_ALLOWED_HOSTS: tuple[str, ...] = (".schwabapi.com", ".schwab.com")
# Schwab access tokens last 30 minutes; used when a refresh response omits or garbles `expires_in`.
SCHWAB_DEFAULT_TOKEN_LIFETIME_S = 1800.0


def validate_schwab_api_base_url(url: str | None) -> str:
    """Validate and host-pin the Schwab Developer API base URL."""
    raw = str(url or SCHWAB_API_BASE).strip() or SCHWAB_API_BASE
    return validate_pinned_endpoint_url(raw, allowed_host_suffixes=SCHWAB_API_ALLOWED_HOSTS).rstrip("/")


def validate_schwab_token_url(url: str | None, *, api_base: str = SCHWAB_API_BASE) -> str:
    """Validate and host-pin the Schwab OAuth token URL."""
    default_url = f"{api_base.rstrip('/')}/v1/oauth/token"
    raw = str(url or default_url).strip() or default_url
    return validate_pinned_endpoint_url(raw, allowed_host_suffixes=SCHWAB_API_ALLOWED_HOSTS)


def validate_schwab_mcp_url(url: str) -> str:
    """Validate and host-pin a Schwab Official MCP pilot endpoint URL."""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("Schwab MCP endpoint URL is required.")
    return validate_pinned_endpoint_url(raw, allowed_host_suffixes=SCHWAB_MCP_ALLOWED_HOSTS).rstrip("/")

SCHWAB_READONLY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "get_accounts",
        "get_account_balances",
        "get_positions",
        "get_portfolio_positions",
        "get_transactions",
        "get_order_history",
        "get_quotes",
        "get_market_data",
    }
)


def _map_schwab_account_type(raw_type: str | None) -> tuple[str, str]:
    spaced = re.sub(r"([A-Za-z])(401|403|457)", r"\1 \2", raw_type or "")
    normalized = re.sub(r"[^A-Z0-9]+", " ", spaced.upper()).strip()
    if re.search(r"\bROTH\b", normalized):
        return "roth_ira", "tax_free"
    if re.search(r"\b401\s*K\b", normalized):
        return "401k", "tax_deferred"
    if re.search(r"\b(?:IRA|SEP|SIMPLE)\b", normalized):
        return "traditional_ira", "tax_deferred"
    return "taxable", "taxable"


def _infer_schwab_account_type_from_label(raw_label: str | None) -> tuple[str, str]:
    """Classify free-text Schwab CSV account labels/filenames without matching 'Sep' or 'Simple'."""
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", raw_label or "")
    spaced = re.sub(r"([A-Za-z])(401|403|457)", r"\1 \2", spaced)
    normalized = re.sub(r"[^A-Z0-9]+", " ", spaced.upper()).strip()
    if re.search(r"\bROTH(?:\s*IRA)?\b", normalized):
        return "roth_ira", "tax_free"
    if re.search(r"\b401\s*K\b", normalized):
        return "401k", "tax_deferred"
    if re.search(r"\b(?:IRA|403\s*B|457\s*B|(?:SEP|SIMPLE)\s+IRA)\b", normalized):
        return "traditional_ira", "tax_deferred"
    return "taxable", "taxable"


def _map_schwab_asset_category(
    asset_type: str | None,
    *,
    ticker: str | None = None,
    description: str | None = None,
    currency: str = "USD",
) -> str:
    return infer_asset_category(
        ticker,
        raw_asset_class=asset_type,
        description=description,
        currency=currency,
    )


def _map_schwab_tx_type(raw_type: str | None, amount: float) -> tuple[str, str]:
    t = (raw_type or "").upper()
    if "DIVIDEND" in t:
        return "dividend", "Dividends"
    if "INTEREST" in t:
        return "interest", "Interest"
    if "TRADE" in t:
        return ("buy" if amount < 0 else "sell"), "Investment"
    if "ELECTRONIC_FUND" in t or "WIRE" in t or "ACH" in t or "RECEIVE_AND_DELIVER" in t:
        return ("deposit" if amount >= 0 else "withdrawal"), "Transfer"
    if "TAX" in t:
        return "tax", "Taxes"
    return ("income" if amount >= 0 else "fee"), "Investment"


class _SchwabConsentRequired(RuntimeError):
    """Raised when Schwab OAuth credentials are expired or revoked and require user re-consent."""


class SchwabApiConnector:
    """Strictly read-only (GET-only Trader endpoints) Charles Schwab Individual Developer API connector."""

    connector_type = "schwab_api"

    def __init__(
        self,
        secrets: SecretStore,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.secrets = secrets
        self._transport = http_transport

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        inst_id = institution["id"]
        has_tok = self.secrets.has_secret(inst_id, "oauth_token_json")
        return HealthStatus(
            institution_id=inst_id,
            ok=has_tok,
            has_credentials=has_tok,
            message=(
                "Schwab Individual Developer API ready (GET-only Trader endpoints)."
                if has_tok
                else "Store OAuth 2.0 'oauth_token_json' in OS Keyring."
            ),
        )

    async def _ensure_access_token(
        self,
        client: httpx.AsyncClient,
        inst_id: str,
        token_data: dict[str, Any],
        token_url: str,
        *,
        force_refresh: bool = False,
    ) -> str:
        access_token = str(token_data.get("access_token") or "").strip()
        refresh_token = str(token_data.get("refresh_token") or "").strip()

        if not token_needs_refresh(token_data, force_refresh=force_refresh):
            return access_token

        if not refresh_token:
            if access_token and not force_refresh:
                return access_token
            raise _SchwabConsentRequired("Schwab OAuth access token expired and no refresh_token is stored.")

        stored_cid = self.secrets.get_secret(inst_id, "client_id")
        stored_csec = self.secrets.get_secret(inst_id, "client_secret")
        client_id = stored_cid or str(token_data.get("client_id") or "")
        client_secret = stored_csec or str(token_data.get("client_secret") or "")
        if not client_id or not client_secret:
            raise _SchwabConsentRequired(
                "Schwab OAuth token expired; store 'client_id' and 'client_secret' in OS Keyring to refresh."
            )

        # Migrate embedded client credentials into dedicated keyring keys before removing from token bundle
        if not stored_cid and client_id:
            self.secrets.set_secret(inst_id, "client_id", client_id)
        if not stored_csec and client_secret:
            self.secrets.set_secret(inst_id, "client_secret", client_secret)

        basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
        resp = await client.post(
            token_url,
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        if resp.status_code in {400, 401, 403}:
            raise _SchwabConsentRequired(
                f"Schwab OAuth refresh rejected (HTTP {resp.status_code}); re-authorize via Schwab OAuth PKCE."
            )
        resp.raise_for_status()
        refreshed = resp.json()
        new_access = str(refreshed.get("access_token") or "").strip()
        if not new_access:
            raise RuntimeError("Schwab OAuth refresh response missing access_token.")

        expires_at = compute_expires_at(refreshed.get("expires_in"))
        if expires_at is None:
            expires_at = round(time.time() + SCHWAB_DEFAULT_TOKEN_LIFETIME_S, 3)
        updated_bundle = {
            **token_data,
            "access_token": new_access,
            "refresh_token": str(refreshed.get("refresh_token") or refresh_token),
            "expires_at": expires_at,
            "token_type": refreshed.get("token_type") or "Bearer",
        }
        updated_bundle.pop("client_secret", None)
        self.secrets.set_secret(inst_id, "oauth_token_json", json.dumps(updated_bundle))
        return new_access

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        del force
        inst_id = institution["id"]
        token_data = load_oauth_token_json(self.secrets, inst_id)
        if not token_data:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                warnings=["Schwab Dev API requires 'oauth_token_json' in OS Keyring."],
            )

        cfg = institution.get("config") or {}
        try:
            api_base = validate_schwab_api_base_url(str(cfg.get("api_base_url") or cfg.get("base_url") or SCHWAB_API_BASE))
            token_url = validate_schwab_token_url(
                str(cfg.get("oauth_token_url") or f"{api_base}/v1/oauth/token"),
                api_base=api_base,
            )
            lookback_days = max(1, min(365, int(cfg.get("tx_lookback_days") or 90)))
            today_str = utc_now_iso()[:10]
            async with httpx.AsyncClient(timeout=25.0, transport=self._transport) as client:
                access_token = await self._ensure_access_token(client, inst_id, token_data, token_url)
                headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}

                # Strictly GET-only Trader API calls (retry once with forced token refresh on HTTP 401)
                acct_resp = await client.get(
                    f"{api_base}/trader/v1/accounts",
                    params={"fields": "positions"},
                    headers=headers,
                )
                if acct_resp.status_code == 401:
                    access_token = await self._ensure_access_token(
                        client, inst_id, token_data, token_url, force_refresh=True
                    )
                    headers["Authorization"] = f"Bearer {access_token}"
                    acct_resp = await client.get(
                        f"{api_base}/trader/v1/accounts",
                        params={"fields": "positions"},
                        headers=headers,
                    )
                if acct_resp.status_code == 401:
                    raise _SchwabConsentRequired("Schwab API returned HTTP 401 after token refresh; re-authorize OAuth.")
                acct_resp.raise_for_status()
                raw_accounts = acct_resp.json()
                if not isinstance(raw_accounts, list):
                    raw_accounts = [raw_accounts]

                # Fetch encrypted account hashes for transaction lookback (best-effort)
                hash_by_number: dict[str, str] = {}
                warnings: list[str] = []
                try:
                    num_resp = await client.get(f"{api_base}/trader/v1/accounts/accountNumbers", headers=headers)
                    if num_resp.status_code == 200:
                        for item in num_resp.json() or []:
                            acct_num = str(item.get("accountNumber") or "")
                            h_val = str(item.get("hashValue") or "")
                            if acct_num and h_val:
                                hash_by_number[acct_num] = h_val
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"Account hash lookup skipped: {redact_secrets(str(exc))}")

                accounts: list[dict[str, Any]] = []
                holdings: list[dict[str, Any]] = []
                transactions: list[dict[str, Any]] = []

                now_utc = datetime.now(UTC)
                start_iso = (now_utc - timedelta(days=lookback_days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                end_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")

                for entry in raw_accounts:
                    sec_acct = entry.get("securitiesAccount") if isinstance(entry, dict) else None
                    if not isinstance(sec_acct, dict):
                        continue
                    acct_num = str(sec_acct.get("accountNumber") or "schwab_acct")
                    # Mask account number in display name so real numbers are never echoed verbosely
                    suffix = acct_num[-4:] if len(acct_num) >= 4 else acct_num
                    acct_type, tax_bucket = _map_schwab_account_type(sec_acct.get("type"))
                    balances = sec_acct.get("currentBalances") or {}
                    cash_bal = _safe_float(
                        balances.get("cashBalance")
                        if balances.get("cashBalance") is not None
                        else balances.get("availableFunds", 0.0)
                    )
                    accounts.append(
                        {
                            "external_id": acct_num,
                            "name": f"Schwab {sec_acct.get('type', 'Account')} (...{suffix})",
                            "account_type": acct_type,
                            "tax_bucket": tax_bucket,
                            "currency": "USD",
                            "balance_local": round(cash_bal, 2),
                            "balance_as_of": today_str,
                        }
                    )

                    for pos in sec_acct.get("positions") or []:
                        inst_obj = pos.get("instrument") or {}
                        sym = str(inst_obj.get("symbol") or "").strip()
                        qty = _safe_float(pos.get("longQuantity")) - _safe_float(pos.get("shortQuantity"))
                        if not sym or abs(qty) < 1e-9:
                            continue
                        mv = _safe_float(pos.get("marketValue"))
                        avg_px = _safe_float(pos.get("averagePrice"))
                        mkt_px = (mv / qty) if qty != 0 else avg_px
                        cost_basis = avg_px * qty if avg_px > 0 else 0.0
                        desc = str(inst_obj.get("description") or sym)
                        raw_asset_type = str(inst_obj.get("assetType") or "").strip() or None
                        holdings.append(
                            {
                                "account_external_id": acct_num,
                                "as_of_date": today_str,
                                "ticker": sym,
                                "normalized_ticker": normalize_ticker_for_yahoo(sym),
                                "name": desc,
                                "asset_category": _map_schwab_asset_category(
                                    raw_asset_type,
                                    ticker=sym,
                                    description=desc,
                                    currency="USD",
                                ),
                                "raw_asset_class": raw_asset_type,
                                "source_category": None,
                                "currency": "USD",
                                "quantity": qty,
                                "cost_basis_local": round(cost_basis, 2),
                                "market_price_local": round(mkt_px, 6),
                                "market_value_local": round(mv, 2),
                            }
                        )

                    acct_hash = hash_by_number.get(acct_num)
                    if acct_hash:
                        tx_resp = await client.get(
                            f"{api_base}/trader/v1/accounts/{acct_hash}/transactions",
                            params={"startDate": start_iso, "endDate": end_iso},
                            headers=headers,
                        )
                        if tx_resp.status_code == 200:
                            for tx in tx_resp.json() or []:
                                amt = _safe_float(tx.get("netAmount"))
                                tx_type, cat = _map_schwab_tx_type(tx.get("type"), amt)
                                dt = str(tx.get("tradeDate") or tx.get("time") or today_str)[:10]
                                items = tx.get("transferItems") or []
                                first_sym = ""
                                for it in items:
                                    cand = str((it.get("instrument") or {}).get("symbol") or "").strip()
                                    if cand and cand != "CURRENCY_USD":
                                        first_sym = cand
                                        break
                                act_id = str(
                                    tx.get("activityId")
                                    or hashlib.sha256(f"schwab:{acct_num}:{dt}:{first_sym}:{amt}".encode()).hexdigest()[:24]
                                )
                                transactions.append(
                                    {
                                        "account_external_id": acct_num,
                                        "external_tx_id": f"schwab_{act_id}",
                                        "booking_date": dt,
                                        "amount_local": round(amt, 2),
                                        "currency": "USD",
                                        "merchant": first_sym or "Schwab",
                                        "description": str(tx.get("description") or f"{tx.get('type', 'TX')} {first_sym}").strip(),
                                        "category": cat,
                                        "tx_type": tx_type,
                                    }
                                )
                        else:
                            warnings.append(
                                f"Schwab transactions lookup for account ...{suffix} returned HTTP {tx_resp.status_code}."
                            )

            parsed = {
                "accounts": accounts,
                "holdings": holdings,
                "tax_lots": [],
                "transactions": transactions,
            }
            return _persist_broker_snapshot(
                repo,
                inst_id=inst_id,
                source_tag="schwab_api",
                parsed=parsed,
                extra_warnings=warnings,
            )
        except _SchwabConsentRequired as exc:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                warnings=[redact_secrets(str(exc)) or "Schwab OAuth consent required."],
            )
        except Exception as exc:  # noqa: BLE001
            return SyncResult(
                institution_id=inst_id,
                status="error",
                error=redact_secrets(f"{type(exc).__name__}: {exc}"),
            )


class SchwabMcpConnector(ReadOnlyBrokerMcpConnector):
    """Strictly read-only Charles Schwab Official MCP connector (pluggable endpoint)."""

    connector_type = "schwab_mcp"
    broker_prefix = "Schwab"
    allowed_tools = SCHWAB_READONLY_ALLOWLIST
    default_mcp_url = None  # Pilot endpoint: `config.mcp_url` is required.
    allowed_host_suffixes = SCHWAB_MCP_ALLOWED_HOSTS
    account_tools = ("get_accounts",)
    position_tools = ("get_positions", "get_portfolio_positions")
    balance_tools = ("get_account_balances",)
    transaction_tools = ("get_transactions", "get_order_history")
    ready_message = "Schwab Official MCP ready (strict read-only allowlist)."
    not_ready_message = (
        "Configure config.mcp_url (Schwab MCP pilot endpoint) and store 'oauth_token_json' in OS Keyring, or use 'schwab_api'."
    )
    needs_consent_warning = (
        "Schwab Official MCP requires config.mcp_url and 'oauth_token_json' in OS Keyring. "
        "Use 'schwab_api' (Schwab Individual Developer API) if you do not yet have Schwab MCP pilot access."
    )
    normalize_payload = staticmethod(normalize_generic_broker_mcp_payload)
