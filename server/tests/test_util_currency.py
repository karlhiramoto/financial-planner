"""Unit and parity tests for `financial_planner.util.currency` normalisation and display validation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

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


@pytest.mark.parametrize(
    ("raw", "expected_usd", "expected_eur"),
    [
        pytest.param(None, "USD", "EUR", id="none"),
        pytest.param("", "USD", "EUR", id="empty"),
        pytest.param("  ", "USD", "EUR", id="whitespace"),
        pytest.param("usd", "USD", "USD", id="lowercase-usd"),
        pytest.param(" eur ", "EUR", "EUR", id="padded-lowercase-eur"),
        pytest.param("GBP", "GBP", "GBP", id="uppercase-gbp"),
        pytest.param(0, "USD", "EUR", id="falsy-zero"),
        pytest.param(False, "USD", "EUR", id="falsy-false"),
        pytest.param("Usd", "USD", "USD", id="mixed-case-usd"),
    ],
)
def test_norm_currency_normalises_and_falls_back_to_default(
    raw: Any, expected_usd: str, expected_eur: str
) -> None:
    """`norm_currency` strips/upper-cases codes and falls back to `default` for blank/falsy inputs."""
    assert norm_currency(raw) == expected_usd
    assert norm_currency(raw, default="EUR") == expected_eur


def test_supported_display_currencies_match_every_engine() -> None:
    """Every engine currently allows exactly the shared display-currency set."""
    for engine in (accounts, analyst, net_worth, real_estate, spending):
        assert set(engine.VALID_CURRENCIES) == set(SUPPORTED_DISPLAY_CURRENCIES), engine.__name__


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "USD"),
        ("", "USD"),
        ("   ", "USD"),
        (" eur ", "EUR"),
        ("usd", "USD"),
        (" gbp ", "GBP"),
        ("chf", "CHF"),
        (" jpy ", "JPY"),
    ],
)
def test_resolve_display_currency_normalises(raw: Any, expected: str) -> None:
    """Blank/whitespace requests default to USD and codes are trimmed and upper-cased."""
    assert resolve_display_currency(raw) == expected


@pytest.mark.parametrize("bad", [" cad ", "AUD", "usdx"])
def test_resolve_display_currency_error_matches_all_five_engines(bad: str) -> None:
    """Unsupported currencies raise the exact same message as all five display-currency engines."""
    with pytest.raises(ValueError) as util_exc:
        resolve_display_currency(bad)
    expected_msg = (
        f"Unsupported currency '{bad.strip().upper()}'. Expected one of {sorted(SUPPORTED_DISPLAY_CURRENCIES)}."
    )
    assert str(util_exc.value) == expected_msg
    for name, fn in ENGINE_CURRENCY_ENTRYPOINTS.items():
        with pytest.raises(ValueError) as eng_exc:
            fn(bad)
        assert str(eng_exc.value) == str(util_exc.value), name


def test_default_fx_fallback_constant() -> None:
    """The shared FX fallback keeps the 1.10 USD-per-EUR value used across parsers and engines."""
    assert DEFAULT_FX_USD_PER_EUR == 1.10
