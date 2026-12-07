"""Display-currency validation parity across engines.

``compute_accounts_overview``, ``get_real_estate_summary`` and ``analyze_spending`` already reject
unsupported display currencies; ``compute_net_worth_summary`` and ``analyze_portfolio_performance``
used to silently fall back to USD (also for padded input such as ``" eur "``). Dashboard surfaces
that intentionally clamp to USD normalize the currency in ``main.py`` before calling engines.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.engines.accounts import compute_accounts_overview
from financial_planner.engines.analyst import analyze_portfolio_performance
from financial_planner.engines.net_worth import compute_net_worth_summary

ENGINES: dict[str, Callable[..., dict[str, Any]]] = {
    "net_worth": lambda repo, ccy: compute_net_worth_summary(repo, currency=ccy, persist_snapshot=False),
    "analyst": lambda repo, ccy: analyze_portfolio_performance(repo, currency=ccy),
    "accounts": lambda repo, ccy: compute_accounts_overview(repo, currency=ccy),
}


@pytest.fixture(scope="module")
def demo_repo(tmp_path_factory: pytest.TempPathFactory) -> LedgerRepository:
    repo = LedgerRepository(Path(tmp_path_factory.mktemp("ccy")) / "demo.db")
    seed_demo_data(repo)
    return repo


@pytest.mark.parametrize("engine", sorted(ENGINES))
@pytest.mark.parametrize("bad", ["GBP", "usdx", "U SD"])
def test_unsupported_display_currency_is_rejected(demo_repo: LedgerRepository, engine: str, bad: str) -> None:
    with pytest.raises(ValueError, match="Unsupported currency"):
        ENGINES[engine](demo_repo, bad)


@pytest.mark.parametrize("engine", sorted(ENGINES))
def test_padded_lowercase_display_currency_is_normalized(demo_repo: LedgerRepository, engine: str) -> None:
    out = ENGINES[engine](demo_repo, " eur ")
    assert out.get("display_currency", out.get("currency")) == "EUR"


@pytest.mark.parametrize("engine", sorted(ENGINES))
def test_empty_display_currency_defaults_to_usd(demo_repo: LedgerRepository, engine: str) -> None:
    out = ENGINES[engine](demo_repo, "")
    assert out.get("display_currency", out.get("currency")) == "USD"
