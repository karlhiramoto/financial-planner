"""Plaid residual-cash reconciliation across one `SyncOrchestrator.run_sync` call.

Plaid investment accounts without a cash-equivalent security get their residual cash inferred as
`balance - priced holdings` while some holdings are still unpriced. When `market_data_global` or the
offline last-known-price fallback later prices those holdings (in the same sync, or in a later one
via `config_json.pending_residual_cash_reconcile`), the inferred cash must drop by exactly the newly
priced value so net worth never double-counts it. `ResidualCashWatch` tracks the affected accounts
for one sync run; `run_sync` seeds it, refreshes it after each `ok` connector sync, and reconciles it
after pricing.
"""

from __future__ import annotations

import json
import math
from typing import Any

from ..db.repository import LedgerRepository
from ..util.currency import norm_currency


class ResidualCashWatch:
    """Per-sync map of `account_id` -> `{institution_id, prev_balance, currency, unpriced_tickers}`."""

    def __init__(self, repo: LedgerRepository) -> None:
        self.repo = repo
        self.entries: dict[str, dict[str, Any]] = {}

    def __bool__(self) -> bool:
        return bool(self.entries)

    def seed_persisted(self, *, only_inst_id: str | None = None) -> None:
        """Load pending Plaid residual-cash reconciliation entries persisted in `config_json`.

        Allows carried-forward Plaid snapshots (`source in {'plaid', 'market_data'}` with unpriced
        Plaid rows dated `>= tracked_date`) so cross-day partial pricing still reconciles cleanly.
        """
        from .market_data import is_unpriced_holding  # noqa: PLC0415

        latest_now = self.repo.list_latest_holdings(primary_only=False)
        for inst_row in self.repo.list_institutions(enabled_only=False):
            if only_inst_id is not None and str(inst_row["id"]) != only_inst_id:
                continue
            if inst_row.get("connector_type") != "plaid":
                continue
            cfg = inst_row.get("config")
            if not isinstance(cfg, dict):
                try:
                    cfg = json.loads(inst_row.get("config_json") or "{}")
                except (TypeError, ValueError):
                    cfg = {}
            pending = cfg.get("pending_residual_cash_reconcile") if isinstance(cfg, dict) else None
            if not isinstance(pending, dict):
                continue
            for aid, entry in pending.items():
                if not isinstance(entry, dict):
                    continue
                tracked_date = str(entry.get("as_of_date") or "").strip()
                raw_tickers = entry.get("tickers")
                if not isinstance(raw_tickers, list):
                    continue
                tracked_tickers = {t for t in raw_tickers if isinstance(t, str) and t}
                if not tracked_tickers:
                    continue
                acct_row = self.repo.get_account(str(aid))
                if acct_row is None or not acct_row.get("active", True):
                    continue
                acct_holdings = [h for h in latest_now if str(h["account_id"]) == str(aid)]
                if not acct_holdings:
                    continue
                if not all(str(h.get("source") or "") in {"plaid", "market_data"} for h in acct_holdings):
                    continue
                still_unp = {
                    str(h["normalized_ticker"])
                    for h in acct_holdings
                    if str(h["normalized_ticker"]) in tracked_tickers
                    and str(h.get("source") or "") == "plaid"
                    and (not tracked_date or str(h.get("as_of_date") or "") >= tracked_date)
                    and is_unpriced_holding(h)
                }
                if still_unp:
                    self.entries[str(aid)] = {
                        "institution_id": str(inst_row["id"]),
                        "prev_balance": float(acct_row.get("balance_local") or 0.0),
                        "currency": norm_currency(acct_row.get("currency")),
                        "unpriced_tickers": still_unp,
                    }

    def record_ok_sync(self, inst_id: str, residual_accts: list[str]) -> None:
        """Refresh the watch after `inst_id` synced `ok` (non-`market_data` connectors only).

        `residual_accts` are the connector's `SyncResult._residual_cash_unpriced_accounts`.
        """
        # Evict any stale pre-seeded watch entries owned by `inst_id` so a fresh Plaid sync
        # that already priced holdings (or switched to cash-equivalent) never gets overwritten!
        for stale_aid in [
            k for k, v in self.entries.items() if str(v.get("institution_id") or "") == inst_id
        ]:
            self.entries.pop(stale_aid, None)
        self.seed_persisted(only_inst_id=inst_id)
        if residual_accts:
            from .market_data import is_unpriced_holding  # noqa: PLC0415

            latest_after_conn = self.repo.list_latest_holdings(primary_only=False)
            for aid in residual_accts:
                if aid in self.entries:
                    continue
                acct_row = self.repo.get_account(aid)
                if acct_row is None:
                    continue
                unp_tickers = {
                    str(h["normalized_ticker"])
                    for h in latest_after_conn
                    if str(h["account_id"]) == aid and is_unpriced_holding(h)
                }
                if unp_tickers:
                    self.entries[aid] = {
                        "institution_id": inst_id,
                        "prev_balance": float(acct_row.get("balance_local") or 0.0),
                        "currency": norm_currency(acct_row.get("currency")),
                        "unpriced_tickers": unp_tickers,
                    }

    def reconcile(self) -> dict[str, list[str]]:
        """Lower inferred residual cash by the value newly priced for watched tickers; return FX warnings by institution.

        Computes every delta and FX warning before opening the write transaction (no nested
        connections), then updates `accounts.balance_local` and clears reconciled tickers from
        `config_json.pending_residual_cash_reconcile` atomically. Clears `self.entries` only after
        the transaction commits (retaining state if a write error rolls it back) so repeat calls on
        the same instance are a safe no-op.
        """
        if not self.entries:
            return {}
        post_holdings = self.repo.list_latest_holdings(primary_only=False)
        pending_updates: list[tuple[str, str, float, set[str], str | None]] = []
        reconcile_warns_by_inst: dict[str, list[str]] = {}
        for aid, info in self.entries.items():
            unp_tickers = set(info["unpriced_tickers"])
            acct_ccy = str(info["currency"])
            prev_bal = float(info["prev_balance"])
            inst_owner = str(info.get("institution_id") or "")
            priced_delta = 0.0
            reconciled_tickers: set[str] = set()
            acct_usd_per_unit: float | None = None
            remaining_max_date: str | None = None
            for h in post_holdings:
                norm_tk = str(h["normalized_ticker"])
                if str(h["account_id"]) != aid or norm_tk not in unp_tickers:
                    continue
                mv_local = float(h.get("market_value_local") or 0.0)
                if not math.isfinite(mv_local) or abs(mv_local) <= 1e-9:
                    dt = str(h.get("as_of_date") or "").strip()
                    if dt and (remaining_max_date is None or dt > remaining_max_date):
                        remaining_max_date = dt
                    continue
                h_ccy = norm_currency(h.get("currency"))
                if h_ccy == acct_ccy:
                    priced_delta += mv_local
                    reconciled_tickers.add(norm_tk)
                else:
                    if acct_usd_per_unit is None:
                        if acct_ccy == "USD":
                            acct_usd_per_unit = 1.0
                        else:
                            acct_usd_per_unit, acct_fx_warn = self.repo.convert_to_usd(1.0, acct_ccy)
                            if acct_fx_warn:
                                reconcile_warns_by_inst.setdefault(inst_owner, []).append(acct_fx_warn)
                    mv_usd, h_fx_warn = self.repo.convert_to_usd(mv_local, h_ccy)
                    if h_fx_warn:
                        reconcile_warns_by_inst.setdefault(inst_owner, []).append(h_fx_warn)
                    if math.isfinite(acct_usd_per_unit) and acct_usd_per_unit > 1e-9:
                        priced_delta += mv_usd / acct_usd_per_unit
                        reconciled_tickers.add(norm_tk)
            if reconciled_tickers and math.isfinite(priced_delta) and abs(priced_delta) > 1e-9:
                new_bal = round(max(0.0, prev_bal - priced_delta), 2)
                pending_updates.append((aid, inst_owner, new_bal, reconciled_tickers, remaining_max_date))

        if pending_updates:
            with self.repo.immediate_transaction() as conn:
                cfg_cache: dict[str, dict[str, Any] | None] = {}
                dirty_insts: set[str] = set()
                for aid, inst_owner, new_bal, reconciled_tickers, remaining_max_date in pending_updates:
                    conn.execute(
                        "UPDATE accounts SET balance_local = ? WHERE id = ?",
                        (new_bal, aid),
                    )
                    if inst_owner:
                        if inst_owner not in cfg_cache:
                            row = conn.execute(
                                "SELECT config_json FROM institutions WHERE id = ?",
                                (inst_owner,),
                            ).fetchone()
                            raw_cfg: Any = None
                            if row:
                                try:
                                    raw_cfg = json.loads(row["config_json"] or "{}")
                                except (TypeError, ValueError):
                                    raw_cfg = None
                            cfg_cache[inst_owner] = raw_cfg if isinstance(raw_cfg, dict) else None
                        cfg_obj = cfg_cache[inst_owner]
                        pending_map = (
                            cfg_obj.get("pending_residual_cash_reconcile")
                            if isinstance(cfg_obj, dict)
                            else None
                        )
                        if isinstance(pending_map, dict) and aid in pending_map:
                            entry = pending_map.get(aid)
                            raw_tickers = entry.get("tickers") if isinstance(entry, dict) else None
                            remaining = [
                                t
                                for t in (raw_tickers if isinstance(raw_tickers, list) else [])
                                if isinstance(t, str) and t and t not in reconciled_tickers
                            ]
                            if remaining and isinstance(entry, dict):
                                updated_entry = {**entry, "tickers": remaining}
                                if remaining_max_date:
                                    updated_entry["as_of_date"] = remaining_max_date
                                if updated_entry != entry:
                                    pending_map[aid] = updated_entry
                                    dirty_insts.add(inst_owner)
                            else:
                                pending_map.pop(aid, None)
                                if not pending_map and isinstance(cfg_obj, dict):
                                    cfg_obj.pop("pending_residual_cash_reconcile", None)
                                dirty_insts.add(inst_owner)
                for inst_owner in sorted(dirty_insts):
                    cfg_obj = cfg_cache[inst_owner]
                    if isinstance(cfg_obj, dict):
                        conn.execute(
                            "UPDATE institutions SET config_json = ? WHERE id = ?",
                            (json.dumps(cfg_obj), inst_owner),
                        )
        self.entries.clear()
        return reconcile_warns_by_inst
