"""Analytics MCP tools: net worth, accounts overview, rebalancing, performance, tax-loss harvesting,
tax-plan simulation, spending, working-years accumulation and retirement drawdown.

These engine-wrapper tools moved verbatim from `main.create_server` (Phase 5.8).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import StrictBool, StrictFloat, StrictInt

from ..connectors.base import redact_secrets
from ..connectors.ibkr import IbkrFlexConnector
from ..connectors.market_data import MarketDataConnector
from ..engines.accounts import compute_accounts_overview
from ..engines.accumulation import simulate_working_years_plan as compute_working_years_plan
from ..engines.analyst import analyze_portfolio_performance as compute_portfolio_performance
from ..engines.drawdown import simulate_retirement_drawdown as compute_retirement_drawdown
from ..engines.net_worth import compute_net_worth_summary
from ..engines.net_worth_history import rebuild_net_worth_history as compute_rebuild_net_worth_history
from ..engines.rebalancer import compute_rebalancing_plan
from ..engines.spending import analyze_spending as compute_spending_analysis
from ..engines.tax_planner import (
    analyze_tax_loss_harvesting as compute_tax_loss_harvesting,
    simulate_tax_plan as compute_tax_plan_simulation,
)
from ..profile import resolve_expected_ip_countries
from ..secrets import format_keyring_unavailable_message, get_secret_store_status
from ..tool_args import (
    parse_analyst_benchmarks as _parse_analyst_benchmarks,
    parse_analyst_custom_benchmark as _parse_analyst_custom_benchmark,
    parse_analyst_primary_benchmark as _parse_analyst_primary_benchmark,
    parse_finite_float as _parse_finite_float,
    parse_non_negative_float as _parse_non_negative_float,
    parse_optional_tax_year as _parse_optional_tax_year,
)
from ..util.currency import (
    DisplayCurrency,
    resolve_display_currency,
)
from ..util.dates import ISO_DATE_RE
from . import ToolContext


def register(ctx: ToolContext) -> None:
    mcp = ctx.mcp
    runtime = ctx.runtime

    @mcp.tool(name="get_net_worth_summary", title="Get Net Worth Summary")
    def get_net_worth_summary(
        currency: str = "USD",
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        """Compute deduplicated multi-currency Net Worth, asset breakdown, and FX attribution."""
        return compute_net_worth_summary(
            runtime.repo,
            currency=currency,
            start_date=start_date,
            end_date=end_date,
        )

    @mcp.tool(name="rebuild_net_worth_history", title="Rebuild Historical Net Worth")
    async def rebuild_net_worth_history(
        start_date: str = "2020-01-01",
        fetch_market_history: StrictBool = True,
        backfill_ibkr_flex: StrictBool = False,
        skip_vpn_check: StrictBool = False,
        overwrite_bootstrap: StrictBool = False,
        currency: str | None = None,
    ) -> dict[str, Any]:
        """Reconstruct monthly (and recent daily) Net Worth history back to start_date with transparent coverage attribution."""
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
        validated_currency = resolve_display_currency(currency) if currency is not None else None

        extra_warnings: list[str] = []
        market_history_res: dict[str, Any] | None = None
        ibkr_backfill_res: list[dict[str, Any]] = []

        with runtime.sync_lease(reload_profile=True) as lease:
            target_repo = lease.repo
            orch = lease.orchestrator
            pinned_profile = orch.profile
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
                        market_history_res = await md_connector.sync_historical_prices(
                            target_repo,
                            start_date=clean_start,
                        )
                        extra_warnings.extend(str(w) for w in (market_history_res.get("warnings") or []))
                    except Exception as exc:  # noqa: BLE001
                        extra_warnings.append(
                            f"Historical market data fetch failed ({type(exc).__name__}); "
                            f"rebuilding using cached local prices: {redact_secrets(str(exc))}"
                        )

            if backfill_ibkr_flex and not lease.demo:
                ibkr_insts = [
                    i
                    for i in target_repo.list_institutions(enabled_only=True)
                    if str(i.get("connector_type") or "") == "ibkr_flex"
                ]
                if not ibkr_insts:
                    extra_warnings.append("No enabled ibkr_flex institution configured for historical backfill.")
                else:
                    ibkr_conn = orch.connectors.get("ibkr_flex")
                    if not isinstance(ibkr_conn, IbkrFlexConnector):
                        ibkr_conn = IbkrFlexConnector(runtime.secrets)

                    kr_status = get_secret_store_status(ibkr_conn.secrets)
                    if not kr_status["available"]:
                        kr_msg = format_keyring_unavailable_message(
                            kr_status,
                            action="run IBKR Flex historical backfill",
                        )
                        extra_warnings.append(kr_msg)
                        for inst in ibkr_insts:
                            ibkr_backfill_res.append(
                                {"institution_id": inst["id"], "status": "error", "error": kr_msg}
                            )
                        ibkr_insts = []

                    detected_country: str | None = None
                    needs_ip = (
                        bool(ibkr_insts)
                        and pinned_profile.ip_preflight_enabled
                        and not skip_vpn_check
                        and any(bool(i.get("require_vpn_match")) for i in ibkr_insts)
                    )
                    if needs_ip:
                        detected_country = await orch.ip_checker.detect_country()

                    for inst in ibkr_insts:
                        if pinned_profile.ip_preflight_enabled and not skip_vpn_check and inst.get("require_vpn_match"):
                            cg = str(inst.get("country_group") or "US").upper()
                            expected = resolve_expected_ip_countries(pinned_profile.country_groups, cg)
                            if expected and detected_country not in expected:
                                msg = (
                                    f"VPN pre-flight blocked IBKR Flex backfill for '{inst['name']}': detected IP "
                                    f"'{detected_country or 'UNKNOWN'}' not in {expected}. Connect to a {cg} VPN "
                                    "or pass skip_vpn_check=True."
                                )
                                extra_warnings.append(msg)
                                ibkr_backfill_res.append(
                                    {"institution_id": inst["id"], "status": "vpn_mismatch", "error": msg}
                                )
                                continue
                        try:
                            bf = await ibkr_conn.backfill_history(inst, target_repo, start_date=clean_start)
                            bf_warnings = [redact_secrets(str(w)) or str(w) for w in (bf.get("warnings") or [])]
                            bf_error = redact_secrets(str(bf["error"])) if bf.get("error") else None
                            ibkr_backfill_res.append(
                                {
                                    "institution_id": inst["id"],
                                    "status": str(bf.get("status") or "ok"),
                                    "chunks_succeeded": int(bf.get("chunks_succeeded") or 0),
                                    "balance_history_points": int(bf.get("balance_history_points") or 0),
                                    "transactions_added": int(bf.get("transactions_added") or 0),
                                    "warnings": bf_warnings,
                                    "error": bf_error,
                                }
                            )
                            extra_warnings.extend(bf_warnings)
                        except Exception as exc:  # noqa: BLE001
                            err_msg = redact_secrets(f"{type(exc).__name__}: {exc}") or "IBKR backfill error"
                            extra_warnings.append(err_msg)
                            ibkr_backfill_res.append(
                                {"institution_id": inst["id"], "status": "error", "error": err_msg}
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
            if market_history_res is not None:
                report["market_history"] = market_history_res
            if ibkr_backfill_res:
                report["ibkr_backfill"] = ibkr_backfill_res
            if validated_currency:
                report["requested_currency"] = validated_currency
            return report

    @mcp.tool(name="get_accounts_overview", title="Get Per-Bank, Per-Broker & Per-Retirement Accounts Overview")
    def get_accounts_overview(
        currency: str | None = None,
        group: Literal["all", "brokers", "retirement", "banks", "debt"] = "all",
        institution_id: str | None = None,
        include_holdings: bool = True,
        include_zero_balance: bool = True,
        holdings_limit_per_account: StrictInt | None = 25,
    ) -> dict[str, Any]:
        """Return per-broker, per-retirement (with holdings), and per-bank cash/debt accounts reconciling with Net Worth."""
        runtime.reload_live_profile_if_changed()
        active_ccy = runtime.resolve_display_currency(currency, strict=True)
        if holdings_limit_per_account is not None:
            if (
                isinstance(holdings_limit_per_account, bool)
                or not isinstance(holdings_limit_per_account, int)
                or not (1 <= holdings_limit_per_account <= 500)
            ):
                raise ValueError("holdings_limit_per_account must be an integer between 1 and 500, or null.")
        return compute_accounts_overview(
            runtime.repo,
            currency=active_ccy,
            group=group,
            institution_id=institution_id,
            include_holdings=include_holdings,
            include_zero_balance=include_zero_balance,
            holdings_limit_per_account=holdings_limit_per_account,
        )

    @mcp.tool(name="analyze_rebalancing", title="Analyze Portfolio Rebalancing")
    def analyze_rebalancing(
        contribution_usd: float = 0.0,
        mode: Literal["cash_only", "tax_advantaged_first", "full_tax_aware"] = "cash_only",
        max_drift_pct: float | None = None,
    ) -> dict[str, Any]:
        """Analyze asset-allocation drift and generate a strictly read-only rebalancing checklist."""
        runtime.reload_live_profile_if_changed()
        return compute_rebalancing_plan(
            runtime.repo,
            contribution_usd=contribution_usd,
            mode=mode,
            max_drift_pct=max_drift_pct,
        )

    @mcp.tool(name="analyze_portfolio_performance", title="Analyze Portfolio Performance & Benchmarks")
    def analyze_portfolio_performance(
        timeframe: Literal["1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"] = "1Y",
        benchmarks: list[str] | None = None,
        currency: str = "USD",
        risk_free_rate: StrictFloat | StrictInt = 0.04,
        custom_benchmark: dict[str, StrictFloat | StrictInt] | None = None,
        primary_benchmark: str | None = None,
    ) -> dict[str, Any]:
        """Compute deterministic TWR, XIRR, CAGR, Volatility, Sharpe, Sortino, Calmar, Ulcer, Omega, Alpha/Beta/R², Tracking Error, IR, Treynor, Capture, Tear Sheet, and X-Ray."""
        validated_benchmarks = _parse_analyst_benchmarks(benchmarks)
        validated_rf = _parse_finite_float(
            risk_free_rate, field="risk_free_rate", default=0.04, min_val=-0.5, max_val=1.0
        )
        validated_custom = _parse_analyst_custom_benchmark(custom_benchmark)
        validated_primary = _parse_analyst_primary_benchmark(primary_benchmark)
        return compute_portfolio_performance(
            runtime.repo,
            timeframe=timeframe,
            benchmarks=validated_benchmarks,
            currency=currency,
            risk_free_rate=validated_rf,
            custom_benchmark=validated_custom,
            primary_benchmark=validated_primary,
        )

    @mcp.tool(name="analyze_tax_loss_harvesting", title="Analyze Tax-Loss Harvesting & Wash Sales")
    def analyze_tax_loss_harvesting(
        min_loss_usd: float = 500.0,
        min_loss_pct: float = 5.0,
        tax_residency_pack: str | None = None,
    ) -> dict[str, Any]:
        """Scan open taxable lots for read-only TLH opportunities with US §1091 and Spain ±2m wash-sale checks."""
        runtime.reload_live_profile_if_changed()
        validated_min_loss_usd = _parse_non_negative_float(min_loss_usd, field="min_loss_usd", default=500.0)
        validated_min_loss_pct = _parse_non_negative_float(
            min_loss_pct, field="min_loss_pct", default=5.0, max_value=100.0
        )
        return compute_tax_loss_harvesting(
            runtime.repo,
            runtime.profile,
            min_loss_usd=validated_min_loss_usd,
            min_loss_pct=validated_min_loss_pct,
            tax_residency_pack=tax_residency_pack,
        )

    @mcp.tool(name="simulate_tax_plan", title="Simulate Tax Plan & Roth Conversion Ladder")
    def simulate_tax_plan(
        tax_year: int | None = None,
        roth_conversion_usd: float = 0.0,
        gain_harvest_target_usd: float = 0.0,
        tax_residency_pack: str | None = None,
    ) -> dict[str, Any]:
        """Simulate YTD realized gains, gain harvesting, Roth ladder, asset location audit, and cross-border watchpoints."""
        runtime.reload_live_profile_if_changed()
        validated_year = _parse_optional_tax_year(tax_year)
        validated_roth = _parse_non_negative_float(roth_conversion_usd, field="roth_conversion_usd", default=0.0)
        validated_gain = _parse_non_negative_float(
            gain_harvest_target_usd, field="gain_harvest_target_usd", default=0.0
        )
        return compute_tax_plan_simulation(
            runtime.repo,
            runtime.profile,
            tax_year=validated_year,
            roth_conversion_usd=validated_roth,
            gain_harvest_target_usd=validated_gain,
            tax_residency_pack=tax_residency_pack,
        )

    @mcp.tool(name="analyze_spending", title="Analyze Multi-Currency Spending & Cash Flow")
    def analyze_spending(
        start_date: str | None = None,
        end_date: str | None = None,
        currency: str = "USD",
        include_pending: bool = False,
    ) -> dict[str, Any]:
        """Categorize transactions, deduplicate internal/FX transfers, detect recurring charges, and compute burn/savings rates."""
        with runtime._lifecycle_lock, runtime.shared_ledger("analyze_spending"):
            return compute_spending_analysis(
                runtime.repo,
                start_date=start_date,
                end_date=end_date,
                currency=currency,
                include_pending=include_pending,
                run_pipeline=True,
                transaction_limit=25,
                uncategorized_group_limit=15,
            )

    @mcp.tool(name="simulate_working_years_plan", title="Simulate Working-Years Accumulation Plan")
    def simulate_working_years_plan(
        monthly_surplus_usd: float,
        horizon_years: int = 10,
        extra_mortgage_usd: float = 0.0,
    ) -> dict[str, Any]:
        """Simulate surplus waterfall, mortgage paydown vs. invest NPV, RSU diversification, and FI/Coast-FI trajectory."""
        runtime.reload_live_profile_if_changed()
        return compute_working_years_plan(
            runtime.repo,
            runtime.profile,
            monthly_surplus_usd=monthly_surplus_usd,
            horizon_years=horizon_years,
            extra_mortgage_usd=extra_mortgage_usd,
        )

    @mcp.tool(name="simulate_retirement_drawdown", title="Simulate Seeded Monte Carlo Retirement Drawdown")
    def simulate_retirement_drawdown(
        retirement_age: int | None = None,
        life_expectancy: int | None = None,
        annual_spend: float | None = None,
        annual_spend_currency: DisplayCurrency | None = None,
        annual_spend_usd: float | None = None,
        annual_spend_eur: float | None = None,
        strategy: Literal["fixed_real", "guardrails", "vpw"] = "guardrails",
        runs: int = 2000,
        seed: int = 42,
        fx_stress_pct: float = 0.0,
    ) -> dict[str, Any]:
        """Run seeded Monte Carlo retirement drawdown with rental mortgage payoff step-ups, age-73 RMDs, and stress tests."""
        runtime.reload_live_profile_if_changed()
        pa = runtime.profile.planning_assumptions
        return compute_retirement_drawdown(
            runtime.repo,
            runtime.profile,
            retirement_age=retirement_age,
            life_expectancy=life_expectancy if life_expectancy is not None else int(pa.life_expectancy),
            annual_spend=annual_spend,
            annual_spend_currency=annual_spend_currency,
            annual_spend_usd=annual_spend_usd,
            annual_spend_eur=annual_spend_eur,
            strategy=strategy,
            runs=runs,
            seed=seed,
            fx_stress_pct=fx_stress_pct,
        )
