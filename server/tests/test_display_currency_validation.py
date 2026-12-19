"""Display-currency validation parity across display-currency engines and MCP surfaces.

All five display-currency engines (``compute_net_worth_summary``, ``analyze_portfolio_performance``,
``compute_accounts_overview``, ``analyze_spending``, and ``get_real_estate_summary``) normalize
``currency`` with ``strip().upper()``, default ``None`` / empty / whitespace-only inputs to
``"USD"``, and raise ``ValueError("Unsupported currency '<CCY>'. Expected one of ['EUR', 'USD'].")``
for any other value. Dashboard and real-estate refresh surfaces in ``main.py`` strip ``currency``
before falling back to ``profile.base_currency`` and intentionally clamp unsupported values to
``"USD"`` prior to calling engines.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import re
from typing import Any

import pytest

from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.engines.accounts import compute_accounts_overview
from financial_planner.engines.analyst import analyze_portfolio_performance
from financial_planner.engines.net_worth import compute_net_worth_summary
from financial_planner.engines.real_estate import get_real_estate_summary
from financial_planner.engines.spending import analyze_spending
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore

ENGINES: dict[str, Callable[..., dict[str, Any]]] = {
    "net_worth": lambda repo, ccy: compute_net_worth_summary(repo, currency=ccy, persist_snapshot=False),
    "analyst": lambda repo, ccy: analyze_portfolio_performance(repo, currency=ccy),
    "accounts": lambda repo, ccy: compute_accounts_overview(repo, currency=ccy),
    "spending": lambda repo, ccy: analyze_spending(repo, currency=ccy, run_pipeline=False),
    "real_estate": lambda repo, ccy: get_real_estate_summary(repo, currency=ccy),
}


@pytest.fixture(scope="module")
def demo_repo(tmp_path_factory: pytest.TempPathFactory) -> LedgerRepository:
    repo = LedgerRepository(Path(tmp_path_factory.mktemp("ccy")) / "demo.db")
    seed_demo_data(repo)
    return repo


@pytest.mark.parametrize("engine", sorted(ENGINES))
@pytest.mark.parametrize("bad", ["CAD", "usdx", "U SD", "  aud  "])
def test_unsupported_display_currency_is_rejected(demo_repo: LedgerRepository, engine: str, bad: str) -> None:
    expected = f"Unsupported currency '{bad.strip().upper()}'. Expected one of ['CHF', 'EUR', 'GBP', 'JPY', 'USD']."
    with pytest.raises(ValueError, match=rf"^{re.escape(expected)}$"):
        ENGINES[engine](demo_repo, bad)


@pytest.mark.parametrize("engine", sorted(ENGINES))
@pytest.mark.parametrize(("raw", "expected"), [(" eur ", "EUR"), (" gbp ", "GBP"), (" chf ", "CHF"), (" jpy ", "JPY")])
def test_padded_lowercase_display_currency_is_normalized(
    demo_repo: LedgerRepository, engine: str, raw: str, expected: str
) -> None:
    out = ENGINES[engine](demo_repo, raw)
    assert out.get("display_currency", out.get("currency")) == expected


@pytest.mark.parametrize("engine", sorted(ENGINES))
@pytest.mark.parametrize("raw", ["", "   ", None])
def test_empty_or_whitespace_display_currency_defaults_to_usd(
    demo_repo: LedgerRepository, engine: str, raw: str | None
) -> None:
    out = ENGINES[engine](demo_repo, raw)
    assert out.get("display_currency", out.get("currency")) == "USD"


def test_net_worth_rejects_unsupported_currency_before_persisting_snapshot(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "nw_snap.db")
    repo.upsert_institution({"id": "b1", "name": "Demo Bank", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account(
        {
            "id": "acc_cash",
            "institution_id": "b1",
            "name": "Demo Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 1000.0,
        }
    )
    assert repo.list_net_worth_snapshots() == []

    expected = "Unsupported currency 'CAD'. Expected one of ['CHF', 'EUR', 'GBP', 'JPY', 'USD']."
    with pytest.raises(ValueError, match=rf"^{re.escape(expected)}$"):
        compute_net_worth_summary(repo, currency="CAD", persist_snapshot=True)

    assert repo.list_net_worth_snapshots() == []

    # Guard against a vacuous test: a valid currency with persist_snapshot=True writes a row.
    compute_net_worth_summary(repo, currency="USD", persist_snapshot=True)
    assert len(repo.list_net_worth_snapshots()) == 1


@pytest.mark.parametrize(
    ("tool_name", "currency_key"),
    [
        ("get_net_worth_summary", "display_currency"),
        ("analyze_portfolio_performance", "currency"),
    ],
)
async def test_mcp_strict_tools_validate_and_normalize_display_currency(
    tmp_path: Path, tool_name: str, currency_key: str
) -> None:
    mcp, _ = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    expected_err = "Unsupported currency 'CAD'. Expected one of ['CHF', 'EUR', 'GBP', 'JPY', 'USD']."
    with pytest.raises(Exception, match=re.escape(expected_err)):
        await mcp.call_tool(tool_name, {"currency": "CAD"})

    eur_res = await mcp.call_tool(tool_name, {"currency": " eur "})
    assert eur_res.structured_content[currency_key] == "EUR"

    ws_res = await mcp.call_tool(tool_name, {"currency": "   "})
    assert ws_res.structured_content[currency_key] == "USD"


async def test_mcp_dashboard_and_real_estate_refresh_clamp_and_preserve_profile_base_currency(
    tmp_path: Path,
) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())

    # 1. With USD profile base_currency, padded lowercase " eur " normalizes to EUR across all 3 clamping sites.
    dash_eur = await mcp.call_tool("open_financial_dashboard", {"tab": "overview", "currency": " eur "})
    assert dash_eur.structured_content["currency"] == "EUR"
    assert dash_eur.structured_content["net_worth"]["display_currency"] == "EUR"

    state_eur = await mcp.call_tool("app_get_dashboard_state", {"tab": "overview", "currency": " eur "})
    assert state_eur.structured_content["currency"] == "EUR"
    assert state_eur.structured_content["net_worth"]["display_currency"] == "EUR"

    re_eur = await mcp.call_tool("app_delete_property", {"property_id": "nonexistent_prop", "currency": " eur "})
    assert re_eur.structured_content["real_estate"]["display_currency"] == "EUR"
    assert re_eur.structured_content["net_worth"]["display_currency"] == "EUR"

    # 2. With EUR profile base_currency:
    #    - Unsupported "CAD" still clamps to USD.
    #    - Whitespace-only "   " (and empty "") strips first and preserves profile.base_currency == "EUR".
    runtime.profile.base_currency = "EUR"

    dash_clamped = await mcp.call_tool("open_financial_dashboard", {"tab": "overview", "currency": "CAD"})
    assert dash_clamped.structured_content["currency"] == "USD"
    assert dash_clamped.structured_content["net_worth"]["display_currency"] == "USD"

    state_clamped = await mcp.call_tool("app_get_dashboard_state", {"tab": "overview", "currency": "CAD"})
    assert state_clamped.structured_content["currency"] == "USD"
    assert state_clamped.structured_content["net_worth"]["display_currency"] == "USD"

    re_clamped = await mcp.call_tool("app_delete_property", {"property_id": "nonexistent_prop", "currency": "CAD"})
    assert re_clamped.structured_content["real_estate"]["display_currency"] == "USD"
    assert re_clamped.structured_content["net_worth"]["display_currency"] == "USD"

    for blank in ("   ", ""):
        dash_blank = await mcp.call_tool("open_financial_dashboard", {"tab": "overview", "currency": blank})
        assert dash_blank.structured_content["currency"] == "EUR"
        assert dash_blank.structured_content["net_worth"]["display_currency"] == "EUR"

        state_blank = await mcp.call_tool("app_get_dashboard_state", {"tab": "overview", "currency": blank})
        assert state_blank.structured_content["currency"] == "EUR"
        assert state_blank.structured_content["net_worth"]["display_currency"] == "EUR"

        re_blank = await mcp.call_tool("app_delete_property", {"property_id": "nonexistent_prop", "currency": blank})
        assert re_blank.structured_content["real_estate"]["display_currency"] == "EUR"
        assert re_blank.structured_content["net_worth"]["display_currency"] == "EUR"
