"""Ticker-classification `app_*` tools return the same refreshed allocation bundle.

`app_set_ticker_category`, `app_import_ticker_categories` and `app_reclassify_holdings` (in
`tools/dashboard.py`) all end with the accounts overview, the rebalancing plan for the requested
allocation filters, and the ticker-category lists. These checks pin each response's keys (in order) and
the bundle's values to a fresh engine computation on the synthetic demo ledger.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import FastMCP

from financial_planner.engines.accounts import compute_accounts_overview
from financial_planner.engines.rebalancer import compute_rebalancing_plan
from financial_planner.runtime import AppRuntime

BUNDLE_KEYS = ["accounts_overview", "rebalancing", "ticker_categories", "available_categories"]
FILTERS = {"contribution_usd": "2500", "mode": "tax_advantaged_first", "max_drift_pct": "3.5"}

CASES: tuple[tuple[str, dict[str, Any], list[str]], ...] = (
    (
        "app_set_ticker_category",
        {"ticker": "VTI", "category": "US Total Market"},
        ["status", "mapping"],
    ),
    (
        "app_import_ticker_categories",
        {"raw_text": "VXUS,International Equity", "apply_auto_reclassify": True},
        ["status", "imported_count", "holdings_updated", "skipped_rows", "warnings", "reclassified_count"],
    ),
    (
        "app_reclassify_holdings",
        {},
        ["status", "updated_count", "unchanged_count", "locked_count", "changes"],
    ),
)


@pytest.mark.parametrize(("tool", "args", "leading_keys"), CASES, ids=[c[0] for c in CASES])
async def test_classification_tools_return_refreshed_bundle(
    demo_app: tuple[FastMCP, AppRuntime], tool: str, args: dict[str, Any], leading_keys: list[str]
) -> None:
    mcp, runtime = demo_app
    res = (
        await mcp.call_tool(tool, {**args, "currency": "EUR", "allocation_filters": FILTERS})
    ).structured_content
    assert res is not None
    assert list(res) == leading_keys + BUNDLE_KEYS
    assert res["status"] == "ok"

    assert res["accounts_overview"] == compute_accounts_overview(
        runtime.repo,
        currency="EUR",
        include_holdings=True,
        include_zero_balance=True,
        holdings_limit_per_account=None,
    )
    assert res["rebalancing"] == compute_rebalancing_plan(
        runtime.repo,
        contribution_usd=2500.0,
        mode="tax_advantaged_first",
        max_drift_pct=3.5,
    )
    assert res["ticker_categories"] == runtime.repo.list_ticker_categories()
    assert res["available_categories"] == runtime.repo.list_available_investment_categories()
