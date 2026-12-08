"""`connectors/residual_cash.ResidualCashWatch` unit tests (Phase 4c extraction from `SyncOrchestrator.run_sync`).

End-to-end Plaid residual-cash behaviour (same-day and cross-day reconciliation, no double subtraction)
stays covered in `test_plaid_connector.py`; these tests pin the seed / record / reconcile steps directly.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from factories import make_account, make_institution

from financial_planner.connectors.residual_cash import ResidualCashWatch
from financial_planner.db.repository import LedgerRepository

AS_OF = "2026-11-02"


def _holding(account_id: str, ticker: str, *, price: float, qty: float = 10.0, source: str = "plaid") -> dict[str, Any]:
    return {
        "account_id": account_id,
        "as_of_date": AS_OF,
        "ticker": ticker,
        "normalized_ticker": ticker,
        "name": f"Synthetic {ticker}",
        "asset_category": "US Total Market",
        "raw_asset_class": "etf",
        "source_category": None,
        "currency": "USD",
        "quantity": qty,
        "cost_basis_local": 0.0,
        "market_price_local": price,
        "market_value_local": round(price * qty, 2),
        "market_value_usd": round(price * qty, 2),
        "market_value_eur": round(price * qty / 1.1, 2),
        "source": source,
    }


def _plaid_setup(tmp_path: Path, *, pending: dict[str, Any] | None = None) -> LedgerRepository:
    repo = LedgerRepository(tmp_path / "ledger.db")
    config: dict[str, Any] = {"environment": "production"}
    if pending is not None:
        config["pending_residual_cash_reconcile"] = pending
    make_institution(repo, "plaid_inst", connector_type="plaid", config_json=json.dumps(config))
    make_account(repo, "plaid_acct", institution_id="plaid_inst", balance_local=1_000.0)
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=0.0))
    return repo


def test_empty_watch_is_falsy_and_reconciles_nothing(tmp_path: Path) -> None:
    watch = ResidualCashWatch(LedgerRepository(tmp_path / "ledger.db"))
    assert not watch
    assert watch.reconcile() == {}


def test_seed_persisted_loads_pending_plaid_entries_with_unpriced_holdings(tmp_path: Path) -> None:
    repo = _plaid_setup(tmp_path, pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI", "GONE"]}})
    watch = ResidualCashWatch(repo)

    watch.seed_persisted()

    assert watch.entries == {
        "plaid_acct": {
            "institution_id": "plaid_inst",
            "prev_balance": 1_000.0,
            "currency": "USD",
            "unpriced_tickers": {"VTI"},
        }
    }


def test_seed_persisted_ignores_non_plaid_and_filtered_institutions(tmp_path: Path) -> None:
    repo = _plaid_setup(tmp_path, pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}})
    pending = {"other_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}}
    make_institution(repo, "manual_inst", connector_type="manual", config_json=json.dumps({"pending_residual_cash_reconcile": pending}))
    make_account(repo, "other_acct", institution_id="manual_inst", balance_local=50.0)
    repo.upsert_holding(_holding("other_acct", "VTI", price=0.0))
    watch = ResidualCashWatch(repo)

    watch.seed_persisted(only_inst_id="manual_inst")
    assert watch.entries == {}
    watch.seed_persisted()
    assert set(watch.entries) == {"plaid_acct"}


def test_record_ok_sync_evicts_stale_entries_and_adds_residual_accounts(tmp_path: Path) -> None:
    repo = _plaid_setup(tmp_path)
    watch = ResidualCashWatch(repo)
    watch.entries["stale_acct"] = {
        "institution_id": "plaid_inst",
        "prev_balance": 1.0,
        "currency": "USD",
        "unpriced_tickers": {"OLD"},
    }

    watch.record_ok_sync("plaid_inst", ["plaid_acct", "missing_acct"])

    assert watch.entries == {
        "plaid_acct": {
            "institution_id": "plaid_inst",
            "prev_balance": 1_000.0,
            "currency": "USD",
            "unpriced_tickers": {"VTI"},
        }
    }


def test_reconcile_lowers_residual_cash_and_clears_pending_config(tmp_path: Path) -> None:
    repo = _plaid_setup(tmp_path, pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}})
    watch = ResidualCashWatch(repo)
    watch.seed_persisted()
    # Holding priced later in the sync (e.g. by market_data_global): 10 x 25.00 = 250.00
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=25.0, source="market_data"))

    warnings = watch.reconcile()

    assert warnings == {}
    acct = repo.get_account("plaid_acct")
    assert acct is not None and acct["balance_local"] == 750.0
    inst = repo.get_institution("plaid_inst")
    assert inst is not None
    cfg = inst.get("config") or json.loads(inst.get("config_json") or "{}")
    assert "pending_residual_cash_reconcile" not in cfg


def test_reconcile_keeps_still_unpriced_tickers_pending(tmp_path: Path) -> None:
    repo = _plaid_setup(tmp_path, pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI", "VXUS"]}})
    repo.upsert_holding(_holding("plaid_acct", "VXUS", price=0.0))
    watch = ResidualCashWatch(repo)
    watch.seed_persisted()
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=20.0, source="market_data"))

    watch.reconcile()

    acct = repo.get_account("plaid_acct")
    assert acct is not None and acct["balance_local"] == 800.0
    inst = repo.get_institution("plaid_inst")
    assert inst is not None
    cfg = inst.get("config") or json.loads(inst.get("config_json") or "{}")
    assert cfg["pending_residual_cash_reconcile"] == {"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VXUS"]}}
