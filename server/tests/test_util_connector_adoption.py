"""Connectors use the shared `financial_planner.util` helpers instead of drifting private copies."""

from __future__ import annotations

from financial_planner.connectors import (
    asset_classification,
    enable_banking,
    gdrive_statements,
    ibkr,
    market_data,
    plaid,
    robinhood,
    schwab,
    sheets_bootstrap,
    simplefin,
    teller,
)
from financial_planner.util.currency import norm_currency
from financial_planner.util.numbers import safe_float, safe_optional_float
from financial_planner.util.text import CONTROL_CHAR_RE, EIN_RE, SSN_RE, mask_digits, sha256_file


def test_connector_number_helpers_are_shared() -> None:
    """Every connector's `_safe_float` is the shared NaN/inf/bool-rejecting helper."""
    for module in (enable_banking, ibkr, plaid, robinhood, schwab, simplefin, teller):
        assert module._safe_float is safe_float, module.__name__
    assert plaid._safe_optional_float is safe_optional_float


def test_connector_text_helpers_are_shared() -> None:
    """Control-character, digit-masking and PII patterns come from `util.text`."""
    for module in (enable_banking, plaid, robinhood):
        assert module.CONTROL_CHAR_RE is CONTROL_CHAR_RE, module.__name__
    for module in (asset_classification, sheets_bootstrap):
        assert module._CONTROL_CHAR_RE is CONTROL_CHAR_RE, module.__name__
    for module in (plaid, simplefin, teller):
        assert module._mask_digits is mask_digits, module.__name__
    assert gdrive_statements._SSN_RE is SSN_RE
    assert gdrive_statements._EIN_RE is EIN_RE
    assert gdrive_statements.sha256_file is sha256_file


def test_market_data_currency_helper_is_shared() -> None:
    """`market_data._norm_currency` is the shared currency normaliser."""
    assert market_data._norm_currency is norm_currency
