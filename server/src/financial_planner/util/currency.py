"""Currency-code normalisation and display-currency validation."""

from __future__ import annotations

from typing import Any

SUPPORTED_DISPLAY_CURRENCIES: frozenset[str] = frozenset({"USD", "EUR"})
"""Currencies the dashboard engines can report in."""

DEFAULT_FX_USD_PER_EUR = 1.10
"""Fallback EUR→USD rate used until a GLOBAL market-data sync caches a real rate."""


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
    display_ccy = str(currency or "").strip().upper() or "USD"
    if display_ccy not in SUPPORTED_DISPLAY_CURRENCIES:
        raise ValueError(
            f"Unsupported currency '{display_ccy}'. Expected one of {sorted(SUPPORTED_DISPLAY_CURRENCIES)}."
        )
    return display_ccy
