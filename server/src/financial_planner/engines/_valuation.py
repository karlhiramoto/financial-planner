"""Shared holding USD valuation and single-stock classification helpers for financial engines."""

from __future__ import annotations

from typing import Any

from ..connectors.asset_classification import TICKER_ASSET_CATEGORIES
from ..db.repository import LedgerRepository

BROAD_FUND_TICKERS: frozenset[str] = frozenset(TICKER_ASSET_CATEGORIES.keys())
_NON_SINGLE_STOCK_PREFIXES: tuple[str, ...] = ("CASH:", "MANUAL:", "TR-")


def holding_value_usd(repo: LedgerRepository, holding: dict[str, Any]) -> tuple[float, str | None]:
    """Convert a holding's local market value dynamically to USD using cached FX rates."""
    mv_local = float(holding.get("market_value_local") or 0.0)
    ccy = str(holding.get("currency") or "USD").upper()
    if mv_local != 0.0:
        return repo.convert_to_usd(mv_local, ccy)
    return float(holding.get("market_value_usd") or 0.0), None


def is_single_stock_holding(ticker: Any, expense_ratio_bps: float | None) -> bool:
    """True for explicit MER=0 equities or unknown-MER non-broad-fund tickers."""
    t_up = str(ticker or "").strip().upper()
    if not t_up:
        return False
    return (expense_ratio_bps == 0.0) or (
        expense_ratio_bps is None
        and t_up not in BROAD_FUND_TICKERS
        and not t_up.startswith(_NON_SINGLE_STOCK_PREFIXES)
    )
