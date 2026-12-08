"""Analytics MCP tools: net worth, accounts overview, rebalancing, performance, tax-loss harvesting,
tax-plan simulation, spending, working-years accumulation and retirement drawdown.

These read-only engine wrappers moved verbatim from `main.create_server` (Phase 5.8).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import StrictInt

from ..engines.accounts import compute_accounts_overview
from ..engines.accumulation import simulate_working_years_plan as compute_working_years_plan
from ..engines.analyst import analyze_portfolio_performance as compute_portfolio_performance
from ..engines.drawdown import simulate_retirement_drawdown as compute_retirement_drawdown
from ..engines.net_worth import compute_net_worth_summary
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
from ..tool_args import parse_non_negative_float as _parse_non_negative_float
from ..tool_args import parse_optional_tax_year as _parse_optional_tax_year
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

    @mcp.tool(name="get_accounts_overview", title="Get Per-Bank & Per-Broker Accounts Overview")
    def get_accounts_overview(
        currency: str | None = None,
        group: Literal["all", "brokers", "banks", "debt"] = "all",
        institution_id: str | None = None,
        include_holdings: bool = True,
        include_zero_balance: bool = True,
        holdings_limit_per_account: StrictInt | None = 25,
    ) -> dict[str, Any]:
        """Return per-broker accounts with holdings and per-bank cash/debt accounts reconciling with Net Worth."""
        runtime.reload_live_profile_if_changed()
        if currency is not None and not isinstance(currency, str):
            raise ValueError("currency must be 'USD' or 'EUR'.")
        clean_ccy = currency.strip().upper() if isinstance(currency, str) else ""
        active_ccy = clean_ccy or (runtime.profile.base_currency or "USD").strip().upper()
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
        risk_free_rate: float = 0.04,
        custom_benchmark: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Compute deterministic TWR, XIRR, CAGR, Volatility, Sharpe, Sortino, Max Drawdown, Alpha/Beta, and X-Ray."""
        return compute_portfolio_performance(
            runtime.repo,
            timeframe=timeframe,
            benchmarks=benchmarks if benchmarks is not None else ["^GSPC", "^NDX"],
            currency=currency,
            risk_free_rate=risk_free_rate,
            custom_benchmark=custom_benchmark,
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
            retirement_age=retirement_age if retirement_age is not None else int(pa.retirement_age),
            life_expectancy=life_expectancy if life_expectancy is not None else int(pa.life_expectancy),
            annual_spend_usd=annual_spend_usd if annual_spend_usd is not None else float(pa.annual_spend_usd),
            annual_spend_eur=annual_spend_eur if annual_spend_eur is not None else float(pa.annual_spend_eur),
            strategy=strategy,
            runs=runs,
            seed=seed,
            fx_stress_pct=fx_stress_pct,
        )
