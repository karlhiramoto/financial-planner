"""Engines use the shared `financial_planner.util` currency, FX, and validation helpers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from financial_planner.db.repository import LedgerRepository
from financial_planner.engines import (
    accounts,
    analyst,
    net_worth,
    net_worth_history,
    real_estate,
    spending,
    tax_planner,
)
from financial_planner.util.currency import (
    DEFAULT_FX_USD_PER_EUR,
    SUPPORTED_DISPLAY_CURRENCIES,
    resolve_display_currency,
)
from financial_planner.util.dates import utc_today


class _SentinelDelegationError(RuntimeError):
    """Raised by monkeypatched shared helpers to prove engines delegate rather than inlining copies."""


@pytest.mark.parametrize(
    ("module", "attr", "expected"),
    [
        pytest.param(accounts, "VALID_CURRENCIES", SUPPORTED_DISPLAY_CURRENCIES, id="accounts.VALID_CURRENCIES"),
        pytest.param(analyst, "VALID_CURRENCIES", SUPPORTED_DISPLAY_CURRENCIES, id="analyst.VALID_CURRENCIES"),
        pytest.param(net_worth, "VALID_CURRENCIES", SUPPORTED_DISPLAY_CURRENCIES, id="net_worth.VALID_CURRENCIES"),
        pytest.param(real_estate, "VALID_CURRENCIES", SUPPORTED_DISPLAY_CURRENCIES, id="real_estate.VALID_CURRENCIES"),
        pytest.param(spending, "VALID_CURRENCIES", SUPPORTED_DISPLAY_CURRENCIES, id="spending.VALID_CURRENCIES"),
        pytest.param(
            accounts, "resolve_display_currency", resolve_display_currency, id="accounts.resolve_display_currency"
        ),
        pytest.param(
            analyst, "resolve_display_currency", resolve_display_currency, id="analyst.resolve_display_currency"
        ),
        pytest.param(
            net_worth, "resolve_display_currency", resolve_display_currency, id="net_worth.resolve_display_currency"
        ),
        pytest.param(
            real_estate,
            "resolve_display_currency",
            resolve_display_currency,
            id="real_estate.resolve_display_currency",
        ),
        pytest.param(
            spending, "resolve_display_currency", resolve_display_currency, id="spending.resolve_display_currency"
        ),
        pytest.param(analyst, "DEFAULT_FX_USD_PER_EUR", DEFAULT_FX_USD_PER_EUR, id="analyst.DEFAULT_FX_USD_PER_EUR"),
        pytest.param(
            real_estate, "DEFAULT_FX_USD_PER_EUR", DEFAULT_FX_USD_PER_EUR, id="real_estate.DEFAULT_FX_USD_PER_EUR"
        ),
        pytest.param(spending, "DEFAULT_FX_USD_PER_EUR", DEFAULT_FX_USD_PER_EUR, id="spending.DEFAULT_FX_USD_PER_EUR"),
        pytest.param(
            tax_planner, "DEFAULT_FX_USD_PER_EUR", DEFAULT_FX_USD_PER_EUR, id="tax_planner.DEFAULT_FX_USD_PER_EUR"
        ),
    ],
)
def test_engines_use_shared_currency_bindings(module: Any, attr: str, expected: Any) -> None:
    """Engine display-currency sets, guards, and FX fallback constants alias `util.currency`."""
    assert getattr(module, attr) is expected


@pytest.mark.parametrize(
    ("module", "attr", "expected"),
    [
        pytest.param(net_worth, "utc_today", utc_today, id="net_worth.utc_today"),
        pytest.param(net_worth_history, "utc_today", utc_today, id="net_worth_history.utc_today"),
    ],
)
def test_engines_use_shared_date_bindings(module: Any, attr: str, expected: Any) -> None:
    """Engine UTC clock lookups alias `util.dates.utc_today`."""
    assert getattr(module, attr) is expected


@pytest.mark.parametrize(
    ("module", "run_engine"),
    [
        pytest.param(
            net_worth,
            lambda repo: net_worth.compute_net_worth_summary(repo, currency="USD"),
            id="net_worth",
        ),
        pytest.param(
            net_worth_history,
            lambda repo: net_worth_history.rebuild_net_worth_history(repo),
            id="net_worth_history",
        ),
    ],
)
def test_date_engines_delegate_to_utc_today(
    ledger_repo: LedgerRepository,
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    run_engine: Callable[[LedgerRepository], Any],
) -> None:
    """Each UTC-dated net-worth engine calls `utc_today` at runtime rather than `datetime.now(UTC)`."""
    called = False

    def _spy() -> Any:
        nonlocal called
        called = True
        raise _SentinelDelegationError("delegated")

    monkeypatch.setattr(module, "utc_today", _spy)
    with pytest.raises(_SentinelDelegationError, match="delegated"):
        run_engine(ledger_repo)
    assert called is True


@pytest.mark.parametrize(
    ("module", "entrypoint"),
    [
        pytest.param(
            accounts,
            lambda ccy: accounts.compute_accounts_overview(None, currency=ccy),  # type: ignore[arg-type]
            id="accounts",
        ),
        pytest.param(
            analyst,
            lambda ccy: analyst.analyze_portfolio_performance(None, timeframe="1Y", currency=ccy),  # type: ignore[arg-type]
            id="analyst",
        ),
        pytest.param(
            net_worth,
            lambda ccy: net_worth.compute_net_worth_summary(None, currency=ccy),  # type: ignore[arg-type]
            id="net_worth",
        ),
        pytest.param(
            real_estate,
            lambda ccy: real_estate.get_real_estate_summary(None, currency=ccy),  # type: ignore[arg-type]
            id="real_estate",
        ),
        pytest.param(
            spending,
            lambda ccy: spending.analyze_spending(None, currency=ccy),  # type: ignore[arg-type]
            id="spending",
        ),
    ],
)
def test_display_currency_engines_delegate_to_resolve_display_currency(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    entrypoint: Callable[[Any], Any],
) -> None:
    """Each display-currency engine invokes `resolve_display_currency` rather than an inline copy."""
    seen: list[Any] = []

    def _spy(raw: Any) -> str:
        seen.append(raw)
        raise _SentinelDelegationError("delegated")

    monkeypatch.setattr(module, "resolve_display_currency", _spy)
    with pytest.raises(_SentinelDelegationError, match="delegated"):
        entrypoint(" eur ")
    assert seen == [" eur "]


def test_analyst_lookup_nearest_fx_uses_default_fx_constant(monkeypatch: pytest.MonkeyPatch) -> None:
    """`analyst._lookup_nearest_fx` falls back to `DEFAULT_FX_USD_PER_EUR`, not a hardcoded `1.1`."""
    assert analyst._lookup_nearest_fx([], [], "2026-01-01", 0.0) == DEFAULT_FX_USD_PER_EUR
    assert analyst._lookup_nearest_fx([], [], "2026-01-01", -1.0) == DEFAULT_FX_USD_PER_EUR

    monkeypatch.setattr(analyst, "DEFAULT_FX_USD_PER_EUR", 1.23)
    assert analyst._lookup_nearest_fx([], [], "2026-01-01", 0.0) == 1.23


@pytest.mark.parametrize(
    ("module", "run_engine"),
    [
        pytest.param(
            real_estate,
            lambda repo: real_estate.get_real_estate_summary(repo, currency="USD"),
            id="real_estate",
        ),
        pytest.param(
            spending,
            lambda repo: spending.analyze_spending(repo, currency="USD", run_pipeline=False),
            id="spending",
        ),
    ],
)
def test_fallback_fx_warning_formats_active_fallback_rate(
    ledger_repo: LedgerRepository,
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    run_engine: Callable[[LedgerRepository], dict[str, Any]],
) -> None:
    """Fallback FX warnings format the active fallback rate (or `DEFAULT_FX_USD_PER_EUR`), not a literal `1.10`."""
    default_out = run_engine(ledger_repo)
    assert any(
        f"using fallback rate ({DEFAULT_FX_USD_PER_EUR:.2f}) until GLOBAL market sync runs." in w
        for w in default_out["warnings"]
    )

    monkeypatch.setattr(ledger_repo, "get_latest_fx_rate", lambda base, quote: (0.0, "fallback"))
    monkeypatch.setattr(module, "DEFAULT_FX_USD_PER_EUR", 1.23)
    patched_out = run_engine(ledger_repo)
    assert any(
        "using fallback rate (1.23) until GLOBAL market sync runs." in w for w in patched_out["warnings"]
    )


@pytest.mark.parametrize(
    ("bad_max_months", "expected_msg"),
    [
        pytest.param(True, "max_months must be an integer between 1 and 1200.", id="bool-true"),
        pytest.param(False, "max_months must be an integer between 1 and 1200.", id="bool-false"),
        pytest.param(12.5, "max_months must be an integer between 1 and 1200.", id="float"),
        pytest.param(0, "max_months must be between 1 and 1200 (got 0).", id="below-min"),
        pytest.param(1201, "max_months must be between 1 and 1200 (got 1201).", id="above-max"),
    ],
)
def test_amortization_max_months_uses_validate_int_range(bad_max_months: Any, expected_msg: str) -> None:
    """`compute_amortization_schedule` validates `max_months` via `validate_int_range`."""
    with pytest.raises(ValueError, match=r".*") as exc_info:
        real_estate.compute_amortization_schedule(100_000.0, 5.0, 1_000.0, max_months=bad_max_months)
    assert str(exc_info.value) == expected_msg


@pytest.mark.parametrize(
    ("bad_sample_limit", "expected_msg"),
    [
        pytest.param(True, "sample_limit must be an integer between 1 and 25.", id="bool-true"),
        pytest.param(False, "sample_limit must be an integer between 1 and 25.", id="bool-false"),
        pytest.param(5.0, "sample_limit must be an integer between 1 and 25.", id="float"),
        pytest.param(0, "sample_limit must be between 1 and 25 (got 0).", id="below-min"),
        pytest.param(26, "sample_limit must be between 1 and 25 (got 26).", id="above-max"),
    ],
)
def test_preview_category_rule_sample_limit_uses_validate_int_range(
    ledger_repo: LedgerRepository,
    bad_sample_limit: Any,
    expected_msg: str,
) -> None:
    """`preview_category_rule` validates `sample_limit` via `validate_int_range`."""
    with pytest.raises(ValueError, match=r".*") as exc_info:
        spending.preview_category_rule(ledger_repo, pattern="grocery", sample_limit=bad_sample_limit)
    assert str(exc_info.value) == expected_msg
