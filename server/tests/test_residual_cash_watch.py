"""`connectors/residual_cash.ResidualCashWatch` unit tests (Phase 4c extraction from `SyncOrchestrator.run_sync`).

End-to-end Plaid residual-cash behaviour (same-day and cross-day reconciliation, no double subtraction)
stays covered in `test_plaid_connector.py`; these tests pin the seed / record / reconcile steps directly.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from factories import make_account, make_institution

from financial_planner.connectors.residual_cash import ResidualCashWatch
from financial_planner.db.repository import LedgerRepository

AS_OF = "2026-11-02"
NEXT_DAY = "2026-11-03"


def _holding(
    account_id: str,
    ticker: str,
    *,
    price: float,
    qty: float = 10.0,
    source: str = "plaid",
    as_of_date: str = AS_OF,
    currency: str = "USD",
) -> dict[str, Any]:
    mv = round(price * qty, 2)
    return {
        "account_id": account_id,
        "as_of_date": as_of_date,
        "ticker": ticker,
        "normalized_ticker": ticker,
        "name": f"Synthetic {ticker}",
        "asset_category": "US Total Market",
        "raw_asset_class": "etf",
        "source_category": None,
        "currency": currency,
        "quantity": qty,
        "cost_basis_local": 0.0,
        "market_price_local": price,
        "market_value_local": mv,
        "market_value_usd": mv,
        "market_value_eur": round(mv / 1.1, 2),
        "source": source,
    }


def _plaid_setup(
    tmp_path: Path,
    *,
    pending: dict[str, Any] | None = None,
    balance_local: float = 1_000.0,
    currency: str = "USD",
    holding_currency: str = "USD",
) -> LedgerRepository:
    repo = LedgerRepository(tmp_path / "ledger.db")
    config: dict[str, Any] = {"environment": "production"}
    if pending is not None:
        config["pending_residual_cash_reconcile"] = pending
    make_institution(repo, "plaid_inst", connector_type="plaid", config_json=json.dumps(config))
    make_account(
        repo,
        "plaid_acct",
        institution_id="plaid_inst",
        balance_local=balance_local,
        currency=currency,
    )
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=0.0, currency=holding_currency))
    return repo


def _raw_config_json(repo: LedgerRepository, inst_id: str) -> str:
    with repo.connect() as conn:
        row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (inst_id,)).fetchone()
    assert row is not None
    return str(row["config_json"])


def test_empty_watch_is_falsy_and_reconciles_nothing(tmp_path: Path) -> None:
    watch = ResidualCashWatch(LedgerRepository(tmp_path / "ledger.db"))
    assert not watch
    assert watch.reconcile() == {}


def test_seed_persisted_loads_pending_plaid_entries_with_unpriced_holdings(tmp_path: Path) -> None:
    repo = _plaid_setup(
        tmp_path,
        pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI", "GONE"]}},
        currency=" usd ",
    )
    watch = ResidualCashWatch(repo)

    watch.seed_persisted()

    assert watch
    assert watch.entries == {
        "plaid_acct": {
            "institution_id": "plaid_inst",
            "prev_balance": 1_000.0,
            "currency": "USD",
            "unpriced_tickers": {"VTI"},
        }
    }


def test_seed_persisted_only_inst_id_and_connector_filtering(tmp_path: Path) -> None:
    repo = _plaid_setup(tmp_path, pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}})
    make_institution(
        repo,
        "plaid_inst_2",
        connector_type="plaid",
        config_json=json.dumps(
            {"pending_residual_cash_reconcile": {"plaid_acct_2": {"as_of_date": AS_OF, "tickers": ["VXUS"]}}}
        ),
    )
    make_account(repo, "plaid_acct_2", institution_id="plaid_inst_2", balance_local=500.0)
    repo.upsert_holding(_holding("plaid_acct_2", "VXUS", price=0.0))

    make_institution(
        repo,
        "manual_inst",
        connector_type="manual",
        config_json=json.dumps(
            {"pending_residual_cash_reconcile": {"manual_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}}}
        ),
    )
    make_account(repo, "manual_acct", institution_id="manual_inst", balance_local=50.0)
    repo.upsert_holding(_holding("manual_acct", "VTI", price=0.0))

    watch = ResidualCashWatch(repo)
    watch.seed_persisted(only_inst_id="manual_inst")
    assert not watch
    assert watch.entries == {}

    watch.seed_persisted(only_inst_id="plaid_inst")
    assert watch
    assert set(watch.entries) == {"plaid_acct"}

    watch.seed_persisted()
    assert set(watch.entries) == {"plaid_acct", "plaid_acct_2"}


@pytest.mark.parametrize(
    ("raw_config_json", "account_active", "create_account", "holding_kwargs"),
    [
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": {"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}}}),
            False,
            True,
            {"ticker": "VTI", "price": 0.0},
            id="inactive-account",
        ),
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": {"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}}}),
            True,
            True,
            {"ticker": "VTI", "price": 0.0, "source": "manual"},
            id="non-plaid-or-market-data-source",
        ),
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": {"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}}}),
            True,
            True,
            {"ticker": "VTI", "price": 0.0, "as_of_date": "2026-11-01"},
            id="holding-older-than-tracked-date",
        ),
        pytest.param("[]", True, True, {"ticker": "VTI", "price": 0.0}, id="non-dict-config-list"),
        pytest.param("null", True, True, {"ticker": "VTI", "price": 0.0}, id="non-dict-config-null"),
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": ["plaid_acct"]}),
            True,
            True,
            {"ticker": "VTI", "price": 0.0},
            id="non-dict-pending-map",
        ),
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": {"plaid_acct": "not-a-dict"}}),
            True,
            True,
            {"ticker": "VTI", "price": 0.0},
            id="non-dict-pending-entry",
        ),
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": {"plaid_acct": {"as_of_date": AS_OF, "tickers": 123}}}),
            True,
            True,
            {"ticker": "VTI", "price": 0.0},
            id="tickers-non-iterable-int",
        ),
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": {"plaid_acct": {"as_of_date": AS_OF, "tickers": "VTI"}}}),
            True,
            True,
            # Single-letter ticker "V" catches accidental character-by-character str iteration.
            {"ticker": "V", "price": 0.0},
            id="tickers-string-not-split-into-chars",
        ),
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": {"plaid_acct": {"as_of_date": AS_OF, "tickers": []}}}),
            True,
            True,
            {"ticker": "VTI", "price": 0.0},
            id="tickers-empty",
        ),
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": {"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}}}),
            True,
            False,
            None,
            id="missing-account",
        ),
        pytest.param(
            json.dumps({"pending_residual_cash_reconcile": {"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}}}),
            True,
            True,
            None,
            id="account-with-no-holdings",
        ),
    ],
)
def test_seed_persisted_skips_excluded_or_malformed_entries(
    tmp_path: Path,
    raw_config_json: str,
    account_active: bool,
    create_account: bool,
    holding_kwargs: dict[str, Any] | None,
) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    make_institution(repo, "plaid_inst", connector_type="plaid", config_json=raw_config_json)
    if create_account:
        make_account(repo, "plaid_acct", institution_id="plaid_inst", balance_local=1_000.0, active=account_active)
        if holding_kwargs is not None:
            repo.upsert_holding(_holding("plaid_acct", **holding_kwargs))

    watch = ResidualCashWatch(repo)
    watch.seed_persisted()

    assert not watch
    assert watch.entries == {}


def test_record_ok_sync_evicts_only_target_inst_reseeds_and_adds_residual_accounts(tmp_path: Path) -> None:
    repo = _plaid_setup(
        tmp_path,
        pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}},
    )
    # Untracked $0 option on plaid_acct: re-seeding from persisted config must keep only {"VTI"}
    # and the residual_accts dedup guard (`if aid in self.entries: continue`) must not widen it.
    repo.upsert_holding(_holding("plaid_acct", "OPT_ZERO", price=0.0))
    # Fresh account reported only via residual_accts (not in persisted config) with padded lowercase currency.
    make_account(repo, "fresh_acct", institution_id="plaid_inst", balance_local=250.0, currency=" cad ")
    repo.upsert_holding(_holding("fresh_acct", "VXUS", price=0.0, currency="CAD"))

    watch = ResidualCashWatch(repo)
    watch.entries["stale_acct"] = {
        "institution_id": "plaid_inst",
        "prev_balance": 1.0,
        "currency": "USD",
        "unpriced_tickers": {"OLD"},
    }
    other_entry = {
        "institution_id": "other_plaid_inst",
        "prev_balance": 420.0,
        "currency": "USD",
        "unpriced_tickers": {"BND"},
    }
    watch.entries["other_inst_acct"] = dict(other_entry)

    watch.record_ok_sync("plaid_inst", ["plaid_acct", "fresh_acct", "missing_acct"])

    assert watch
    assert watch.entries == {
        "other_inst_acct": other_entry,
        "plaid_acct": {
            "institution_id": "plaid_inst",
            "prev_balance": 1_000.0,
            "currency": "USD",
            "unpriced_tickers": {"VTI"},
        },
        "fresh_acct": {
            "institution_id": "plaid_inst",
            "prev_balance": 250.0,
            "currency": "CAD",
            "unpriced_tickers": {"VXUS"},
        },
    }


def test_reconcile_lowers_residual_cash_clears_pending_and_is_idempotent(tmp_path: Path) -> None:
    repo = _plaid_setup(tmp_path, pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}})
    watch = ResidualCashWatch(repo)
    watch.seed_persisted()
    assert watch
    # Holding priced later in the sync (e.g. by market_data_global): 10 x 25.00 = 250.00
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=25.0, source="market_data"))

    warnings = watch.reconcile()

    assert warnings == {}
    assert not watch
    assert watch.entries == {}
    acct = repo.get_account("plaid_acct")
    assert acct is not None and acct["balance_local"] == 750.0
    inst = repo.get_institution("plaid_inst")
    assert inst is not None
    cfg = inst.get("config") or json.loads(inst.get("config_json") or "{}")
    assert "pending_residual_cash_reconcile" not in cfg

    # Repeat reconcile() on the same instance must be a safe no-op and never clobber intervening changes.
    with repo.connect() as conn:
        conn.execute("UPDATE accounts SET balance_local = ? WHERE id = ?", (900.0, "plaid_acct"))
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=40.0, source="market_data"))
    assert watch.reconcile() == {}
    acct_after = repo.get_account("plaid_acct")
    assert acct_after is not None and acct_after["balance_local"] == 900.0


def test_reconcile_preserves_entries_when_transaction_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _plaid_setup(tmp_path, pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}})
    watch = ResidualCashWatch(repo)
    watch.seed_persisted()
    expected_entries = {k: dict(v) for k, v in watch.entries.items()}
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=25.0, source="market_data"))

    real_tx = repo.immediate_transaction

    @contextmanager
    def failing_tx() -> Iterator[sqlite3.Connection]:
        with real_tx() as conn:
            yield conn
            raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(repo, "immediate_transaction", failing_tx)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        watch.reconcile()

    # Transaction rolled back AND watch entries were NOT prematurely cleared.
    assert watch
    assert watch.entries == expected_entries
    acct = repo.get_account("plaid_acct")
    assert acct is not None and acct["balance_local"] == 1_000.0
    cfg = json.loads(_raw_config_json(repo, "plaid_inst"))
    assert "pending_residual_cash_reconcile" in cfg

    # Retrying after the transient DB error commits cleanly and clears entries.
    monkeypatch.setattr(repo, "immediate_transaction", real_tx)
    assert watch.reconcile() == {}
    assert not watch
    acct_after = repo.get_account("plaid_acct")
    assert acct_after is not None and acct_after["balance_local"] == 750.0


def test_reconcile_keeps_still_unpriced_tickers_pending_and_advances_as_of_date(tmp_path: Path) -> None:
    repo = _plaid_setup(tmp_path, pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI", "VXUS"]}})
    repo.upsert_holding(_holding("plaid_acct", "VXUS", price=0.0, as_of_date=AS_OF))
    watch = ResidualCashWatch(repo)
    watch.seed_persisted()

    # Next day: VTI prices at $200, while VXUS carries forward unpriced on NEXT_DAY.
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=20.0, source="market_data", as_of_date=NEXT_DAY))
    repo.upsert_holding(_holding("plaid_acct", "VXUS", price=0.0, source="plaid", as_of_date=NEXT_DAY))

    assert watch.reconcile() == {}
    assert not watch

    acct = repo.get_account("plaid_acct")
    assert acct is not None and acct["balance_local"] == 800.0
    cfg = json.loads(_raw_config_json(repo, "plaid_inst"))
    assert cfg["pending_residual_cash_reconcile"] == {
        "plaid_acct": {"as_of_date": NEXT_DAY, "tickers": ["VXUS"]}
    }

    # Immediate repeat reconcile() is a no-op; re-seeding after VXUS prices finishes reconciliation.
    assert watch.reconcile() == {}
    watch.seed_persisted()
    assert watch
    repo.upsert_holding(_holding("plaid_acct", "VXUS", price=15.0, source="market_data", as_of_date=NEXT_DAY))
    assert watch.reconcile() == {}
    acct_final = repo.get_account("plaid_acct")
    assert acct_final is not None and acct_final["balance_local"] == 650.0
    assert "pending_residual_cash_reconcile" not in json.loads(_raw_config_json(repo, "plaid_inst"))


@pytest.mark.parametrize(
    ("prev_balance", "priced_price", "expected_balance", "expect_pending_present"),
    [
        pytest.param(100.0, 25.0, 0.0, False, id="clamps-floor-at-zero"),
        pytest.param(1_000.0, 0.0, 1_000.0, True, id="noop-when-still-unpriced"),
    ],
)
def test_reconcile_balance_floor_and_noop_cases(
    tmp_path: Path,
    prev_balance: float,
    priced_price: float,
    expected_balance: float,
    expect_pending_present: bool,
) -> None:
    repo = _plaid_setup(
        tmp_path,
        pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}},
        balance_local=prev_balance,
    )
    watch = ResidualCashWatch(repo)
    watch.seed_persisted()
    if priced_price > 0.0:
        repo.upsert_holding(_holding("plaid_acct", "VTI", price=priced_price, source="market_data"))

    assert watch.reconcile() == {}
    assert not watch
    acct = repo.get_account("plaid_acct")
    assert acct is not None and acct["balance_local"] == expected_balance
    cfg = json.loads(_raw_config_json(repo, "plaid_inst"))
    assert ("pending_residual_cash_reconcile" in cfg) is expect_pending_present


def test_reconcile_preserves_sibling_account_in_pending_config(tmp_path: Path) -> None:
    pending = {
        "plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]},
        "plaid_acct_2": {"as_of_date": AS_OF, "tickers": ["VXUS"]},
    }
    repo = _plaid_setup(tmp_path, pending=pending)
    make_account(repo, "plaid_acct_2", institution_id="plaid_inst", balance_local=500.0)
    repo.upsert_holding(_holding("plaid_acct_2", "VXUS", price=0.0))

    watch = ResidualCashWatch(repo)
    watch.seed_persisted()
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=25.0, source="market_data"))

    assert watch.reconcile() == {}
    acct1 = repo.get_account("plaid_acct")
    acct2 = repo.get_account("plaid_acct_2")
    assert acct1 is not None and acct1["balance_local"] == 750.0
    assert acct2 is not None and acct2["balance_local"] == 500.0
    cfg = json.loads(_raw_config_json(repo, "plaid_inst"))
    assert cfg["pending_residual_cash_reconcile"] == {
        "plaid_acct_2": {"as_of_date": AS_OF, "tickers": ["VXUS"]}
    }


@pytest.mark.parametrize(
    ("acct_ccy", "holding_ccy", "fx_rates", "priced_price", "expected_balance", "expected_warn_substrings"),
    [
        pytest.param(
            " cad ",
            " usd ",
            [("CAD", "USD", 0.75)],
            30.0,  # 10 x 30 USD = 300 USD / 0.75 = 400 CAD -> 1000 - 400 = 600 CAD
            600.0,
            [],
            id="cad-account-usd-holding-with-fx-rate",
        ),
        pytest.param(
            "USD",
            "EUR",
            [("EUR", "USD", 1.25)],
            20.0,  # 10 x 20 EUR = 200 EUR * 1.25 = 250 USD -> 1000 - 250 = 750 USD
            750.0,
            [],
            id="usd-account-eur-holding-with-fx-rate",
        ),
        pytest.param(
            "CAD",
            "USD",
            [],
            25.0,  # Missing CAD/USD falls back to 1:1 with warning
            750.0,
            ["CAD/USD"],
            id="missing-acct-fx-rate-emits-warning",
        ),
        pytest.param(
            "USD",
            "AUD",
            [],
            25.0,  # Missing AUD/USD falls back to 1:1 with warning
            750.0,
            ["AUD/USD"],
            id="missing-holding-fx-rate-emits-warning",
        ),
        pytest.param(
            "CAD",
            "AUD",
            [],
            25.0,
            750.0,
            ["CAD/USD", "AUD/USD"],
            id="missing-both-fx-rates-emits-both-warnings",
        ),
    ],
)
def test_reconcile_cross_currency_fx_conversion_and_warnings(
    tmp_path: Path,
    acct_ccy: str,
    holding_ccy: str,
    fx_rates: list[tuple[str, str, float]],
    priced_price: float,
    expected_balance: float,
    expected_warn_substrings: list[str],
) -> None:
    repo = _plaid_setup(
        tmp_path,
        pending={"plaid_acct": {"as_of_date": AS_OF, "tickers": ["VTI"]}},
        currency=acct_ccy,
        holding_currency=holding_ccy,
    )
    for base_ccy, quote_ccy, rate in fx_rates:
        repo.upsert_fx_rate(AS_OF, base_ccy, quote_ccy, rate, "test")

    watch = ResidualCashWatch(repo)
    watch.seed_persisted()
    repo.upsert_holding(
        _holding("plaid_acct", "VTI", price=priced_price, source="market_data", currency=holding_ccy)
    )

    warnings = watch.reconcile()
    acct = repo.get_account("plaid_acct")
    assert acct is not None and acct["balance_local"] == expected_balance
    if not expected_warn_substrings:
        assert warnings == {}
    else:
        inst_warns = warnings.get("plaid_inst", [])
        assert len(inst_warns) == len(expected_warn_substrings)
        for sub in expected_warn_substrings:
            assert any(sub in w for w in inst_warns)
    # Repeat call must not re-emit duplicate FX warnings.
    assert watch.reconcile() == {}


@pytest.mark.parametrize(
    "raw_config_json",
    [
        pytest.param("{corrupt", id="corrupt-json-preserved"),
        pytest.param("[]", id="non-dict-list-preserved"),
        pytest.param("null", id="non-dict-null-preserved"),
        pytest.param('{  "environment": "production"  }', id="no-pending-skips-writeback"),
    ],
)
def test_reconcile_handles_malformed_config_json_and_skips_clean_writeback(
    tmp_path: Path,
    raw_config_json: str,
) -> None:
    repo = _plaid_setup(tmp_path)
    watch = ResidualCashWatch(repo)
    watch.record_ok_sync("plaid_inst", ["plaid_acct"])
    with repo.connect() as conn:
        conn.execute("UPDATE institutions SET config_json = ? WHERE id = ?", (raw_config_json, "plaid_inst"))
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=25.0, source="market_data"))

    assert watch.reconcile() == {}
    assert not watch
    acct = repo.get_account("plaid_acct")
    assert acct is not None and acct["balance_local"] == 750.0
    assert _raw_config_json(repo, "plaid_inst") == raw_config_json


@pytest.mark.parametrize(
    "malformed_entry",
    [
        pytest.param({"as_of_date": AS_OF, "tickers": 123}, id="tickers-int"),
        pytest.param({"as_of_date": AS_OF, "tickers": "VTI"}, id="tickers-string"),
        pytest.param({"as_of_date": AS_OF, "tickers": {"VTI": True}}, id="tickers-dict"),
        pytest.param("not-a-dict", id="entry-not-dict"),
    ],
)
def test_reconcile_cleans_malformed_tickers_in_pending_config(
    tmp_path: Path,
    malformed_entry: Any,
) -> None:
    repo = _plaid_setup(tmp_path)
    watch = ResidualCashWatch(repo)
    watch.record_ok_sync("plaid_inst", ["plaid_acct"])
    cfg = {"environment": "production", "pending_residual_cash_reconcile": {"plaid_acct": malformed_entry}}
    with repo.connect() as conn:
        conn.execute("UPDATE institutions SET config_json = ? WHERE id = ?", (json.dumps(cfg), "plaid_inst"))
    repo.upsert_holding(_holding("plaid_acct", "VTI", price=25.0, source="market_data"))

    assert watch.reconcile() == {}
    assert not watch
    acct = repo.get_account("plaid_acct")
    assert acct is not None and acct["balance_local"] == 750.0
    assert json.loads(_raw_config_json(repo, "plaid_inst")) == {"environment": "production"}
