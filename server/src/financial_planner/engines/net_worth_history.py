"""Deterministic Historical Net Worth Reconstruction Engine.

Reconstructs monthly month-end (and recent daily) historical Net Worth snapshots
back to 2020-01 (or earliest available ledger evidence) using strictly local
SQLite data and cached historical market prices/FX rates, with zero fabrication
before coverage and full per-date coverage attribution.
"""

from __future__ import annotations

import calendar
import json
import math
import re
from bisect import bisect_left, bisect_right
from datetime import date, timedelta
from typing import Any

from ..connector_config import POSITION_SYNC_CONNECTOR_TYPES
from ..connectors.market_data import (
    _OCC_OPTION_RE,
    is_market_quoteable_holding,
    normalize_ticker_for_yahoo,
)
from ..db.enums import (
    CASH_ACCOUNT_TYPES,
    CREDIT_CARD_TYPES,
    STANDALONE_DEBT_TYPES,
    AccountGroup,
    classify_account_group,
)
from ..db.repository import LedgerRepository
from ..util.currency import DEFAULT_FX_USD_PER_EUR
from ..util.dates import utc_today
from ..util.numbers import round2 as _round2
from ._fx import lookup_nearest_fx as _lookup_nearest_fx
from ._fx import lookup_prior as _lookup_prior
from .net_worth import compute_net_worth_summary
from .real_estate import interpolate_geometric_value, reconstruct_mortgage_balance_history

_TRADE_DESC_QTY_RE = re.compile(
    r"^\s*(?:BUY|SELL|PURCHASE|SOLD)\s+([0-9]+(?:\.[0-9]+)?)\s+([A-Z0-9._\-:/]+)\b",
    re.IGNORECASE,
)
_CORP_ACTION_SPLIT_EXCLUDE_RE = re.compile(
    r"\bnon[- ]?(?:(?:reverse|stock)[- ]?)?splits?\b"
    r"|\b(?:(?:reverse|stock)[- ]?)?splits?[- ]adjusted\b"
    r"|\bpost[- ](?:(?:reverse|stock)[- ]?)?splits?(?=\s+spin[- ]?off\b)",
    re.IGNORECASE,
)
_CORP_ACTION_SPLIT_RE = re.compile(
    r"\b(?:splits?|fraccionamiento|desdoblamiento|contrasplit)\b",
    re.IGNORECASE,
)
_CORP_ACTION_CASH_OR_REDEMPTION_RE = re.compile(
    r"\b(?:cash(?:\s*[-–—]\s*|\s+)(?:merger|reorg(?:anization)?|spin[- ]?off|payout|distribution)"
    r"|(?:merger|reorg(?:anization)?|spin[- ]?off)(?:\s*[-–—]\s*|\s+)cash"
    r"|cash[- ]?out|cash[- ]?in[- ]?lieu|in[- ]lieu\s+of\s+fractional"
    r"|return[- ]of[- ]capital|return\s+of\s+capital|dividend|redemption|tender|surrender)\b",
    re.IGNORECASE,
)
# Longest span between two observed balances that may be interpolated
MAX_INTERPOLATION_GAP_DAYS = 400
# How long the latest checkpoint is carried forward when no later observation exists
CHECKPOINT_CARRY_FORWARD_DAYS = 45
# Shares a forward trade replay may still hold at the account's latest date when its connector reports no holdings
FORWARD_REPLAY_RECONCILE_TOLERANCE_USD = 1000.0
_EXTERNAL_FLOW_TX_TYPES = frozenset({"deposit", "withdrawal", "transfer"})


def _month_end_date(ym: str) -> str:
    year = int(ym[:4])
    month = int(ym[5:7])
    last_day = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-{last_day:02d}"


def _iter_months(start_ym: str, end_ym: str) -> list[str]:
    y, m = int(start_ym[:4]), int(start_ym[5:7])
    end_y, end_m = int(end_ym[:4]), int(end_ym[5:7])
    out: list[str] = []
    while (y, m) <= (end_y, end_m):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def _lookup_nearest_or_prior(sorted_dates: list[str], values: list[float], target_date: str, fallback: float) -> float:
    return _lookup_nearest_fx(sorted_dates, values, target_date, fallback, default_fallback=fallback)


class _HistoricalFxLookup:
    """Fast in-memory historical FX rate resolver to USD."""

    def __init__(self, repo: LedgerRepository) -> None:
        self._series: dict[str, tuple[list[str], list[float]]] = {}
        self._latest: dict[str, float] = {"USD": 1.0}
        self.missing_currencies: set[str] = set()
        rows = repo.list_all_fx_rates()
        grouped: dict[str, list[tuple[str, float]]] = {}
        for r in rows:
            b = str(r["base_currency"]).upper()
            q = str(r["quote_currency"]).upper()
            rate = float(r["rate"])
            if not math.isfinite(rate) or rate <= 1e-9:
                continue
            dt_s = str(r["as_of_date"])[:10]
            if q == "USD":
                grouped.setdefault(b, []).append((dt_s, rate))
            elif b == "USD":
                grouped.setdefault(q, []).append((dt_s, 1.0 / rate))
        for ccy, pts in grouped.items():
            pts.sort(key=lambda x: x[0])
            self._series[ccy] = ([p[0] for p in pts], [p[1] for p in pts])
            self._latest[ccy] = pts[-1][1]
        if "EUR" not in self._latest:
            eur_latest, _ = repo.get_latest_fx_rate("EUR", "USD")
            self._latest["EUR"] = eur_latest if eur_latest > 0 else DEFAULT_FX_USD_PER_EUR

    def rate_to_usd(self, currency: str, target_date: str) -> float:
        ccy = (currency or "USD").strip().upper()
        if ccy == "USD":
            return 1.0
        pair = self._series.get(ccy)
        if pair is not None:
            return _lookup_nearest_or_prior(pair[0], pair[1], target_date, self._latest.get(ccy, 1.0))
        if ccy not in self._latest:
            self.missing_currencies.add(ccy)
        return self._latest.get(ccy, 1.0)


def _extract_trade_ticker_and_qty(tx: dict[str, Any]) -> tuple[str | None, float | None]:
    raw_sym = str(tx.get("normalized_ticker") or "").strip()
    raw_qty = tx.get("quantity")
    qty: float | None = None
    if raw_qty is not None and not isinstance(raw_qty, bool):
        try:
            q_val = abs(float(raw_qty))
            if math.isfinite(q_val) and q_val > 1e-9:
                qty = q_val
        except (TypeError, ValueError):
            qty = None

    if raw_sym and qty is not None:
        return normalize_ticker_for_yahoo(raw_sym), qty

    desc = str(tx.get("description") or "")
    m = _TRADE_DESC_QTY_RE.match(desc)
    if m:
        try:
            q_parsed = abs(float(m.group(1)))
            sym_parsed = normalize_ticker_for_yahoo(m.group(2))
            if math.isfinite(q_parsed) and q_parsed > 1e-9 and sym_parsed:
                return sym_parsed, q_parsed
        except ValueError:
            pass
    return None, None


def _cumulative_split_factor_after(
    splits: list[tuple[str, float]],
    trade_date: str,
) -> float:
    """Product of split ratios occurring strictly after `trade_date` (converts raw traded qty -> today's split-adjusted shares)."""
    factor = 1.0
    for sp_date, ratio in splits:
        if sp_date > trade_date and math.isfinite(ratio) and ratio > 1e-9:
            factor *= ratio
    return factor


def _reconstruct_single_account(
    acc: dict[str, Any],
    *,
    target_dates: list[str],
    bal_history: list[dict[str, Any]],
    holdings_rows: list[dict[str, Any]],
    tax_lots: list[dict[str, Any]],
    transactions: list[dict[str, Any]],
    price_series: dict[str, tuple[list[str], list[float], str]],
    splits_by_sym: dict[str, list[tuple[str, float]]],
    fx: _HistoricalFxLookup,
    warnings: list[str],
    positions_synced: bool = False,
) -> tuple[dict[str, float | None], str | None, str]:
    """Reconstruct USD net value for one account across `target_dates` via the 5-tier waterfall.

    Returns `(value_usd_by_date, earliest_covered_date, primary_method)`.
    Dates before the account's earliest evidence map to `None` (uncovered, zero fabrication).
    """
    acct_id = str(acc["id"])
    acct_type = str(acc["account_type"] or "").strip().lower()
    acct_ccy = str(acc.get("currency") or "USD").strip().upper()
    acct_group = classify_account_group(acct_type, tax_bucket=acc.get("tax_bucket"))
    is_broker = acct_group in {AccountGroup.BROKER, AccountGroup.RETIREMENT}
    is_cash_or_debt = acct_group in {AccountGroup.BANK, AccountGroup.DEBT}
    is_debt_acct = acct_type in (CREDIT_CARD_TYPES | STANDALONE_DEBT_TYPES)

    # Tier 1: Direct account_balance_history points (sorted ascending; explicit source priority on same date)
    _T1_SOURCE_PRIORITY = {
        "manual_checkpoint": 4,
        "manual": 4,
        "ibkr_flex_nav": 3,
        "ibkr_flex_file": 3,
        "ibkr_activity_csv": 2,
    }
    t1_points: list[tuple[str, float, str]] = []
    seen_t1_dates: dict[str, tuple[int, float, str]] = {}
    for row in bal_history:
        dt_s = str(row["as_of_date"])[:10]
        src_l = str(row.get("source") or "").strip().lower()
        prio = _T1_SOURCE_PRIORITY.get(src_l, 1)
        prev = seen_t1_dates.get(dt_s)
        if prev is None or prio >= prev[0]:
            seen_t1_dates[dt_s] = (prio, float(row["total_value_local"]), str(row.get("currency") or acct_ccy).upper())
    for dt_s in sorted(seen_t1_dates.keys()):
        _, val_l, ccy_l = seen_t1_dates[dt_s]
        if is_debt_acct:
            val_l = 0.0 if val_l == 0.0 else -abs(val_l)
        t1_points.append((dt_s, val_l, ccy_l))
    t1_dates = [p[0] for p in t1_points]

    # Tier 2: Dated holdings snapshots grouped by as_of_date
    holdings_by_date: dict[str, list[dict[str, Any]]] = {}
    for h in holdings_rows:
        dt_s = str(h["as_of_date"])[:10]
        holdings_by_date.setdefault(dt_s, []).append(h)
    sorted_hold_dates = sorted(holdings_by_date.keys())

    # Helper to compute USD total of a holdings snapshot on its date or marked-to-market at target_date
    def _value_holdings_snapshot(snap_date: str, eval_date: str, next_snap_date: str | None) -> float:
        snap_rows = holdings_by_date[snap_date]
        next_rows_by_ticker: dict[str, dict[str, Any]] = {}
        if next_snap_date:
            for nh in holdings_by_date[next_snap_date]:
                next_rows_by_ticker[str(nh["normalized_ticker"])] = nh
        total_usd = 0.0
        for h in snap_rows:
            qty = float(h.get("quantity") or 0.0)
            if abs(qty) <= 1e-9:
                continue
            h_ccy = str(h.get("currency") or acct_ccy).upper()
            mv_local = float(h.get("market_value_local") or 0.0)
            if eval_date == snap_date:
                val_local = mv_local
            elif is_market_quoteable_holding(h):
                yahoo_sym = normalize_ticker_for_yahoo(str(h.get("normalized_ticker") or h.get("ticker") or ""))
                p_entry = price_series.get(yahoo_sym)
                if p_entry is not None and (p_entry[2] == h_ccy or not p_entry[2]):
                    px = _lookup_prior(p_entry[0], p_entry[1], eval_date)
                    sp_factor = _cumulative_split_factor_after(splits_by_sym.get(yahoo_sym, []), snap_date)
                    adj_qty = qty * sp_factor
                    val_local = adj_qty * px if (px is not None and px > 0.0) else mv_local
                else:
                    val_local = mv_local
            else:
                # Non-quoteable fund (e.g. MANUAL:SANTANDER_*): linearly interpolate to next snapshot if available
                nh_opt: dict[str, Any] | None = next_rows_by_ticker.get(str(h["normalized_ticker"]))
                if nh_opt is not None and next_snap_date and next_snap_date > snap_date:
                    d0 = date.fromisoformat(snap_date)
                    d1 = date.fromisoformat(next_snap_date)
                    dt_e = date.fromisoformat(eval_date)
                    span = (d1 - d0).days
                    frac = ((dt_e - d0).days / float(span)) if span > 0 else 0.0
                    next_mv = float(nh_opt.get("market_value_local") or 0.0)
                    val_local = mv_local + (next_mv - mv_local) * max(0.0, min(1.0, frac))
                else:
                    val_local = mv_local
            total_usd += val_local * fx.rate_to_usd(h_ccy, eval_date)
        return total_usd

    # Tier 3: Split-aware trade replay (brokerage buy/sell and non-split share-changing corporate actions)
    parsed_trades: list[tuple[str, str, str, float, str]] = []  # (date, tx_type, norm_ticker, split_adj_qty, ccy)
    if is_broker and transactions:
        for tx in transactions:
            t_type = str(tx.get("tx_type") or "").strip().lower()
            if t_type == "corporate_action":
                action_text = f"{tx.get('merchant') or ''} {tx.get('description') or ''}"
                if _CORP_ACTION_SPLIT_RE.search(_CORP_ACTION_SPLIT_EXCLUDE_RE.sub(" ", action_text)):
                    continue
                raw_qty_signed = tx.get("quantity")
                if raw_qty_signed is None or isinstance(raw_qty_signed, bool):
                    continue
                try:
                    q_signed = float(raw_qty_signed)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(q_signed) or abs(q_signed) <= 1e-9:
                    continue
                if q_signed < 0.0:
                    replay_type = "sell"
                elif _CORP_ACTION_CASH_OR_REDEMPTION_RE.search(action_text):
                    continue
                else:
                    replay_type = "buy"
            elif t_type in {"buy", "sell"}:
                replay_type = t_type
            else:
                continue
            sym, raw_qty = _extract_trade_ticker_and_qty(tx)
            if not sym or raw_qty is None:
                continue
            t_date = str(tx["booking_date"])[:10]
            sp_factor = _cumulative_split_factor_after(splits_by_sym.get(sym, []), t_date)
            adj_qty = raw_qty * sp_factor
            t_ccy = str(tx.get("currency") or acct_ccy).upper()
            parsed_trades.append((t_date, replay_type, sym, adj_qty, t_ccy))
        # Same-day buys precede sells so day-trades never clamp mid-day in forward (or reversed backward) replay
        parsed_trades.sort(key=lambda x: (x[0], 0 if x[1] == "buy" else 1))

    # Tier 4: Open tax lots earlier than earliest holdings snapshot
    valid_lots: list[tuple[str, str | None, str, float, str]] = []
    if is_broker and tax_lots:
        for lot in tax_lots:
            acq = str(lot.get("acquired_date") or "")[:10]
            disp = str(lot.get("disposed_date") or "")[:10] or None
            sym = normalize_ticker_for_yahoo(str(lot.get("normalized_ticker") or ""))
            qty = float(lot.get("quantity") or 0.0)
            ccy = str(lot.get("currency") or acct_ccy).upper()
            if acq and sym and qty > 1e-9:
                # Open lots reported today are already post-split; closed lots disposed prior to a split
                # carry share counts as of `disposed_date` and must be adjusted to split-adjusted prices.
                if disp is not None and not bool(lot.get("is_open")):
                    qty = qty * _cumulative_split_factor_after(splits_by_sym.get(sym, []), disp)
                valid_lots.append((acq, disp, sym, qty, ccy))

    # Tier 5: Cash/bank/credit-card walk-backward from balance_local at balance_as_of
    bal_as_of = str(acc.get("balance_as_of") or "").strip()[:10]
    curr_cash_local = float(acc.get("balance_local") or 0.0)
    sorted_cash_txs = sorted(
        [(str(t["booking_date"])[:10], float(t.get("amount_local") or 0.0)) for t in transactions if t.get("booking_date")],
        key=lambda x: x[0],
    )
    earliest_cash_tx = sorted_cash_txs[0][0] if sorted_cash_txs else None

    # Pre-compute Tier 3 anchor share map in today's split-adjusted units (at earliest holdings date if holdings exist)
    earliest_hold_date = sorted_hold_dates[0] if sorted_hold_dates else None
    t3_anchor_date = earliest_hold_date or (bal_as_of or target_dates[-1])
    t3_anchor_shares: dict[str, tuple[float, str]] = {}
    if earliest_hold_date:
        for h in holdings_by_date[earliest_hold_date]:
            sym = normalize_ticker_for_yahoo(str(h.get("normalized_ticker") or h.get("ticker") or ""))
            qty = float(h.get("quantity") or 0.0)
            if sym and abs(qty) > 1e-9 and not sym.startswith("CASH:"):
                sp_factor = _cumulative_split_factor_after(splits_by_sym.get(sym, []), earliest_hold_date)
                adj_q = qty * sp_factor
                h_ccy = str(h.get("currency") or acct_ccy).upper()
                prev_q, prev_ccy = t3_anchor_shares.get(sym, (0.0, h_ccy))
                t3_anchor_shares[sym] = (prev_q + adj_q, prev_ccy)

    # Brokerage cash walked back from `balance_as_of`, converted into the account currency
    dated_flows: list[tuple[str, str, float]] = []  # (date, tx_type, amount in acct_ccy)
    if is_broker and bal_as_of:
        acct_rate_by_date: dict[str, float] = {}
        for tx in transactions:
            f_date = str(tx.get("booking_date") or "")[:10]
            f_amt = float(tx.get("amount_local") or 0.0)
            if not f_date or f_date > bal_as_of or f_amt == 0.0:
                continue
            f_ccy = str(tx.get("currency") or acct_ccy).strip().upper()
            if f_ccy != acct_ccy:
                acct_rate = acct_rate_by_date.setdefault(f_date, fx.rate_to_usd(acct_ccy, f_date))
                f_amt = f_amt * fx.rate_to_usd(f_ccy, f_date) / acct_rate if acct_rate > 0 else f_amt
            dated_flows.append((f_date, str(tx.get("tx_type") or "").strip().lower(), f_amt))
    # Purchases can only be turned back into earlier cash when the deposits that funded them are recorded too
    has_external_flows = any(t_type in _EXTERNAL_FLOW_TX_TYPES for _, t_type, _ in dated_flows)

    def _broker_cash_usd(eval_date: str, *, shares_as_of: str) -> float:
        """Cash at `eval_date`, leaving out trades after `shares_as_of` that the valued share counts do not reflect."""
        cash = curr_cash_local
        for f_date, f_type, f_amt in dated_flows:
            cutoff = shares_as_of if f_type in {"buy", "sell", "trade"} else eval_date
            if f_date > cutoff:
                cash -= f_amt
        if curr_cash_local >= 0.0:
            cash = max(0.0, cash)
        return cash * fx.rate_to_usd(acct_ccy, eval_date)

    unpriced_symbols: set[str] = set()

    def _value_shares(shares: dict[str, float], ccy_map: dict[str, str], eval_date: str) -> float | None:
        """USD value of held shares, or `None` when shares are held but none of them has a cached price."""
        total_usd = 0.0
        held = priced = 0
        for sym, q in shares.items():
            if q <= 1e-9:
                continue
            held += 1
            p_entry = price_series.get(sym)
            px = _lookup_prior(p_entry[0], p_entry[1], eval_date) if p_entry is not None else None
            if p_entry is None or px is None or px <= 0.0:
                unpriced_symbols.add(sym)
                continue
            priced += 1
            total_usd += q * px * fx.rate_to_usd(p_entry[2] or ccy_map.get(sym, acct_ccy), eval_date)
        return None if held and not priced else total_usd

    def _holdings_total_usd(snap_date: str, eval_date: str, next_snap_date: str | None) -> float:
        return _value_holdings_snapshot(snap_date, eval_date, next_snap_date) + _broker_cash_usd(
            eval_date, shares_as_of=snap_date
        )

    cash_start = (earliest_cash_tx or bal_as_of) if is_cash_or_debt else None

    def _walked_back_balance_usd(eval_date: str) -> float:
        bal_local = -abs(curr_cash_local) if is_debt_acct else curr_cash_local
        if bal_as_of and eval_date < bal_as_of:
            bal_local -= sum(amt for t_dt, amt in sorted_cash_txs if eval_date < t_dt <= bal_as_of)
        if is_debt_acct:
            bal_local = min(0.0, bal_local)
        return bal_local * fx.rate_to_usd(acct_ccy, eval_date)

    # First synced observation after the latest checkpoint: closes the gap between manual checkpoints and live data
    bridge_to: tuple[str, float] | None = None
    if t1_points:
        last_cp = t1_points[-1][0]
        if earliest_hold_date is not None:
            if earliest_hold_date > last_cp:
                bridge_to = (earliest_hold_date, _holdings_total_usd(earliest_hold_date, earliest_hold_date, None))
        elif cash_start and cash_start > last_cp:
            bridge_to = (cash_start, _walked_back_balance_usd(cash_start))

    earliest_t3 = parsed_trades[0][0] if parsed_trades else None
    earliest_t4 = min((lot_item[0] for lot_item in valid_lots), default=None)

    # When the account's connector syncs positions, no holdings snapshot means it holds no shares today. If replaying
    # every trade forward still leaves shares worth more than the tolerance, outflows the trades do not record (share
    # transfers out, ACATS/account moves, mergers/delistings) are missing, so the replay would price shares the account
    # no longer has. Trades-only imports (CSV/OFX, manual) can genuinely hold shares and keep their replay.
    if positions_synced and is_broker and earliest_t3 is not None and earliest_hold_date is None:
        end_shares: dict[str, float] = {}
        end_ccy: dict[str, str] = {}
        for _t_date, t_type, sym, adj_qty, t_ccy in parsed_trades:
            # Step-clamp identically to Tier 3 forward replay (same-day buys are already sorted before sells)
            cur_q = end_shares.get(sym, 0.0) + (adj_qty if t_type == "buy" else -adj_qty)
            end_shares[sym] = max(0.0, cur_q)
            end_ccy.setdefault(sym, t_ccy)
        end_date = max(bal_as_of or "", target_dates[-1], parsed_trades[-1][0])
        end_value_usd = 0.0
        for sym, q in end_shares.items():
            # Expired or assigned option contracts leave no closing trade, so they never count as unreconciled shares
            if q <= 1e-9 or sym.startswith("OPT:") or _OCC_OPTION_RE.match(sym):
                continue
            p_entry = price_series.get(sym)
            px = _lookup_prior(p_entry[0], p_entry[1], end_date) if p_entry is not None else None
            if p_entry is not None and px is not None and px > 0.0:
                end_value_usd += q * px * fx.rate_to_usd(p_entry[2] or end_ccy.get(sym, acct_ccy), end_date)
        if end_value_usd > FORWARD_REPLAY_RECONCILE_TOLERANCE_USD:
            warnings.append(
                f"Account '{acct_id}' trade replay still holds ~${end_value_usd:,.0f} of shares on {end_date} although its "
                "connector reports no holdings (likely unrecorded share transfers out, or positions that were not synced); "
                "its trade-replay history is skipped."
            )
            earliest_t3 = None

    drift_warned = False
    result: dict[str, float | None] = {}
    methods_used: set[str] = set()

    for dt_s in target_dates:
        # Tier 1: Direct account_balance_history
        if t1_points and dt_s >= t1_points[0][0]:
            # Exact or between two checkpoints <= 400 days apart, or within 45 days after latest checkpoint
            idx = bisect_right(t1_dates, dt_s) - 1
            if idx >= 0:
                d0, v0, c0 = t1_points[idx]
                if d0 == dt_s:
                    result[dt_s] = round(v0 * fx.rate_to_usd(c0, dt_s), 2)
                    methods_used.add("balance_history")
                    continue
                if idx + 1 < len(t1_points):
                    d1, v1, c1 = t1_points[idx + 1]
                    gap_days = (date.fromisoformat(d1) - date.fromisoformat(d0)).days
                    if 0 < gap_days <= MAX_INTERPOLATION_GAP_DAYS:
                        frac = (date.fromisoformat(dt_s) - date.fromisoformat(d0)).days / float(gap_days)
                        v0_usd = v0 * fx.rate_to_usd(c0, d0)
                        v1_usd = v1 * fx.rate_to_usd(c1, d1)
                        result[dt_s] = round(v0_usd + (v1_usd - v0_usd) * frac, 2)
                        methods_used.add("balance_history")
                        continue
                else:
                    # After the latest checkpoint: interpolate to the first synced observation when it is close enough,
                    # fall through to Tier 2 once newer holdings exist, else carry the checkpoint forward briefly
                    age_days = (date.fromisoformat(dt_s) - date.fromisoformat(d0)).days
                    before_bridge = bridge_to is not None and dt_s < bridge_to[0]
                    if bridge_to is not None and before_bridge:
                        gap_days = (date.fromisoformat(bridge_to[0]) - date.fromisoformat(d0)).days
                        if gap_days <= MAX_INTERPOLATION_GAP_DAYS:
                            v0_usd = v0 * fx.rate_to_usd(c0, d0)
                            result[dt_s] = round(v0_usd + (bridge_to[1] - v0_usd) * (age_days / float(gap_days)), 2)
                            methods_used.add("balance_history")
                            continue
                    if before_bridge or not (sorted_hold_dates and sorted_hold_dates[-1] > d0):
                        if age_days <= CHECKPOINT_CARRY_FORWARD_DAYS:
                            result[dt_s] = round(v0 * fx.rate_to_usd(c0, dt_s), 2)
                            methods_used.add("balance_history")
                            continue

        # Tier 2: Dated holdings snapshots (+ mark-to-market between snapshots)
        if sorted_hold_dates and dt_s >= sorted_hold_dates[0]:
            idx = bisect_right(sorted_hold_dates, dt_s) - 1
            if idx >= 0:
                snap_d = sorted_hold_dates[idx]
                next_d = sorted_hold_dates[idx + 1] if idx + 1 < len(sorted_hold_dates) else None
                result[dt_s] = round(_holdings_total_usd(snap_d, dt_s, next_d), 2)
                methods_used.add("holdings_snapshots")
                continue

        # Tier 3: Split-aware trade replay (backward from earliest holdings snapshot, or forward from 0 if no holdings)
        if is_broker and parsed_trades and earliest_t3 is not None and dt_s >= earliest_t3 and (
            earliest_hold_date is None or dt_s < t3_anchor_date
        ):
            shares: dict[str, float] = {}
            ccy_map: dict[str, str] = {}
            if earliest_hold_date is not None:
                shares = {sym: q for sym, (q, _) in t3_anchor_shares.items()}
                ccy_map = {sym: c for sym, (_, c) in t3_anchor_shares.items()}
                # Walk backward from t3_anchor_date down to dt_s: undo trades with dt_s < t_date <= t3_anchor_date
                for t_date, t_type, sym, adj_qty, t_ccy in reversed(parsed_trades):
                    if t_date > t3_anchor_date:
                        continue
                    if t_date <= dt_s:
                        break
                    ccy_map.setdefault(sym, t_ccy)
                    cur_q = shares.get(sym, 0.0)
                    if t_type == "buy":
                        cur_q -= adj_qty
                    elif t_type == "sell":
                        cur_q += adj_qty
                    if cur_q < -1e-4:
                        if not drift_warned:
                            warnings.append(
                                f"Account '{acct_id}' trade-replay encountered negative share drift (e.g., transfer/corporate action); clamped at 0."
                            )
                            drift_warned = True
                        cur_q = 0.0
                    shares[sym] = max(0.0, cur_q)
            else:
                # Forward replay from 0 shares when no holdings snapshot exists
                for t_date, t_type, sym, adj_qty, t_ccy in parsed_trades:
                    if t_date > dt_s:
                        break
                    ccy_map.setdefault(sym, t_ccy)
                    cur_q = shares.get(sym, 0.0)
                    if t_type == "buy":
                        cur_q += adj_qty
                    elif t_type == "sell":
                        cur_q -= adj_qty
                    if cur_q < -1e-4:
                        if not drift_warned:
                            warnings.append(
                                f"Account '{acct_id}' trade-replay encountered negative share drift (e.g., transfer/corporate action); clamped at 0."
                            )
                            drift_warned = True
                        cur_q = 0.0
                    shares[sym] = max(0.0, cur_q)
            replayed_usd = _value_shares(shares, ccy_map, dt_s)
            if replayed_usd is not None:
                if has_external_flows:
                    replayed_usd += _broker_cash_usd(dt_s, shares_as_of=dt_s)
                result[dt_s] = round(replayed_usd, 2)
                methods_used.add("trade_replay")
                continue

        # Tier 4: Open tax lots back-projection (e.g., Robinhood IRA lots back to 2019)
        if is_broker and valid_lots and earliest_t4 is not None and dt_s >= earliest_t4:
            qty_by_sym: dict[str, float] = {}
            ccy_by_sym: dict[str, str] = {}
            for acq, disp, sym, qty, ccy in valid_lots:
                if acq <= dt_s and (disp is None or disp > dt_s):
                    qty_by_sym[sym] = qty_by_sym.get(sym, 0.0) + qty
                    ccy_by_sym[sym] = ccy
            lots_usd = _value_shares(qty_by_sym, ccy_by_sym, dt_s)
            if lots_usd is not None:
                result[dt_s] = round(lots_usd, 2)
                methods_used.add("open_tax_lots")
                continue

        # Tier 5: Bank / Cash / Credit Card walk-backward from balance_as_of using transactions
        if cash_start and dt_s >= cash_start:
            result[dt_s] = round(_walked_back_balance_usd(dt_s), 2)
            methods_used.add("cash_walkback")
            continue

        # Uncovered date: zero fabrication!
        result[dt_s] = None

    if unpriced_symbols:
        listed = ", ".join(sorted(unpriced_symbols)[:10]) + (", ..." if len(unpriced_symbols) > 10 else "")
        warnings.append(
            f"Account '{acct_id}' has no cached historical price for {listed} on some dates; those shares are left out, "
            "and dates where nothing could be priced are treated as uncovered."
        )

    covered_dates = [d for d, v in result.items() if v is not None]
    earliest_cov = covered_dates[0] if covered_dates else None
    primary_method = (
        "balance_history"
        if "balance_history" in methods_used
        else (
            "holdings_snapshots"
            if "holdings_snapshots" in methods_used
            else (
                "trade_replay"
                if "trade_replay" in methods_used
                else (
                    "open_tax_lots"
                    if "open_tax_lots" in methods_used
                    else ("cash_walkback" if "cash_walkback" in methods_used else "uncovered")
                )
            )
        )
    )
    return result, earliest_cov, primary_method


def _recorded_dates_to_keep(existing: list[dict[str, Any]], rebuilt: list[dict[str, Any]]) -> set[str]:
    """Dates of live-recorded (`computed`) rows that are at least as complete as the reconstruction around them.

    A recorded row is an observation, so it beats an estimate unless it predates connecting some accounts (an
    onboarding cliff). Rows recorded before schema v7 have no coverage and cannot be told apart from a cliff. A
    different property count means a property was added, or marked as sold, after the row was recorded.
    """
    rebuilt_dates = [str(s["as_of_date"]) for s in rebuilt]
    keep: set[str] = set()
    for row in existing:
        raw_cov = row.get("coverage_json")
        if str(row.get("source") or "") != "computed" or not raw_cov or not rebuilt_dates:
            continue
        try:
            recorded = json.loads(raw_cov)
            dt_s = str(row["as_of_date"])[:10]
            nearest = rebuilt[min(bisect_left(rebuilt_dates, dt_s), len(rebuilt) - 1)]
            estimated = json.loads(nearest["coverage_json"])
            if int(recorded["covered_accounts"]) >= int(estimated["covered_accounts"]) and int(
                recorded["covered_properties"]
            ) == int(estimated["covered_properties"]):
                keep.add(dt_s)
        except (KeyError, TypeError, ValueError):
            continue
    return keep


def rebuild_net_worth_history(
    repo: LedgerRepository,
    *,
    start_date: str = "2020-01-01",
    overwrite_bootstrap: bool = False,
    today: str | None = None,
) -> dict[str, Any]:
    """Deterministically reconstruct historical Net Worth snapshots and persist to SQLite."""
    today_str = (
        str(today).strip()[:10]
        if today
        else utc_today().isoformat()
    )
    try:
        start_dt = date.fromisoformat(str(start_date).strip()[:10])
    except ValueError:
        start_dt = date(2020, 1, 1)
    if start_dt < date(1970, 1, 1):
        start_dt = date(1970, 1, 1)
    today_dt = date.fromisoformat(today_str)
    if start_dt > today_dt:
        start_dt = today_dt

    # Build target date grid: monthly month-ends from start_dt up to last completed month,
    # plus any recent dates from the last 30 days that already had snapshots (excluding today, handled live).
    start_ym = start_dt.strftime("%Y-%m")
    today_ym = today_dt.strftime("%Y-%m")
    all_months = _iter_months(start_ym, today_ym)
    monthly_dates = [
        _month_end_date(ym) for ym in all_months if _month_end_date(ym) < today_str
    ]
    recent_cutoff = (today_dt - timedelta(days=30)).isoformat()
    existing_snaps = repo.list_net_worth_snapshots()
    recent_daily = [
        str(s["as_of_date"])[:10]
        for s in existing_snaps
        if recent_cutoff <= str(s["as_of_date"])[:10] < today_str
        and str(s.get("source") or "") in {"computed", "reconstructed"}
    ]
    target_dates = sorted(set(monthly_dates) | set(recent_daily))
    if not target_dates:
        live = compute_net_worth_summary(repo, persist_snapshot=True)
        return {
            "status": "ok",
            "snapshots_written": 1,
            "start_date": today_str,
            "end_date": today_str,
            "coverage_summary": {"earliest_date": today_str, "sources": [], "gaps": []},
            "warnings": [],
            "latest_total_usd": live["totals"]["total_usd"],
        }

    fx = _HistoricalFxLookup(repo)
    warnings: list[str] = []

    # Load all local SQLite data once into memory
    accounts = [
        a
        for a in repo.list_accounts(active_only=True)
        if a["include_in_net_worth"] and a["is_dedup_primary"]
    ]
    all_bal_hist = repo.list_account_balance_history()
    bal_hist_by_acct: dict[str, list[dict[str, Any]]] = {}
    for row in all_bal_hist:
        bal_hist_by_acct.setdefault(str(row["account_id"]), []).append(row)

    all_holdings = repo.list_all_holdings_history(primary_only=True)
    holdings_by_acct: dict[str, list[dict[str, Any]]] = {}
    for h in all_holdings:
        holdings_by_acct.setdefault(str(h["account_id"]), []).append(h)

    all_lots = repo.list_all_tax_lots(primary_only=True)
    lots_by_acct: dict[str, list[dict[str, Any]]] = {}
    for lot in all_lots:
        lots_by_acct.setdefault(str(lot["account_id"]), []).append(lot)

    all_txs = repo.list_transactions()
    txs_by_acct: dict[str, list[dict[str, Any]]] = {}
    for tx in all_txs:
        txs_by_acct.setdefault(str(tx["account_id"]), []).append(tx)

    # Load cached security prices & splits
    price_series: dict[str, tuple[list[str], list[float], str]] = {}
    grouped_px: dict[str, list[tuple[str, float, str]]] = {}
    for p in repo.list_security_prices():
        grouped_px.setdefault(str(p["symbol"]), []).append(
            (str(p["as_of_date"])[:10], float(p["close_price"]), str(p.get("currency") or "USD").upper())
        )
    for sym, pts in grouped_px.items():
        pts.sort(key=lambda x: x[0])
        price_series[sym] = ([x[0] for x in pts], [x[1] for x in pts], pts[-1][2])

    splits_by_sym: dict[str, list[tuple[str, float]]] = {}
    for sp in repo.list_security_splits():
        splits_by_sym.setdefault(str(sp["symbol"]), []).append((str(sp["split_date"])[:10], float(sp["ratio"])))

    # Reconstruct each account
    acct_series: dict[str, dict[str, float | None]] = {}
    source_reports: list[dict[str, Any]] = []
    gaps: list[str] = []

    # Current account USD weights for coverage_pct calculation
    live_nw = compute_net_worth_summary(repo, persist_snapshot=False)
    current_total_gross = max(1.0, abs(float(live_nw["totals"]["total_usd"])))
    current_brokers_total = max(
        1.0,
        float(live_nw["totals"]["brokers_usd"]) + float(live_nw["totals"].get("retirement_usd", 0.0)),
    )

    latest_holdings_by_acct: dict[str, float] = {}
    for h in repo.list_latest_holdings(primary_only=True):
        aid = str(h["account_id"])
        latest_holdings_by_acct[aid] = latest_holdings_by_acct.get(aid, 0.0) + float(h.get("market_value_usd") or 0.0)

    acct_current_abs_usd: dict[str, float] = {}
    inst_connector_types = {
        str(inst["id"]): str(inst.get("connector_type") or "") for inst in repo.list_institutions()
    }
    for acc in accounts:
        aid = str(acc["id"])
        ccy = str(acc.get("currency") or "USD").upper()
        bal_usd = float(acc.get("balance_local") or 0.0) * fx.rate_to_usd(ccy, today_str)
        acct_current_abs_usd[aid] = abs(latest_holdings_by_acct.get(aid, 0.0) + bal_usd)

        series, earliest_cov, method = _reconstruct_single_account(
            acc,
            target_dates=target_dates,
            bal_history=bal_hist_by_acct.get(aid, []),
            holdings_rows=holdings_by_acct.get(aid, []),
            tax_lots=lots_by_acct.get(aid, []),
            transactions=txs_by_acct.get(aid, []),
            price_series=price_series,
            splits_by_sym=splits_by_sym,
            fx=fx,
            warnings=warnings,
            positions_synced=inst_connector_types.get(str(acc["institution_id"])) in POSITION_SYNC_CONNECTOR_TYPES,
        )
        acct_series[aid] = series
        label = (acc.get("display_name") or "").strip() or acc["name"]
        source_reports.append(
            {
                "kind": "account",
                "id": aid,
                "name": label,
                "institution_id": acc["institution_id"],
                "account_type": acc["account_type"],
                "earliest_date": earliest_cov,
                "method": method,
                "current_value_usd": _round2(acct_current_abs_usd[aid]),
            }
        )
        if earliest_cov is None or earliest_cov > f"{start_ym}-31":
            if acct_current_abs_usd[aid] >= 1000.0:
                gaps.append(
                    f"{label} ({acc['institution_id']}): covered from {earliest_cov or 'today only'} "
                    f"(method: {method}) — import older statements or add year-end balance checkpoints to extend."
                )
        covered_idx = [i for i, d in enumerate(target_dates) if series[d] is not None]
        for prev_i, next_i in zip(covered_idx, covered_idx[1:], strict=False):
            if next_i - prev_i > 1:
                gaps.append(
                    f"{label} ({acc['institution_id']}): no data between {target_dates[prev_i]} and "
                    f"{target_dates[next_i]} — add a balance checkpoint in between to fill it."
                )

    # Reconstruct Real Estate & Mortgages across all months (include disposed inactive properties for historical equity)
    all_props_raw = repo.list_properties_with_mortgages(active_only=False)
    properties: list[dict[str, Any]] = []
    for p in all_props_raw:
        if p.get("active", True) or str(p.get("disposed_date") or "").strip():
            properties.append(p)
        else:
            gaps.append(
                f"{p['name']} (sold): no Sale Date (disposed_date) set — add its Sale Date in Real Estate -> Sold Properties "
                "to include its pre-sale equity in historical Net Worth."
            )
    all_cashflows = repo.list_all_property_cashflows()
    cf_months_by_prop: dict[str, list[str]] = {}
    for cf in all_cashflows:
        cf_months_by_prop.setdefault(str(cf["property_id"]), []).append(str(cf["month"])[:7])

    all_ledger = repo.list_property_ledger_entries()
    ledger_by_prop: dict[str, list[dict[str, Any]]] = {}
    for le in all_ledger:
        ledger_by_prop.setdefault(str(le["property_id"]), []).append(le)

    all_prop_vals = repo.list_property_valuations()
    vals_by_prop: dict[str, list[dict[str, Any]]] = {}
    for pv in all_prop_vals:
        vals_by_prop.setdefault(str(pv["property_id"]), []).append(pv)

    target_months = sorted({d[:7] for d in target_dates})
    prop_equity_by_date: dict[str, dict[str, tuple[float, float] | None]] = {}  # prop_id -> {dt: (net_usd, debt_usd)}
    prop_role_by_id: dict[str, str] = {}
    prop_current_abs_usd: dict[str, float] = {}
    prop_disposed_date_by_id: dict[str, str | None] = {}

    for prop in properties:
        pid = str(prop["id"])
        role = str(prop["property_role"])
        prop_role_by_id[pid] = role
        p_ccy = str(prop.get("currency") or "USD").strip().upper()
        est_val = float(prop.get("estimated_value") or 0.0)
        val_as_of = str(prop.get("valuation_as_of") or today_str)[:10]
        acq_date = str(prop.get("acquired_date") or "").strip()[:10] or None
        disp_date = str(prop.get("disposed_date") or "").strip()[:10] or None
        purch_price = prop.get("purchase_price_local")

        prop_cfs = cf_months_by_prop.get(pid, [])
        prop_les = ledger_by_prop.get(pid, [])
        earliest_cf = min(prop_cfs) if prop_cfs else None
        earliest_le = min((str(e.get("period_month") or e.get("entry_date") or "")[:7] for e in prop_les), default=None)
        obs_start_month = min([m for m in (earliest_cf, earliest_le) if m], default=None)

        # Reconstruct each mortgage on this property (only match unlinked ledger entries when sole mortgage)
        prop_mortgages = list(prop.get("mortgages", []))
        is_sole_mtg = len(prop_mortgages) == 1
        mtg_local_by_month: list[tuple[str, dict[str, float]]] = []
        inferred_mtg_starts: list[str] = []
        mtg_start_notes: list[str] = []
        for m in prop_mortgages:
            mid = str(m["id"])
            m_ccy = str(m.get("currency") or p_ccy).strip().upper()
            m_les = [
                e
                for e in prop_les
                if str(e.get("mortgage_id") or "") == mid or (is_sole_mtg and not str(e.get("mortgage_id") or ""))
            ]
            m_hist, m_start, m_basis = reconstruct_mortgage_balance_history(
                m,
                m_les,
                months=target_months,
                property_start_month=(acq_date[:7] if acq_date else obs_start_month),
                is_sole_mortgage=is_sole_mtg,
            )
            if m_start:
                inferred_mtg_starts.append(m_start)
                if m_basis == "maturity_minus_30y":
                    mtg_start_notes.append(f"inferred loan start {m_start} from maturity-30y")
            mtg_local_by_month.append((m_ccy, m_hist))

        # Property ownership start month
        if acq_date:
            prop_start_ym = acq_date[:7]
            prop_start_basis = "acquired_date"
        else:
            candidates = [m for m in (obs_start_month, *inferred_mtg_starts) if m]
            if candidates:
                prop_start_ym = min(candidates)
                prop_start_basis = "inferred_from_statements"
            else:
                prop_start_ym = val_as_of[:7]
                prop_start_basis = "valuation_as_of_only"

        prop_disposed_date_by_id[pid] = disp_date

        # Valuation anchors (converted into property currency `p_ccy` if a checkpoint uses another currency)
        anchors_map: dict[str, float] = {}
        if acq_date and purch_price is not None and float(purch_price) > 0.0:
            anchors_map[acq_date] = float(purch_price)
        for pv in vals_by_prop.get(pid, []):
            pv_dt = str(pv["as_of_date"])[:10]
            pv_val = float(pv["value_local"])
            pv_ccy = str(pv.get("currency") or p_ccy).strip().upper()
            if pv_ccy != p_ccy:
                p_rate = fx.rate_to_usd(p_ccy, pv_dt)
                pv_val = (pv_val * fx.rate_to_usd(pv_ccy, pv_dt)) / p_rate if p_rate > 0 else pv_val
            anchors_map[pv_dt] = pv_val
        if est_val > 0.0:
            anchors_map[val_as_of] = est_val
        sorted_anchors = sorted(anchors_map.items(), key=lambda x: x[0])

        curr_mtg_usd = sum(
            float(m.get("principal_balance") or 0.0) * fx.rate_to_usd(str(m.get("currency") or p_ccy), today_str)
            for m in prop_mortgages
        )
        prop_current_abs_usd[pid] = abs(est_val * fx.rate_to_usd(p_ccy, today_str) - curr_mtg_usd)

        p_series: dict[str, tuple[float, float] | None] = {}
        for dt_s in target_dates:
            ym = dt_s[:7]
            if ym < prop_start_ym or (disp_date is not None and dt_s >= disp_date):
                p_series[dt_s] = None
                continue
            val_local = interpolate_geometric_value(sorted_anchors, dt_s)
            val_usd = val_local * fx.rate_to_usd(p_ccy, dt_s)
            debt_usd = sum(m_hist.get(ym, 0.0) * fx.rate_to_usd(m_ccy, dt_s) for m_ccy, m_hist in mtg_local_by_month)
            p_series[dt_s] = (round(val_usd - debt_usd, 2), round(debt_usd, 2))

        prop_equity_by_date[pid] = p_series
        source_reports.append(
            {
                "kind": "property",
                "id": pid,
                "name": prop["name"],
                "property_role": role,
                "earliest_date": f"{prop_start_ym}-01" if prop_start_ym else None,
                "method": prop_start_basis + (f" ({'; '.join(mtg_start_notes)})" if mtg_start_notes else ""),
                "current_value_usd": _round2(prop_current_abs_usd[pid]),
            }
        )
        if prop_start_basis == "valuation_as_of_only":
            gaps.append(
                f"{prop['name']} ({role.replace('_', ' ')}): no acquisition date or statements yet — "
                "add Acquisition Date & Purchase Price in the Real Estate tab to extend its equity history."
            )

    # Assemble reconstructed snapshots per target_date
    snapshots: list[dict[str, Any]] = []
    total_accounts_count = len(accounts)
    total_props_count = len(properties)

    for dt_s in target_dates:
        brokers_usd = 0.0
        retirement_usd = 0.0
        cash_usd = 0.0
        standalone_debt_usd = 0.0
        card_debt_usd = 0.0
        broker_values_by_acct: dict[str, float] = {}
        covered_accounts = 0
        covered_current_weight = 0.0
        covered_broker_weight = 0.0

        for acc in accounts:
            aid = str(acc["id"])
            val = acct_series[aid].get(dt_s)
            if val is None:
                continue
            covered_accounts += 1
            covered_current_weight += acct_current_abs_usd.get(aid, 0.0)
            acct_type = str(acc["account_type"] or "").strip().lower()
            acct_group = classify_account_group(acct_type, tax_bucket=acc.get("tax_bucket"))
            if acct_group == AccountGroup.BROKER:
                brokers_usd += val
                broker_values_by_acct[aid] = _round2(val)
                covered_broker_weight += acct_current_abs_usd.get(aid, 0.0)
            elif acct_group == AccountGroup.RETIREMENT:
                retirement_usd += val
                broker_values_by_acct[aid] = _round2(val)
                covered_broker_weight += acct_current_abs_usd.get(aid, 0.0)
            elif acct_type in CASH_ACCOUNT_TYPES:
                cash_usd += val
            elif acct_type in CREDIT_CARD_TYPES:
                debt = abs(val)
                card_debt_usd += debt
                cash_usd -= debt
            elif acct_type in STANDALONE_DEBT_TYPES:
                standalone_debt_usd += abs(val)

        primary_re_net_usd = 0.0
        rental_re_net_usd = 0.0
        re_debt_usd = 0.0
        covered_props = 0
        for pid, p_series in prop_equity_by_date.items():
            entry = p_series.get(dt_s)
            if entry is None:
                continue
            covered_props += 1
            covered_current_weight += prop_current_abs_usd.get(pid, 0.0)
            net_u, debt_u = entry
            re_debt_usd += debt_u
            if prop_role_by_id[pid] == "primary_residence":
                primary_re_net_usd += net_u
            else:
                rental_re_net_usd += net_u

        if covered_accounts == 0 and covered_props == 0:
            continue

        total_debt_usd = re_debt_usd + card_debt_usd + standalone_debt_usd
        total_usd = brokers_usd + retirement_usd + cash_usd + primary_re_net_usd + rental_re_net_usd - standalone_debt_usd
        fx_eur_usd = fx.rate_to_usd("EUR", dt_s)
        total_eur = total_usd / fx_eur_usd if fx_eur_usd > 0 else total_usd

        active_prop_ids_on_date = [
            pid
            for pid, d_date in prop_disposed_date_by_id.items()
            if d_date is None or dt_s < d_date
        ]
        props_total_on_date = len(active_prop_ids_on_date)
        total_weight_denom = max(
            1.0,
            sum(acct_current_abs_usd.values())
            + sum(prop_current_abs_usd.get(pid, 0.0) for pid in active_prop_ids_on_date),
        )
        cov_pct = min(100.0, round(covered_current_weight / total_weight_denom * 100.0, 1))
        broker_cov_pct = min(100.0, round(covered_broker_weight / current_brokers_total * 100.0, 1))
        missing_cnt = max(0, (total_accounts_count - covered_accounts) + (props_total_on_date - covered_props))

        coverage_obj = {
            "covered_accounts": covered_accounts,
            "total_accounts": total_accounts_count,
            "covered_properties": covered_props,
            "total_properties": props_total_on_date,
            "coverage_pct": cov_pct,
            "broker_coverage_pct": broker_cov_pct,
            "missing_sources_count": missing_cnt,
            "broker_values_by_account_usd": broker_values_by_acct,
        }
        snapshots.append(
            {
                "as_of_date": dt_s,
                "fx_usd_per_eur": round(fx_eur_usd, 6),
                "brokers_usd": _round2(brokers_usd),
                "retirement_usd": _round2(retirement_usd),
                "cash_usd": _round2(cash_usd),
                "primary_residence_net_usd": _round2(primary_re_net_usd),
                "rental_real_estate_net_usd": _round2(rental_re_net_usd),
                "total_debt_usd": _round2(total_debt_usd),
                "total_usd": _round2(total_usd),
                "total_eur": _round2(total_eur),
                "source": "reconstructed",
                "coverage_json": json.dumps(coverage_obj, separators=(",", ":")),
            }
        )

    if fx.missing_currencies:
        warnings.append(
            f"No cached USD exchange rate for {', '.join(sorted(fx.missing_currencies))}; converted at 1.0. "
            "Rebuild with market history enabled to fetch it."
        )

    written = repo.replace_reconstructed_snapshots(
        snapshots,
        overwrite_bootstrap=overwrite_bootstrap,
        today_str=today_str,
        keep_dates=_recorded_dates_to_keep(existing_snaps, snapshots),
    )
    # Refresh today's live computed snapshot
    live_after = compute_net_worth_summary(repo, persist_snapshot=True)

    earliest_written = snapshots[0]["as_of_date"] if snapshots else today_str
    return {
        "status": "ok",
        "snapshots_written": written,
        "start_date": earliest_written,
        "end_date": today_str,
        "coverage_summary": {
            "earliest_date": earliest_written,
            "total_accounts": total_accounts_count,
            "total_properties": total_props_count,
            "sources": source_reports,
            "gaps": gaps,
        },
        "warnings": warnings,
        "latest_total_usd": live_after["totals"]["total_usd"],
        "current_total_gross_usd": _round2(current_total_gross),
    }


def maybe_refresh_reconstructed_history(repo: LedgerRepository) -> bool:
    """Fast offline auto-refresh (~50ms, zero network) if reconstructed history already exists."""
    if not repo.has_reconstructed_snapshots():
        return False
    snaps = repo.list_net_worth_snapshots()
    recon_dates = [str(s["as_of_date"]) for s in snaps if str(s.get("source") or "") == "reconstructed"]
    if not recon_dates:
        return False
    earliest = min(recon_dates)
    start_floor = earliest[:7] + "-01"
    rebuild_net_worth_history(repo, start_date=start_floor, overwrite_bootstrap=False)
    return True
