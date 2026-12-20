"""Shared broker snapshot persistence for read-only broker connectors.

`persist_broker_snapshot` writes a normalized `{accounts, holdings, tax_lots, transactions}` snapshot
(as produced by `ibkr.parse_ibkr_flex_xml`, `ibkr.normalize_generic_broker_mcp_payload`, the Schwab
API mapper or the Robinhood MCP mapper) in one transaction, converting values to USD/EUR and pruning
holdings sold since the last snapshot of the same day. `extract_list` pulls a list of dict rows out
of a loosely shaped MCP/REST payload. Both used to live in `ibkr.py` as private helpers imported by
`schwab.py` and `robinhood.py`; `ibkr.py` keeps the old private names as aliases.
"""

from __future__ import annotations

from datetime import date, timedelta
import re
from typing import Any

from ..db.repository import LedgerRepository, utc_now_iso
from ..util.text import stable_id
from .base import SyncResult


# Broker data older than this is history only: too old to stand in for today's balances or positions
STALE_STATEMENT_DAYS = 400


def is_stale_statement_date(as_of_date: str) -> bool:
    """True when a `YYYY-MM-DD` statement date is too old to describe a live account."""
    cutoff = date.fromisoformat(utc_now_iso()[:10]) - timedelta(days=STALE_STATEMENT_DAYS)
    return bool(as_of_date) and as_of_date[:10] < cutoff.isoformat()


_BROKER_NAME_ACCT_NUM_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:\d{1,2}[a-z]{1,4}[-_]?\d(?:[\d-]{1,})\d|[a-z]{1,4}[-_]?\d(?:[\d-]{3,})\d|\d(?:[\d-]{3,})\d)[a-z]?(?![a-z0-9])"
)
_DATE_OR_YEAR_RANGE_RE = re.compile(
    r"^(?:"
    r"(?:19|20)\d{2}-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?"
    r"|(?:19|20)\d{2}-(?:19|20)\d{2}"
    r"|(?:0[1-9]|[12]\d|3[01])-(?:0[1-9]|[12]\d|3[01])-(?:19|20)\d{2}"
    r")$"
)
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def mask_broker_account_label(external_id: str) -> str:
    """Return a masked display label (`...last4`) when `external_id` contains 5+ digits (or `Account` for UUIDs)."""
    ext = str(external_id or "").strip()
    if _UUID_RE.match(ext):
        return "Account"
    digits = re.findall(r"\d", ext)
    if len(digits) >= 5:
        return f"...{''.join(digits[-4:])}"
    return ext


def mask_broker_account_name(raw_name: str, external_id: str, broker_prefix: str) -> str:
    """Mask any 5+ digit account number (including letter/digit-prefixed or dashed forms) in a broker display name."""
    cleaned_name = str(raw_name or "").strip()
    ext = str(external_id or "").strip()
    masked_ext = mask_broker_account_label(ext)
    if not cleaned_name:
        return f"{broker_prefix} {masked_ext}".strip()

    scrubbed = cleaned_name
    if ext and (masked_ext.startswith("...") or _UUID_RE.match(ext)):
        scrubbed = re.sub(
            rf"(?i)(?<![A-Za-z0-9]){re.escape(ext)}(?![A-Za-z0-9])",
            masked_ext,
            scrubbed,
        )

    def _mask_token(match: re.Match[str]) -> str:
        token = match.group(0)
        if _DATE_OR_YEAR_RANGE_RE.match(token):
            return token
        digits = re.sub(r"\D", "", token)
        if len(digits) >= 5:
            return f"...{digits[-4:]}"
        return token

    scrubbed = _BROKER_NAME_ACCT_NUM_RE.sub(_mask_token, scrubbed)
    if scrubbed == masked_ext and (masked_ext.startswith("...") or _UUID_RE.match(ext)):
        return f"{broker_prefix} {masked_ext}"
    return scrubbed


def resolve_broker_account_id(
    repo: LedgerRepository,
    *,
    inst_id: str,
    external_id: str,
    conn: Any | None = None,
) -> str:
    """Resolve a deterministic, PII-free local account ID while preserving legacy rows on upgrade."""
    ext = str(external_id).strip()
    norm_ext = ext.lower()
    legacy_id = f"{inst_id}_{norm_ext}".lower().replace(" ", "_")
    needs_hash = len(re.findall(r"\d", ext)) >= 5
    hashed_id = f"{inst_id.lower()}_bh_{stable_id(inst_id.lower(), norm_ext, length=12)}" if needs_hash else legacy_id

    def _find_existing(c: Any) -> str | None:
        # Prefer this institution's own deterministic IDs (hashed or legacy) before falling back
        # to `(institution_id, LOWER(TRIM(external_id)))` so a reassigned account from another
        # institution cannot hijack this institution's own row.
        if needs_hash and repo.get_account(hashed_id, conn=c) is not None:
            return hashed_id
        if repo.get_account(legacy_id, conn=c) is not None:
            return legacy_id
        if norm_ext:
            row = c.execute(
                "SELECT id FROM accounts WHERE institution_id = ? AND LOWER(TRIM(external_id)) = ? "
                "ORDER BY active DESC, id ASC LIMIT 1",
                (inst_id, norm_ext),
            ).fetchone()
            if row is not None and row["id"]:
                return str(row["id"])
        return None

    existing_id = _find_existing(conn) if conn is not None else None
    if conn is None:
        with repo.connect() as c:
            existing_id = _find_existing(c)
    if existing_id is not None:
        return existing_id

    return hashed_id


def extract_list(payload: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for k in keys:
            val = payload.get(k)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def prune_stale_and_mark_liquidated_holdings(
    repo: LedgerRepository,
    conn: Any,
    *,
    source_tag: str,
    synced_tickers_by_acct_date: dict[tuple[str, str], set[str]],
    synced_acct_dates: dict[str, str],
    accounts_with_holdings: set[str],
    currency_by_account: dict[str, str] | None = None,
    only_check_latest_snapshot: bool = False,
) -> None:
    """Prune stale/sold same-day holdings and write ``CASH:ZERO`` markers for liquidated accounts.

    Shared by ``persist_broker_snapshot`` (IBKR, Schwab, Robinhood) and ``PlaidConnector.sync``.
    """
    for (acc_id, as_of_d), active_tickers in synced_tickers_by_acct_date.items():
        if not active_tickers:
            continue
        placeholders = ",".join("?" for _ in active_tickers)
        conn.execute(
            f"DELETE FROM holdings WHERE account_id = ? AND as_of_date = ? AND source IN (?, 'market_data') "  # noqa: S608
            f"AND normalized_ticker NOT IN ({placeholders})",
            [acc_id, as_of_d, source_tag, *sorted(active_tickers)],
        )

    for acc_id, as_of_d in synced_acct_dates.items():
        if acc_id in accounts_with_holdings:
            continue
        if only_check_latest_snapshot:
            prior_row = conn.execute(
                """
                SELECT 1
                FROM holdings h
                WHERE h.account_id = ?
                  AND h.as_of_date = (SELECT MAX(as_of_date) FROM holdings WHERE account_id = ?)
                  AND ABS(h.quantity) > 1e-9
                LIMIT 1
                """,
                (acc_id, acc_id),
            ).fetchone()
        else:
            prior_row = conn.execute(
                "SELECT 1 FROM holdings WHERE account_id = ? AND ABS(quantity) > 1e-9 LIMIT 1",
                (acc_id,),
            ).fetchone()
        if prior_row:
            conn.execute(
                "DELETE FROM holdings WHERE account_id = ? AND as_of_date = ? AND source IN (?, 'market_data')",
                (acc_id, as_of_d, source_tag),
            )
            repo.upsert_holding(
                {
                    "account_id": acc_id,
                    "as_of_date": as_of_d,
                    "ticker": "CASH:ZERO",
                    "normalized_ticker": "CASH:ZERO",
                    "name": "No Open Positions",
                    "asset_category": "Cash",
                    "raw_asset_class": "CASH",
                    "source_category": None,
                    "currency": (currency_by_account or {}).get(acc_id, "USD"),
                    "quantity": 0.0,
                    "cost_basis_local": 0.0,
                    "market_price_local": 0.0,
                    "market_value_local": 0.0,
                    "market_value_usd": 0.0,
                    "market_value_eur": 0.0,
                    "source": source_tag,
                },
                conn=conn,
            )


def persist_broker_snapshot(
    repo: LedgerRepository,
    *,
    inst_id: str,
    source_tag: str,
    parsed: dict[str, Any],
    extra_warnings: list[str] | None = None,
    historical_only: bool = False,
    source_document_id: int | None = None,
    conn: Any | None = None,
) -> SyncResult:
    """Persist normalized accounts, holdings, balance history, tax lots, and transactions atomically.

    When `historical_only=True` (used for multi-year backfill chunks or older statement files),
    existing accounts are never clobbered with older cash balances, current open tax lots are
    left untouched, and `CASH:ZERO` liquidation markers are skipped.
    """
    fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
    warnings: list[str] = list(extra_warnings or [])
    ext_to_id: dict[str, str] = {}

    def _run(c: Any) -> SyncResult:
        acct_count = 0
        synced_acct_dates: dict[str, str] = {}
        today_iso = utc_now_iso()[:10]
        for acc in parsed.get("accounts", []):
            ext = str(acc["external_id"]).strip()
            local_id = resolve_broker_account_id(repo, inst_id=inst_id, external_id=ext, conn=c)
            ext_to_id[ext.lower()] = local_id
            as_of_d = acc.get("balance_as_of") or today_iso
            synced_acct_dates[local_id] = as_of_d
            if acc.get("_cash_warning"):
                warnings.append(str(acc["_cash_warning"]))
            bal_to_store = float(acc.get("balance_local", 0.0))
            if historical_only:
                existing_acc = repo.get_account(local_id, conn=c)
                if existing_acc is not None:
                    if not existing_acc.get("active", True):
                        continue
                    prev_as_of = str(existing_acc.get("balance_as_of") or "")
                    if (prev_as_of and prev_as_of >= as_of_d) or is_stale_statement_date(as_of_d):
                        continue
                else:
                    # Brand-new account seen only in a historical statement: keep balance_local=0.0 so a
                    # closed historical account cannot leak stale cash into today's live Net Worth.
                    bal_to_store = 0.0
            repo.upsert_account(
                {
                    "id": local_id,
                    "institution_id": inst_id,
                    "external_id": ext,
                    "name": mask_broker_account_name(str(acc.get("name") or ""), ext, inst_id),
                    "account_type": acc["account_type"],
                    "tax_bucket": acc["tax_bucket"],
                    "currency": acc["currency"],
                    "balance_local": bal_to_store,
                    "balance_as_of": as_of_d,
                },
                conn=c,
            )
            acct_count += 1

        def _resolve_acct(ext_id: str) -> str:
            clean_ext = str(ext_id).strip()
            ext_key = clean_ext.lower()
            if ext_key in ext_to_id:
                return ext_to_id[ext_key]
            fallback = resolve_broker_account_id(repo, inst_id=inst_id, external_id=clean_ext, conn=c)
            ext_to_id[ext_key] = fallback
            today_d = utc_now_iso()[:10]
            synced_acct_dates[fallback] = today_d
            if not (historical_only and repo.get_account(fallback, conn=c) is not None):
                repo.upsert_account(
                    {
                        "id": fallback,
                        "institution_id": inst_id,
                        "external_id": clean_ext,
                        "name": f"{inst_id} {mask_broker_account_label(clean_ext)}",
                        "account_type": "taxable",
                        "tax_bucket": "taxable",
                        "currency": "USD",
                        "balance_local": 0.0,
                        "balance_as_of": today_d,
                    },
                    conn=c,
                )
            return fallback

        holdings_count = 0
        synced_tickers_by_acct_date: dict[tuple[str, str], set[str]] = {}
        accounts_with_holdings: set[str] = set()
        max_existing_holding_as_of: dict[str, str | None] = {}
        for h in parsed.get("holdings", []):
            acc_id = _resolve_acct(str(h["account_external_id"]))
            if historical_only:
                if acc_id not in max_existing_holding_as_of:
                    row = c.execute(
                        "SELECT MAX(as_of_date) AS max_dt FROM holdings WHERE account_id = ?",
                        (acc_id,),
                    ).fetchone()
                    max_existing_holding_as_of[acc_id] = str(row["max_dt"]) if (row and row["max_dt"]) else None
                max_dt = max_existing_holding_as_of[acc_id]
                # Only persist historical holdings when a strictly newer holdings snapshot already exists,
                # so closed historical accounts or 0-position live accounts never promote old positions into live Net Worth.
                if not max_dt or str(h["as_of_date"]) >= max_dt:
                    continue
            ccy = str(h.get("currency") or "USD").upper()
            mv_local = float(h.get("market_value_local") or 0.0)
            mv_usd, warn = repo.convert_to_usd(mv_local, ccy)
            if warn and warn not in warnings:
                warnings.append(warn)
            mv_eur = mv_usd / fx_rate if fx_rate > 0 else mv_usd
            repo.upsert_holding(
                {
                    "account_id": acc_id,
                    "as_of_date": h["as_of_date"],
                    "ticker": h["ticker"],
                    "normalized_ticker": h["normalized_ticker"],
                    "name": h.get("name"),
                    "asset_category": h.get("asset_category", "Uncategorized"),
                    "raw_asset_class": h.get("raw_asset_class"),
                    "source_category": h.get("source_category"),
                    "currency": ccy,
                    "quantity": float(h["quantity"]),
                    "cost_basis_local": float(h.get("cost_basis_local", 0.0)),
                    "market_price_local": float(h.get("market_price_local", 0.0)),
                    "market_value_local": round(mv_local, 2),
                    "market_value_usd": round(mv_usd, 2),
                    "market_value_eur": round(mv_eur, 2),
                    "source": source_tag,
                    "source_document_id": source_document_id,
                },
                conn=c,
            )
            synced_tickers_by_acct_date.setdefault((acc_id, h["as_of_date"]), set()).add(h["normalized_ticker"])
            accounts_with_holdings.add(acc_id)
            holdings_count += 1

        # Persist direct historical NAV / balance checkpoints (e.g. IBKR EquitySummaryByReportDateInBase)
        for bh in parsed.get("balance_history", []):
            acc_id = _resolve_acct(str(bh["account_external_id"]))
            repo.upsert_account_balance_history(
                {
                    "account_id": acc_id,
                    "as_of_date": bh["as_of_date"],
                    "currency": str(bh.get("currency") or "USD").upper(),
                    "cash_balance_local": float(bh.get("cash_balance_local", 0.0)),
                    "holdings_value_local": float(bh.get("holdings_value_local", 0.0)),
                    "total_value_local": float(bh.get("total_value_local", 0.0)),
                    "source": str(bh.get("source") or f"{source_tag}_nav"),
                    "source_document_id": source_document_id,
                },
                conn=c,
            )

        if not historical_only:
            prune_stale_and_mark_liquidated_holdings(
                repo,
                c,
                source_tag=source_tag,
                synced_tickers_by_acct_date=synced_tickers_by_acct_date,
                synced_acct_dates=synced_acct_dates,
                accounts_with_holdings=accounts_with_holdings,
            )

            # Refresh open tax lots for accounts that supplied lot-level data (avoid duplicate inserts on re-sync
            # and prevent cross-source double-counting across IBKR Flex API / Flex XML / Activity CSV imports)
            lot_rows = parsed.get("tax_lots") or []
            if lot_rows:
                ibkr_lot_sources = ("ibkr_flex", "ibkr_flex_file", "ibkr_activity_csv")
                lot_acct_ids = {_resolve_acct(str(lot["account_external_id"])) for lot in lot_rows}
                for acc_id in lot_acct_ids:
                    if source_tag in ibkr_lot_sources:
                        c.execute(
                            "DELETE FROM tax_lots WHERE account_id = ? AND source IN (?, ?, ?) AND is_open = 1",
                            (acc_id, *ibkr_lot_sources),
                        )
                    else:
                        c.execute(
                            "DELETE FROM tax_lots WHERE account_id = ? AND source = ? AND is_open = 1",
                            (acc_id, source_tag),
                        )
                for lot in lot_rows:
                    acc_id = _resolve_acct(str(lot["account_external_id"]))
                    ccy = str(lot.get("currency") or "USD").upper()
                    cb_local = float(lot["cost_basis_local"])
                    cb_usd, warn = repo.convert_to_usd(cb_local, ccy)
                    if warn and warn not in warnings:
                        warnings.append(warn)
                    c.execute(
                        """
                        INSERT INTO tax_lots (
                            account_id, normalized_ticker, acquired_date, quantity,
                            cost_basis_local, currency, fx_rate_at_acquisition,
                            cost_basis_usd, is_open, source, source_document_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                        """,
                        (
                            acc_id,
                            lot["normalized_ticker"],
                            lot["acquired_date"],
                            float(lot["quantity"]),
                            round(cb_local, 2),
                            ccy,
                            lot.get("fx_rate_at_acquisition"),
                            round(cb_usd, 2),
                            source_tag,
                            source_document_id,
                        ),
                    )

        tx_count = 0
        for tx in parsed.get("transactions", []):
            acc_id = _resolve_acct(str(tx["account_external_id"]))
            ccy = str(tx.get("currency") or "USD").upper()
            amt_local = float(tx["amount_local"])
            amt_usd, warn = repo.convert_to_usd(amt_local, ccy)
            if warn and warn not in warnings:
                warnings.append(warn)
            amt_eur = amt_usd / fx_rate if fx_rate > 0 else amt_usd
            repo.upsert_transaction(
                {
                    "account_id": acc_id,
                    "external_tx_id": tx["external_tx_id"],
                    "booking_date": tx["booking_date"],
                    "amount_local": amt_local,
                    "currency": ccy,
                    "amount_usd": round(amt_usd, 2),
                    "amount_eur": round(amt_eur, 2),
                    "merchant": tx.get("merchant"),
                    "description": tx.get("description"),
                    "category": tx.get("category", "Investment"),
                    "tx_type": tx.get("tx_type", "trade"),
                    "normalized_ticker": tx.get("normalized_ticker"),
                    "quantity": tx.get("quantity"),
                    "source": source_tag,
                    "source_document_id": source_document_id,
                },
                conn=c,
            )
            tx_count += 1

        return SyncResult(
            institution_id=inst_id,
            status="ok",
            accounts_updated=acct_count,
            holdings_updated=holdings_count,
            transactions_added=tx_count,
            warnings=warnings,
            synced_at=utc_now_iso(),
        )

    if conn is not None:
        return _run(conn)
    with repo.connect() as c:
        return _run(c)
