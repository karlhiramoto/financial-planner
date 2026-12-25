"""Per-tab dashboard payloads shared by `open_financial_dashboard` and `app_get_dashboard_state`.

`build_dashboard_tab` is the only place that defines a tab's keys, filter validation and default engine
arguments. Where the two tools differ on purpose (list limits, filters), the caller passes the
difference in. Sits at the same layer as `connections_payload.py`: never imports `main`, `tools` or
`harness`.
"""

from __future__ import annotations

from typing import Any, Literal

from .connections_payload import ConnectionsPayloadBuilder
from .engines.accounts import compute_accounts_overview
from .engines.accumulation import simulate_working_years_plan as compute_working_years_plan
from .engines.analyst import analyze_portfolio_performance as compute_portfolio_performance
from .engines.drawdown import parse_drawdown_spend_inputs
from .engines.drawdown import simulate_retirement_drawdown as compute_retirement_drawdown
from .engines.net_worth import compute_net_worth_summary
from .engines.real_estate import get_real_estate_summary as compute_real_estate_summary
from .engines.rebalancer import compute_rebalancing_plan
from .engines.spending import analyze_spending as compute_spending_analysis
from .engines.tax_planner import analyze_tax_loss_harvesting as compute_tax_loss_harvesting
from .engines.tax_planner import simulate_tax_plan as compute_tax_plan_simulation
from .runtime import AppRuntime
from .tool_args import (
    parse_analyst_benchmarks,
    parse_analyst_custom_benchmark,
    parse_analyst_primary_benchmark,
    parse_finite_float,
    parse_int_range,
    parse_non_negative_float,
    parse_optional_tax_year,
    parse_strict_bool,
    resolve_spending_window,
)

RebalancingMode = Literal["cash_only", "tax_advantaged_first", "full_tax_aware"]


def parse_allocation_filters(
    allocation_filters: dict[str, Any] | None,
) -> tuple[float, RebalancingMode, float | None]:
    """Parse the Allocation tab filters: `(contribution_usd, mode, max_drift_pct)`."""
    if allocation_filters is not None and not isinstance(allocation_filters, dict):
        raise ValueError("allocation_filters must be a JSON object or null.")
    af = allocation_filters or {}
    raw_contrib = af.get("contribution_usd")
    if raw_contrib is None or (isinstance(raw_contrib, str) and not raw_contrib.strip()):
        contribution = 0.0
    else:
        contribution = parse_finite_float(raw_contrib, field="contribution_usd", default=0.0)
    raw_mode = af.get("mode")
    if raw_mode is None or (isinstance(raw_mode, str) and not raw_mode.strip()):
        mode_val: RebalancingMode = "cash_only"
    elif isinstance(raw_mode, str) and raw_mode.strip() in {
        "cash_only",
        "tax_advantaged_first",
        "full_tax_aware",
    }:
        mode_val = raw_mode.strip()  # type: ignore[assignment]
    else:
        raise ValueError(
            f"Unsupported rebalancing mode '{raw_mode}'. "
            "Expected one of ['cash_only', 'full_tax_aware', 'tax_advantaged_first']."
        )
    raw_max_drift = af.get("max_drift_pct")
    if raw_max_drift is None or (isinstance(raw_max_drift, str) and not raw_max_drift.strip()):
        max_drift: float | None = None
    else:
        max_drift = parse_non_negative_float(
            raw_max_drift, field="max_drift_pct", default=2.0, max_value=100.0
        )
    return contribution, mode_val, max_drift


def build_dashboard_tab(
    runtime: AppRuntime,
    build_connections_payload: ConnectionsPayloadBuilder | None,
    tab: str,
    currency: str,
    *,
    operation: str,
    filters: dict[str, Any] | None,
    include_category_lists: bool,
    holdings_limit_per_account: int | None,
    transaction_limit: int,
    uncategorized_group_limit: int,
) -> dict[str, Any]:
    """Return the payload keys specific to `tab`; a missing filter means that tab's default.

    `currency` must already be a supported display currency. Unknown tabs return a small overview.
    `operation` is the calling tool's name, shown if another process blocks the ledger.
    `include_category_lists=False` skips the ticker category lists when the caller already has them.

    The `connections` tab calls `build_connections_payload(include_ui_config=True)`, whose editable config,
    backups and credential checklist must never reach the model. Only App-only tools may pass the builder;
    model-facing tools pass None, which makes that tab an error.
    """
    if filters is not None and not isinstance(filters, dict):
        raise ValueError("filters must be a JSON object or null.")
    f = filters or {}
    payload: dict[str, Any] = {}
    if tab == "overview":
        payload["net_worth"] = compute_net_worth_summary(runtime.repo, currency=currency)
        payload["holdings_count"] = len(runtime.repo.list_latest_holdings())
        payload["properties"] = runtime.repo.list_properties_with_mortgages()
    elif tab == "accounts":
        raw_group = f.get("group")
        if raw_group is None:
            group_val: Literal["all", "brokers", "retirement", "banks", "debt"] = "all"
        elif isinstance(raw_group, str) and raw_group.strip().lower() in {
            "all",
            "brokers",
            "retirement",
            "banks",
            "debt",
        }:
            group_val = raw_group.strip().lower()  # type: ignore[assignment]
        else:
            raise ValueError(
                f"Unsupported group '{raw_group}'. Expected one of ['all', 'brokers', 'retirement', 'banks', 'debt']."
            )
        raw_inst = f.get("institution_id")
        if raw_inst is not None and not isinstance(raw_inst, str):
            raise ValueError("institution_id must be a string.")
        inst_filter = raw_inst.strip() if isinstance(raw_inst, str) and raw_inst.strip() else None
        raw_inc_h = f.get("include_holdings")
        include_holdings = True if raw_inc_h is None else parse_strict_bool(raw_inc_h, field="include_holdings")
        raw_inc_z = f.get("include_zero_balance")
        include_zero_balance = (
            True if raw_inc_z is None else parse_strict_bool(raw_inc_z, field="include_zero_balance")
        )
        payload["accounts_overview"] = compute_accounts_overview(
            runtime.repo,
            currency=currency,
            group=group_val,
            institution_id=inst_filter,
            include_holdings=include_holdings,
            include_zero_balance=include_zero_balance,
            holdings_limit_per_account=holdings_limit_per_account,
        )
    elif tab == "allocation":
        alloc_contrib, alloc_mode, alloc_max_drift = parse_allocation_filters(f)
        payload["rebalancing"] = compute_rebalancing_plan(
            runtime.repo,
            contribution_usd=alloc_contrib,
            mode=alloc_mode,
            max_drift_pct=alloc_max_drift,
        )
        payload["holdings"] = runtime.repo.list_latest_holdings()
    elif tab == "analyst":
        raw_tf = str(f.get("timeframe") or "1Y").upper()
        tf: Literal["1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"] = (
            raw_tf if raw_tf in {"1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"} else "1Y"  # type: ignore[assignment]
        )
        bench_list = parse_analyst_benchmarks(f.get("benchmarks"))
        raw_rf = f.get("risk_free_rate")
        if raw_rf is None or (isinstance(raw_rf, str) and not raw_rf.strip()):
            rf_rate = 0.04
        else:
            rf_rate = parse_finite_float(raw_rf, field="risk_free_rate", default=0.04, min_val=-0.5, max_val=1.0)
        primary_bm = parse_analyst_primary_benchmark(f.get("primary_benchmark"))
        custom_bm = parse_analyst_custom_benchmark(f.get("custom_benchmark"))
        payload["analyst"] = compute_portfolio_performance(
            runtime.repo,
            timeframe=tf,
            benchmarks=bench_list,
            currency=currency,
            risk_free_rate=rf_rate,
            custom_benchmark=custom_bm,
            primary_benchmark=primary_bm,
        )
    elif tab == "tax":
        min_loss_usd = parse_non_negative_float(f.get("min_loss_usd"), field="min_loss_usd", default=500.0)
        min_loss_pct = parse_non_negative_float(
            f.get("min_loss_pct"), field="min_loss_pct", default=5.0, max_value=100.0
        )
        raw_pack = f.get("tax_residency_pack")
        if raw_pack is None:
            pack = None
        elif isinstance(raw_pack, str):
            pack = raw_pack.strip().upper() or None
        else:
            raise ValueError("tax_residency_pack must be a string.")
        roth_conversion_usd = parse_non_negative_float(
            f.get("roth_conversion_usd"), field="roth_conversion_usd", default=0.0
        )
        gain_harvest_target_usd = parse_non_negative_float(
            f.get("gain_harvest_target_usd"), field="gain_harvest_target_usd", default=0.0
        )
        tax_year = parse_optional_tax_year(f.get("tax_year"))
        payload["tlh"] = compute_tax_loss_harvesting(
            runtime.repo,
            runtime.profile,
            min_loss_usd=min_loss_usd,
            min_loss_pct=min_loss_pct,
            tax_residency_pack=pack,
        )
        payload["tax_plan"] = compute_tax_plan_simulation(
            runtime.repo,
            runtime.profile,
            tax_year=tax_year,
            roth_conversion_usd=roth_conversion_usd,
            gain_harvest_target_usd=gain_harvest_target_usd,
            tax_residency_pack=pack,
        )
    elif tab == "spending":
        raw_pending = f.get("include_pending")
        if raw_pending is None:
            include_pending = False
        elif isinstance(raw_pending, bool):
            include_pending = raw_pending
        else:
            raise ValueError("include_pending must be a boolean.")
        raw_start = f.get("start_date")
        raw_end = f.get("end_date")
        if raw_start is not None and not isinstance(raw_start, str):
            raise ValueError("start_date must be a YYYY-MM-DD string.")
        if raw_end is not None and not isinstance(raw_end, str):
            raise ValueError("end_date must be a YYYY-MM-DD string.")
        raw_window = f.get("window")
        if raw_window is not None and not isinstance(raw_window, str):
            raise ValueError("window must be a string.")
        raw_category = f.get("category")
        if raw_category is not None and not isinstance(raw_category, str):
            raise ValueError("category must be a string.")
        category_filter = raw_category.strip() if isinstance(raw_category, str) and raw_category.strip() else None
        if category_filter is not None and len(category_filter) > 80:
            raise ValueError("category must be <= 80 characters.")
        s_start, s_end = resolve_spending_window(
            raw_window,
            start_date=raw_start,
            end_date=raw_end,
        )
        # The spending pipeline writes to the ledger, so keep restores and resets out while it runs.
        with runtime._lifecycle_lock, runtime.shared_ledger(operation):
            payload["spending"] = compute_spending_analysis(
                runtime.repo,
                start_date=s_start,
                end_date=s_end,
                currency=currency,
                include_pending=include_pending,
                run_pipeline=True,
                transaction_limit=transaction_limit,
                category_filter=category_filter,
                uncategorized_group_limit=uncategorized_group_limit,
            )
    elif tab == "real_estate":
        raw_prop_id = f.get("property_id")
        if raw_prop_id is not None and not isinstance(raw_prop_id, str):
            raise ValueError("property_id must be a string.")
        prop_id = raw_prop_id.strip() if isinstance(raw_prop_id, str) and raw_prop_id.strip() else None
        raw_period = f.get("period")
        if raw_period is not None and not isinstance(raw_period, str):
            raise ValueError("period must be a string ('TTM', 'YTD', 'ALL', or 'YYYY').")
        period_val = raw_period.strip() if isinstance(raw_period, str) and raw_period.strip() else "TTM"
        payload["real_estate"] = compute_real_estate_summary(
            runtime.repo,
            property_id=prop_id,
            currency=currency,
            period=period_val,
        )
    elif tab == "planning":
        pa = runtime.profile.planning_assumptions
        monthly_surplus = parse_non_negative_float(
            f.get("monthly_surplus_usd"), field="monthly_surplus_usd", default=3500.0
        )
        horizon_years = parse_int_range(
            f.get("horizon_years"), field="horizon_years", default=10, min_val=1, max_val=50
        )
        extra_mortgage = parse_non_negative_float(
            f.get("extra_mortgage_usd"), field="extra_mortgage_usd", default=0.0
        )
        raw_ret_age = f.get("retirement_age")
        retirement_age: int | None = (
            None
            if raw_ret_age is None or (isinstance(raw_ret_age, str) and not raw_ret_age.strip())
            else parse_int_range(
                raw_ret_age,
                field="retirement_age",
                default=int(pa.retirement_age),
                min_val=18,
                max_val=119,
            )
        )
        life_expectancy = parse_int_range(
            f.get("life_expectancy"),
            field="life_expectancy",
            default=int(pa.life_expectancy),
            min_val=19,
            max_val=120,
        )
        has_legacy_spend, parsed_spend, parsed_spend_ccy, legacy_usd, legacy_eur = parse_drawdown_spend_inputs(
            annual_spend=f.get("annual_spend"),
            annual_spend_currency=f.get("annual_spend_currency"),
            annual_spend_usd=f.get("annual_spend_usd"),
            annual_spend_eur=f.get("annual_spend_eur"),
            default_annual_spend=float(pa.annual_spend),
            default_annual_spend_currency=pa.annual_spend_currency,
            allow_numeric_strings=True,
        )
        drawdown_spend_kwargs: dict[str, Any]
        if has_legacy_spend:
            drawdown_spend_kwargs = {
                "annual_spend_usd": legacy_usd,
                "annual_spend_eur": legacy_eur,
            }
        else:
            drawdown_spend_kwargs = {
                "annual_spend": parsed_spend if f.get("annual_spend") is not None else None,
                "annual_spend_currency": parsed_spend_ccy,
            }
        raw_strat = f.get("strategy")
        if raw_strat is None:
            strat_val: Literal["fixed_real", "guardrails", "vpw"] = pa.withdrawal_strategy
        elif isinstance(raw_strat, str) and raw_strat.strip().lower() in {"fixed_real", "guardrails", "vpw"}:
            strat_val = raw_strat.strip().lower()  # type: ignore[assignment]
        else:
            raise ValueError(
                f"Unsupported strategy '{raw_strat}'. Expected one of ['fixed_real', 'guardrails', 'vpw']."
            )
        runs = parse_int_range(f.get("runs"), field="runs", default=2000, min_val=100, max_val=10000)
        seed = parse_int_range(f.get("seed"), field="seed", default=42, min_val=0, max_val=2**31 - 1)
        fx_stress_pct = parse_finite_float(
            f.get("fx_stress_pct"), field="fx_stress_pct", default=0.0, min_val=-50.0, max_val=50.0
        )
        payload["accumulation"] = compute_working_years_plan(
            runtime.repo,
            runtime.profile,
            monthly_surplus_usd=monthly_surplus,
            horizon_years=horizon_years,
            extra_mortgage_usd=extra_mortgage,
        )
        payload["drawdown"] = compute_retirement_drawdown(
            runtime.repo,
            runtime.profile,
            retirement_age=retirement_age,
            life_expectancy=life_expectancy,
            **drawdown_spend_kwargs,
            strategy=strat_val,
            runs=runs,
            seed=seed,
            fx_stress_pct=fx_stress_pct,
        )
    elif tab == "connections":
        if build_connections_payload is None:
            raise ValueError("The connections tab is only available to App-only tools.")
        if f.get("recheck_keyring") is True:
            clear_fn = getattr(runtime.secrets, "clear_cache", None)
            if callable(clear_fn):
                clear_fn()
            else:
                reset_fn = getattr(runtime.secrets, "reset_lock_state", None)
                if callable(reset_fn):
                    reset_fn()
        conns = build_connections_payload(include_ui_config=True)
        payload["connections"] = conns
        payload["plugin_update"] = conns.get("plugin_update")
    else:
        payload["net_worth"] = compute_net_worth_summary(runtime.repo, currency=currency)
        payload["properties"] = runtime.repo.list_properties_with_mortgages()
        payload["benchmarks_available"] = ["^GSPC", "^NDX", "VT", "VGK", "AGG"]
        payload["tax_lots_count"] = len(runtime.repo.list_open_tax_lots())
    if include_category_lists and tab in {"accounts", "allocation"}:
        payload["ticker_categories"] = runtime.repo.list_ticker_categories()
        payload["available_categories"] = runtime.repo.list_available_investment_categories()
    return payload
