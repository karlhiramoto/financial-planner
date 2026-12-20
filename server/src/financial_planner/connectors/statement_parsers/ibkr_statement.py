"""Offline Interactive Brokers statement parsers (Flex XML & Activity Statement CSV).

Supports importing multi-year historical IBKR Client Portal exports (e.g., 2020-2021
beyond the 4-year Flex Web Service API retention window) strictly read-only into
`account_balance_history`, `holdings`, and `transactions` without clobbering newer
live account balances (`historical_only=True` when the statement date precedes the stored
balance, or is too old to describe a live account).
"""

from __future__ import annotations

import csv
import hashlib
import io
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from ...util.dates import ISO_DATE_RE
from ..broker_snapshot import (
    is_stale_statement_date,
    mask_broker_account_name,
    persist_broker_snapshot,
    resolve_broker_account_id,
)
from ..ibkr import (
    MAX_FLEX_XML_BYTES,
    _map_ibkr_account_type,
    _map_ibkr_asset_category,
    _normalize_ibkr_date,
    parse_ibkr_flex_xml,
)
from ..market_data import normalize_ticker_for_yahoo
from ._common import normalize_date_str, parse_number, parse_number_optional, read_bounded_text

MAX_IBKR_CSV_ROWS = 200_000


def _strict_iso_date(raw: str) -> str | None:
    cleaned = str(raw or "").strip().split(";")[0].split("T")[0].strip()
    if len(cleaned) == 8 and cleaned.isdigit():
        candidate = f"{cleaned[:4]}-{cleaned[4:6]}-{cleaned[6:8]}"
    elif ISO_DATE_RE.match(cleaned):
        candidate = cleaned
    else:
        return None
    try:
        date.fromisoformat(candidate)
    except ValueError:
        return None
    return candidate


def _strict_iso_currency(raw: str | None, fallback: str = "USD") -> str:
    cleaned = str(raw or "").strip().upper()
    if len(cleaned) == 3 and cleaned.isascii() and cleaned.isalpha():
        return cleaned
    return fallback


def _resolve_ibkr_institution_id(
    repo: LedgerRepository,
    conn: sqlite3.Connection,
    *,
    account_external_ids: list[str] | None = None,
) -> str:
    # Prefer the institution that already owns an account with a matching external_id
    for ext in account_external_ids or []:
        clean_ext = str(ext or "").strip()
        if not clean_ext:
            continue
        acct_row = conn.execute(
            "SELECT institution_id FROM accounts WHERE LOWER(TRIM(external_id)) = ? AND active = 1 ORDER BY id LIMIT 1",
            (clean_ext.lower(),),
        ).fetchone()
        if acct_row is not None:
            return str(acct_row["institution_id"])
    row = conn.execute(
        "SELECT id FROM institutions WHERE enabled = 1 AND (id = 'ibkr' OR connector_type IN ('ibkr_flex', 'ibkr_mcp')) ORDER BY id LIMIT 1"
    ).fetchone()
    if row is not None:
        return str(row["id"])
    existing_imp = conn.execute("SELECT 1 FROM institutions WHERE id = 'statement_imports'").fetchone()
    if existing_imp is None:
        repo.upsert_institution(
            {
                "id": "statement_imports",
                "name": "Imported Statements",
                "connector_type": "gdrive_folder",
                "country_group": "GLOBAL",
                "require_vpn_match": False,
                "enabled": True,
            },
            conn=conn,
        )
    return "statement_imports"


def _should_use_historical_only(
    repo: LedgerRepository,
    *,
    inst_id: str,
    accounts: list[dict[str, Any]],
    conn: sqlite3.Connection,
) -> bool:
    for acc in accounts:
        if is_stale_statement_date(str(acc.get("balance_as_of") or "")):
            return True
        ext = str(acc.get("external_id") or "")
        local_id = resolve_broker_account_id(repo, inst_id=inst_id, external_id=ext, conn=conn)
        existing = repo.get_account(local_id, conn=conn)
        if existing is not None:
            prev_as_of = str(existing.get("balance_as_of") or "")
            stmt_as_of = str(acc.get("balance_as_of") or "")
            if prev_as_of and stmt_as_of and stmt_as_of < prev_as_of:
                return True
    return False


def parse_ibkr_flex_xml_file(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse a locally downloaded IBKR Flex Query XML export."""
    del fx_usd_per_eur
    text = read_bounded_text(path, max_bytes=MAX_FLEX_XML_BYTES)
    if not text:
        return None
    head = text[:2048]
    if "<FlexQueryResponse" not in head and "<FlexStatement" not in head:
        return None
    try:
        parsed = parse_ibkr_flex_xml(text)
    except Exception:  # noqa: BLE001
        return None

    acct_exts = [str(a.get("external_id") or "") for a in (parsed.get("accounts") or []) if a.get("external_id")]
    inst_id = _resolve_ibkr_institution_id(repo, conn, account_external_ids=acct_exts)
    hist_only = _should_use_historical_only(
        repo,
        inst_id=inst_id,
        accounts=parsed.get("accounts") or [],
        conn=conn,
    )
    res = persist_broker_snapshot(
        repo,
        inst_id=inst_id,
        source_tag="ibkr_flex_file",
        parsed=parsed,
        extra_warnings=None if hist_only else parsed.get("warnings"),
        historical_only=hist_only,
        source_document_id=document_id,
        conn=conn,
    )
    return (
        "ibkr_flex_xml",
        {
            "record_type": "broker_statement",
            "profile": "ibkr_flex_xml",
            "institution_id": inst_id,
            "historical_only": hist_only,
            "accounts_updated": res.accounts_updated,
            "holdings_ingested": res.holdings_updated,
            "balance_history_ingested": len(parsed.get("balance_history") or []),
            "transactions_ingested": res.transactions_added,
            "warnings": res.warnings,
        },
    )


def _extract_period_end_date(period_text: str) -> str | None:
    raw = str(period_text or "").strip()
    if not raw:
        return None
    # Typical IBKR Activity CSV: "January 1, 2021 - December 31, 2021" or "2021-01-01 - 2021-12-31"
    part = raw.split(" - ")[-1].strip() if " - " in raw else raw
    parsed = normalize_date_str(part)
    if parsed and ISO_DATE_RE.match(parsed):
        return parsed
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(part, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_ibkr_activity_csv(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse an Interactive Brokers multi-section Activity Statement CSV export."""
    del fx_usd_per_eur
    text = read_bounded_text(path)
    if not text:
        return None

    lines = text.splitlines()
    if len(lines) < 3:
        return None

    # Strict negative-match isolation: require IBKR Activity Statement multi-section header signature
    head_block = "\n".join(lines[:40])
    if "Statement,Header,Field Name,Field Value" not in head_block:
        return None
    if "Interactive Brokers" not in head_block and "Account Information,Header" not in head_block:
        return None

    if "\x00" in text:
        return None
    reader = csv.reader(io.StringIO(text))
    headers_by_section: dict[str, list[str]] = {}
    acct_code = ""
    acct_alias = ""
    acct_raw_type = ""
    acct_ccy = "USD"
    stmt_end_date: str | None = None

    accounts_meta: dict[str, dict[str, str]] = {}
    nav_by_acct: dict[str, dict[str, float | None]] = {}
    holdings: list[dict[str, Any]] = []
    tax_lots: list[dict[str, Any]] = []
    lot_cost_basis_by_key: dict[tuple[str, str], float] = {}
    transactions: list[dict[str, Any]] = []

    try:
        rows_iter = list(reader)
    except csv.Error:
        return None
    if len(rows_iter) > MAX_IBKR_CSV_ROWS:
        return None

    # `Trade` rows itemize the executions of an `Order` row, so only use them when no orders are listed
    trade_rows = [r for r in rows_iter if len(r) >= 3 and r[0].strip() == "Trades" and r[1].strip() == "Data"]
    wanted_trade_rows = "order" if any(r[2].strip().lower() == "order" for r in trade_rows) else "trade"
    seen_signatures: dict[str, int] = {}

    def _tx_hash(signature: str) -> str:
        """Stable hash that keeps genuinely repeated rows apart by their occurrence number."""
        occurrence = seen_signatures.get(signature, 0)
        seen_signatures[signature] = occurrence + 1
        return hashlib.sha256(f"{signature}:{occurrence}".encode()).hexdigest()[:24]

    for row in rows_iter:
        if len(row) < 3:
            continue
        section = row[0].strip()
        row_type = row[1].strip()
        if row_type == "Header":
            headers_by_section[section] = [c.strip() for c in row[2:]]
            if section == "Account Information":
                acct_code = ""
                acct_alias = ""
                acct_raw_type = ""
                acct_ccy = "USD"
            continue
        if row_type != "Data":
            continue

        if section == "Statement" and len(row) >= 4:
            fname = row[2].strip().lower()
            fval = row[3].strip()
            if fname == "period":
                stmt_end_date = _extract_period_end_date(fval) or stmt_end_date
        elif section == "Account Information" and len(row) >= 4:
            fname = row[2].strip().lower()
            fval = row[3].strip()
            if fname == "account" and fval:
                acct_code = fval
            elif fname == "account alias" and fval:
                acct_alias = fval
            elif fname == "account type" and fval:
                acct_raw_type = fval
            elif fname == "base currency" and len(fval) == 3:
                acct_ccy = fval.upper()
            if acct_code:
                accounts_meta[acct_code] = {
                    "alias": acct_alias,
                    "raw_type": acct_raw_type,
                    "currency": acct_ccy,
                }
        elif section == "Net Asset Value":
            hdrs = headers_by_section.get(section, [])
            if not hdrs:
                continue
            vals = dict(zip(hdrs, row[2:], strict=False))
            asset_cls = (vals.get("Asset Class") or "").strip().lower()
            curr_total = parse_number_optional(vals.get("Current Total") or vals.get("Total") or "")
            if curr_total is None:
                continue
            nav_acct = acct_code or "IBKR"
            nav_entry = nav_by_acct.setdefault(nav_acct, {"cash": 0.0, "stock": 0.0, "total": None})
            if asset_cls == "cash":
                nav_entry["cash"] = curr_total
            elif asset_cls in {"stock", "stocks", "options", "bonds", "funds"}:
                nav_entry["stock"] = float(nav_entry["stock"] or 0.0) + curr_total
            elif asset_cls == "total":
                nav_entry["total"] = curr_total
        elif section == "Open Positions":
            hdrs = headers_by_section.get(section, [])
            if not hdrs:
                continue
            vals = dict(zip(hdrs, row[2:], strict=False))
            discriminator = (vals.get("DataDiscriminator") or "Summary").strip().lower()
            sym = (vals.get("Symbol") or "").strip()
            qty = parse_number(vals.get("Quantity") or "") or 0.0
            if not sym or abs(qty) < 1e-9:
                continue
            ccy = _strict_iso_currency(vals.get("Currency"), acct_ccy)
            norm = normalize_ticker_for_yahoo(sym)
            cost_basis = parse_number(vals.get("Cost Basis") or "") or 0.0
            if abs(cost_basis) < 1e-9:
                cost_px = parse_number(vals.get("Cost Price") or vals.get("Open Price") or "") or 0.0
                if abs(cost_px) > 1e-9:
                    mult = parse_number(vals.get("Mult") or "") or 1.0
                    if abs(mult) < 1e-9:
                        mult = 1.0
                    cost_basis = cost_px * qty * mult
            if discriminator == "lot":
                if qty <= 0.0:
                    continue
                open_dt_raw = (vals.get("Open Date/Time") or vals.get("Date/Time") or "").strip()
                open_dt = (
                    _strict_iso_date(open_dt_raw.split(",")[0].split(" ")[0].strip())
                    if open_dt_raw
                    else None
                ) or stmt_end_date or _normalize_ibkr_date(None)
                tax_lots.append(
                    {
                        "account_external_id": acct_code,
                        "normalized_ticker": norm,
                        "acquired_date": open_dt,
                        "quantity": qty,
                        "cost_basis_local": round(cost_basis, 2),
                        "currency": ccy,
                        "fx_rate_at_acquisition": None,
                    }
                )
                lot_cost_basis_by_key[(acct_code, norm)] = lot_cost_basis_by_key.get((acct_code, norm), 0.0) + cost_basis
                continue
            if discriminator not in {"summary", ""}:
                continue
            close_px = parse_number(vals.get("Close Price") or vals.get("Mark Price") or "") or 0.0
            mv = parse_number(vals.get("Value") or "") or (qty * close_px)
            raw_cls = (vals.get("Asset Category") or "").strip().upper() or None
            holdings.append(
                {
                    "account_external_id": acct_code,
                    "as_of_date": stmt_end_date or _normalize_ibkr_date(None),
                    "ticker": sym,
                    "normalized_ticker": norm,
                    "name": sym,
                    "asset_category": _map_ibkr_asset_category(raw_cls, ccy, ticker=sym),
                    "raw_asset_class": raw_cls,
                    "source_category": None,
                    "currency": ccy,
                    "quantity": qty,
                    "cost_basis_local": round(cost_basis, 2),
                    "market_price_local": round(close_px, 6),
                    "market_value_local": round(mv, 2),
                }
            )
        elif section == "Trades":
            hdrs = headers_by_section.get(section, [])
            if not hdrs:
                continue
            vals = dict(zip(hdrs, row[2:], strict=False))
            discriminator = (vals.get("DataDiscriminator") or wanted_trade_rows).strip().lower()
            if discriminator != wanted_trade_rows:
                continue
            sym = (vals.get("Symbol") or "").strip()
            dt_raw = (vals.get("Date/Time") or "").strip()
            qty = parse_number(vals.get("Quantity") or "") or 0.0
            if not sym or not dt_raw or abs(qty) < 1e-9:
                continue
            t_date = _strict_iso_date(dt_raw.split(",")[0].strip())
            if not t_date:
                continue
            proceeds = parse_number(vals.get("Proceeds") or "") or 0.0
            comm = parse_number(vals.get("Comm/Fee") or vals.get("Comm in USD") or "") or 0.0
            net_amt = proceeds + comm
            tx_type = "buy" if qty > 0 else "sell"
            ccy = _strict_iso_currency(vals.get("Currency"), acct_ccy)
            ext_hash = _tx_hash(f"ibkr_csv_trade:{acct_code}:{t_date}:{sym}:{qty}:{net_amt:.2f}")
            transactions.append(
                {
                    "account_external_id": acct_code,
                    "external_tx_id": f"ibkr_csv_{ext_hash}",
                    "booking_date": t_date,
                    "amount_local": round(net_amt, 2),
                    "currency": ccy,
                    "merchant": sym,
                    "description": f"{tx_type.upper()} {abs(qty):g} {sym}",
                    "category": "Investment",
                    "tx_type": tx_type,
                    "normalized_ticker": normalize_ticker_for_yahoo(sym),
                    "quantity": abs(qty),
                }
            )
        elif section == "Deposits & Withdrawals":
            hdrs = headers_by_section.get(section, [])
            if not hdrs:
                continue
            vals = dict(zip(hdrs, row[2:], strict=False))
            dt_raw = (vals.get("Settle Date") or vals.get("Date") or "").strip()
            amt = parse_number_optional(vals.get("Amount") or "")
            if not dt_raw or amt is None or abs(amt) < 1e-9:
                continue
            t_date = _strict_iso_date(dt_raw)
            if not t_date:
                continue
            ccy = _strict_iso_currency(vals.get("Currency"), acct_ccy)
            desc = (vals.get("Description") or "IBKR Transfer").strip()
            tx_type = "deposit" if amt > 0 else "withdrawal"
            ext_hash = _tx_hash(f"ibkr_csv_dep:{acct_code}:{t_date}:{amt:.2f}:{desc}")
            transactions.append(
                {
                    "account_external_id": acct_code,
                    "external_tx_id": f"ibkr_csv_dep_{ext_hash}",
                    "booking_date": t_date,
                    "amount_local": round(amt, 2),
                    "currency": ccy,
                    "merchant": "IBKR Cash",
                    "description": desc,
                    "category": "Transfer",
                    "tx_type": tx_type,
                }
            )

    if not nav_by_acct and not holdings and not transactions:
        return None

    as_of = stmt_end_date or _normalize_ibkr_date(None)
    if not accounts_meta:
        fallback_code = acct_code or "IBKR"
        accounts_meta[fallback_code] = {"alias": acct_alias, "raw_type": acct_raw_type, "currency": acct_ccy}

    accounts: list[dict[str, Any]] = []
    balance_history: list[dict[str, Any]] = []
    for code, meta in accounts_meta.items():
        masked_code = f"...{code[-4:]}" if len(code) > 4 else code
        alias = meta.get("alias") or ""
        raw_t = meta.get("raw_type") or ""
        ccy_a = meta.get("currency") or "USD"
        acct_type, tax_bucket = _map_ibkr_account_type(raw_t, acct_alias=alias or None)
        nav_entry = nav_by_acct.get(code, {})
        n_cash = float(nav_entry.get("cash") or 0.0)
        n_stock = float(nav_entry.get("stock") or 0.0)
        n_total = nav_entry.get("total")
        accounts.append(
            {
                "external_id": code,
                "name": mask_broker_account_name(alias, code, "IBKR") if alias else f"IBKR ({masked_code})",
                "account_type": acct_type,
                "tax_bucket": tax_bucket,
                "currency": ccy_a,
                "balance_local": round(n_cash, 2),
                "balance_as_of": as_of,
            }
        )
        if n_total is not None:
            balance_history.append(
                {
                    "account_external_id": code,
                    "as_of_date": as_of,
                    "currency": ccy_a,
                    "cash_balance_local": round(n_cash, 2),
                    "holdings_value_local": round(n_stock if n_stock != 0.0 else (float(n_total) - n_cash), 2),
                    "total_value_local": round(float(n_total), 2),
                    "source": "ibkr_activity_csv",
                }
            )

    for h in holdings:
        if abs(float(h.get("cost_basis_local") or 0.0)) < 1e-9:
            lot_cb = lot_cost_basis_by_key.get((str(h["account_external_id"]), str(h["normalized_ticker"])), 0.0)
            if abs(lot_cb) > 1e-9:
                h["cost_basis_local"] = round(lot_cb, 2)

    inst_id = _resolve_ibkr_institution_id(repo, conn, account_external_ids=list(accounts_meta.keys()))
    hist_only = _should_use_historical_only(repo, inst_id=inst_id, accounts=accounts, conn=conn)
    parsed_bundle = {
        "accounts": accounts,
        "holdings": holdings,
        "tax_lots": tax_lots,
        "transactions": transactions,
        "balance_history": balance_history,
    }
    res = persist_broker_snapshot(
        repo,
        inst_id=inst_id,
        source_tag="ibkr_activity_csv",
        parsed=parsed_bundle,
        historical_only=hist_only,
        source_document_id=document_id,
        conn=conn,
    )
    return (
        "ibkr_activity_csv",
        {
            "record_type": "broker_statement",
            "profile": "ibkr_activity_csv",
            "institution_id": inst_id,
            "as_of_date": as_of,
            "historical_only": hist_only,
            "accounts_updated": res.accounts_updated,
            "holdings_ingested": res.holdings_updated,
            "balance_history_ingested": len(balance_history),
            "transactions_ingested": res.transactions_added,
            "warnings": res.warnings,
        },
    )
