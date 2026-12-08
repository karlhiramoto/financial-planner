"""Connectors use the shared `financial_planner.util` helpers instead of drifting private copies."""

from __future__ import annotations

from types import ModuleType
from typing import Any

import pytest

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
from financial_planner.util.currency import DEFAULT_FX_USD_PER_EUR, norm_currency
from financial_planner.util.numbers import safe_float, safe_optional_float
from financial_planner.util.text import (
    CONTROL_CHAR_RE,
    EIN_RE,
    PII_LONG_DIGITS_RE,
    SSN_RE,
    mask_digits,
    sha256_file,
)


def _helper_case(module: ModuleType, attr: str, expected: Any) -> Any:
    return pytest.param(module, attr, expected, id=f"{module.__name__.rsplit('.', 1)[-1]}.{attr}")


@pytest.mark.parametrize(
    ("module", "attr", "expected"),
    [
        _helper_case(enable_banking, "_safe_float", safe_float),
        _helper_case(ibkr, "_safe_float", safe_float),
        _helper_case(plaid, "_safe_float", safe_float),
        _helper_case(robinhood, "_safe_float", safe_float),
        _helper_case(schwab, "_safe_float", safe_float),
        _helper_case(simplefin, "_safe_float", safe_float),
        _helper_case(teller, "_safe_float", safe_float),
        _helper_case(plaid, "_safe_optional_float", safe_optional_float),
    ],
)
def test_connector_number_helpers_are_shared(module: ModuleType, attr: str, expected: Any) -> None:
    """Every connector's `_safe_float` / `_safe_optional_float` is the shared NaN/inf/bool-rejecting helper."""
    assert getattr(module, attr) is expected


@pytest.mark.parametrize(
    ("module", "attr", "expected"),
    [
        _helper_case(enable_banking, "CONTROL_CHAR_RE", CONTROL_CHAR_RE),
        _helper_case(plaid, "CONTROL_CHAR_RE", CONTROL_CHAR_RE),
        _helper_case(robinhood, "CONTROL_CHAR_RE", CONTROL_CHAR_RE),
        _helper_case(asset_classification, "_CONTROL_CHAR_RE", CONTROL_CHAR_RE),
        _helper_case(sheets_bootstrap, "_CONTROL_CHAR_RE", CONTROL_CHAR_RE),
        _helper_case(plaid, "_mask_digits", mask_digits),
        _helper_case(simplefin, "_mask_digits", mask_digits),
        _helper_case(teller, "_mask_digits", mask_digits),
        _helper_case(gdrive_statements, "_SSN_RE", SSN_RE),
        _helper_case(gdrive_statements, "_EIN_RE", EIN_RE),
        _helper_case(gdrive_statements, "_LONG_DIGIT_RE", PII_LONG_DIGITS_RE),
        _helper_case(gdrive_statements, "sha256_file", sha256_file),
        _helper_case(sheets_bootstrap, "sha256_file", sha256_file),
    ],
)
def test_connector_text_helpers_are_shared(module: ModuleType, attr: str, expected: Any) -> None:
    """Control-character, digit-masking, PII patterns, and file hashing come from `util.text`."""
    assert getattr(module, attr) is expected


@pytest.mark.parametrize(
    ("module", "attr", "expected"),
    [
        _helper_case(market_data, "_norm_currency", norm_currency),
        _helper_case(sheets_bootstrap, "DEFAULT_FX_USD_PER_EUR", DEFAULT_FX_USD_PER_EUR),
    ],
)
def test_connector_currency_helpers_are_shared(module: ModuleType, attr: str, expected: Any) -> None:
    """Connector currency normalisation and FX fallback constants come from `util.currency`."""
    assert getattr(module, attr) is expected
