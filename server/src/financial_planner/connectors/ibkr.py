"""Strictly Read-Only Interactive Brokers Connectors (`ibkr_flex` & `ibkr_mcp`).

- Mode A (`ibkr_flex`): IBKR Flex Web Service XML (`SendRequest` + `GetStatement` polling).
  Zero order/trading endpoints exist in Flex Web Service.
- Mode B (`ibkr_mcp`): Official IBKR Remote MCP (`https://api.ibkr.com/v1/api/mcp-public`)
  accessed on demand through `ReadOnlyMcpClient` with a strict read-only tool allowlist.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse

import httpx

from ..db.repository import LedgerRepository, utc_now_iso
from ..secrets import SecretStore
from ..util.numbers import safe_float as _safe_float
from .asset_classification import (
    extract_explicit_source_category,
    extract_generic_raw_asset_class,
    infer_asset_category,
)
from .base import HealthStatus, SyncResult, redact_secrets, validate_secure_endpoint_url
from .broker_mcp import ReadOnlyBrokerMcpConnector
from .broker_snapshot import extract_list as _extract_list
from .broker_snapshot import persist_broker_snapshot as _persist_broker_snapshot
from .market_data import normalize_ticker_for_yahoo

IBKR_FLEX_DEFAULT_BASE_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
IBKR_MCP_DEFAULT_URL = "https://api.ibkr.com/v1/api/mcp-public"
MAX_FLEX_XML_BYTES = 25 * 1024 * 1024  # 25 MiB defensive cap

IBKR_READONLY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "get_accounts",
        "get_portfolio_accounts",
        "get_account_summary",
        "get_account_balances",
        "get_positions",
        "get_portfolio_positions",
        "get_ledger",
        "get_cash_balances",
        "get_trades",
        "get_transactions",
        "get_market_data",
        "get_contract_details",
    }
)


def _normalize_ibkr_date(raw: str | None) -> str:
    if not raw:
        return utc_now_iso()[:10]
    cleaned = raw.strip().split(";")[0].split("T")[0].split(" ")[0]
    if len(cleaned) == 8 and cleaned.isdigit():
        return f"{cleaned[0:4]}-{cleaned[4:6]}-{cleaned[6:8]}"
    if len(cleaned) >= 10:
        return cleaned[:10]
    return utc_now_iso()[:10]


def _normalize_ibkr_type_tokens(text: str | None) -> str:
    if not text:
        return ""
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    spaced = re.sub(r"([A-Za-z])(401|403|457)", r"\1 \2", spaced)
    return re.sub(r"[^A-Z0-9]+", " ", spaced.upper()).strip()


def _map_ibkr_account_type(raw_type: str | None, acct_alias: str | None = None) -> tuple[str, str]:
    """Map IBKR structured `accountType` first, falling back to strict free-text alias checks."""
    # Step 1: Classify explicit structured raw_type first (never let acct_alias override).
    norm_type = _normalize_ibkr_type_tokens(raw_type)
    if norm_type:
        if re.search(r"\b(?:ROTH(?:\s*(?:IRA|401\s*K))?|IRA\s*ROTH)\b", norm_type):
            return "roth_ira", "tax_free"
        if re.search(r"\b(?:SOLO\s*)?401\s*K\b", norm_type):
            return "401k", "tax_deferred"
        if re.search(
            r"\b(?:(?:TRADITIONAL|TRAD|ROLLOVER|SEP|SIMPLE|INHERITED|BENEFICIARY|SPOUSAL|CUSTODIAL|CONDUIT|INDIVIDUAL)?\s*IRA"
            r"|IRA\s*(?:ROLLOVER|TRADITIONAL|TRAD|SEP|SIMPLE|INHERITED|BENEFICIARY)"
            r"|403\s*B|457\s*B|RETIREMENT)\b",
            norm_type,
        ):
            return "traditional_ira", "tax_deferred"
        if re.search(r"\bTAXABLE\b", norm_type) and not re.search(r"\bNON\s+TAXABLE\b", norm_type):
            return "taxable", "taxable"

    # Step 2: Only when raw_type is empty, generic (Individual/Joint/Trust/IB-LLC/etc.), or
    # unrecognized, fall back to strict qualified-plan phrase checks on acct_alias.
    norm_alias = _normalize_ibkr_type_tokens(acct_alias)
    if norm_alias:
        if norm_alias == "ROTH" or re.search(
            r"\b(?:ROTH\s*(?:IRA|401\s*K|403\s*B|457\s*B|ACCOUNT|ACCT)"
            r"|(?:IRA|401\s*K|403\s*B|457\s*B)\s*ROTH)\b",
            norm_alias,
        ):
            return "roth_ira", "tax_free"
        if re.search(r"\b(?:SOLO\s*)?401\s*K\b", norm_alias):
            return "401k", "tax_deferred"
        if norm_alias == "IRA" or re.search(
            r"\b(?:(?:TRADITIONAL|TRAD|ROLLOVER|SEP|SIMPLE|INHERITED|BENEFICIARY|SPOUSAL|CUSTODIAL|CONDUIT|INDIVIDUAL)\s*IRA"
            r"|(?:MY|IBKR|PRIMARY|MAIN|PERSONAL)\s+IRA"
            r"|IRA\s*(?:ROLLOVER|TRADITIONAL|TRAD|SEP|SIMPLE|INHERITED|BENEFICIARY|CONTRIB(?:UTORY)?|ACCOUNT|ACCT)"
            r"|IRA\s+(?:IBKR|MAIN|PRIMARY|PERSONAL)"
            r"|403\s*B|457\s*B)\b",
            norm_alias,
        ):
            return "traditional_ira", "tax_deferred"

    return "taxable", "taxable"


def _map_ibkr_asset_category(
    raw_cat: str | None,
    currency: str,
    *,
    ticker: str | None = None,
    description: str | None = None,
    existing_category: str | None = None,
) -> str:
    return infer_asset_category(
        ticker,
        raw_asset_class=raw_cat,
        description=description,
        currency=currency,
        existing_category=existing_category,
    )


def _first_not_none(*values: Any) -> Any:
    for v in values:
        if v is not None:
            return v
    return None


def _parse_xml_safely(xml_text: str) -> ET.Element:
    raw_bytes = xml_text.encode("utf-8", errors="ignore")
    if len(raw_bytes) > MAX_FLEX_XML_BYTES:
        raise ValueError("IBKR Flex XML statement exceeds maximum allowed size (25 MiB).")
    upper_xml = xml_text.upper()
    if "<!DOCTYPE" in upper_xml or "<!ENTITY" in upper_xml:
        raise ValueError("Rejected XML containing DOCTYPE/ENTITY declarations.")
    return ET.fromstring(xml_text)  # noqa: S314


def parse_ibkr_flex_xml(xml_text: str) -> dict[str, Any]:
    """Parse IBKR Flex Query XML into normalized accounts, holdings, tax lots, and transactions."""
    root = _parse_xml_safely(xml_text)

    # Check if IBKR returned an error wrapper instead of a statement
    if root.tag == "FlexStatementResponse":
        status = (root.findtext("Status") or "").strip()
        if status.lower() != "success":
            code = (root.findtext("ErrorCode") or "").strip()
            msg = (root.findtext("ErrorMessage") or "Unknown Flex error").strip()
            raise RuntimeError(f"IBKR Flex error {code}: {msg}")

    accounts: dict[str, dict[str, Any]] = {}
    holdings: list[dict[str, Any]] = []
    tax_lots: list[dict[str, Any]] = []
    transactions: list[dict[str, Any]] = []

    statements = root.findall(".//FlexStatement")
    if not statements and root.tag == "FlexStatement":
        statements = [root]

    for stmt in statements:
        stmt_acct_id = stmt.attrib.get("accountId") or "IBKR"
        stmt_date = _normalize_ibkr_date(stmt.attrib.get("toDate") or stmt.attrib.get("whenGenerated"))

        # 1. AccountInfo (mask raw account number to last 4 digits when alias is absent)
        acct_info = stmt.find("AccountInformation")
        info_attr = acct_info.attrib if acct_info is not None else {}
        acct_code = info_attr.get("accountId") or stmt_acct_id
        masked_code = f"...{acct_code[-4:]}" if len(acct_code) > 4 else acct_code
        acct_alias = info_attr.get("acctAlias") or f"IBKR ({masked_code})"
        acct_ccy = (info_attr.get("currency") or "USD").upper()
        acct_type, tax_bucket = _map_ibkr_account_type(
            info_attr.get("accountType") or info_attr.get("ibEntity"),
            acct_alias=acct_alias,
        )
        accounts[acct_code] = {
            "external_id": acct_code,
            "name": acct_alias,
            "account_type": acct_type,
            "tax_bucket": tax_bucket,
            "currency": acct_ccy,
            "balance_local": 0.0,
            "balance_as_of": stmt_date,
        }

        # 2. CashReport (prefer BASE_SUMMARY for unified cash balance in account base currency)
        cash_rows = stmt.findall(".//CashReportCurrency")
        base_summary = next((c for c in cash_rows if (c.attrib.get("currency") or "").upper() == "BASE_SUMMARY"), None)
        if base_summary is not None:
            accounts[acct_code]["balance_local"] = _safe_float(base_summary.attrib.get("endingCash"))
        elif cash_rows:
            matching_ccy = [c for c in cash_rows if (c.attrib.get("currency") or "").upper() == acct_ccy]
            target_cash = matching_ccy[0] if matching_ccy else cash_rows[0]
            accounts[acct_code]["balance_local"] = _safe_float(target_cash.attrib.get("endingCash"))
            accounts[acct_code]["currency"] = (target_cash.attrib.get("currency") or acct_ccy).upper()
            extra_ccys = sorted({
                (c.attrib.get("currency") or "").upper()
                for c in cash_rows
                if (c.attrib.get("currency") or "").upper() not in {"", accounts[acct_code]["currency"]}
            })
            if extra_ccys:
                accounts[acct_code]["_cash_warning"] = (
                    f"IBKR Flex CashReport lacked BASE_SUMMARY; additional cash currencies ({', '.join(extra_ccys)}) "
                    "were not summed. Enable BASE_SUMMARY in your Flex Query."
                )

        # 3. OpenPositions (handle SUMMARY vs LOT rows without double-counting)
        open_pos_nodes = stmt.findall(".//OpenPosition")
        summary_nodes = [n for n in open_pos_nodes if (n.attrib.get("levelOfDetail") or "SUMMARY").upper() == "SUMMARY"]
        lot_nodes = [n for n in open_pos_nodes if (n.attrib.get("levelOfDetail") or "").upper() == "LOT"]

        # Aggregate holdings from SUMMARY rows when present, else aggregate from LOT rows
        source_pos_nodes = summary_nodes if summary_nodes else lot_nodes
        agg_positions: dict[tuple[str, str], dict[str, Any]] = {}
        for node in source_pos_nodes:
            a = node.attrib
            raw_sym = (a.get("symbol") or "").strip()
            qty = _safe_float(a.get("position"))
            if not raw_sym or abs(qty) < 1e-9:
                continue
            pos_acct = a.get("accountId") or acct_code
            ccy = (a.get("currency") or acct_ccy).upper()
            norm = normalize_ticker_for_yahoo(raw_sym)
            mark_px = _safe_float(a.get("markPrice"))
            pos_val = _safe_float(a.get("positionValue")) or (qty * mark_px)
            cost_basis = _safe_float(a.get("costBasisMoney"))
            if cost_basis == 0.0 and a.get("costBasisPrice"):
                cost_basis = _safe_float(a.get("costBasisPrice")) * qty
            as_of = _normalize_ibkr_date(a.get("reportDate") or stmt_date)

            key = (pos_acct, norm)
            if key not in agg_positions:
                raw_asset_cls = (a.get("assetCategory") or "").strip().upper() or None
                agg_positions[key] = {
                    "account_external_id": pos_acct,
                    "as_of_date": as_of,
                    "ticker": raw_sym,
                    "normalized_ticker": norm,
                    "name": (a.get("description") or raw_sym).strip(),
                    "asset_category": _map_ibkr_asset_category(
                        raw_asset_cls,
                        ccy,
                        ticker=raw_sym,
                        description=a.get("description"),
                    ),
                    "raw_asset_class": raw_asset_cls,
                    "source_category": None,
                    "currency": ccy,
                    "quantity": 0.0,
                    "cost_basis_local": 0.0,
                    "market_price_local": mark_px,
                    "market_value_local": 0.0,
                }
            agg_positions[key]["quantity"] += qty
            agg_positions[key]["cost_basis_local"] += cost_basis
            agg_positions[key]["market_value_local"] += pos_val
            if mark_px > 0:
                agg_positions[key]["market_price_local"] = mark_px

        holdings.extend(agg_positions.values())

        for node in lot_nodes:
            a = node.attrib
            raw_sym = (a.get("symbol") or "").strip()
            qty = _safe_float(a.get("position"))
            if not raw_sym or qty <= 0:
                continue
            pos_acct = a.get("accountId") or acct_code
            ccy = (a.get("currency") or acct_ccy).upper()
            cost_basis = _safe_float(a.get("costBasisMoney")) or (_safe_float(a.get("costBasisPrice")) * qty)
            fx_to_base = _safe_float(a.get("fxRateToBase"), 1.0)
            tax_lots.append(
                {
                    "account_external_id": pos_acct,
                    "normalized_ticker": normalize_ticker_for_yahoo(raw_sym),
                    "acquired_date": _normalize_ibkr_date(a.get("openDateTime") or a.get("holdingPeriodDateTime") or stmt_date),
                    "quantity": qty,
                    "cost_basis_local": round(cost_basis, 2),
                    "currency": ccy,
                    "fx_rate_at_acquisition": fx_to_base if fx_to_base > 0 else None,
                }
            )

        # 4. Trades & CashTransactions (dividends, deposits, withdrawals)
        for trade in stmt.findall(".//Trade"):
            a = trade.attrib
            t_acct = a.get("accountId") or acct_code
            sym = (a.get("symbol") or "").strip()
            bs = (a.get("buySell") or "").upper()
            tx_type = "buy" if "BUY" in bs else ("sell" if "SELL" in bs else "trade")
            net_cash = _safe_float(a.get("netCash"))
            if net_cash == 0.0:
                net_cash = _safe_float(a.get("proceeds"))
            t_date = _normalize_ibkr_date(a.get("tradeDate") or a.get("dateTime") or stmt_date)
            ext_id = a.get("tradeID") or a.get("ibExecID") or hashlib.sha256(
                f"ibkr_trade:{t_acct}:{t_date}:{sym}:{net_cash}:{a.get('quantity')}".encode()
            ).hexdigest()[:24]
            transactions.append(
                {
                    "account_external_id": t_acct,
                    "external_tx_id": f"ibkr_{ext_id}",
                    "booking_date": t_date,
                    "amount_local": round(net_cash, 2),
                    "currency": (a.get("currency") or acct_ccy).upper(),
                    "merchant": sym or "IBKR Trade",
                    "description": f"{bs or 'TRADE'} {a.get('quantity', '')} {sym} @ {a.get('tradePrice', '')}".strip(),
                    "category": "Investment",
                    "tx_type": tx_type,
                }
            )

        for ctx in stmt.findall(".//CashTransaction"):
            a = ctx.attrib
            t_acct = a.get("accountId") or acct_code
            raw_type = (a.get("type") or "").lower()
            amt = _safe_float(a.get("amount"))
            if "dividend" in raw_type or "payment in lieu" in raw_type:
                tx_type = "dividend"
                cat = "Dividends"
            elif "deposit" in raw_type or "withdraw" in raw_type:
                # IBKR uses "Deposits/Withdrawals" for both; sign determines direction!
                tx_type = "withdrawal" if amt < 0 else "deposit"
                cat = "Transfer"
            elif "tax" in raw_type or "withholding" in raw_type:
                tx_type = "tax"
                cat = "Taxes"
            elif "interest" in raw_type:
                tx_type = "interest"
                cat = "Interest"
            else:
                tx_type = "fee" if amt < 0 else "income"
                cat = "Investment"
            t_date = _normalize_ibkr_date(a.get("dateTime") or a.get("reportDate") or stmt_date)
            ext_id = a.get("transactionID") or hashlib.sha256(
                f"ibkr_cash:{t_acct}:{t_date}:{raw_type}:{amt}:{a.get('description')}".encode()
            ).hexdigest()[:24]
            transactions.append(
                {
                    "account_external_id": t_acct,
                    "external_tx_id": f"ibkr_cash_{ext_id}",
                    "booking_date": t_date,
                    "amount_local": round(amt, 2),
                    "currency": (a.get("currency") or acct_ccy).upper(),
                    "merchant": (a.get("symbol") or "IBKR Cash").strip(),
                    "description": (a.get("description") or raw_type).strip(),
                    "category": cat,
                    "tx_type": tx_type,
                }
            )

    return {
        "accounts": list(accounts.values()),
        "holdings": holdings,
        "tax_lots": tax_lots,
        "transactions": transactions,
    }


class IbkrFlexConnector:
    """Strictly read-only Interactive Brokers Flex Web Service connector."""

    connector_type = "ibkr_flex"

    def __init__(
        self,
        secrets: SecretStore,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_poll_attempts: int = 6,
    ) -> None:
        self.secrets = secrets
        self._transport = http_transport
        self._sleep = sleep_fn
        self._max_poll_attempts = max_poll_attempts

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        inst_id = institution["id"]
        has_token = self.secrets.has_secret(inst_id, "token")
        query_id = str((institution.get("config") or {}).get("query_id") or "").strip()
        ok = has_token and bool(query_id)
        msg = (
            "IBKR Flex Web Service ready (read-only XML)."
            if ok
            else "Store Flex 'token' in OS Keyring and set config.query_id."
        )
        return HealthStatus(institution_id=inst_id, ok=ok, has_credentials=has_token, message=msg)

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        del force
        inst_id = institution["id"]
        cfg = institution.get("config") or {}
        token = self.secrets.get_secret(inst_id, "token")
        query_id = str(cfg.get("query_id") or "").strip()
        if not token or not query_id:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                warnings=["IBKR Flex requires 'token' in OS Keyring and 'query_id' in institution config."],
            )

        base_url = validate_secure_endpoint_url(
            str(cfg.get("base_url") or IBKR_FLEX_DEFAULT_BASE_URL),
            allow_localhost=True,
        ).rstrip("/")
        base_host = (urlparse(base_url).hostname or "").lower()
        allowed_stmt_hosts = (base_host, ".interactivebrokers.com")

        try:
            async with httpx.AsyncClient(timeout=25.0, transport=self._transport) as client:
                send_resp = await client.get(
                    f"{base_url}/SendRequest",
                    params={"t": token, "q": query_id, "v": "3"},
                )
                send_resp.raise_for_status()
                send_xml = _parse_xml_safely(send_resp.text)
                status_text = (send_xml.findtext("Status") or "").strip()
                if status_text.lower() != "success":
                    code = (send_xml.findtext("ErrorCode") or "").strip()
                    err_msg = redact_secrets((send_xml.findtext("ErrorMessage") or "Flex SendRequest failed").strip())
                    return SyncResult(institution_id=inst_id, status="error", error=f"IBKR Flex {code}: {err_msg}")

                ref_code = (send_xml.findtext("ReferenceCode") or "").strip()
                raw_stmt_url = (send_xml.findtext("Url") or f"{base_url}/GetStatement").strip()
                if not ref_code:
                    return SyncResult(institution_id=inst_id, status="error", error="IBKR Flex missing ReferenceCode.")

                stmt_url = validate_secure_endpoint_url(
                    raw_stmt_url,
                    allow_localhost=base_host in {"127.0.0.1", "localhost", "::1"},
                    allowed_host_suffixes=allowed_stmt_hosts,
                )

                xml_payload: str | None = None
                for attempt in range(self._max_poll_attempts):
                    if attempt > 0:
                        await self._sleep(min(2.0 * attempt, 6.0))
                    get_resp = await client.get(
                        stmt_url,
                        params={"t": token, "q": ref_code, "v": "3"},
                    )
                    get_resp.raise_for_status()
                    body = get_resp.text
                    if "<ErrorCode>1019</ErrorCode>" in body or "<ErrorCode>1003</ErrorCode>" in body:
                        continue
                    xml_payload = body
                    break

                if not xml_payload:
                    return SyncResult(
                        institution_id=inst_id,
                        status="error",
                        error="IBKR Flex statement generation timed out after polling.",
                    )

            parsed = parse_ibkr_flex_xml(xml_payload)
            return _persist_broker_snapshot(repo, inst_id=inst_id, source_tag="ibkr_flex", parsed=parsed)
        except Exception as exc:  # noqa: BLE001
            safe = redact_secrets(f"{type(exc).__name__}: {exc}") or "IBKR Flex sync error"
            return SyncResult(institution_id=inst_id, status="error", error=safe)


def normalize_generic_broker_mcp_payload(
    *,
    broker_prefix: str,
    raw_accounts: Any,
    raw_positions: Any,
    raw_balances: Any = None,
    raw_transactions: Any = None,
) -> dict[str, Any]:
    """Normalize heterogeneous official broker MCP JSON responses into canonical ledger dicts."""
    today_str = utc_now_iso()[:10]
    acct_rows = _extract_list(raw_accounts, "accounts", "data", "items")
    pos_rows = _extract_list(raw_positions, "positions", "holdings", "data", "items")
    tx_rows = _extract_list(raw_transactions, "transactions", "trades", "orders", "dividends", "items")

    balance_by_acct: dict[str, float] = {}
    if isinstance(raw_balances, dict):
        if "cash" in raw_balances or "cash_balance" in raw_balances:
            acct_key = str(raw_balances.get("account_id") or raw_balances.get("accountId") or "default")
            balance_by_acct[acct_key] = _safe_float(
                _first_not_none(raw_balances.get("cash"), raw_balances.get("cash_balance"))
            )
        for item in _extract_list(raw_balances, "balances", "accounts", "ledgers"):
            k = str(item.get("account_id") or item.get("accountId") or "default")
            balance_by_acct[k] = _safe_float(
                _first_not_none(
                    item.get("cash"),
                    item.get("cash_balance"),
                    item.get("settled_cash"),
                    item.get("buying_power_cash"),
                )
            )

    accounts: list[dict[str, Any]] = []
    default_ext = f"{broker_prefix.lower()}_primary"
    for idx, row in enumerate(acct_rows):
        ext_id = str(row.get("account_id") or row.get("accountId") or row.get("id") or f"{broker_prefix.lower()}_{idx}")
        if idx == 0:
            default_ext = ext_id
        raw_name = str(row.get("name") or row.get("alias") or row.get("acctAlias") or "").strip()
        acct_type, tax_bucket = _map_ibkr_account_type(
            str(row.get("account_type") or row.get("type") or ""),
            acct_alias=raw_name or None,
        )
        cash_bal = _safe_float(
            row.get("cash_balance")
            if row.get("cash_balance") is not None
            else row.get("cash", balance_by_acct.get(ext_id, 0.0))
        )
        accounts.append(
            {
                "external_id": ext_id,
                "name": raw_name or f"{broker_prefix} {ext_id}",
                "account_type": acct_type,
                "tax_bucket": tax_bucket,
                "currency": str(row.get("currency") or "USD").upper(),
                "balance_local": round(cash_bal, 2),
                "balance_as_of": today_str,
            }
        )

    if not accounts and (pos_rows or balance_by_acct):
        accounts.append(
            {
                "external_id": default_ext,
                "name": f"{broker_prefix} Primary Account",
                "account_type": "taxable",
                "tax_bucket": "taxable",
                "currency": "USD",
                "balance_local": round(balance_by_acct.get("default", 0.0), 2),
                "balance_as_of": today_str,
            }
        )

    holdings: list[dict[str, Any]] = []
    for p in pos_rows:
        sym = str(p.get("symbol") or p.get("ticker") or p.get("contractDesc") or "").strip()
        qty = _safe_float(p.get("quantity") if p.get("quantity") is not None else p.get("position"))
        if not sym or abs(qty) < 1e-9:
            continue
        ccy = str(p.get("currency") or "USD").upper()
        price = _safe_float(p.get("market_price") or p.get("mktPrice") or p.get("price") or p.get("last_price"))
        mv = _safe_float(p.get("market_value") or p.get("mktValue") or p.get("equity")) or (qty * price)
        if price == 0.0 and qty != 0:
            price = mv / qty
        cost_total = _safe_float(p.get("cost_basis") or p.get("total_cost"))
        if cost_total == 0.0 and (p.get("avg_cost") or p.get("average_buy_price") or p.get("avgPrice")):
            cost_total = _safe_float(p.get("avg_cost") or p.get("average_buy_price") or p.get("avgPrice")) * qty
        ext_acct = str(p.get("account_id") or p.get("accountId") or default_ext)
        pos_desc = str(p.get("description") or p.get("name") or "").strip()
        raw_cls_val = p.get("asset_class") if p.get("asset_class") is not None else p.get("assetCategory")
        raw_cls = str(raw_cls_val).strip() if raw_cls_val is not None and str(raw_cls_val).strip() else None
        raw_src_cat = p.get("asset_category") if isinstance(p.get("asset_category"), str) else None
        src_cat = extract_explicit_source_category(raw_src_cat)
        stored_raw_cls = raw_cls or extract_generic_raw_asset_class(raw_src_cat)
        holdings.append(
            {
                "account_external_id": ext_acct,
                "as_of_date": today_str,
                "ticker": sym,
                "normalized_ticker": normalize_ticker_for_yahoo(sym),
                "name": str(p.get("name") or p.get("description") or sym),
                "asset_category": _map_ibkr_asset_category(
                    raw_cls,
                    ccy,
                    ticker=sym,
                    description=pos_desc or None,
                    existing_category=raw_src_cat,
                ),
                "raw_asset_class": stored_raw_cls,
                "source_category": src_cat,
                "currency": ccy,
                "quantity": qty,
                "cost_basis_local": round(cost_total, 2),
                "market_price_local": round(price, 6),
                "market_value_local": round(mv, 2),
            }
        )

    transactions: list[dict[str, Any]] = []
    for t in tx_rows:
        dt = _normalize_ibkr_date(str(t.get("date") or t.get("booking_date") or t.get("executed_at") or today_str))
        amt = _safe_float(t.get("amount") or t.get("net_amount") or t.get("total"))
        sym = str(t.get("symbol") or t.get("ticker") or "")
        ext_acct = str(t.get("account_id") or t.get("accountId") or default_ext)
        raw_side = str(t.get("type") or t.get("side") or t.get("tx_type") or "trade").lower()
        if "buy" in raw_side:
            tx_type, cat = "buy", "Investment"
        elif "sell" in raw_side:
            tx_type, cat = "sell", "Investment"
        elif "div" in raw_side:
            tx_type, cat = "dividend", "Dividends"
        elif any(k in raw_side for k in ("deposit", "withdraw", "ach", "wire", "transfer")):
            tx_type = "withdrawal" if (amt < 0 or "withdraw" in raw_side) else "deposit"
            cat = "Transfer"
        elif "interest" in raw_side:
            tx_type, cat = "interest", "Interest"
        else:
            tx_type, cat = raw_side, "Investment"
        ext_tx_id = str(
            t.get("id")
            or t.get("transaction_id")
            or hashlib.sha256(f"{broker_prefix}:{ext_acct}:{dt}:{sym}:{amt}:{tx_type}".encode()).hexdigest()[:24]
        )
        transactions.append(
            {
                "account_external_id": ext_acct,
                "external_tx_id": f"{broker_prefix.lower()}_{ext_tx_id}",
                "booking_date": dt,
                "amount_local": round(amt, 2),
                "currency": str(t.get("currency") or "USD").upper(),
                "merchant": sym or f"{broker_prefix} Activity",
                "description": str(t.get("description") or f"{tx_type.upper()} {sym}".strip()),
                "category": cat,
                "tx_type": tx_type,
            }
        )

    return {
        "accounts": accounts,
        "holdings": holdings,
        "tax_lots": [],
        "transactions": transactions,
    }


class IbkrMcpConnector(ReadOnlyBrokerMcpConnector):
    """Strictly read-only Interactive Brokers Official Remote MCP connector."""

    connector_type = "ibkr_mcp"
    broker_prefix = "IBKR"
    allowed_tools = IBKR_READONLY_ALLOWLIST
    default_mcp_url = IBKR_MCP_DEFAULT_URL
    account_tools = ("get_portfolio_accounts", "get_accounts")
    position_tools = ("get_portfolio_positions", "get_positions")
    balance_tools = ("get_account_balances", "get_ledger", "get_cash_balances")
    transaction_tools = ("get_trades", "get_transactions")
    ready_message = "IBKR Official MCP ready (strict read-only allowlist)."
    not_ready_message = "Store OAuth token JSON in OS Keyring."
    needs_consent_warning = "IBKR Official MCP requires 'oauth_token_json' (with access_token) in OS Keyring."
    normalize_payload = staticmethod(normalize_generic_broker_mcp_payload)
