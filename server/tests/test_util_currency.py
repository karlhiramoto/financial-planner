"""Unit and parity tests for `financial_planner.util.currency` normalisation and display validation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from financial_planner.connectors.market_data import _norm_currency as market_norm_currency
from financial_planner.engines import accounts, analyst, net_worth, real_estate, spending
from financial_planner.util.currency import (
    DEFAULT_FX_USD_PER_EUR,
    SUPPORTED_DISPLAY_CURRENCIES,
    norm_currency,
    resolve_display_currency,
)

ENGINE_CURRENCY_ENTRYPOINTS: dict[str, Callable[[Any], Any]] = {
    "accounts": lambda ccy: accounts.compute_accounts_overview(None, currency=ccy),  # type: ignore[arg-type]
    "analyst": lambda ccy: analyst.analyze_portfolio_performance(None, timeframe="1Y", currency=ccy),  # type: ignore[arg-type]
    "net_worth": lambda ccy: net_worth.compute_net_worth_summary(None, currency=ccy),  # type: ignore[arg-type]
    "real_estate": lambda ccy: real_estate.get_real_estate_summary(None, currency=ccy),  # type: ignore[arg-type]
    "spending": lambda ccy: spending.analyze_spending(None, currency=ccy),  # type: ignore[arg-type]
}


@pytest.mark.parametrize("raw", [None, "", "  ", "usd", " eur ", "GBP", 0, False, "Usd"])
def test_norm_currency_matches_market_data_copy(raw: Any) -> None:
    """`norm_currency` matches the market-data copy, including the default fallback."""
    assert norm_currency(raw) == market_norm_currency(raw)
    assert norm_currency(raw, default="EUR") == market_norm_currency(raw, "EUR")


def test_supported_display_currencies_match_every_engine() -> None:
    """Every engine currently allows exactly the shared display-currency set."""
    for engine in (accounts, analyst, net_worth, real_estate, spending):
        assert set(engine.VALID_CURRENCIES) == set(SUPPORTED_DISPLAY_CURRENCIES), engine.__name__


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, "USD"), ("", "USD"), ("   ", "USD"), (" eur ", "EUR"), ("usd", "USD")],
)
def test_resolve_display_currency_normalises(raw: Any, expected: str) -> None:
    """Blank/whitespace requests default to USD and codes are trimmed and upper-cased."""
    assert resolve_display_currency(raw) == expected


@pytest.mark.parametrize("bad", [" gbp ", "CHF", "usdx"])
def test_resolve_display_currency_error_matches_all_five_engines(bad: str) -> None:
    """Unsupported currencies raise the exact same message as all five display-currency engines."""
    with pytest.raises(ValueError) as util_exc:
        resolve_display_currency(bad)
    expected_msg = f"Unsupported currency '{bad.strip().upper()}'. Expected one of ['EUR', 'USD']."
    assert str(util_exc.value) == expected_msg
    for name, fn in ENGINE_CURRENCY_ENTRYPOINTS.items():
        with pytest.raises(ValueError) as eng_exc:
            fn(bad)
        assert str(eng_exc.value) == str(util_exc.value), name


def test_default_fx_fallback_constant() -> None:
    """The shared FX fallback keeps the 1.10 USD-per-EUR value used across parsers and engines."""
    assert DEFAULT_FX_USD_PER_EUR == 1.10
