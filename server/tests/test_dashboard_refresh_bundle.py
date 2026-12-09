"""Ticker-classification `app_*` tools return the same refreshed allocation bundle.

`app_set_ticker_category`, `app_import_ticker_categories` and `app_reclassify_holdings` (in
`tools/dashboard.py`) all end with the accounts overview, the rebalancing plan for the requested
allocation filters, and the ticker-category lists. These checks pin each response's keys (in order) and
the bundle's values to a fresh engine computation on the synthetic demo ledger.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from fastmcp import FastMCP

from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.accounts import compute_accounts_overview
from financial_planner.engines.rebalancer import compute_rebalancing_plan
from financial_planner.runtime import AppRuntime

BUNDLE_KEYS = ["accounts_overview", "rebalancing", "ticker_categories", "available_categories"]
FILTERS = {"contribution_usd": "2500", "mode": "tax_advantaged_first", "max_drift_pct": "3.5"}


def _seed_qqq_override(repo: LedgerRepository) -> None:
    repo.set_ticker_category("QQQ", "US Total Market", source="user")


def _dirty_qqq_category(repo: LedgerRepository) -> None:
    with repo.immediate_transaction() as conn:
        cur = conn.execute(
            "UPDATE holdings SET asset_category = 'Uncategorized' WHERE normalized_ticker = 'QQQ'"
        )
        assert cur.rowcount >= 1


CASES: tuple[tuple[str, str, dict[str, Any], list[str], Callable[[LedgerRepository], None] | None, Callable[[dict[str, Any]], int]], ...] = (
    (
        "app_set_ticker_category:set",
        "app_set_ticker_category",
        {"ticker": "QQQ", "category": "US Total Market"},
        ["status", "mapping"],
        None,
        lambda res: int(res["mapping"]["holdings_updated"]),
    ),
    (
        "app_set_ticker_category:reset_to_auto",
        "app_set_ticker_category",
        {"ticker": "QQQ", "reset_to_auto": True},
        ["status", "mapping"],
        _seed_qqq_override,
        lambda res: int(res["mapping"]["holdings_updated"]),
    ),
    (
        "app_import_ticker_categories",
        "app_import_ticker_categories",
        {"raw_text": "AGGH,Euro Fixed Income", "apply_auto_reclassify": True},
        ["status", "imported_count", "holdings_updated", "skipped_rows", "warnings", "reclassified_count"],
        None,
        lambda res: int(res["holdings_updated"]),
    ),
    (
        "app_reclassify_holdings",
        "app_reclassify_holdings",
        {},
        ["status", "updated_count", "unchanged_count", "locked_count", "changes"],
        _dirty_qqq_category,
        lambda res: int(res["updated_count"]),
    ),
)


@pytest.mark.parametrize(
    ("tool", "args", "leading_keys", "setup", "updated_count_of"),
    [c[1:] for c in CASES],
    ids=[c[0] for c in CASES],
)
async def test_classification_tools_return_refreshed_bundle(
    demo_app: tuple[FastMCP, AppRuntime],
    tool: str,
    args: dict[str, Any],
    leading_keys: list[str],
    setup: Callable[[LedgerRepository], None] | None,
    updated_count_of: Callable[[dict[str, Any]], int],
) -> None:
    mcp, runtime = demo_app
    if setup is not None:
        setup(runtime.repo)

    pre_overview = compute_accounts_overview(
        runtime.repo,
        currency="EUR",
        include_holdings=True,
        include_zero_balance=True,
        holdings_limit_per_account=None,
    )
    pre_rebal = compute_rebalancing_plan(
        runtime.repo,
        contribution_usd=2500.0,
        mode="tax_advantaged_first",
        max_drift_pct=3.5,
    )

    res = (
        await mcp.call_tool(tool, {**args, "currency": "EUR", "allocation_filters": FILTERS})
    ).structured_content
    assert res is not None
    assert list(res) == leading_keys + BUNDLE_KEYS
    assert res["status"] == "ok"
    assert updated_count_of(res) >= 1

    expected_overview = compute_accounts_overview(
        runtime.repo,
        currency="EUR",
        include_holdings=True,
        include_zero_balance=True,
        holdings_limit_per_account=None,
    )
    expected_rebal = compute_rebalancing_plan(
        runtime.repo,
        contribution_usd=2500.0,
        mode="tax_advantaged_first",
        max_drift_pct=3.5,
    )
    assert res["accounts_overview"] == expected_overview
    assert res["accounts_overview"] != pre_overview
    assert res["accounts_overview"] != compute_accounts_overview(
        runtime.repo,
        currency="USD",
        include_holdings=True,
        include_zero_balance=True,
        holdings_limit_per_account=None,
    )
    assert res["rebalancing"] == expected_rebal
    assert res["rebalancing"] != pre_rebal
    assert res["rebalancing"] != compute_rebalancing_plan(
        runtime.repo,
        contribution_usd=2500.0,
        mode="tax_advantaged_first",
        max_drift_pct=None,
    )
    assert res["ticker_categories"] == runtime.repo.list_ticker_categories()
    assert res["available_categories"] == runtime.repo.list_available_investment_categories()
