"""Deterministic Charles Schwab Equity Award Center (EAC) PDF & CSV statement parsers.

Strictly read-only parsers for:
- Schwab Equity Award Center quarterly/annual PDF statements (`Account Statement_YYYY-MM-DD.PDF`)
  containing `Account Summary`, `Stock Transaction Summary` (RSU Deposit / Sale rows with
  `Purchase/Vest Date` and `Acquisition FMV`), and `Cash Transaction Summary`.
- Schwab Equity Award Center hierarchical Transactions CSV exports
  (`EquityAwardsCenter_Transactions_*.csv`) with indented `Award Date / Award ID / Vest Date / Vest FMV`
  and lot-level `Sale` detail rows.

Reconstructs deterministic, deduplicated `tax_lots` (`source='schwab_eac'`) from all persisted
EAC deposit/sale events on the resolved Equity Award Center account, records RSU vests as `buy`
transactions (enabling wash-sale detection), and updates `holdings.cost_basis_local` when open
lots reconcile with the latest holding snapshot.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import sqlite3
import stat
from datetime import date
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from ...util.dates import ISO_DATE_RE
from ..asset_classification import infer_asset_category
from ..broker_snapshot import is_stale_statement_date
from ..market_data import normalize_ticker_for_yahoo
from ._common import normalize_date_str, parse_number, parse_number_optional, read_bounded_text

MAX_EAC_PDF_BYTES = 25 * 1024 * 1024  # 25 MiB defensive cap
MAX_EAC_PDF_PAGES = 100
MAX_EAC_PDF_CHARS = 500_000
MAX_EAC_CSV_ROWS = 100_000
MAX_EAC_CSV_COLS = 64

_PERIOD_RE = re.compile(
    r"For\s*Period\s*:\s*(\d{2}/\d{2}/\d{4})\s*-\s*(\d{2}/\d{2}/\d{4})",
    re.IGNORECASE,
)
_SUMMARY_TICKER_RE = re.compile(
    r"(?:Account\s*Summary|Stock\s*Transaction\s*Summary)\s*:\s*([A-Z][A-Z0-9._-]{0,11})\b"
)
_STOCK_SUMMARY_ROW_RE = re.compile(
    r"^\s*([\d,]+\.\d+)\s+([\d,]+\.\d+)\s+\$([\d,]+\.\d+)\s+\$([\d,]+\.\d+)\s*$"
)
_CASH_SUMMARY_ROW_RE = re.compile(
    r"^\s*\$([\d,]+\.\d+)\s+\$([\d,]+\.\d+)\s+\$([\d,]+\.\d+)\s*$"
)
_STANDALONE_DATE_RE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{2,4})\s*$")
_STANDALONE_TIME_RE = re.compile(r"^\s*\d{2}:\d{2}:\d{2}\s*$")
_STOCK_TX_ROW_RE = re.compile(
    r"^\s*(?:(?P<tx_date>\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{2,4})\s+)?"
    r"(?P<activity>Deposit|Sale|Transfer|Distribution)\s+"
    r"(?P<desc>.+?)\s+"
    r"(?P<vest_date>\d{2}/\d{2}/\d{2,4}|\d{4}-\d{2}-\d{2})\s+"
    r"(?P<purch_px>--|\$[\d,]+\.\d+)\s+"
    r"(?P<acq_fmv>--|\$[\d,]+\.\d+)\s+"
    r"(?P<sub_fmv>--|\$[\d,]+\.\d+)\s+"
    r"(?P<shares>\(?[\d,]+\.\d+\)?)\s+"
    r"(?P<sale_px>--|\$[\d,]+\.\d+)\s+"
    r"(?P<proceeds>--|\$[\d,]+\.\d+)\s*$",
    re.IGNORECASE,
)
_CASH_TX_ROW_RE = re.compile(
    r"^\s*(?:(?P<tx_date>\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{2,4})\s+)?"
    r"(?P<amount>--|\(?\$[\d,]+\.\d+\)?)\s+"
    r"(?P<desc>[A-Za-z][A-Za-z0-9 _/-]*?)\s+"
    r"(?P<fee>--|\(?\$[\d,]+\.\d+\)?)\s*$"
)
_DESC_META_RE = re.compile(
    r"vest=(?P<vest>\d{4}-\d{2}-\d{2})\s+fmv=(?P<fmv>\d+(?:\.\d+)?)\s+qty=(?P<qty>\d+(?:\.\d+)?)"
    r"(?:\s+px=(?P<px>\d+(?:\.\d+)?))?"
)


def _parse_eac_date(raw: str | None) -> str | None:
    cleaned = str(raw or "").strip().split(" ")[0].strip()
    if not cleaned:
        return None
    if ISO_DATE_RE.match(cleaned):
        try:
            date.fromisoformat(cleaned)
            return cleaned
        except ValueError:
            return None
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", cleaned)
    if m:
        mm, dd, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if yy < 100:
            yy += 2000 if yy < 70 else 1900
        try:
            return date(yy, mm, dd).isoformat()
        except ValueError:
            return None
    normalized = normalize_date_str(cleaned)
    if normalized and ISO_DATE_RE.match(normalized):
        return normalized
    return None


def _parse_money_cell(raw: str | None) -> float | None:
    s = str(raw or "").strip()
    if not s or s == "--":
        return None
    return parse_number_optional(s)


def _first_col_wins_dict(headers: list[str], cells: list[str]) -> dict[str, str]:
    """Map header names to cell values using first-column-wins semantics on duplicate headers."""
    out: dict[str, str] = {}
    for h, val in zip(headers, cells, strict=False):
        if h and h not in out:
            out[h] = val.strip()
    return out


def _resolve_schwab_eac_account(
    repo: LedgerRepository,
    conn: sqlite3.Connection,
) -> tuple[str, str]:
    """Resolve `(account_id, institution_id)` for Schwab Equity Award Center without creating duplicates.

    Checks both active and inactive rows so a previously deactivated account is reactivated in-place
    without wiping its stored balance, and attaches newly created accounts only to non-aggregator
    Schwab institutions (locking `institution_locked = 1`) or `statement_imports`.
    """
    existing = conn.execute(
        """
        SELECT id, institution_id, active
        FROM accounts
        WHERE id = 'schwab_equity_awards'
           OR (LOWER(name) LIKE '%equity award%' AND LOWER(institution_id) LIKE '%schwab%')
        ORDER BY active DESC, CASE WHEN id = 'schwab_equity_awards' THEN 0 ELSE 1 END, id
        LIMIT 1
        """
    ).fetchone()
    if existing is not None:
        acc_id = str(existing["id"])
        inst_id = str(existing["institution_id"])
        if not existing["active"]:
            repo.prepare_account_reactivation(conn, acc_id)
            conn.execute("UPDATE accounts SET active = 1 WHERE id = ?", (acc_id,))
        return acc_id, inst_id

    inst_row = conn.execute(
        """
        SELECT id
        FROM institutions
        WHERE enabled = 1
          AND connector_type IN ('browser_fallback', 'schwab_api', 'schwab_mcp')
          AND (LOWER(id) = 'schwab' OR LOWER(name) LIKE '%schwab%' OR connector_type IN ('schwab_api', 'schwab_mcp'))
        ORDER BY CASE WHEN LOWER(id) = 'schwab' THEN 0 ELSE 1 END, id
        LIMIT 1
        """
    ).fetchone()
    if inst_row is not None:
        inst_id = str(inst_row["id"])
    else:
        inst_id = "statement_imports"
        if conn.execute("SELECT 1 FROM institutions WHERE id = ?", (inst_id,)).fetchone() is None:
            repo.upsert_institution(
                {
                    "id": inst_id,
                    "name": "Imported Statements",
                    "connector_type": "gdrive_folder",
                    "country_group": "GLOBAL",
                    "require_vpn_match": False,
                    "enabled": True,
                },
                conn=conn,
            )

    account_id = "schwab_equity_awards"
    repo.upsert_account(
        {
            "id": account_id,
            "institution_id": inst_id,
            "external_id": None,
            "name": "Schwab Equity Award Center",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
            "balance_as_of": None,
            "institution_locked": inst_id != "statement_imports",
            "origin_institution_id": "statement_imports" if inst_id != "statement_imports" else None,
        },
        conn=conn,
    )
    return account_id, inst_id


def _rebuild_schwab_eac_tax_lots(
    repo: LedgerRepository,
    *,
    account_id: str,
    ticker: str,
    conn: sqlite3.Connection,
) -> dict[str, Any]:
    """Deterministically rebuild `tax_lots` (`source='schwab_eac'`) from all persisted EAC deposit/sale txs."""
    rows = conn.execute(
        """
        SELECT id, external_tx_id, booking_date, amount_local, currency, description,
               tx_type, normalized_ticker, quantity, source_document_id
        FROM transactions
        WHERE account_id = ?
          AND normalized_ticker = ?
          AND (external_tx_id LIKE 'schwab_eac_dep_%' OR external_tx_id LIKE 'schwab_eac_sale_%')
        ORDER BY booking_date ASC,
                 CASE WHEN external_tx_id LIKE 'schwab_eac_dep_%' THEN 0 ELSE 1 END ASC,
                 id ASC
        """,
        (account_id, ticker),
    ).fetchall()

    open_lots: list[dict[str, Any]] = []
    closed_lots: list[dict[str, Any]] = []
    unmatched_sold_shares = 0.0

    for r in rows:
        ext_id = str(r["external_tx_id"] or "")
        desc = str(r["description"] or "")
        m = _DESC_META_RE.search(desc)
        if not m:
            continue
        vest_date = m.group("vest")
        fmv = float(m.group("fmv"))
        qty = float(m.group("qty"))
        sale_px = float(m.group("px")) if m.group("px") else 0.0
        if qty <= 1e-9:
            continue
        tx_date = str(r["booking_date"])
        ccy = str(r["currency"] or "USD").upper()
        doc_id = r["source_document_id"]

        if ext_id.startswith("schwab_eac_dep_"):
            open_lots.append(
                {
                    "acquired_date": vest_date,
                    "quantity": qty,
                    "unit_basis": fmv,
                    "currency": ccy,
                    "source_document_id": doc_id,
                }
            )
        elif ext_id.startswith("schwab_eac_sale_"):
            remaining = qty
            # Match priority: (1) exact vest_date + unit_basis within $0.02, (2) exact vest_date, (3) FIFO
            for match_pass in (0, 1, 2):
                if remaining <= 1e-6:
                    break
                for lot in open_lots:
                    if remaining <= 1e-6:
                        break
                    lot_qty = float(lot["quantity"])
                    if lot_qty <= 1e-6:
                        continue
                    if match_pass == 0 and not (
                        lot["acquired_date"] == vest_date and abs(float(lot["unit_basis"]) - fmv) <= 0.02
                    ):
                        continue
                    if match_pass == 1 and lot["acquired_date"] != vest_date:
                        continue
                    take = min(lot_qty, remaining)
                    lot["quantity"] = lot_qty - take
                    remaining -= take
                    basis_used = round(take * float(lot["unit_basis"]), 2)
                    proceeds_val = round(take * sale_px, 2) if sale_px > 0 else round(abs(float(r["amount_local"] or 0.0)) * (take / qty), 2)
                    closed_lots.append(
                        {
                            "acquired_date": lot["acquired_date"],
                            "quantity": round(take, 6),
                            "cost_basis_local": basis_used,
                            "currency": lot["currency"],
                            "disposed_date": tx_date,
                            "proceeds_usd": proceeds_val,
                            "source_document_id": doc_id,
                        }
                    )
            if remaining > 1e-4:
                unmatched_sold_shares += remaining

    conn.execute(
        "DELETE FROM tax_lots WHERE account_id = ? AND normalized_ticker = ? AND source = 'schwab_eac'",
        (account_id, ticker),
    )

    surviving_open = [lot for lot in open_lots if float(lot["quantity"]) > 1e-6]
    total_open_qty = 0.0
    total_open_basis = 0.0
    for lot in surviving_open:
        q = round(float(lot["quantity"]), 6)
        cb = round(q * float(lot["unit_basis"]), 2)
        total_open_qty += q
        total_open_basis += cb
        conn.execute(
            """
            INSERT INTO tax_lots (
                account_id, normalized_ticker, acquired_date, quantity,
                cost_basis_local, currency, fx_rate_at_acquisition,
                cost_basis_usd, is_open, disposed_date, proceeds_usd,
                source, source_document_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, NULL, 'schwab_eac', ?)
            """,
            (
                account_id,
                ticker,
                lot["acquired_date"],
                q,
                cb,
                lot["currency"],
                1.0 if lot["currency"] == "USD" else None,
                cb,
                lot["source_document_id"],
            ),
        )

    for clot in closed_lots:
        conn.execute(
            """
            INSERT INTO tax_lots (
                account_id, normalized_ticker, acquired_date, quantity,
                cost_basis_local, currency, fx_rate_at_acquisition,
                cost_basis_usd, is_open, disposed_date, proceeds_usd,
                source, source_document_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'schwab_eac', ?)
            """,
            (
                account_id,
                ticker,
                clot["acquired_date"],
                clot["quantity"],
                clot["cost_basis_local"],
                clot["currency"],
                1.0 if clot["currency"] == "USD" else None,
                clot["cost_basis_local"],
                clot["disposed_date"],
                clot["proceeds_usd"],
                clot["source_document_id"],
            ),
        )

    warnings: list[str] = []
    if unmatched_sold_shares > 1e-4:
        warnings.append(
            f"Schwab EAC ({ticker}): {unmatched_sold_shares:.4f} sold shares had no matching prior deposit lot "
            "(likely vested before the earliest imported statement)."
        )

    # Reconcile aggregate cost_basis_local onto the latest holding row when share counts match closely
    latest_h = conn.execute(
        """
        SELECT id, as_of_date, quantity, cost_basis_local
        FROM holdings
        WHERE account_id = ? AND normalized_ticker = ?
        ORDER BY as_of_date DESC
        LIMIT 1
        """,
        (account_id, ticker),
    ).fetchone()
    holding_basis_updated = False
    if latest_h is not None and total_open_qty > 1e-6:
        held_qty = float(latest_h["quantity"] or 0.0)
        tol = max(0.05, held_qty * 0.01)
        if held_qty > 1e-6 and abs(total_open_qty - held_qty) <= tol:
            conn.execute(
                "UPDATE holdings SET cost_basis_local = ? WHERE id = ?",
                (round(total_open_basis, 2), int(latest_h["id"])),
            )
            holding_basis_updated = True
        elif held_qty > 1e-6:
            diff = held_qty - total_open_qty
            warnings.append(
                f"Schwab EAC ({ticker}): reconstructed {total_open_qty:.4f} open shares across {len(surviving_open)} lot(s) "
                f"vs. {held_qty:.4f} held shares (delta {diff:+.4f} shares from unimported quarters/vests or pre-split lots). "
                "Export a full Equity Awards Center Transactions CSV to reconcile 100% of shares."
            )

    return {
        "open_lots_count": len(surviving_open),
        "closed_lots_count": len(closed_lots),
        "open_shares": round(total_open_qty, 6),
        "open_cost_basis_usd": round(total_open_basis, 2),
        "holding_basis_updated": holding_basis_updated,
        "warnings": warnings,
    }


def _persist_eac_bundle(
    repo: LedgerRepository,
    *,
    profile: str,
    ticker: str,
    period_end: str | None,
    closing_shares: float | None,
    closing_price: float | None,
    closing_value: float | None,
    closing_cash: float | None,
    lot_events: list[dict[str, Any]],
    cash_events: list[dict[str, Any]],
    document_id: int,
    fx_usd_per_eur: float,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]]:
    account_id, inst_id = _resolve_schwab_eac_account(repo, conn)
    norm_ticker = normalize_ticker_for_yahoo(ticker)
    warnings: list[str] = []

    # 1. Persist balance history & non-clobbering live holding snapshot when summary is available
    if period_end and (closing_value is not None or closing_cash is not None):
        h_val = float(closing_value or 0.0)
        c_val = float(closing_cash or 0.0)
        repo.upsert_account_balance_history(
            {
                "account_id": account_id,
                "as_of_date": period_end,
                "currency": "USD",
                "cash_balance_local": round(c_val, 2),
                "holdings_value_local": round(h_val, 2),
                "total_value_local": round(h_val + c_val, 2),
                "source": profile,
                "source_document_id": document_id,
            },
            conn=conn,
        )

        # Only update live account/holding if statement is recent and strictly newer than stored data
        if not is_stale_statement_date(period_end):
            existing_acc = repo.get_account(account_id, conn=conn)
            prev_bal_dt = str(existing_acc.get("balance_as_of") or "") if existing_acc else ""
            if closing_cash is not None and (not prev_bal_dt or period_end >= prev_bal_dt):
                repo.upsert_account(
                    {
                        "id": account_id,
                        "institution_id": inst_id,
                        "external_id": existing_acc.get("external_id") if existing_acc else None,
                        "name": existing_acc["name"] if existing_acc else "Schwab Equity Award Center",
                        "account_type": existing_acc["account_type"] if existing_acc else "taxable",
                        "tax_bucket": existing_acc["tax_bucket"] if existing_acc else "taxable",
                        "currency": "USD",
                        "balance_local": round(c_val, 2),
                        "balance_as_of": period_end,
                    },
                    conn=conn,
                )
            if closing_shares is not None:
                max_h_row = conn.execute(
                    "SELECT MAX(as_of_date) AS max_dt FROM holdings WHERE account_id = ?",
                    (account_id,),
                ).fetchone()
                max_h_dt = str(max_h_row["max_dt"]) if (max_h_row and max_h_row["max_dt"]) else ""
                if not max_h_dt or period_end >= max_h_dt:
                    if closing_shares > 1e-9 and closing_price is not None and closing_price > 0:
                        existing_cb_row = conn.execute(
                            """
                            SELECT cost_basis_local
                            FROM holdings
                            WHERE account_id = ? AND normalized_ticker = ? AND cost_basis_local > 0
                            ORDER BY CASE WHEN as_of_date = ? THEN 0 ELSE 1 END, as_of_date DESC
                            LIMIT 1
                            """,
                            (account_id, norm_ticker, period_end),
                        ).fetchone()
                        preserved_cb = float(existing_cb_row["cost_basis_local"]) if existing_cb_row else 0.0
                        mv_usd = round(h_val if h_val > 0 else closing_shares * closing_price, 2)
                        mv_eur = round(mv_usd / fx_usd_per_eur, 2) if fx_usd_per_eur > 0 else mv_usd
                        repo.upsert_holding(
                            {
                                "account_id": account_id,
                                "as_of_date": period_end,
                                "ticker": ticker,
                                "normalized_ticker": norm_ticker,
                                "name": f"{ticker} (Vested RSU)",
                                "asset_category": infer_asset_category(ticker, currency="USD"),
                                "currency": "USD",
                                "quantity": round(closing_shares, 6),
                                "cost_basis_local": preserved_cb,
                                "market_price_local": round(closing_price, 6),
                                "market_value_local": mv_usd,
                                "market_value_usd": mv_usd,
                                "market_value_eur": mv_eur,
                                "source": profile,
                                "source_document_id": document_id,
                            },
                            conn=conn,
                        )
                    elif abs(closing_shares) < 1e-9:
                        prior_nonzero = conn.execute(
                            "SELECT 1 FROM holdings WHERE account_id = ? AND ABS(quantity) > 1e-9 LIMIT 1",
                            (account_id,),
                        ).fetchone()
                        if prior_nonzero is not None:
                            repo.upsert_holding(
                                {
                                    "account_id": account_id,
                                    "as_of_date": period_end,
                                    "ticker": "CASH:ZERO",
                                    "normalized_ticker": "CASH:ZERO",
                                    "name": "No Open Positions",
                                    "asset_category": "Cash",
                                    "raw_asset_class": "CASH",
                                    "currency": "USD",
                                    "quantity": 0.0,
                                    "cost_basis_local": 0.0,
                                    "market_price_local": 0.0,
                                    "market_value_local": 0.0,
                                    "market_value_usd": 0.0,
                                    "market_value_eur": 0.0,
                                    "source": profile,
                                    "source_document_id": document_id,
                                },
                                conn=conn,
                            )

    # 2. Persist deduplicated deposit/sale lot events into `transactions` (preserving per-event ticker)
    seen_event_occ: dict[str, int] = {}
    lot_txs_ingested = 0
    touched_tickers: set[str] = {norm_ticker}
    for ev in lot_events:
        kind = ev["kind"]  # "deposit" or "sale"
        ev_ticker = normalize_ticker_for_yahoo(str(ev.get("ticker") or ticker).strip().upper())
        touched_tickers.add(ev_ticker)
        tx_date = ev["tx_date"]
        vest_date = ev["vest_date"]
        qty = float(ev["quantity"])
        fmv = float(ev["fmv"])
        grant_id = str(ev.get("grant_id") or "RSU").strip()
        sig = f"{account_id}:{ev_ticker}:{kind}:{tx_date}:{vest_date}:{qty:.4f}:{fmv:.4f}"
        occ = seen_event_occ.get(sig, 0)
        seen_event_occ[sig] = occ + 1
        digest = hashlib.sha256(f"{sig}:{occ}".encode()).hexdigest()[:24]

        if kind == "deposit":
            ext_id = f"schwab_eac_dep_{digest}"
            amt_local = -round(qty * fmv, 2)
            desc = f"RSU Vest {grant_id} vest={vest_date} fmv={fmv:.4f} qty={qty:.4f}"
            tx_type = "buy"
        else:
            ext_id = f"schwab_eac_sale_{digest}"
            sale_px = float(ev.get("sale_price") or 0.0)
            proceeds = float(ev.get("proceeds") or round(qty * sale_px, 2))
            amt_local = round(abs(proceeds), 2)
            desc = f"RSU Sale {grant_id} vest={vest_date} fmv={fmv:.4f} qty={qty:.4f} px={sale_px:.4f}"
            tx_type = "sell"

        amt_eur = round(amt_local / fx_usd_per_eur, 2) if fx_usd_per_eur > 0 else amt_local
        repo.upsert_transaction(
            {
                "account_id": account_id,
                "external_tx_id": ext_id,
                "booking_date": tx_date,
                "amount_local": amt_local,
                "currency": "USD",
                "amount_usd": amt_local,
                "amount_eur": amt_eur,
                "merchant": ev_ticker,
                "description": desc,
                "category": "Investment",
                "tx_type": tx_type,
                "normalized_ticker": ev_ticker,
                "quantity": round(qty, 6),
                "source": profile,
                "source_document_id": document_id,
            },
            conn=conn,
        )
        # Paired external contribution leg for RSU vests so TWR/XIRR treats newly vested FMV
        # as an external inflow rather than inflated market return (mirrors troweprice_csv two-leg pattern)
        if kind == "deposit" and abs(amt_local) > 1e-9:
            contrib_usd = abs(amt_local)
            contrib_eur = round(contrib_usd / fx_usd_per_eur, 2) if fx_usd_per_eur > 0 else contrib_usd
            repo.upsert_transaction(
                {
                    "account_id": account_id,
                    "external_tx_id": f"schwab_eac_vest_contrib_{digest}",
                    "booking_date": tx_date,
                    "amount_local": contrib_usd,
                    "currency": "USD",
                    "amount_usd": contrib_usd,
                    "amount_eur": contrib_eur,
                    "merchant": ev_ticker,
                    "description": f"RSU Vest Contribution {grant_id} ({ev_ticker})",
                    "category": "Transfer",
                    "tx_type": "deposit",
                    "normalized_ticker": None,
                    "quantity": None,
                    "source": profile,
                    "source_document_id": document_id,
                },
                conn=conn,
            )
        lot_txs_ingested += 1

    # 3. Persist deduplicated cash transactions (dividends, fees, journals)
    seen_cash_occ: dict[str, int] = {}
    cash_txs_ingested = 0
    for cev in cash_events:
        tx_date = cev["tx_date"]
        amt_local = round(float(cev["amount"]), 2)
        desc = str(cev["description"]).strip()
        tx_type = str(cev["tx_type"])
        cat = str(cev["category"])
        cev_ticker = normalize_ticker_for_yahoo(str(cev.get("ticker") or ticker).strip().upper())
        # Key strictly on format-independent fields (no free-text description) so PDF + CSV dedup identically
        sig = f"{account_id}:{tx_date}:{tx_type}:{amt_local:.2f}"
        occ = seen_cash_occ.get(sig, 0)
        seen_cash_occ[sig] = occ + 1
        digest = hashlib.sha256(f"{sig}:{occ}".encode()).hexdigest()[:24]
        amt_eur = round(amt_local / fx_usd_per_eur, 2) if fx_usd_per_eur > 0 else amt_local
        repo.upsert_transaction(
            {
                "account_id": account_id,
                "external_tx_id": f"schwab_eac_cash_{digest}",
                "booking_date": tx_date,
                "amount_local": amt_local,
                "currency": "USD",
                "amount_usd": amt_local,
                "amount_eur": amt_eur,
                "merchant": cev_ticker if tx_type == "dividend" else "Schwab EAC",
                "description": desc,
                "category": cat,
                "tx_type": tx_type,
                "normalized_ticker": cev_ticker if tx_type == "dividend" else None,
                "source": profile,
                "source_document_id": document_id,
            },
            conn=conn,
        )
        cash_txs_ingested += 1

    # 4. Deterministically rebuild tax_lots per distinct ticker from all persisted EAC events
    total_open_lots = 0
    total_closed_lots = 0
    total_open_shares = 0.0
    total_open_basis = 0.0
    any_basis_updated = False
    for tkr in sorted(touched_tickers):
        lot_summary = _rebuild_schwab_eac_tax_lots(
            repo,
            account_id=account_id,
            ticker=tkr,
            conn=conn,
        )
        total_open_lots += int(lot_summary["open_lots_count"])
        total_closed_lots += int(lot_summary["closed_lots_count"])
        total_open_shares += float(lot_summary["open_shares"])
        total_open_basis += float(lot_summary["open_cost_basis_usd"])
        any_basis_updated = any_basis_updated or bool(lot_summary["holding_basis_updated"])
        warnings.extend(lot_summary["warnings"])

    return (
        profile,
        {
            "record_type": "schwab_eac_statement",
            "profile": profile,
            "institution_id": inst_id,
            "account_id": account_id,
            "ticker": norm_ticker,
            "tickers": sorted(touched_tickers),
            "period_end": period_end,
            "lot_events_ingested": lot_txs_ingested,
            "cash_events_ingested": cash_txs_ingested,
            "open_lots_count": total_open_lots,
            "closed_lots_count": total_closed_lots,
            "open_shares": round(total_open_shares, 6),
            "open_cost_basis_usd": round(total_open_basis, 2),
            "holding_basis_updated": any_basis_updated,
            "warnings": warnings,
        },
    )


def parse_schwab_eac_pdf(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse a Charles Schwab Equity Award Center quarterly/annual PDF statement."""
    del parser_hint
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_EAC_PDF_BYTES:
            return None
    except OSError:
        return None

    try:
        import pdfplumber
    except ImportError:
        return None

    page_texts: list[str] = []
    total_chars = 0
    try:
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages[:MAX_EAC_PDF_PAGES]:
                p_txt = page.extract_text() or ""
                total_chars += len(p_txt)
                if total_chars > MAX_EAC_PDF_CHARS:
                    return None
                page_texts.append(p_txt)
    except Exception:  # noqa: BLE001
        return None

    full_text = "\n".join(page_texts)
    if not full_text.strip():
        return None

    # Strict negative-match isolation: require Schwab EAC signature markers
    has_tx_header = bool(re.search(r"Stock\s*Transaction\s*Summary\s*:", full_text, re.IGNORECASE))
    has_summary_header = bool(
        re.search(r"Account\s*Summary\s*:", full_text, re.IGNORECASE)
        and re.search(r"Stock\s*Summary\s*:", full_text, re.IGNORECASE)
    )
    has_schwab_marker = bool(
        re.search(r"Charles\s*Schwab|Acquisition\s*FMV|Subscription\s*FMV", full_text, re.IGNORECASE)
    )
    if not ((has_tx_header or has_summary_header) and has_schwab_marker):
        return None

    # Extract ticker
    ticker_m = _SUMMARY_TICKER_RE.search(full_text)
    if not ticker_m:
        return None
    ticker = ticker_m.group(1).strip().upper()

    # Extract statement period end date
    period_end: str | None = None
    period_m = _PERIOD_RE.search(page_texts[0] if page_texts else full_text)
    if period_m:
        period_end = _parse_eac_date(period_m.group(2))

    # Extract Page 1 Stock Summary & Cash Summary
    closing_shares: float | None = None
    closing_price: float | None = None
    closing_value: float | None = None
    closing_cash: float | None = None
    if page_texts:
        p1_lines = page_texts[0].splitlines()
        section = ""
        for line in p1_lines:
            stripped = line.strip()
            if re.search(r"^Stock\s*Summary\s*:", stripped, re.IGNORECASE):
                section = "stock"
                continue
            if re.search(r"^Cash\s*Summary\s*:", stripped, re.IGNORECASE):
                section = "cash"
                continue
            if section == "stock":
                sm = _STOCK_SUMMARY_ROW_RE.match(stripped)
                if sm:
                    closing_shares = parse_number(sm.group(2))
                    closing_price = parse_number(sm.group(3))
                    closing_value = parse_number(sm.group(4))
                    section = ""
            elif section == "cash":
                cm = _CASH_SUMMARY_ROW_RE.match(stripped)
                if cm:
                    closing_cash = parse_number(cm.group(2))
                    section = ""

    # Parse Stock Transaction Summary & Cash Transaction Summary across all pages
    # (keep `mode` across continuation pages that omit the repeated section header)
    lot_events: list[dict[str, Any]] = []
    cash_events: list[dict[str, Any]] = []
    mode = ""
    pending_date: str | None = None
    for p_text in page_texts:
        lines = p_text.splitlines()
        pending_date = None
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if re.search(r"^Stock\s*Transaction\s*Summary\s*:", stripped, re.IGNORECASE):
                mode = "stock_tx"
                pending_date = None
                continue
            if re.search(r"^Cash\s*Transaction\s*Summary", stripped, re.IGNORECASE):
                mode = "cash_tx"
                pending_date = None
                continue
            if re.search(r"^(?:Terms\s+and\s+Conditions|Account\s*Summary\s*:)", stripped, re.IGNORECASE):
                mode = ""
                pending_date = None
                continue
            if stripped.startswith("©") or re.match(r"^Page\s*\d+\s*of\s*\d+$", stripped, re.IGNORECASE):
                pending_date = None
                continue
            if _STANDALONE_TIME_RE.match(stripped):
                continue

            if mode == "stock_tx":
                dm = _STANDALONE_DATE_RE.match(stripped)
                if dm:
                    pending_date = _parse_eac_date(dm.group(1))
                    continue
                tm = _STOCK_TX_ROW_RE.match(stripped)
                if not tm:
                    continue
                tx_date = _parse_eac_date(tm.group("tx_date")) or pending_date
                pending_date = None
                vest_date = _parse_eac_date(tm.group("vest_date"))
                if not tx_date or not vest_date:
                    continue
                activity = tm.group("activity").strip().lower()
                if activity not in {"deposit", "sale"}:
                    continue
                fmv = _parse_money_cell(tm.group("acq_fmv")) or _parse_money_cell(tm.group("purch_px")) or 0.0
                shares_raw = parse_number_optional(tm.group("shares"))
                if shares_raw is None or abs(shares_raw) < 1e-9:
                    continue
                qty = abs(shares_raw)
                sale_px = _parse_money_cell(tm.group("sale_px")) or 0.0
                proceeds = _parse_money_cell(tm.group("proceeds"))
                lot_events.append(
                    {
                        "kind": activity,
                        "tx_date": tx_date,
                        "vest_date": vest_date,
                        "grant_id": tm.group("desc").strip(),
                        "quantity": qty,
                        "fmv": fmv,
                        "sale_price": sale_px,
                        "proceeds": proceeds if proceeds is not None else round(qty * sale_px, 2),
                    }
                )
            elif mode == "cash_tx":
                dm = _STANDALONE_DATE_RE.match(stripped)
                if dm:
                    pending_date = _parse_eac_date(dm.group(1))
                    continue
                cm = _CASH_TX_ROW_RE.match(stripped)
                if not cm:
                    continue
                tx_date = _parse_eac_date(cm.group("tx_date")) or pending_date
                pending_date = None
                if not tx_date:
                    continue
                desc = cm.group("desc").strip()
                desc_l = desc.lower().replace(" ", "")
                amt = _parse_money_cell(cm.group("amount"))
                fee = _parse_money_cell(cm.group("fee"))
                if "dividend" in desc_l and amt is not None and abs(amt) > 1e-9:
                    cash_events.append(
                        {"tx_date": tx_date, "amount": amt, "description": desc, "tx_type": "dividend", "category": "Dividends"}
                    )
                elif "journal" in desc_l and amt is not None and abs(amt) > 1e-9:
                    cash_events.append(
                        {
                            "tx_date": tx_date,
                            "amount": amt,
                            "description": desc,
                            "tx_type": "withdrawal" if amt < 0 else "deposit",
                            "category": "Transfer",
                        }
                    )
                elif "fee" in desc_l and fee is not None and abs(fee) > 1e-9:
                    cash_events.append(
                        {"tx_date": tx_date, "amount": -abs(fee), "description": desc, "tx_type": "fee", "category": "Fees"}
                    )

    if not lot_events and not cash_events and period_end is None:
        return None

    return _persist_eac_bundle(
        repo,
        profile="schwab_eac_pdf",
        ticker=ticker,
        period_end=period_end,
        closing_shares=closing_shares,
        closing_price=closing_price,
        closing_value=closing_value,
        closing_cash=closing_cash,
        lot_events=lot_events,
        cash_events=cash_events,
        document_id=document_id,
        fx_usd_per_eur=fx_usd_per_eur,
        conn=conn,
    )


def parse_schwab_eac_csv(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse a Charles Schwab Equity Award Center hierarchical Transactions CSV export."""
    text = read_bounded_text(path)
    if not text or "\x00" in text:
        return None

    lines = text.splitlines()
    if len(lines) < 3:
        return None

    head_block = "\n".join(lines[:10]).lower()
    head_compact = re.sub(r"[\s_]+", "", head_block)
    has_title = "equity awards center" in head_block
    has_parent_cols = (
        "disbursementelection" in head_compact
        and "action" in head_compact
        and "symbol" in head_compact
    )
    if not (has_title or has_parent_cols):
        return None

    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error:
        return None
    if len(rows) > MAX_EAC_CSV_ROWS or any(len(r) > MAX_EAC_CSV_COLS for r in rows):
        return None

    # Locate parent header row (supports both legacy spaced headers and 2026 compact CamelCase headers)
    header_idx: int | None = None
    parent_headers: list[str] = []
    for idx, row in enumerate(rows[:10]):
        norm_cols = [re.sub(r"[\s_]+", "", c.strip().lower()) for c in row]
        if "date" in norm_cols and "action" in norm_cols and "symbol" in norm_cols:
            header_idx = idx
            parent_headers = norm_cols
            break
    if header_idx is None:
        return None

    is_flat_eac_header = "vestdate" in parent_headers and (
        "vestfairmarketvalue" in parent_headers or "vestfmv" in parent_headers
    )
    # Require either the EAC title, flat 2026 EAC columns, or an indented ("Vest Date" + "Vest FMV") sub-header
    has_vest_subrow = any(
        len(r) >= 4
        and not r[0].strip()
        and (
            "vestdate" in {re.sub(r"[\s_]+", "", c.strip().lower()) for c in r}
            and (
                "vestfmv" in {re.sub(r"[\s_]+", "", c.strip().lower()) for c in r}
                or "vestfairmarketvalue" in {re.sub(r"[\s_]+", "", c.strip().lower()) for c in r}
            )
        )
        for r in rows[header_idx + 1 :]
    )
    if not (has_title or is_flat_eac_header or has_vest_subrow):
        return None

    lot_events: list[dict[str, Any]] = []
    cash_events: list[dict[str, Any]] = []
    primary_ticker: str | None = None

    current_parent: dict[str, Any] | None = None
    sub_headers: list[str] = []

    for row in rows[header_idx + 1 :]:
        if not any(c.strip() for c in row):
            continue
        first_cell = row[0].strip()
        if first_cell:
            # Parent transaction row
            sub_headers = []
            vals = _first_col_wins_dict(parent_headers, row)
            tx_date = _parse_eac_date(vals.get("date"))
            action = (vals.get("action") or "").strip().lower()
            symbol = (vals.get("symbol") or "").strip().upper()
            if symbol and primary_ticker is None:
                primary_ticker = symbol
            qty = parse_number_optional(vals.get("quantity") or "")
            amt = parse_number_optional(vals.get("amount") or "")
            desc = (vals.get("description") or action).strip()
            current_parent = {
                "tx_date": tx_date,
                "action": action,
                "symbol": symbol,
                "quantity": qty,
                "amount": amt,
                "description": desc,
            }
            if tx_date and action in {"journal", "wire", "transfer"} and amt is not None and abs(amt) > 1e-9:
                cash_events.append(
                    {
                        "tx_date": tx_date,
                        "amount": amt,
                        "description": desc,
                        "tx_type": "withdrawal" if amt < 0 else "deposit",
                        "category": "Transfer",
                        "ticker": symbol or primary_ticker,
                    }
                )
            elif tx_date and "dividend" in action and amt is not None and abs(amt) > 1e-9:
                cash_events.append(
                    {
                        "tx_date": tx_date,
                        "amount": amt,
                        "description": desc,
                        "tx_type": "dividend",
                        "category": "Dividends",
                        "ticker": symbol or primary_ticker,
                    }
                )
            if is_flat_eac_header and tx_date and action in {"deposit", "sale"}:
                inline_sym = (symbol or primary_ticker or "").strip().upper()
                inline_vest_dt = _parse_eac_date(vals.get("vestdate"))
                inline_vest_fmv = _parse_money_cell(vals.get("vestfmv") or vals.get("vestfairmarketvalue"))
                if inline_sym and inline_vest_dt and inline_vest_fmv is not None and inline_vest_fmv > 0.0:
                    if action == "deposit":
                        inline_dep_qty = parse_number_optional(vals.get("shares") or "")
                        if inline_dep_qty is None:
                            inline_dep_qty = qty
                        if inline_dep_qty is not None and abs(float(inline_dep_qty)) > 1e-9:
                            lot_events.append(
                                {
                                    "kind": "deposit",
                                    "ticker": inline_sym,
                                    "tx_date": tx_date,
                                    "vest_date": inline_vest_dt,
                                    "grant_id": (vals.get("awardid") or vals.get("grantid") or "RSU").strip(),
                                    "quantity": abs(float(inline_dep_qty)),
                                    "fmv": abs(float(inline_vest_fmv)),
                                    "sale_price": 0.0,
                                    "proceeds": 0.0,
                                }
                            )
                    elif action == "sale":
                        inline_sold_qty = parse_number_optional(vals.get("shares") or "")
                        if inline_sold_qty is None:
                            inline_sold_qty = qty
                        if inline_sold_qty is not None and abs(float(inline_sold_qty)) > 1e-9:
                            sale_px = _parse_money_cell(vals.get("saleprice")) or 0.0
                            proceeds = _parse_money_cell(vals.get("grossproceeds"))
                            lot_events.append(
                                {
                                    "kind": "sale",
                                    "ticker": inline_sym,
                                    "tx_date": tx_date,
                                    "vest_date": inline_vest_dt,
                                    "grant_id": (vals.get("grantid") or vals.get("awardid") or "RSU").strip(),
                                    "quantity": abs(float(inline_sold_qty)),
                                    "fmv": abs(float(inline_vest_fmv)),
                                    "sale_price": abs(float(sale_px)),
                                    "proceeds": abs(float(proceeds)) if proceeds is not None else round(abs(float(inline_sold_qty)) * abs(float(sale_px)), 2),
                                }
                            )
            continue

        # Indented sub-row (empty first cell)
        if current_parent is None:
            continue
        lower_cells = [re.sub(r"[\s_]+", "", c.strip().lower()) for c in row[1:]]
        if "vestdate" in lower_cells and ("vestfmv" in lower_cells or "vestfairmarketvalue" in lower_cells):
            sub_headers = lower_cells
            continue
        if sub_headers:
            svals = _first_col_wins_dict(sub_headers, row[1:])
        elif is_flat_eac_header:
            svals = _first_col_wins_dict(parent_headers, row)
        else:
            continue

        tx_date = current_parent.get("tx_date")
        action = str(current_parent.get("action") or "")
        parent_sym = str(current_parent.get("symbol") or primary_ticker or "").strip().upper()
        vest_date = _parse_eac_date(svals.get("vestdate"))
        vest_fmv = _parse_money_cell(svals.get("vestfmv") or svals.get("vestfairmarketvalue"))
        if not tx_date or not vest_date or vest_fmv is None or vest_fmv <= 0.0 or not parent_sym:
            continue

        if action == "deposit":
            dep_qty = parse_number_optional(svals.get("shares") or "")
            if dep_qty is None:
                dep_qty = current_parent.get("quantity")
            if dep_qty is None or abs(float(dep_qty)) < 1e-9:
                continue
            grant_id = (svals.get("awardid") or svals.get("grantid") or "RSU").strip()
            lot_events.append(
                {
                    "kind": "deposit",
                    "ticker": parent_sym,
                    "tx_date": tx_date,
                    "vest_date": vest_date,
                    "grant_id": grant_id,
                    "quantity": abs(float(dep_qty)),
                    "fmv": abs(float(vest_fmv)),
                    "sale_price": 0.0,
                    "proceeds": 0.0,
                }
            )
        elif action == "sale":
            sold_qty = parse_number_optional(svals.get("shares") or "")
            if sold_qty is None or abs(float(sold_qty)) < 1e-9:
                continue
            sale_px = _parse_money_cell(svals.get("saleprice")) or 0.0
            proceeds = _parse_money_cell(svals.get("grossproceeds"))
            grant_id = (svals.get("grantid") or svals.get("awardid") or "RSU").strip()
            lot_events.append(
                {
                    "kind": "sale",
                    "ticker": parent_sym,
                    "tx_date": tx_date,
                    "vest_date": vest_date,
                    "grant_id": grant_id,
                    "quantity": abs(float(sold_qty)),
                    "fmv": abs(float(vest_fmv)),
                    "sale_price": abs(float(sale_px)),
                    "proceeds": abs(float(proceeds)) if proceeds is not None else round(abs(float(sold_qty)) * abs(float(sale_px)), 2),
                }
            )

    if not lot_events and not cash_events:
        return None
    if not primary_ticker:
        return None

    return _persist_eac_bundle(
        repo,
        profile="schwab_eac_csv",
        ticker=primary_ticker,
        period_end=None,
        closing_shares=None,
        closing_price=None,
        closing_value=None,
        closing_cash=None,
        lot_events=lot_events,
        cash_events=cash_events,
        document_id=document_id,
        fx_usd_per_eur=fx_usd_per_eur,
        conn=conn,
    )
