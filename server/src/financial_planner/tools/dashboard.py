"""Dashboard MCP tools: `open_financial_dashboard` (MCP App entrypoint, or a text/structured summary in
chat-only hosts), the App-only `app_get_dashboard_state` / `app_save_profile_settings`, and the
allocation-filter and ticker-category tools.

These moved verbatim from `main` (Phase 5.12). The `ui://` dashboard resource stays in `main`
because `_load_dashboard_html` reads `main.UI_DIST_HTML`; the connections payload builder shared
with `tools/sync.py` and `tools/backup.py` lives in `connections_payload.py` and arrives via
`ToolContext.build_connections_payload`.
"""

from __future__ import annotations

import math
import re
from datetime import date
from typing import Any, Literal

from fastmcp.apps.config import UI_EXTENSION_ID
from fastmcp.server.dependencies import get_context
from fastmcp.tools import ToolResult
from mcp.types import TextContent
from pydantic import StrictBool

from .. import __version__ as PACKAGE_VERSION
from ..connections_payload import read_local_plugin_update
from ..connectors.asset_classification import (
    validate_investment_category_label,
)
from ..connectors.base import redact_secrets
from ..connectors.market_data import (
    MarketDataConnector,
    normalize_ticker_for_yahoo,
)
from ..connectors.sheets_bootstrap import (
    parse_ticker_category_text,
)
from ..constants import (
    DASHBOARD_META,
    MAX_TICKER_CATEGORY_IMPORT_ROWS,
    MAX_TICKER_CATEGORY_TEXT_BYTES,
    SERVER_API_VERSION,
)
from ..engines.accounts import compute_accounts_overview
from ..engines.accumulation import simulate_working_years_plan as compute_working_years_plan
from ..engines.analyst import analyze_portfolio_performance as compute_portfolio_performance
from ..engines.drawdown import parse_drawdown_spend_inputs, simulate_retirement_drawdown as compute_retirement_drawdown
from ..engines.net_worth import compute_net_worth_summary
from ..engines.net_worth_history import (
    maybe_refresh_reconstructed_history,
    rebuild_net_worth_history as compute_rebuild_net_worth_history,
)
from ..engines.real_estate import get_real_estate_summary as compute_real_estate_summary
from ..engines.rebalancer import compute_rebalancing_plan
from ..engines.spending import (
    analyze_spending as compute_spending_analysis,
)
from ..engines.tax_planner import (
    analyze_tax_loss_harvesting as compute_tax_loss_harvesting,
)
from ..engines.tax_planner import (
    simulate_tax_plan as compute_tax_plan_simulation,
)
from ..profile import (
    AllocationTargetConfig,
    CountryGroupConfig,
    PlanningAssumptions,
    UserProfile,
)
from ..tool_args import (
    parse_analyst_benchmarks as _parse_analyst_benchmarks,
    parse_analyst_custom_benchmark as _parse_analyst_custom_benchmark,
    parse_analyst_primary_benchmark as _parse_analyst_primary_benchmark,
    parse_finite_float as _parse_finite_float,
    parse_int_range as _parse_int_range,
    parse_non_negative_float as _parse_non_negative_float,
    parse_optional_tax_year as _parse_optional_tax_year,
    parse_strict_bool as _parse_strict_bool,
    resolve_spending_window as _resolve_spending_window,
)
from ..util.currency import (
    SUPPORTED_DISPLAY_CURRENCIES,
    format_fx_pair,
)
from ..util.dates import ISO_DATE_RE
from ..util.text import CONTROL_CHAR_RE
from . import ToolContext

_COUNTRY_GROUP_CODE_RE = re.compile(r"^[A-Z0-9_-]{1,16}$")
_ISO_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")


def register(ctx: ToolContext) -> None:
    mcp = ctx.mcp
    runtime = ctx.runtime
    _app_tool = ctx.app_tool
    host = ctx.host
    _build_connections_payload = ctx.build_connections_payload
    registered_app_tools = ctx.registered_app_tools

    # ── Model + App Tools (Phase 1) ───────────────────────────────────────

    @mcp.tool(
        name="open_financial_dashboard",
        title="Financial Planner",
        description=host.dashboard_description,
        meta=DASHBOARD_META if host.app_tools else None,
    )
    def open_financial_dashboard(
        tab: str = "overview",
        currency: str | None = None,
    ) -> ToolResult:
        """Open or update the Financial Planner dashboard (or return a text/structured summary in chat-only hosts)."""
        runtime.reload_live_profile_if_changed()
        req_ccy = (currency or "").strip().upper() or (runtime.profile.base_currency or "USD").strip().upper()
        active_ccy = req_ccy if req_ccy in SUPPORTED_DISPLAY_CURRENCIES else "USD"
        nw = compute_net_worth_summary(runtime.repo, currency=active_ccy)
        rebal = compute_rebalancing_plan(runtime.repo, contribution_usd=0.0, mode="cash_only")
        conns = _build_connections_payload()
        data_mode = "demo" if runtime.demo else "live"
        totals = nw["totals"]
        session_lacks_ui = False
        if host.require_ui_capability:
            try:
                req_ctx = get_context()
                _ = req_ctx.session  # raises RuntimeError outside an active client session
            except RuntimeError:
                session_lacks_ui = False
            else:
                session_lacks_ui = not req_ctx.client_supports_extension(UI_EXTENSION_ID)
        headline_template = host.text_only_dashboard_headline if session_lacks_ui else host.dashboard_headline
        headline = headline_template.format(mode=data_mode, tab=tab, currency=active_ccy)
        fx_rates = nw.get("fx_rates_usd") or {}
        fx_label = (
            format_fx_pair(active_ccy, float(fx_rates.get(active_ccy, 1.0)))
            if active_ccy != "USD"
            else f"EUR/USD {nw['fx_usd_per_eur']:.4f}"
        )
        summary_text = (
            f"{headline} "
            f"Net Worth: ${totals['total_usd']:,.0f} / €{totals['total_eur']:,.0f} "
            f"({active_ccy} {totals['display_total']:,.0f}, FX {fx_label}); "
            f"Drift alerts: {len(rebal['drift_alerts'])}; "
            f"Linked institutions: {len(conns['institutions'])}, Drive folders: {len(conns['gdrive_folders'])}."
        )
        kr_status = conns.get("keyring_status")
        if isinstance(kr_status, dict) and not kr_status.get("available", True):
            kr_state = str(kr_status.get("state") or "locked")
            kr_backend = str(kr_status.get("backend") or "OS Keyring")
            kr_hint = str(kr_status.get("unlock_hint") or "").strip()
            summary_text += (
                f" Notice: OS Keyring ({kr_backend}) is {kr_state} — local analytics and Demo Mode remain available"
                + (f"; {kr_hint}" if kr_hint else ".")
            )
        if host.lean_dashboard:
            # Claude passes `structuredContent` (not the text block) to the model and truncates large
            # results, so return the summary only; the UI loads tabs via `app_get_dashboard_state`.
            return ToolResult(
                content=[TextContent(type="text", text=summary_text)],
                structured_content={
                    "lean": True,
                    "active_tab": tab,
                    "currency": active_ccy,
                    "data_mode": data_mode,
                    "server_api_version": SERVER_API_VERSION,
                    "plugin_version": PACKAGE_VERSION,
                    "summary": summary_text,
                    "totals": totals,
                    # Lets the inline card convert `totals` before any tab has loaded.
                    "fx_usd_per_eur": nw["fx_usd_per_eur"],
                    "fx_rates_usd": fx_rates,
                    "fx_as_of": nw.get("fx_as_of"),
                    "fx_warnings": nw.get("fx_warnings") or [],
                    "stale_sources": nw.get("stale_sources") or [],
                },
            )
        structured: dict[str, Any] = {
            "active_tab": tab,
            "currency": active_ccy,
            "data_mode": data_mode,
            "server_api_version": SERVER_API_VERSION,
            "plugin_version": PACKAGE_VERSION,
            "plugin_update": conns.get("plugin_update"),
            "net_worth": nw,
            "rebalancing": rebal,
            "connections": conns,
            "profile": runtime.profile.model_dump(mode="json"),
            "ticker_categories": runtime.repo.list_ticker_categories(),
            "available_categories": runtime.repo.list_available_investment_categories(),
        }
        if tab == "accounts":
            structured["accounts_overview"] = compute_accounts_overview(
                runtime.repo,
                currency=active_ccy,
                include_holdings=True,
                include_zero_balance=True,
                holdings_limit_per_account=host.holdings_limit_per_account,
            )
        elif tab == "analyst":
            structured["analyst"] = compute_portfolio_performance(
                runtime.repo,
                timeframe="1Y",
                benchmarks=["^GSPC", "^NDX"],
                currency=active_ccy,
            )
        elif tab == "tax":
            structured["tlh"] = compute_tax_loss_harvesting(
                runtime.repo,
                runtime.profile,
            )
            structured["tax_plan"] = compute_tax_plan_simulation(
                runtime.repo,
                runtime.profile,
            )
        elif tab == "spending":
            s_start, s_end = _resolve_spending_window("90D")
            with runtime._lifecycle_lock, runtime.shared_ledger("open_financial_dashboard"):
                structured["spending"] = compute_spending_analysis(
                    runtime.repo,
                    start_date=s_start,
                    end_date=s_end,
                    currency=active_ccy,
                    include_pending=False,
                    run_pipeline=True,
                    transaction_limit=100,
                    uncategorized_group_limit=25,
                )
        elif tab == "real_estate":
            structured["real_estate"] = compute_real_estate_summary(
                runtime.repo,
                currency=active_ccy,
            )
        elif tab == "planning":
            pa = runtime.profile.planning_assumptions
            structured["accumulation"] = compute_working_years_plan(
                runtime.repo,
                runtime.profile,
                monthly_surplus_usd=3500.0,
                horizon_years=10,
                extra_mortgage_usd=0.0,
            )
            structured["drawdown"] = compute_retirement_drawdown(
                runtime.repo,
                runtime.profile,
                retirement_age=None,
                life_expectancy=int(pa.life_expectancy),
                annual_spend=float(pa.annual_spend),
                annual_spend_currency=pa.annual_spend_currency,
                strategy=pa.withdrawal_strategy,
                runs=2000,
                seed=42,
                fx_stress_pct=0.0,
            )
        return ToolResult(
            content=[TextContent(type="text", text=summary_text)],
            structured_content=structured,
        )

    # ── App-Only Tools (Hidden from LLM; Called Directly by MCP App UI) ───

    def _resolve_strict_currency(currency: str | None) -> str:
        return runtime.resolve_display_currency(currency, strict=True)

    def _parse_allocation_filters(
        allocation_filters: dict[str, Any] | None,
    ) -> tuple[float, Literal["cash_only", "tax_advantaged_first", "full_tax_aware"], float | None]:
        if allocation_filters is not None and not isinstance(allocation_filters, dict):
            raise ValueError("allocation_filters must be a JSON object or null.")
        af = allocation_filters or {}
        raw_contrib = af.get("contribution_usd")
        if raw_contrib is None or (isinstance(raw_contrib, str) and not raw_contrib.strip()):
            contribution = 0.0
        else:
            contribution = _parse_finite_float(raw_contrib, field="contribution_usd", default=0.0)
        raw_mode = af.get("mode")
        if raw_mode is None or (isinstance(raw_mode, str) and not raw_mode.strip()):
            mode_val: Literal["cash_only", "tax_advantaged_first", "full_tax_aware"] = "cash_only"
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
            max_drift = _parse_non_negative_float(
                raw_max_drift, field="max_drift_pct", default=2.0, max_value=100.0
            )
        return contribution, mode_val, max_drift

    def _validate_ticker_input(raw: Any) -> str:
        if not isinstance(raw, str):
            raise ValueError("ticker must be a non-empty string.")
        if CONTROL_CHAR_RE.search(raw):
            raise ValueError("ticker cannot contain control characters.")
        clean = raw.strip()
        if not clean:
            raise ValueError("ticker cannot be empty.")
        if len(clean) > 64:
            raise ValueError("ticker must be <= 64 characters.")
        if not normalize_ticker_for_yahoo(clean):
            raise ValueError(f"Invalid ticker '{clean}'.")
        return clean

    def _allocation_refresh_bundle(
        req_ccy: str,
        alloc_contrib: float,
        alloc_mode: Literal["cash_only", "tax_advantaged_first", "full_tax_aware"],
        alloc_max_drift: float | None,
    ) -> dict[str, Any]:
        """Accounts overview, rebalancing plan and ticker categories returned after a classification change."""
        overview = compute_accounts_overview(
            runtime.repo,
            currency=req_ccy,
            include_holdings=True,
            include_zero_balance=True,
            holdings_limit_per_account=None,
        )
        rebal = compute_rebalancing_plan(
            runtime.repo,
            contribution_usd=alloc_contrib,
            mode=alloc_mode,
            max_drift_pct=alloc_max_drift,
        )
        return {
            "accounts_overview": overview,
            "rebalancing": rebal,
            "ticker_categories": runtime.repo.list_ticker_categories(),
            "available_categories": runtime.repo.list_available_investment_categories(),
        }

    @_app_tool("app_get_dashboard_state")
    def app_get_dashboard_state(
        tab: str = "overview",
        currency: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return full interactive payload for the requested MCP App tab."""
        runtime.reload_live_profile_if_changed()
        f = filters or {}
        req_ccy = (currency or "").strip().upper() or (runtime.profile.base_currency or "USD").strip().upper()
        active_ccy = req_ccy if req_ccy in SUPPORTED_DISPLAY_CURRENCIES else "USD"
        base_info: dict[str, Any] = {
            "tab": tab,
            "currency": active_ccy,
            "data_mode": "demo" if runtime.demo else "live",
            "server_api_version": SERVER_API_VERSION,
            "plugin_version": PACKAGE_VERSION,
            "server_app_tools": sorted(registered_app_tools),
            "profile": runtime.profile.model_dump(mode="json"),
        }
        if runtime.last_profile_reload_warning:
            base_info["profile_reload_warning"] = runtime.last_profile_reload_warning
        if tab == "overview":
            base_info["net_worth"] = compute_net_worth_summary(runtime.repo, currency=active_ccy)
            base_info["holdings_count"] = len(runtime.repo.list_latest_holdings())
            base_info["properties"] = runtime.repo.list_properties_with_mortgages()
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
            include_holdings = True if raw_inc_h is None else _parse_strict_bool(raw_inc_h, field="include_holdings")
            raw_inc_z = f.get("include_zero_balance")
            include_zero_balance = (
                True if raw_inc_z is None else _parse_strict_bool(raw_inc_z, field="include_zero_balance")
            )
            base_info["accounts_overview"] = compute_accounts_overview(
                runtime.repo,
                currency=active_ccy,
                group=group_val,
                institution_id=inst_filter,
                include_holdings=include_holdings,
                include_zero_balance=include_zero_balance,
                holdings_limit_per_account=None,
            )
            base_info["ticker_categories"] = runtime.repo.list_ticker_categories()
            base_info["available_categories"] = runtime.repo.list_available_investment_categories()
        elif tab == "allocation":
            alloc_contrib, alloc_mode, alloc_max_drift = _parse_allocation_filters(f)
            base_info["rebalancing"] = compute_rebalancing_plan(
                runtime.repo,
                contribution_usd=alloc_contrib,
                mode=alloc_mode,
                max_drift_pct=alloc_max_drift,
            )
            base_info["holdings"] = runtime.repo.list_latest_holdings()
            base_info["ticker_categories"] = runtime.repo.list_ticker_categories()
            base_info["available_categories"] = runtime.repo.list_available_investment_categories()
        elif tab == "analyst":
            raw_tf = str(f.get("timeframe") or "1Y").upper()
            tf: Literal["1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"] = (
                raw_tf if raw_tf in {"1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"} else "1Y"  # type: ignore[assignment]
            )
            bench_list = _parse_analyst_benchmarks(f.get("benchmarks"))
            raw_rf = f.get("risk_free_rate")
            if raw_rf is None or (isinstance(raw_rf, str) and not raw_rf.strip()):
                rf_rate = 0.04
            else:
                rf_rate = _parse_finite_float(
                    raw_rf, field="risk_free_rate", default=0.04, min_val=-0.5, max_val=1.0
                )
            primary_bm = _parse_analyst_primary_benchmark(f.get("primary_benchmark"))
            custom_bm = _parse_analyst_custom_benchmark(f.get("custom_benchmark"))

            base_info["analyst"] = compute_portfolio_performance(
                runtime.repo,
                timeframe=tf,
                benchmarks=bench_list,
                currency=active_ccy,
                risk_free_rate=rf_rate,
                custom_benchmark=custom_bm,
                primary_benchmark=primary_bm,
            )
        elif tab == "tax":
            min_loss_usd = _parse_non_negative_float(f.get("min_loss_usd"), field="min_loss_usd", default=500.0)
            min_loss_pct = _parse_non_negative_float(
                f.get("min_loss_pct"), field="min_loss_pct", default=5.0, max_value=100.0
            )
            raw_pack = f.get("tax_residency_pack")
            if raw_pack is None:
                pack = None
            elif isinstance(raw_pack, str):
                pack = raw_pack.strip().upper() or None
            else:
                raise ValueError("tax_residency_pack must be a string.")
            roth_conversion_usd = _parse_non_negative_float(
                f.get("roth_conversion_usd"), field="roth_conversion_usd", default=0.0
            )
            gain_harvest_target_usd = _parse_non_negative_float(
                f.get("gain_harvest_target_usd"), field="gain_harvest_target_usd", default=0.0
            )
            tax_year = _parse_optional_tax_year(f.get("tax_year"))
            base_info["tlh"] = compute_tax_loss_harvesting(
                runtime.repo,
                runtime.profile,
                min_loss_usd=min_loss_usd,
                min_loss_pct=min_loss_pct,
                tax_residency_pack=pack,
            )
            base_info["tax_plan"] = compute_tax_plan_simulation(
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
            s_start, s_end = _resolve_spending_window(
                raw_window,
                start_date=raw_start,
                end_date=raw_end,
            )
            with runtime._lifecycle_lock, runtime.shared_ledger("app_get_dashboard_state"):
                base_info["spending"] = compute_spending_analysis(
                    runtime.repo,
                    start_date=s_start,
                    end_date=s_end,
                    currency=active_ccy,
                    include_pending=include_pending,
                    run_pipeline=True,
                    transaction_limit=250,
                    category_filter=category_filter,
                    uncategorized_group_limit=50,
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
            base_info["real_estate"] = compute_real_estate_summary(
                runtime.repo,
                property_id=prop_id,
                currency=active_ccy,
                period=period_val,
            )
        elif tab == "planning":
            pa = runtime.profile.planning_assumptions
            monthly_surplus = _parse_non_negative_float(
                f.get("monthly_surplus_usd"), field="monthly_surplus_usd", default=3500.0
            )
            horizon_years = _parse_int_range(
                f.get("horizon_years"), field="horizon_years", default=10, min_val=1, max_val=50
            )
            extra_mortgage = _parse_non_negative_float(
                f.get("extra_mortgage_usd"), field="extra_mortgage_usd", default=0.0
            )
            raw_ret_age = f.get("retirement_age")
            retirement_age: int | None = (
                None
                if raw_ret_age is None or (isinstance(raw_ret_age, str) and not raw_ret_age.strip())
                else _parse_int_range(
                    raw_ret_age,
                    field="retirement_age",
                    default=int(pa.retirement_age),
                    min_val=18,
                    max_val=119,
                )
            )
            life_expectancy = _parse_int_range(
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
            runs = _parse_int_range(f.get("runs"), field="runs", default=2000, min_val=100, max_val=10000)
            seed = _parse_int_range(f.get("seed"), field="seed", default=42, min_val=0, max_val=2**31 - 1)
            fx_stress_pct = _parse_finite_float(
                f.get("fx_stress_pct"), field="fx_stress_pct", default=0.0, min_val=-50.0, max_val=50.0
            )
            base_info["accumulation"] = compute_working_years_plan(
                runtime.repo,
                runtime.profile,
                monthly_surplus_usd=monthly_surplus,
                horizon_years=horizon_years,
                extra_mortgage_usd=extra_mortgage,
            )
            base_info["drawdown"] = compute_retirement_drawdown(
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
            if f.get("recheck_keyring") is True:
                clear_fn = getattr(runtime.secrets, "clear_cache", None)
                if callable(clear_fn):
                    clear_fn()
                else:
                    reset_fn = getattr(runtime.secrets, "reset_lock_state", None)
                    if callable(reset_fn):
                        reset_fn()
            conns = _build_connections_payload(include_ui_config=True)
            base_info["connections"] = conns
            base_info["plugin_update"] = conns.get("plugin_update")
        else:
            base_info["net_worth"] = compute_net_worth_summary(runtime.repo, currency=active_ccy)
            base_info["properties"] = runtime.repo.list_properties_with_mortgages()
            base_info["benchmarks_available"] = ["^GSPC", "^NDX", "VT", "VGK", "AGG"]
            base_info["tax_lots_count"] = len(runtime.repo.list_open_tax_lots())
        if "plugin_update" not in base_info:
            base_info["plugin_update"] = read_local_plugin_update(runtime)
        return base_info

    @_app_tool("app_save_profile_settings")
    def app_save_profile_settings(section: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist validated profile edits eagerly from the MCP App UI into `${PLUGIN_DATA}/profile.yaml`."""
        allowed_sections = {"general", "allocation_targets", "planning_assumptions", "swap_pairs", "country_groups"}
        if section not in allowed_sections:
            raise ValueError(f"Unsupported profile section: {section}")
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object.")

        validated_targets_list: list[AllocationTargetConfig] | None = None
        validated_swap_pairs: dict[str, list[str]] | None = None
        validated_country_groups: dict[str, CountryGroupConfig] | None = None
        validated_general: dict[str, Any] | None = None
        alloc_contrib = 0.0
        alloc_mode: Literal["cash_only", "tax_advantaged_first", "full_tax_aware"] = "cash_only"
        alloc_max_drift: float | None = None

        if section == "general":
            allowed_general_keys = {
                "base_currency",
                "secondary_currency",
                "tax_residency_pack",
                "ip_preflight_enabled",
                "auto_check_updates",
                "default_sync_cadence_hours",
            }
            unknown_general = sorted(set(payload.keys()) - allowed_general_keys)
            if unknown_general:
                raise ValueError(f"Unsupported general profile field(s): {', '.join(unknown_general)}.")
            validated_general = {}
            for key in ("base_currency", "secondary_currency"):
                if key in payload:
                    raw_ccy = payload[key]
                    if (
                        not isinstance(raw_ccy, str)
                        or CONTROL_CHAR_RE.search(raw_ccy)
                        or raw_ccy.strip().upper() not in SUPPORTED_DISPLAY_CURRENCIES
                    ):
                        raise ValueError(f"{key} must be one of {sorted(SUPPORTED_DISPLAY_CURRENCIES)}.")
                    validated_general[key] = raw_ccy.strip().upper()
            if "tax_residency_pack" in payload:
                raw_pack = payload["tax_residency_pack"]
                if (
                    not isinstance(raw_pack, str)
                    or CONTROL_CHAR_RE.search(raw_pack)
                    or raw_pack.strip().upper()
                    not in {
                        "US",
                        "ES",
                        "US_ES",
                        "EU_GENERIC",
                    }
                ):
                    raise ValueError("tax_residency_pack must be one of US, ES, US_ES, EU_GENERIC.")
                validated_general["tax_residency_pack"] = raw_pack.strip().upper()
            if "ip_preflight_enabled" in payload:
                validated_general["ip_preflight_enabled"] = _parse_strict_bool(
                    payload["ip_preflight_enabled"],
                    field="ip_preflight_enabled",
                )
            if "auto_check_updates" in payload:
                validated_general["auto_check_updates"] = _parse_strict_bool(
                    payload["auto_check_updates"],
                    field="auto_check_updates",
                )
            if "default_sync_cadence_hours" in payload:
                raw_cadence = payload["default_sync_cadence_hours"]
                if raw_cadence is None or (isinstance(raw_cadence, str) and not raw_cadence.strip()):
                    raise ValueError("default_sync_cadence_hours must be an integer between 1 and 720.")
                validated_general["default_sync_cadence_hours"] = _parse_int_range(
                    raw_cadence,
                    field="default_sync_cadence_hours",
                    default=24,
                    min_val=1,
                    max_val=720,
                )

        if section == "allocation_targets":
            alloc_contrib, alloc_mode, alloc_max_drift = _parse_allocation_filters(payload.get("allocation_filters"))
            raw_targets = payload.get("targets")
            if not isinstance(raw_targets, list):
                raise ValueError("payload.targets must be a list of allocation target objects.")
            if len(raw_targets) > 100:
                raise ValueError("Cannot configure more than 100 allocation targets.")
            validated_targets_list = []
            seen_cats_cf: set[str] = set()
            for item in raw_targets:
                if not isinstance(item, dict):
                    raise ValueError("Each allocation target must be a JSON object.")
                clean_cat = validate_investment_category_label(
                    item.get("category"),
                    allow_uncategorized=False,
                )
                cat_cf = clean_cat.casefold()
                if cat_cf in seen_cats_cf:
                    raise ValueError(
                        f"Duplicate allocation target category '{clean_cat}' "
                        "(categories are matched case-insensitively)."
                    )
                seen_cats_cf.add(cat_cf)
                if item.get("target_pct") is None:
                    raise ValueError(f"target_pct is required for category '{clean_cat}'.")
                target_pct = _parse_finite_float(
                    item.get("target_pct"),
                    field="target_pct",
                    default=0.0,
                    min_val=0.0,
                    max_val=100.0,
                )
                drift_abs = _parse_finite_float(
                    item.get("drift_band_abs_pct"),
                    field="drift_band_abs_pct",
                    default=2.0,
                    min_val=0.0,
                    max_val=50.0,
                )
                drift_rel = _parse_finite_float(
                    item.get("drift_band_rel_pct"),
                    field="drift_band_rel_pct",
                    default=20.0,
                    min_val=0.0,
                    max_val=200.0,
                )
                raw_pref = item.get("preferred_ticker")
                if raw_pref is None:
                    pref_ticker: str | None = None
                elif isinstance(raw_pref, str):
                    if CONTROL_CHAR_RE.search(raw_pref):
                        raise ValueError("preferred_ticker cannot contain control characters.")
                    trimmed_pref = raw_pref.strip()
                    if not trimmed_pref:
                        pref_ticker = None
                    else:
                        if len(trimmed_pref) > 32:
                            raise ValueError("preferred_ticker must be <= 32 characters.")
                        pref_ticker = trimmed_pref
                else:
                    raise ValueError("preferred_ticker must be a string or null.")
                validated_targets_list.append(
                    AllocationTargetConfig(
                        category=clean_cat,
                        target_pct=target_pct,
                        drift_band_abs_pct=drift_abs,
                        drift_band_rel_pct=drift_rel,
                        preferred_ticker=pref_ticker,
                    )
                )

        if section == "swap_pairs":
            unknown_sp = sorted(set(payload.keys()) - {"pairs"})
            if unknown_sp:
                raise ValueError(f"Unsupported swap_pairs field(s): {', '.join(unknown_sp)}.")
            raw_pairs = payload.get("pairs")
            if not isinstance(raw_pairs, dict):
                raise ValueError("payload.pairs must be a JSON object mapping ticker to replacement tickers.")
            if len(raw_pairs) > 200:
                raise ValueError("Cannot configure more than 200 swap pair entries.")
            validated_swap_pairs = {}
            for raw_key, raw_repls in raw_pairs.items():
                if not isinstance(raw_key, str) or CONTROL_CHAR_RE.search(raw_key):
                    raise ValueError("Swap pair ticker must be a valid string without control characters.")
                clean_key = raw_key.strip().upper()
                if not clean_key or len(clean_key) > 32 or "," in clean_key or any(ch.isspace() for ch in clean_key):
                    raise ValueError("Swap pair ticker must be 1..32 non-whitespace characters without commas.")
                if clean_key in validated_swap_pairs:
                    raise ValueError(f"Duplicate swap pair ticker '{clean_key}'.")
                if not isinstance(raw_repls, list):
                    raise ValueError(f"Replacements for '{clean_key}' must be a list of tickers.")
                if len(raw_repls) > 20:
                    raise ValueError(f"Replacements for '{clean_key}' cannot exceed 20 tickers.")
                cleaned_repls: list[str] = []
                seen_repls: set[str] = set()
                for rep in raw_repls:
                    if not isinstance(rep, str) or CONTROL_CHAR_RE.search(rep):
                        raise ValueError(f"Replacement ticker for '{clean_key}' must be a valid string.")
                    clean_rep = rep.strip().upper()
                    if not clean_rep or len(clean_rep) > 32 or "," in clean_rep or any(ch.isspace() for ch in clean_rep):
                        raise ValueError(
                            f"Replacement ticker for '{clean_key}' must be 1..32 non-whitespace characters without commas."
                        )
                    if clean_rep == clean_key:
                        raise ValueError(f"Ticker '{clean_key}' cannot list itself as a swap replacement.")
                    if clean_rep not in seen_repls:
                        seen_repls.add(clean_rep)
                        cleaned_repls.append(clean_rep)
                if not cleaned_repls:
                    raise ValueError(f"Ticker '{clean_key}' must have at least one replacement ticker.")
                validated_swap_pairs[clean_key] = cleaned_repls

        if section == "country_groups":
            unknown_cg = sorted(set(payload.keys()) - {"groups"})
            if unknown_cg:
                raise ValueError(f"Unsupported country_groups field(s): {', '.join(unknown_cg)}.")
            raw_groups = payload.get("groups")
            if not isinstance(raw_groups, dict):
                raise ValueError("payload.groups must be a JSON object mapping group code to config.")
            if len(raw_groups) > 50:
                raise ValueError("Cannot configure more than 50 country groups.")
            validated_country_groups = {}
            for raw_code, raw_cfg in raw_groups.items():
                if not isinstance(raw_code, str) or CONTROL_CHAR_RE.search(raw_code):
                    raise ValueError("Country group code must be a valid string.")
                clean_code = raw_code.strip().upper()
                if not _COUNTRY_GROUP_CODE_RE.match(clean_code):
                    preview = raw_code[:32]
                    raise ValueError(
                        f"Invalid country group code '{preview}'. Use 1..16 uppercase letters, digits, '_' or '-'."
                    )
                if clean_code in validated_country_groups:
                    raise ValueError(f"Duplicate country group code '{clean_code}'.")
                if not isinstance(raw_cfg, dict):
                    raise ValueError(f"Country group '{clean_code}' config must be a JSON object.")
                unknown_cfg_keys = sorted(set(raw_cfg.keys()) - {"label", "expected_ip_countries"})
                if unknown_cfg_keys:
                    raise ValueError(
                        f"Unsupported field(s) in country group '{clean_code}': {', '.join(unknown_cfg_keys)}."
                    )
                raw_label = raw_cfg.get("label")
                if not isinstance(raw_label, str) or CONTROL_CHAR_RE.search(raw_label) or not raw_label.strip():
                    raise ValueError(f"Country group '{clean_code}' requires a non-empty label.")
                clean_label = raw_label.strip()
                if len(clean_label) > 80:
                    raise ValueError(f"Country group '{clean_code}' label must be <= 80 characters.")
                raw_ips = raw_cfg.get("expected_ip_countries", [])
                if not isinstance(raw_ips, list):
                    raise ValueError(f"expected_ip_countries for '{clean_code}' must be a list of ISO codes.")
                if len(raw_ips) > 40:
                    raise ValueError(f"expected_ip_countries for '{clean_code}' cannot exceed 40 codes.")
                cleaned_ips: list[str] = []
                seen_ips: set[str] = set()
                for ip_code in raw_ips:
                    if not isinstance(ip_code, str) or CONTROL_CHAR_RE.search(ip_code):
                        raise ValueError(f"Invalid IP country code in '{clean_code}'.")
                    clean_ip = ip_code.strip().upper()
                    if not _ISO_COUNTRY_RE.match(clean_ip):
                        ip_preview = ip_code[:32]
                        raise ValueError(
                            f"Invalid ISO country code '{ip_preview}' in '{clean_code}'. Expected 2-letter code (e.g. US, ES)."
                        )
                    if clean_ip not in seen_ips:
                        seen_ips.add(clean_ip)
                        cleaned_ips.append(clean_ip)
                if clean_code == "GLOBAL" and cleaned_ips:
                    raise ValueError("Country group 'GLOBAL' must have an empty expected_ip_countries list.")
                validated_country_groups[clean_code] = CountryGroupConfig(
                    label=clean_label,
                    expected_ip_countries=cleaned_ips,
                )
            if "GLOBAL" not in validated_country_groups:
                raise ValueError("Country group 'GLOBAL' is required and cannot be removed.")

        def _apply(profile: UserProfile) -> UserProfile:
            current_data = profile.model_dump(mode="json")
            if section == "general":
                if validated_general is None:
                    raise RuntimeError("general settings were not validated before profile mutation.")
                current_data.update(validated_general)
                return UserProfile.model_validate(current_data)
            if section == "allocation_targets":
                if validated_targets_list is None:
                    raise RuntimeError("allocation_targets were not validated before profile mutation.")
                current_data["allocation_targets"] = [t.model_dump(mode="json") for t in validated_targets_list]
                return UserProfile.model_validate(current_data)
            if section == "swap_pairs":
                if validated_swap_pairs is None:
                    raise RuntimeError("swap_pairs were not validated before profile mutation.")
                current_data["swap_pairs"] = validated_swap_pairs
                return UserProfile.model_validate(current_data)
            if section == "country_groups":
                if validated_country_groups is None:
                    raise RuntimeError("country_groups were not validated before profile mutation.")
                removed_codes = {
                    code.strip().upper() for code in profile.country_groups
                } - set(validated_country_groups.keys())
                if removed_codes:
                    orphans: dict[str, list[str]] = {}
                    for inst in runtime.repo.list_institutions(enabled_only=False):
                        cg = str(inst.get("country_group") or "").strip().upper()
                        if cg in removed_codes:
                            label = str(inst.get("name") or inst.get("id") or "institution")
                            orphans.setdefault(cg, []).append(f"institution '{label}'")
                    for portal in runtime.repo.list_property_portals():
                        cg = str(portal.get("country_group") or "").strip().upper()
                        if cg in removed_codes:
                            label = str(portal.get("name") or portal.get("id") or "portal")
                            orphans.setdefault(cg, []).append(f"property portal '{label}'")
                    if orphans:
                        details = "; ".join(
                            f"{code} (used by {', '.join(refs)})" for code, refs in sorted(orphans.items())
                        )
                        raise ValueError(
                            f"Cannot remove or rename country group(s) still referenced by configured sources: {details}. "
                            "Reassign those sources first."
                        )
                current_data["country_groups"] = {
                    code: cfg.model_dump(mode="json") for code, cfg in validated_country_groups.items()
                }
                return UserProfile.model_validate(current_data)
            allowed_pa_keys = set(PlanningAssumptions.model_fields.keys())
            unknown_pa = sorted(set(payload.keys()) - allowed_pa_keys)
            if unknown_pa:
                raise ValueError(f"Unsupported planning_assumptions field(s): {', '.join(unknown_pa)}.")
            for k, v in payload.items():
                if isinstance(v, bool):
                    raise ValueError(f"planning_assumptions.{k} cannot be a boolean.")
                if isinstance(v, float) and not math.isfinite(v):
                    raise ValueError(f"planning_assumptions.{k} must be a finite number.")
            merged_pa = dict(current_data.get("planning_assumptions") or {})
            merged_pa.update(payload)
            assumptions = PlanningAssumptions.model_validate(merged_pa)
            effective_age = assumptions.effective_current_age()
            if assumptions.birth_date:
                dob = date.fromisoformat(assumptions.birth_date)
                today = date.today()
                raw_age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
                if raw_age < 18 or raw_age > 100:
                    raise ValueError(f"birth_date implies age {raw_age}, which must be between 18 and 100.")
                assumptions.current_age = effective_age
            if assumptions.retirement_age < effective_age:
                raise ValueError(
                    f"retirement_age ({assumptions.retirement_age}) must be >= current_age ({effective_age})."
                )
            if assumptions.life_expectancy <= assumptions.retirement_age:
                raise ValueError(
                    f"life_expectancy ({assumptions.life_expectancy}) must be strictly greater than "
                    f"retirement_age ({assumptions.retirement_age})."
                )
            current_data["planning_assumptions"] = assumptions.model_dump(mode="json")
            return UserProfile.model_validate(current_data)

        runtime.mutate_active_profile(
            _apply,
            force_sync_targets=(section == "allocation_targets"),
        )
        profile_dump = runtime.profile.model_dump(mode="json")
        if section == "allocation_targets":
            return {
                "status": "saved",
                "section": section,
                "profile": profile_dump,
                "rebalancing": compute_rebalancing_plan(
                    runtime.repo,
                    contribution_usd=alloc_contrib,
                    mode=alloc_mode,
                    max_drift_pct=alloc_max_drift,
                ),
                "available_categories": runtime.repo.list_available_investment_categories(),
                "ticker_categories": runtime.repo.list_ticker_categories(),
            }
        return {"status": "saved", "section": section, "profile": profile_dump}

    @_app_tool("app_set_ticker_category")
    def app_set_ticker_category(
        ticker: str,
        category: str | None = None,
        reset_to_auto: StrictBool = False,
        currency: str | None = None,
        allocation_filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Set or reset a sync-safe ticker -> investment category override and refresh Accounts & Allocation."""
        with runtime._lifecycle_lock, runtime.shared_ledger("app_set_ticker_category"):
            runtime.reload_live_profile_if_changed()
            clean_ticker = _validate_ticker_input(ticker)
            if not isinstance(reset_to_auto, bool):
                raise ValueError("reset_to_auto must be a boolean.")
            req_ccy = _resolve_strict_currency(currency)
            alloc_contrib, alloc_mode, alloc_max_drift = _parse_allocation_filters(allocation_filters)

            if reset_to_auto:
                res = runtime.repo.delete_ticker_category(clean_ticker, reclassify=True)
            else:
                if not isinstance(category, str) or not category.strip():
                    raise ValueError("category is required when reset_to_auto is false.")
                res = runtime.repo.set_ticker_category(clean_ticker, category, source="user")

            refreshed = _allocation_refresh_bundle(req_ccy, alloc_contrib, alloc_mode, alloc_max_drift)
            return {
                "status": "ok",
                "mapping": res,
                **refreshed,
            }

    @_app_tool("app_import_ticker_categories")
    def app_import_ticker_categories(
        mappings: list[dict[str, str]] | None = None,
        raw_text: str | None = None,
        apply_auto_reclassify: StrictBool = False,
        currency: str | None = None,
        allocation_filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Bulk-import sync-safe ticker -> category overrides from structured rows or pasted CSV/TSV text."""
        with runtime._lifecycle_lock, runtime.shared_ledger("app_import_ticker_categories"):
            runtime.reload_live_profile_if_changed()
            if not isinstance(apply_auto_reclassify, bool):
                raise ValueError("apply_auto_reclassify must be a boolean.")
            req_ccy = _resolve_strict_currency(currency)
            alloc_contrib, alloc_mode, alloc_max_drift = _parse_allocation_filters(allocation_filters)

            if raw_text is not None:
                if not isinstance(raw_text, str):
                    raise ValueError("raw_text must be a string or null.")
                if len(raw_text.encode("utf-8")) > MAX_TICKER_CATEGORY_TEXT_BYTES:
                    raise ValueError("raw_text exceeds maximum size of 256 KB.")
            if mappings is not None:
                if not isinstance(mappings, list):
                    raise ValueError("mappings must be a list of {ticker, category} objects or null.")
                if len(mappings) > MAX_TICKER_CATEGORY_IMPORT_ROWS:
                    raise ValueError(f"mappings cannot exceed {MAX_TICKER_CATEGORY_IMPORT_ROWS} entries per call.")

            has_raw = isinstance(raw_text, str) and bool(raw_text.strip())
            has_mappings = isinstance(mappings, list) and len(mappings) > 0
            if not has_raw and not has_mappings:
                raise ValueError("Provide either non-empty 'mappings' or non-empty 'raw_text' to import ticker categories.")

            batch_known = list(runtime.repo.list_available_investment_categories())
            batch_known_cf = {c.casefold() for c in batch_known}
            combined_by_ticker: dict[str, dict[str, str]] = {}
            skipped_rows = 0
            warnings: list[str] = []

            if has_raw and isinstance(raw_text, str):
                parsed = parse_ticker_category_text(raw_text, known_categories=batch_known)
                skipped_rows += int(parsed.get("skipped_rows", 0))
                warnings.extend(str(w) for w in (parsed.get("warnings") or []))
                for item in parsed.get("mappings") or []:
                    raw_t = item.get("normalized_ticker") or item.get("ticker")
                    clean_t = _validate_ticker_input(raw_t)
                    canon_t = normalize_ticker_for_yahoo(clean_t)
                    if not canon_t:
                        continue
                    clean_c = validate_investment_category_label(
                        item.get("category"),
                        allow_uncategorized=False,
                        known_categories=batch_known,
                    )
                    if clean_c.casefold() not in batch_known_cf:
                        batch_known.append(clean_c)
                        batch_known_cf.add(clean_c.casefold())
                    combined_by_ticker[canon_t] = {
                        "ticker": str(item.get("ticker") or canon_t),
                        "normalized_ticker": canon_t,
                        "category": clean_c,
                    }

            if has_mappings and isinstance(mappings, list):
                for idx, item in enumerate(mappings):
                    if not isinstance(item, dict):
                        raise ValueError(f"mappings[{idx}] must be an object with 'ticker' and 'category'.")
                    raw_t = item.get("ticker") if item.get("ticker") is not None else item.get("normalized_ticker")
                    clean_t = _validate_ticker_input(raw_t)
                    canon_t = normalize_ticker_for_yahoo(clean_t)
                    if not canon_t:
                        raise ValueError(f"mappings[{idx}] contains an invalid ticker.")
                    clean_c = validate_investment_category_label(
                        item.get("category"),
                        allow_uncategorized=False,
                        known_categories=batch_known,
                    )
                    if clean_c.casefold() not in batch_known_cf:
                        batch_known.append(clean_c)
                        batch_known_cf.add(clean_c.casefold())
                    prev = combined_by_ticker.get(canon_t)
                    if prev is not None and prev["category"].casefold() != clean_c.casefold():
                        warnings.append(
                            f"Conflicting categories for '{canon_t}' ('{prev['category']}' vs '{clean_c}'); "
                            f"using '{clean_c}'."
                        )
                    combined_by_ticker[canon_t] = {
                        "ticker": clean_t,
                        "normalized_ticker": canon_t,
                        "category": clean_c,
                    }

            deduped_mappings = list(combined_by_ticker.values())
            if not deduped_mappings:
                detail = f": {'; '.join(warnings[:3])}" if warnings else "."
                raise ValueError(f"No valid ticker-to-category mappings found{detail}")
            if len(deduped_mappings) > MAX_TICKER_CATEGORY_IMPORT_ROWS:
                raise ValueError(
                    f"Cannot import more than {MAX_TICKER_CATEGORY_IMPORT_ROWS} unique ticker mappings in a single call "
                    f"(received {len(deduped_mappings)})."
                )

            reclassified_count = 0
            with runtime.repo.immediate_transaction() as conn:
                bulk_res = runtime.repo.bulk_upsert_ticker_categories(
                    deduped_mappings,
                    source="csv_import",
                    conn=conn,
                )
                if apply_auto_reclassify:
                    reclass_res = runtime.repo.reclassify_unlocked_holdings(conn=conn)
                    reclassified_count = int(reclass_res.get("updated_count", 0))

            refreshed = _allocation_refresh_bundle(req_ccy, alloc_contrib, alloc_mode, alloc_max_drift)
            return {
                "status": "ok",
                "imported_count": int(bulk_res["imported_count"]),
                "holdings_updated": int(bulk_res["holdings_updated"]),
                "skipped_rows": skipped_rows,
                "warnings": warnings,
                "reclassified_count": reclassified_count,
                **refreshed,
            }

    @_app_tool("app_reclassify_holdings")
    def app_reclassify_holdings(
        currency: str | None = None,
        allocation_filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Re-apply sync-safe overrides and built-in taxonomy classification across all latest active holdings."""
        with runtime._lifecycle_lock, runtime.shared_ledger("app_reclassify_holdings"):
            runtime.reload_live_profile_if_changed()
            req_ccy = _resolve_strict_currency(currency)
            alloc_contrib, alloc_mode, alloc_max_drift = _parse_allocation_filters(allocation_filters)

            res = runtime.repo.reclassify_unlocked_holdings()
            refreshed = _allocation_refresh_bundle(req_ccy, alloc_contrib, alloc_mode, alloc_max_drift)
            return {
                "status": "ok",
                "updated_count": int(res["updated_count"]),
                "unchanged_count": int(res["unchanged_count"]),
                "locked_count": int(res["locked_count"]),
                "changes": list(res["changes"]),
                **refreshed,
            }

    @_app_tool("app_rebuild_net_worth_history")
    async def app_rebuild_net_worth_history(
        start_date: str = "2020-01-01",
        fetch_market_history: StrictBool = True,
        overwrite_bootstrap: StrictBool = False,
        currency: str | None = None,
    ) -> dict[str, Any]:
        """Rebuild historical Net Worth snapshots from the Overview tab (GLOBAL market history + local SQLite)."""
        runtime.reload_live_profile_if_changed()
        req_ccy = _resolve_strict_currency(currency)
        if not isinstance(start_date, str):
            raise ValueError("start_date must be a YYYY-MM-DD string.")
        clean_start = start_date.strip()
        if not ISO_DATE_RE.match(clean_start):
            raise ValueError(f"start_date must be a valid YYYY-MM-DD date, got '{start_date}'.")
        try:
            parsed_start = date.fromisoformat(clean_start)
        except ValueError as exc:
            raise ValueError(f"start_date must be a valid YYYY-MM-DD date, got '{start_date}'.") from exc
        if parsed_start < date(1970, 1, 1):
            raise ValueError("start_date must be on or after 1970-01-01.")
        if not isinstance(fetch_market_history, bool):
            raise ValueError("fetch_market_history must be a boolean.")
        if not isinstance(overwrite_bootstrap, bool):
            raise ValueError("overwrite_bootstrap must be a boolean.")

        extra_warnings: list[str] = []
        with runtime.sync_lease(reload_profile=True) as lease:
            target_repo = lease.repo
            orch = lease.orchestrator
            if fetch_market_history and not lease.demo:
                md_inst = target_repo.get_institution("market_data_global")
                if md_inst is not None and not md_inst.get("enabled", True):
                    extra_warnings.append(
                        "market_data_global is disabled; skipped historical market price fetch and rebuilt from local cache."
                    )
                else:
                    md_connector = orch.connectors.get("market_data")
                    if not isinstance(md_connector, MarketDataConnector):
                        md_connector = MarketDataConnector()
                    try:
                        mh = await md_connector.sync_historical_prices(target_repo, start_date=clean_start)
                        extra_warnings.extend(str(w) for w in (mh.get("warnings") or []))
                    except Exception as exc:  # noqa: BLE001
                        extra_warnings.append(
                            f"Historical market data fetch failed ({type(exc).__name__}); "
                            f"rebuilt using cached local prices: {redact_secrets(str(exc))}"
                        )

            report = lease.run_if_current(
                lambda: compute_rebuild_net_worth_history(
                    target_repo,
                    start_date=clean_start,
                    overwrite_bootstrap=overwrite_bootstrap,
                )
            )
            if report is None:
                return {"status": "stale_lease", "warnings": extra_warnings}
            if extra_warnings:
                report["warnings"] = [*list(report.get("warnings") or []), *extra_warnings]
            nw = lease.run_if_current(lambda: compute_net_worth_summary(target_repo, currency=req_ccy))
            if nw is None:
                return {"status": "stale_lease", "warnings": extra_warnings}
            return {
                "status": "ok",
                "rebuild_report": report,
                "net_worth": nw,
            }

    @_app_tool("app_upsert_balance_checkpoint")
    def app_upsert_balance_checkpoint(
        account_id: str,
        as_of_date: str,
        total_local: float,
        currency: str | None = None,
        display_currency: str | None = None,
        source: str = "manual_checkpoint",
    ) -> dict[str, Any]:
        """Record a historical account balance checkpoint from the Overview tab and refresh reconstructed history."""
        with runtime.sync_lease(reload_profile=True) as lease:
            req_ccy = _resolve_strict_currency(display_currency)
            acct_id = str(account_id or "").strip()
            accounts_by_id = {str(a["id"]): a for a in lease.repo.list_accounts(active_only=True)}
            if not acct_id or acct_id not in accounts_by_id:
                raise ValueError(f"Active account '{acct_id}' not found.")
            if not isinstance(as_of_date, str):
                raise ValueError("as_of_date must be a YYYY-MM-DD string.")
            clean_date = as_of_date.strip()
            if not ISO_DATE_RE.match(clean_date):
                raise ValueError(f"as_of_date must be a valid YYYY-MM-DD date, got '{as_of_date}'.")
            try:
                date.fromisoformat(clean_date)
            except ValueError as exc:
                raise ValueError(f"as_of_date must be a valid YYYY-MM-DD date, got '{as_of_date}'.") from exc
            if isinstance(total_local, bool) or not math.isfinite(float(total_local)) or abs(float(total_local)) > 1e12:
                raise ValueError("total_local must be a finite number within ±1e12.")
            acct_ccy = str(accounts_by_id[acct_id].get("currency") or "USD").strip().upper()
            ccy = (str(currency).strip().upper() if currency else acct_ccy)
            if len(ccy) != 3 or not (ccy.isascii() and ccy.isalpha()):
                raise ValueError("currency must be a 3-letter ASCII ISO-4217 code.")
            if not isinstance(source, str) or CONTROL_CHAR_RE.search(source):
                raise ValueError("source cannot contain control characters.")
            clean_src = source.strip()[:64] or "manual_checkpoint"
            lease.repo.upsert_account_balance_history(
                {
                    "account_id": acct_id,
                    "as_of_date": clean_date,
                    "currency": ccy,
                    "total_value_local": float(total_local),
                    "source": clean_src,
                }
            )
            maybe_refresh_reconstructed_history(lease.repo)
            return {
                "status": "saved",
                "net_worth": compute_net_worth_summary(lease.repo, currency=req_ccy),
            }
