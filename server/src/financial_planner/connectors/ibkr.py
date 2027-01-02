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
from datetime import date, timedelta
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
from .base import (
    HealthStatus,
    SyncResult,
    allow_local_api_base,
    redact_secrets,
    validate_pinned_endpoint_url,
    validate_secure_endpoint_url,
)
from .broker_mcp import ReadOnlyBrokerMcpConnector
from .broker_snapshot import (
    extract_list as _extract_list,
    mask_broker_account_name as _mask_broker_account_name,
    persist_broker_snapshot as _persist_broker_snapshot,
)
from .market_data import normalize_ticker_for_yahoo

IBKR_FLEX_DEFAULT_BASE_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
IBKR_MCP_DEFAULT_URL = "https://api.ibkr.com/v1/api/mcp-public"
IBKR_FLEX_ALLOWED_HOSTS: tuple[str, ...] = (
    "ndcdyn.interactivebrokers.com",
    "gdcdyn.interactivebrokers.com",
    ".interactivebrokers.com",
    ".ibkr.com",
)
IBKR_MCP_ALLOWED_HOSTS: tuple[str, ...] = (
    "api.ibkr.com",
    ".interactivebrokers.com",
    ".ibkr.com",
)
MAX_FLEX_XML_BYTES = 25 * 1024 * 1024  # 25 MiB defensive cap


def validate_ibkr_flex_base_url(url: str | None) -> str:
    """Validate and host-pin the IBKR Flex Web Service base URL."""
    raw = str(url or IBKR_FLEX_DEFAULT_BASE_URL).strip() or IBKR_FLEX_DEFAULT_BASE_URL
    return validate_pinned_endpoint_url(raw, allowed_host_suffixes=IBKR_FLEX_ALLOWED_HOSTS).rstrip("/")


def validate_ibkr_mcp_url(url: str | None) -> str:
    """Validate and host-pin the IBKR Official Remote MCP URL."""
    raw = str(url or IBKR_MCP_DEFAULT_URL).strip() or IBKR_MCP_DEFAULT_URL
    return validate_pinned_endpoint_url(raw, allowed_host_suffixes=IBKR_MCP_ALLOWED_HOSTS).rstrip("/")


def validate_ibkr_token_url(url: str | None) -> str:
    """Validate and host-pin an optional IBKR OAuth token endpoint URL."""
    raw = str(url or "").strip()
    return validate_pinned_endpoint_url(raw, allowed_host_suffixes=IBKR_MCP_ALLOWED_HOSTS).rstrip("/")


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


def _extract_ibkr_open_position_cost_basis(
    attrib: dict[str, str],
    *,
    qty: float,
    pos_val: float,
) -> float:
    """Extract IBKR Flex OpenPosition cost basis with multi-field fallbacks."""
    cost_basis = _safe_float(attrib.get("costBasisMoney"))
    if abs(cost_basis) > 1e-9:
        return cost_basis
    mult = _safe_float(attrib.get("multiplier"), 1.0)
    if abs(mult) < 1e-9:
        mult = 1.0
    cost_px = _safe_float(attrib.get("costBasisPrice"))
    if abs(cost_px) > 1e-9:
        return cost_px * qty * mult
    open_px = _safe_float(attrib.get("openPrice"))
    if abs(open_px) > 1e-9:
        return open_px * qty * mult
    raw_pnl = attrib.get("fifoPnlUnrealized")
    explicit_zero_cb = attrib.get("costBasisMoney") not in (None, "")
    if qty > 0.0 and pos_val > 0.0 and raw_pnl not in (None, ""):
        pnl = _safe_float(raw_pnl)
        if not (explicit_zero_cb and abs(pnl) <= 1e-9):
            derived = pos_val - pnl
            if derived > 0.0:
                return derived
    return 0.0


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
    balance_history: list[dict[str, Any]] = []
    warnings: list[str] = []
    saw_summary_positions = False
    saw_lot_positions = False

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
        raw_alias = str(info_attr.get("acctAlias") or "").strip()
        acct_alias = _mask_broker_account_name(raw_alias, acct_code, "IBKR") if raw_alias else f"IBKR ({masked_code})"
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
        if summary_nodes:
            saw_summary_positions = True
        if lot_nodes:
            saw_lot_positions = True

        # Parse LOT rows first so we can backfill SUMMARY holdings when SUMMARY omits cost basis
        lot_cost_basis_by_key: dict[tuple[str, str], float] = {}
        for node in lot_nodes:
            a = node.attrib
            raw_sym = (a.get("symbol") or "").strip()
            qty = _safe_float(a.get("position"))
            if not raw_sym or qty <= 0:
                continue
            pos_acct = a.get("accountId") or acct_code
            ccy = (a.get("currency") or acct_ccy).upper()
            norm = normalize_ticker_for_yahoo(raw_sym)
            mark_px = _safe_float(a.get("markPrice"))
            pos_val = _safe_float(a.get("positionValue")) or (qty * mark_px)
            cost_basis = _extract_ibkr_open_position_cost_basis(a, qty=qty, pos_val=pos_val)
            lot_cost_basis_by_key[(pos_acct, norm)] = lot_cost_basis_by_key.get((pos_acct, norm), 0.0) + cost_basis
            fx_to_base = _safe_float(a.get("fxRateToBase"), 1.0)
            tax_lots.append(
                {
                    "account_external_id": pos_acct,
                    "normalized_ticker": norm,
                    "acquired_date": _normalize_ibkr_date(a.get("openDateTime") or a.get("holdingPeriodDateTime") or stmt_date),
                    "quantity": qty,
                    "cost_basis_local": round(cost_basis, 2),
                    "currency": ccy,
                    "fx_rate_at_acquisition": fx_to_base if fx_to_base > 0 else None,
                }
            )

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
            cost_basis = _extract_ibkr_open_position_cost_basis(a, qty=qty, pos_val=pos_val)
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

        for key, pos in agg_positions.items():
            if abs(float(pos["cost_basis_local"])) < 1e-9 and abs(lot_cost_basis_by_key.get(key, 0.0)) > 1e-9:
                pos["cost_basis_local"] = round(lot_cost_basis_by_key[key], 2)

        holdings.extend(agg_positions.values())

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
            qty_raw = abs(_safe_float(a.get("quantity")))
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
                    "normalized_ticker": normalize_ticker_for_yahoo(sym) if sym else None,
                    "quantity": qty_raw if qty_raw > 1e-9 else None,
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

        # 5. Historical Net Asset Value (EquitySummaryByReportDateInBase / EquitySummaryInBase)
        nav_nodes = stmt.findall(".//EquitySummaryByReportDateInBase")
        if not nav_nodes:
            nav_nodes = stmt.findall(".//EquitySummaryInBase")
        for nav in nav_nodes:
            a = nav.attrib
            nav_acct = a.get("accountId") or acct_code
            raw_nav_date = (a.get("reportDate") or a.get("date") or "").strip()
            if not raw_nav_date:
                continue
            # Strictly validate YYYYMMDD or YYYY-MM-DD (skip summary/invalid rows instead of defaulting to today)
            cleaned_d = raw_nav_date.split(";")[0].split("T")[0].strip()
            if len(cleaned_d) == 8 and cleaned_d.isdigit():
                nav_date = f"{cleaned_d[:4]}-{cleaned_d[4:6]}-{cleaned_d[6:8]}"
            elif len(cleaned_d) == 10 and cleaned_d[4] == "-" and cleaned_d[7] == "-":
                nav_date = cleaned_d
            else:
                continue
            try:
                date.fromisoformat(nav_date)
            except ValueError:
                continue
            raw_nav_ccy = (a.get("currency") or "").strip().upper()
            nav_ccy = raw_nav_ccy if (len(raw_nav_ccy) == 3 and raw_nav_ccy.isascii() and raw_nav_ccy.isalpha()) else acct_ccy
            total_val = _safe_float(a.get("total"))
            cash_val = _safe_float(a.get("cash"))
            holdings_val = (
                _safe_float(a.get("stock"))
                + _safe_float(a.get("options"))
                + _safe_float(a.get("bonds"))
                + _safe_float(a.get("funds"))
                + _safe_float(a.get("commodities"))
                + _safe_float(a.get("slb"))
            )
            if total_val == 0.0 and (cash_val != 0.0 or holdings_val != 0.0):
                total_val = cash_val + holdings_val
            elif holdings_val == 0.0 and total_val != 0.0:
                holdings_val = total_val - cash_val
            balance_history.append(
                {
                    "account_external_id": nav_acct,
                    "as_of_date": nav_date,
                    "currency": nav_ccy,
                    "cash_balance_local": round(cash_val, 2),
                    "holdings_value_local": round(holdings_val, 2),
                    "total_value_local": round(total_val, 2),
                    "source": "ibkr_flex_nav",
                }
            )

    if holdings and all(abs(float(h.get("cost_basis_local") or 0.0)) < 1e-9 for h in holdings):
        warnings.append(
            "IBKR Flex OpenPositions returned $0 cost basis for all holdings. In IBKR Client Portal -> Flex Queries -> "
            "Open Positions, enable 'Cost Basis Money', 'Cost Basis Price', 'Open Price', and 'FIFO P&L Unrealized'."
        )
    if saw_summary_positions and not saw_lot_positions:
        warnings.append(
            "IBKR Flex OpenPositions returned SUMMARY rows only (no LOT rows). Enable 'Level of Detail: Lot' "
            "(alongside Summary) in your IBKR Flex Query for lot-level Tax-Loss Harvesting."
        )

    return {
        "accounts": list(accounts.values()),
        "holdings": holdings,
        "tax_lots": tax_lots,
        "transactions": transactions,
        "balance_history": balance_history,
        "warnings": warnings,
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

        try:
            base_url = validate_ibkr_flex_base_url(
                str(cfg.get("base_url") or cfg.get("api_base_url") or IBKR_FLEX_DEFAULT_BASE_URL)
            )
            base_host = (urlparse(base_url).hostname or "").lower()
            allowed_stmt_hosts = (
                base_host,
                "ndcdyn.interactivebrokers.com",
                "gdcdyn.interactivebrokers.com",
                "api.ibkr.com",
            )
            async with httpx.AsyncClient(timeout=25.0, follow_redirects=False, transport=self._transport) as client:
                xml_payload, err_code, err_msg = await self._fetch_flex_xml(
                    client=client,
                    base_url=base_url,
                    allowed_stmt_hosts=allowed_stmt_hosts,
                    base_host=base_host,
                    token=token,
                    query_id=query_id,
                )
                if not xml_payload:
                    if err_code in {"missing_ref", "timeout"}:
                        detail = err_msg or "IBKR Flex request failed."
                    elif err_code or err_msg:
                        detail = f"IBKR Flex {err_code or ''}: {err_msg or 'Flex SendRequest failed'}"
                    else:
                        detail = "IBKR Flex returned an empty statement body."
                    return SyncResult(institution_id=inst_id, status="error", error=detail)

            parsed = parse_ibkr_flex_xml(xml_payload)
            return _persist_broker_snapshot(
                repo,
                inst_id=inst_id,
                source_tag="ibkr_flex",
                parsed=parsed,
                extra_warnings=parsed.get("warnings"),
            )
        except Exception as exc:  # noqa: BLE001
            safe = redact_secrets(f"{type(exc).__name__}: {exc}") or "IBKR Flex sync error"
            return SyncResult(institution_id=inst_id, status="error", error=safe)

    async def _fetch_flex_xml(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        allowed_stmt_hosts: tuple[str, ...],
        base_host: str,
        token: str,
        query_id: str,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> tuple[str | None, str | None, str | None]:
        """Execute read-only SendRequest + GetStatement polling, returning `(xml, error_code, error_msg)`."""
        params: dict[str, str] = {"t": token, "q": query_id, "v": "3"}
        if from_date and to_date:
            params["fd"] = from_date.replace("-", "")[:8]
            params["td"] = to_date.replace("-", "")[:8]

        send_resp = await client.get(f"{base_url}/SendRequest", params=params)
        send_resp.raise_for_status()
        send_xml = _parse_xml_safely(send_resp.text)
        status_text = (send_xml.findtext("Status") or "").strip()
        if status_text.lower() != "success":
            code = (send_xml.findtext("ErrorCode") or "").strip()
            err_msg = redact_secrets((send_xml.findtext("ErrorMessage") or "Flex SendRequest failed").strip())
            return None, code, err_msg

        ref_code = (send_xml.findtext("ReferenceCode") or "").strip()
        raw_stmt_url = (send_xml.findtext("Url") or f"{base_url}/GetStatement").strip()
        if not ref_code:
            return None, "missing_ref", "IBKR Flex missing ReferenceCode."

        stmt_url = validate_secure_endpoint_url(
            raw_stmt_url,
            allow_localhost=base_host in {"127.0.0.1", "localhost", "::1"} and allow_local_api_base(),
            allowed_host_suffixes=allowed_stmt_hosts,
            allow_query_fragment=False,
        )
        for attempt in range(self._max_poll_attempts):
            if attempt > 0:
                await self._sleep(min(2.0 * attempt, 6.0))
            get_resp = await client.get(stmt_url, params={"t": token, "q": ref_code, "v": "3"})
            get_resp.raise_for_status()
            body = get_resp.text
            if "<ErrorCode>1019</ErrorCode>" in body or "<ErrorCode>1003</ErrorCode>" in body:
                continue
            return body, None, None
        return None, "timeout", "IBKR Flex statement generation timed out after polling."

    async def backfill_history(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        *,
        start_date: str = "2020-01-01",
        end_date: str | None = None,
        max_chunks: int = 5,
    ) -> dict[str, Any]:
        """Pull historical IBKR Flex windows in <= 365-day chunks (strictly read-only, non-clobbering)."""
        inst_id = institution["id"]
        cfg = institution.get("config") or {}
        token = self.secrets.get_secret(inst_id, "token")
        query_id = str(cfg.get("query_id") or "").strip()
        if not token or not query_id:
            return {
                "institution_id": inst_id,
                "status": "needs_consent",
                "chunks_succeeded": 0,
                "balance_history_points": 0,
                "transactions_added": 0,
                "warnings": ["IBKR Flex requires 'token' in OS Keyring and 'query_id' in institution config."],
            }

        try:
            start_dt = date.fromisoformat(str(start_date).strip()[:10])
        except ValueError:
            start_dt = date(2020, 1, 1)
        try:
            end_dt = date.fromisoformat(str(end_date).strip()[:10]) if end_date else date.fromisoformat(utc_now_iso()[:10])
        except ValueError:
            end_dt = date.fromisoformat(utc_now_iso()[:10])
        if end_dt < start_dt:
            end_dt = start_dt

        # Build <= 365-day chunks newest-to-oldest (IBKR API retains YTD + 4 prior calendar years)
        chunks: list[tuple[date, date]] = []
        cursor_end = end_dt
        while cursor_end >= start_dt and len(chunks) < max(1, min(max_chunks, 6)):
            cursor_start = max(start_dt, cursor_end - timedelta(days=364))
            chunks.append((cursor_start, cursor_end))
            cursor_end = cursor_start - timedelta(days=1)

        base_url = validate_ibkr_flex_base_url(str(cfg.get("base_url") or cfg.get("api_base_url") or IBKR_FLEX_DEFAULT_BASE_URL))
        base_host = (urlparse(base_url).hostname or "").lower()
        allowed_stmt_hosts = (
            base_host,
            "ndcdyn.interactivebrokers.com",
            "gdcdyn.interactivebrokers.com",
            "api.ibkr.com",
        )

        chunks_succeeded = 0
        total_nav_points = 0
        total_txs = 0
        warnings: list[str] = []

        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=False, transport=self._transport) as client:
                for idx, (c_start, c_end) in enumerate(chunks):
                    if idx > 0:
                        await self._sleep(1.5)
                    xml_payload, err_code, err_msg = await self._fetch_flex_xml(
                        client=client,
                        base_url=base_url,
                        allowed_stmt_hosts=allowed_stmt_hosts,
                        base_host=base_host,
                        token=token,
                        query_id=query_id,
                        from_date=c_start.isoformat(),
                        to_date=c_end.isoformat(),
                    )
                    if not xml_payload:
                        msg_l = str(err_msg or "").lower()
                        if err_code in {"1007", "1014", "1015", "1020"} or "date" in msg_l or "period" in msg_l:
                            warnings.append(
                                f"IBKR Flex API window {c_start.isoformat()}..{c_end.isoformat()} outside API retention "
                                f"({err_code}: {err_msg}); export older years from IBKR Client Portal as Flex XML or Activity CSV into imports/manual/ibkr/."
                            )
                            break
                        warnings.append(
                            f"IBKR Flex chunk {c_start.isoformat()}..{c_end.isoformat()} failed ({err_code}: {err_msg})."
                        )
                        continue

                    parsed = parse_ibkr_flex_xml(xml_payload)
                    nav_cnt = len(parsed.get("balance_history") or [])
                    res = _persist_broker_snapshot(
                        repo,
                        inst_id=inst_id,
                        source_tag="ibkr_flex",
                        parsed=parsed,
                        historical_only=True,
                    )
                    chunks_succeeded += 1
                    total_nav_points += nav_cnt
                    total_txs += res.transactions_added
                    for w in res.warnings:
                        if w not in warnings:
                            warnings.append(w)
        except Exception as exc:  # noqa: BLE001
            warnings.append(redact_secrets(f"{type(exc).__name__}: {exc}") or "IBKR Flex backfill error")

        if chunks_succeeded > 0 and total_nav_points == 0:
            warnings.append(
                "IBKR Flex backfill returned 0 Net Asset Value rows. Enable 'Net Asset Value (NAV) in Base' "
                "(EquitySummaryByReportDateInBase) in your IBKR Flex Query for exact historical NAV."
            )
        if cursor_end >= start_dt:
            warnings.append(
                f"IBKR Flex API backfill covered up to {len(chunks)} annual windows; for dates before "
                f"{chunks[-1][0].isoformat()}, export annual Flex XML or Activity Statement CSVs from IBKR Client Portal."
            )

        return {
            "institution_id": inst_id,
            "status": "ok" if chunks_succeeded > 0 else "error",
            "chunks_attempted": len(chunks),
            "chunks_succeeded": chunks_succeeded,
            "balance_history_points": total_nav_points,
            "transactions_added": total_txs,
            "warnings": warnings,
        }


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
        safe_name = _mask_broker_account_name(raw_name, ext_id, broker_prefix)
        accounts.append(
            {
                "external_id": ext_id,
                "name": safe_name,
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
    allowed_host_suffixes = IBKR_MCP_ALLOWED_HOSTS
    account_tools = ("get_portfolio_accounts", "get_accounts")
    position_tools = ("get_portfolio_positions", "get_positions")
    balance_tools = ("get_account_balances", "get_ledger", "get_cash_balances")
    transaction_tools = ("get_trades", "get_transactions")
    ready_message = "IBKR Official MCP ready (strict read-only allowlist)."
    not_ready_message = "Store OAuth token JSON in OS Keyring."
    needs_consent_warning = "IBKR Official MCP requires 'oauth_token_json' (with access_token) in OS Keyring."
    normalize_payload = staticmethod(normalize_generic_broker_mcp_payload)
