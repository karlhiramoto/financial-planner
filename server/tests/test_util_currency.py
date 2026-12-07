"""Unit and parity tests for `financial_planner.util.currency` normalisation and display validation."""

from __future__ import annotations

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


@pytest.mark.parametrize("raw", [None, "", "  ", "usd", " eur ", "GBP", 0, "Usd"])
def test_norm_currency_matches_market_data_copy(raw: Any) -> None:
    """`norm_currency` matches the market-data copy, including the default fallback."""
    assert norm_currency(raw) == market_norm_currency(raw)
    assert norm_currency(raw, default="EUR") == market_norm_currency(raw, "EUR")


def test_supported_display_currencies_match_every_engine() -> None:
    """Every engine currently allows exactly the shared display-currency set."""
    for engine in (accounts, analyst, net_worth, real_estate, spending):
        assert set(engine.VALID_CURRENCIES) == set(SUPPORTED_DISPLAY_CURRENCIES), engine.__name__


@pytest.mark.parametrize(("raw", "expected"), [(None, "USD"), ("", "USD"), (" eur ", "EUR"), ("usd", "USD")])
def test_resolve_display_currency_normalises(raw: Any, expected: str) -> None:
    """Blank requests default to USD and codes are trimmed and upper-cased."""
    assert resolve_display_currency(raw) == expected


def test_resolve_display_currency_error_matches_engines() -> None:
    """Unsupported currencies raise the same message the engines raise today."""
    with pytest.raises(ValueError) as exc_info:
        resolve_display_currency(" gbp ")
    assert str(exc_info.value) == "Unsupported currency 'GBP'. Expected one of ['EUR', 'USD']."


def test_default_fx_fallback_constant() -> None:
    """The shared FX fallback keeps the 1.10 USD-per-EUR value used across parsers and engines."""
    assert DEFAULT_FX_USD_PER_EUR == 1.10
