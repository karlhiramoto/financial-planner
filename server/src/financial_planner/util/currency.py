"""Currency-code normalisation and display-currency validation."""

from __future__ import annotations

import math
from typing import Any, Literal

DisplayCurrency = Literal["USD", "EUR", "GBP", "CHF", "JPY"]

DISPLAY_CURRENCY_ORDER: tuple[DisplayCurrency, ...] = ("USD", "EUR", "GBP", "CHF", "JPY")
"""Ordered display currencies supported across the dashboard and planning engines."""

SUPPORTED_DISPLAY_CURRENCIES: frozenset[str] = frozenset(DISPLAY_CURRENCY_ORDER)
"""Currencies the dashboard engines can report in."""

DEFAULT_FX_USD_PER_EUR = 1.10
"""Fallback EUR→USD rate used until a GLOBAL market-data sync caches a real rate."""

DEFAULT_FX_USD_PER_CCY: dict[str, float] = {
    "USD": 1.0,
    "EUR": DEFAULT_FX_USD_PER_EUR,
    "GBP": 1.27,
    "CHF": 1.13,
    "JPY": 1.0 / 150.0,
}
"""Fallback USD-per-1-unit FX rates for supported display currencies before GLOBAL market sync."""


def norm_currency(raw: Any, default: str = "USD") -> str:
    """Upper-case and strip a currency code, falling back to ``default`` when blank.

    Source: ``connectors/market_data.py::_norm_currency``.
    """
    cleaned = str(raw or "").strip().upper()
    return cleaned or default


def resolve_display_currency(currency: Any) -> str:
    """Normalise a requested display currency (blank → ``USD``) and raise ``ValueError`` if unsupported.

    Sources (identical copies): the display-currency guard at the top of the ``accounts``,
    ``analyst``, ``net_worth``, ``real_estate`` and ``spending`` engines.
    """
    display_ccy = norm_currency(currency, default="USD")
    if display_ccy not in SUPPORTED_DISPLAY_CURRENCIES:
        raise ValueError(
            f"Unsupported currency '{display_ccy}'. Expected one of {sorted(SUPPORTED_DISPLAY_CURRENCIES)}."
        )
    return display_ccy


def validate_iso_currency_code(raw: Any, *, field: str = "currency") -> str:
    """Validate and normalize a 3-letter ASCII ISO-4217 currency code (e.g. ``USD``, ``EUR``)."""
    ccy = str(raw or "").strip().upper()
    if len(ccy) != 3 or not ccy.isascii() or not ccy.isalpha():
        raise ValueError(f"{field} must be a 3-letter ISO-4217 code (e.g. 'USD', 'EUR').")
    return ccy


def format_fx_pair(currency: str, usd_per_ccy: float) -> str:
    """Format a USD FX pair in standard market convention (e.g. ``EUR/USD 1.1400``, ``USD/JPY 150.00``)."""
    ccy = norm_currency(currency, default="USD")
    if ccy == "USD":
        return "USD/USD 1.0000"
    rate = (
        usd_per_ccy
        if (math.isfinite(usd_per_ccy) and usd_per_ccy > 1e-9)
        else DEFAULT_FX_USD_PER_CCY.get(ccy, 1.0)
    )
    if ccy == "JPY":
        return f"USD/JPY {1.0 / rate:.2f}"
    return f"{ccy}/USD {rate:.4f}"


def format_fx_fallback_warning(currency: str, usd_per_ccy: float, *, subject: str | None = None) -> str:
    """Build a consistent missing-cache FX fallback warning message for ``currency``/USD."""
    ccy = norm_currency(currency, default="USD")
    pair_str = format_fx_pair(ccy, usd_per_ccy)
    suffix = f" for {subject}" if subject else ""
    return f"No cached {ccy}/USD FX rates found; using fallback rate ({pair_str}){suffix} until GLOBAL market sync runs."
