"""Unit tests for PR 2 (Phases 4–5) shared connector, parser, and engine helpers."""

from __future__ import annotations

import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from financial_planner.connectors.broker_snapshot import prune_stale_and_mark_liquidated_holdings
from financial_planner.connectors.statement_parsers._pdf_common import extract_pdf_text_bounded
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines._fx import lookup_nearest_fx, lookup_prior
from financial_planner.engines._valuation import holding_value_usd, is_single_stock_holding


def test_prune_stale_and_mark_liquidated_holdings(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    repo.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "ibkr_flex", "country_group": "US"})
    for acc_id, name, ccy in (
        ("acc_active", "Active", "USD"),
        ("acc_liq", "Liquidated", "EUR"),
        ("acc_already_liq", "Already Liquidated", "USD"),
        ("acc_never_held", "Never Held", "USD"),
    ):
        repo.upsert_account(
            {
                "id": acc_id,
                "institution_id": "b1",
                "name": name,
                "account_type": "taxable",
                "tax_bucket": "taxable",
                "currency": ccy,
                "balance_local": 1000.0,
            }
        )

    # Seed holdings:
    # - acc_active: VTI (kept), SOLD (ibkr_flex -> pruned), SOLD_MD (market_data -> pruned), MANUAL_POS (other source -> kept)
    # - acc_liq: AAPL on 2026-04-09 (liquidated -> CASH:ZERO on 2026-04-10)
    # - acc_already_liq: AAPL on 2026-04-08 + CASH:ZERO on 2026-04-09 (already liquidated; differentiates only_check_latest_snapshot!)
    for acc_id, dt, ticker, qty, src in (
        ("acc_active", "2026-04-10", "VTI", 10.0, "ibkr_flex"),
        ("acc_active", "2026-04-10", "SOLD", 5.0, "ibkr_flex"),
        ("acc_active", "2026-04-10", "SOLD_MD", 2.0, "market_data"),
        ("acc_active", "2026-04-10", "MANUAL_POS", 1.0, "manual"),
        ("acc_liq", "2026-04-09", "AAPL", 3.0, "ibkr_flex"),
        ("acc_already_liq", "2026-04-08", "AAPL", 3.0, "ibkr_flex"),
        ("acc_already_liq", "2026-04-09", "CASH:ZERO", 0.0, "ibkr_flex"),
    ):
        repo.upsert_holding(
            {
                "account_id": acc_id,
                "as_of_date": dt,
                "ticker": ticker,
                "normalized_ticker": ticker,
                "asset_category": "US Equity",
                "currency": "USD",
                "quantity": qty,
                "cost_basis_local": 100.0,
                "market_price_local": 100.0,
                "market_value_local": qty * 100.0,
                "market_value_usd": qty * 100.0,
                "market_value_eur": qty * 90.0,
                "source": src,
            }
        )

    with repo.connect() as conn:
        prune_stale_and_mark_liquidated_holdings(
            repo,
            conn,
            source_tag="ibkr_flex",
            synced_tickers_by_acct_date={("acc_active", "2026-04-10"): {"VTI"}},
            synced_acct_dates={
                "acc_active": "2026-04-10",
                "acc_liq": "2026-04-10",
                "acc_already_liq": "2026-04-10",
                "acc_never_held": "2026-04-10",
            },
            accounts_with_holdings={"acc_active"},
            currency_by_account={"acc_liq": "EUR"},
            only_check_latest_snapshot=True,
        )

    latest = repo.list_latest_holdings(primary_only=False)
    by_acct = {(h["account_id"], h["normalized_ticker"]): h for h in latest}
    assert ("acc_active", "VTI") in by_acct
    assert ("acc_active", "MANUAL_POS") in by_acct
    assert ("acc_active", "SOLD") not in by_acct
    assert ("acc_active", "SOLD_MD") not in by_acct
    assert ("acc_liq", "AAPL") not in by_acct

    with repo.connect() as conn:
        marker = conn.execute(
            "SELECT currency, quantity, as_of_date FROM holdings WHERE account_id = 'acc_liq' AND normalized_ticker = 'CASH:ZERO'"
        ).fetchone()
        already_liq_today = conn.execute(
            "SELECT 1 FROM holdings WHERE account_id = 'acc_already_liq' AND as_of_date = '2026-04-10'"
        ).fetchone()
        never_held_marker = conn.execute(
            "SELECT 1 FROM holdings WHERE account_id = 'acc_never_held'"
        ).fetchone()
    assert marker is not None
    assert marker["currency"] == "EUR"
    assert marker["quantity"] == 0.0
    assert marker["as_of_date"] == "2026-04-10"
    assert already_liq_today is None
    assert never_held_marker is None

    # With only_check_latest_snapshot=False (broker_snapshot mode), acc_already_liq DOES get a 2026-04-10 marker
    with repo.connect() as conn:
        prune_stale_and_mark_liquidated_holdings(
            repo,
            conn,
            source_tag="ibkr_flex",
            synced_tickers_by_acct_date={},
            synced_acct_dates={"acc_already_liq": "2026-04-10"},
            accounts_with_holdings=set(),
            only_check_latest_snapshot=False,
        )
        already_liq_today_after = conn.execute(
            "SELECT normalized_ticker FROM holdings WHERE account_id = 'acc_already_liq' AND as_of_date = '2026-04-10'"
        ).fetchone()
    assert already_liq_today_after is not None
    assert already_liq_today_after["normalized_ticker"] == "CASH:ZERO"


def test_extract_pdf_text_bounded_enforces_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Directory (non-regular) -> None
    assert extract_pdf_text_bounded(tmp_path, max_bytes=1024, max_pages=5) is None

    pdf_file = tmp_path / "sample.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n" + b"x" * 200)
    # Oversized -> None
    assert extract_pdf_text_bounded(pdf_file, max_bytes=50, max_pages=5) is None

    class _FakePage:
        def __init__(self, text: str) -> None:
            self._text = text

        def extract_text(self) -> str:
            return self._text

    class _FakePdf:
        def __init__(self, pages: list[str]) -> None:
            self.pages = [_FakePage(p) for p in pages]

        def __enter__(self) -> _FakePdf:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    fake_mod = SimpleNamespace(open=lambda _p: _FakePdf(["Page 1", "   ", "Page 3", "Page 4"]))
    monkeypatch.setitem(__import__("sys").modules, "pdfplumber", fake_mod)

    out = extract_pdf_text_bounded(pdf_file, max_bytes=1024, max_pages=3, join_sep="\n\n", skip_blank_pages=True)
    assert out == "Page 1\n\nPage 3"

    # Truncation mode (reject_over_max_chars=False)
    truncated = extract_pdf_text_bounded(
        pdf_file,
        max_bytes=1024,
        max_pages=4,
        max_chars=8,
        join_sep="\n\n",
        skip_blank_pages=True,
        reject_over_max_chars=False,
    )
    assert truncated == "Page 1\n\n"

    # reject_over_max_chars=True returns None when total exceeds max_chars
    assert (
        extract_pdf_text_bounded(
            pdf_file,
            max_bytes=1024,
            max_pages=4,
            max_chars=8,
            reject_over_max_chars=True,
        )
        is None
    )

    # Blank-only PDF: require_non_empty=True -> None; require_non_empty=False -> ""
    blank_mod = SimpleNamespace(open=lambda _p: _FakePdf(["   ", "\n"]))
    monkeypatch.setitem(__import__("sys").modules, "pdfplumber", blank_mod)
    assert extract_pdf_text_bounded(pdf_file, max_bytes=1024, max_pages=4, require_non_empty=True) is None
    assert (
        extract_pdf_text_bounded(
            pdf_file,
            max_bytes=1024,
            max_pages=4,
            skip_blank_pages=True,
            require_non_empty=False,
        )
        == ""
    )

    # require_regular_file_lstat=True rejects symlinks via lstat()
    monkeypatch.setattr(Path, "lstat", lambda _self: SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_size=10))
    assert (
        extract_pdf_text_bounded(
            pdf_file,
            max_bytes=1024,
            max_pages=4,
            require_regular_file_lstat=True,
        )
        is None
    )


def test_lookup_prior_and_nearest_fx() -> None:
    dates = ["2026-01-10", "2026-02-10", "2026-03-10"]
    vals = [1.05, 1.10, 1.15]
    assert lookup_prior(dates, vals, "2026-01-01") is None
    assert lookup_prior(dates, vals, "2026-02-10") == 1.10
    assert lookup_prior(dates, vals, "2026-02-20") == 1.10
    assert lookup_nearest_fx(dates, vals, "2026-01-01", 1.20) == 1.05
    assert lookup_nearest_fx([], [], "2026-01-01", 1.20) == 1.20
    assert lookup_nearest_fx([], [], "2026-01-01", 0.0, default_fallback=1.08) == 1.08


def test_valuation_holding_value_usd_and_single_stock(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    repo.upsert_fx_rate("2026-04-01", "EUR", "USD", 1.12, "test")

    val, warn = holding_value_usd(repo, {"market_value_local": 1000.0, "currency": "EUR"})
    assert val == pytest.approx(1120.0)
    assert warn is None

    val_fb, warn_fb = holding_value_usd(repo, {"market_value_local": 0.0, "market_value_usd": 425.0, "currency": "USD"})
    assert val_fb == pytest.approx(425.0)
    assert warn_fb is None

    assert is_single_stock_holding("AAPL", 0.0) is True
    assert is_single_stock_holding("NVDA", None) is True
    assert is_single_stock_holding("VTI", None) is False
    assert is_single_stock_holding("CASH:ZERO", None) is False
    assert is_single_stock_holding("MANUAL:NOTE", None) is False
    assert is_single_stock_holding("VOO", 3.0) is False
