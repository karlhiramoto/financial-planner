"""Cross-connector parity for 401(k) / IRA account-type classification.

IBKR and Plaid already map 401(k) plans to the canonical ``AccountType.K401`` (``"401k"``);
Robinhood, Schwab, and SimpleFIN previously collapsed them into ``traditional_ira``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from financial_planner.connectors.ibkr import _map_ibkr_account_type
from financial_planner.connectors.robinhood import _map_robinhood_account_type
from financial_planner.connectors.schwab import _infer_schwab_account_type_from_label, _map_schwab_account_type
from financial_planner.connectors.simplefin import _classify_simplefin_account
from financial_planner.db.enums import AccountType

K401 = (AccountType.K401.value, "tax_deferred")
TRAD = (AccountType.TRADITIONAL_IRA.value, "tax_deferred")
ROTH = (AccountType.ROTH_IRA.value, "tax_free")


def _simplefin(name: str) -> tuple[str, str]:
    return _classify_simplefin_account({"name": name})


def _robinhood(name: str) -> tuple[str, str]:
    return _map_robinhood_account_type(None, name)


MAPPERS: dict[str, Callable[[str], tuple[str, str]]] = {
    "ibkr": lambda s: _map_ibkr_account_type(s),
    "robinhood": _robinhood,
    "schwab_api": _map_schwab_account_type,
    "schwab_label": _infer_schwab_account_type_from_label,
    "simplefin": _simplefin,
}


@pytest.mark.parametrize("name", sorted(MAPPERS))
@pytest.mark.parametrize("label", ["401k", "401(k)", "Solo 401k", "Company 401K Plan"])
def test_401k_maps_to_canonical_401k(name: str, label: str) -> None:
    assert MAPPERS[name](label) == K401


@pytest.mark.parametrize("name", sorted(MAPPERS))
@pytest.mark.parametrize("label", ["Traditional IRA", "Rollover IRA"])
def test_ira_stays_traditional_ira(name: str, label: str) -> None:
    assert MAPPERS[name](label) == TRAD


@pytest.mark.parametrize("name", sorted(MAPPERS))
@pytest.mark.parametrize("label", ["Roth IRA", "Roth 401k"])
def test_roth_wins_over_401k(name: str, label: str) -> None:
    assert MAPPERS[name](label) == ROTH


def test_robinhood_does_not_treat_account_digits_as_401k() -> None:
    assert _map_robinhood_account_type("individual", "Individual ...4012") == ("taxable", "taxable")
