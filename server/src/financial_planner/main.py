"""Financial Planner FastMCP Server (strictly read-only).

Serves deterministic financial planning tools, read-only sync orchestration,
and the single-file interactive Antigravity MCP App dashboard at
`ui://financial-planner/dashboard.html`.

Demo Mode Isolation:
  Switching to Demo Mode (`--demo` or `load_demo_data`) uses an isolated
  `demo_ledger.db` and in-memory `demo_profile` — it NEVER wipes or mutates
  the user's live `ledger.db` or `profile.yaml`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from .connectors.base import BaseConnector, IpCountryChecker, SyncOrchestrator, validate_secure_endpoint_url
from .connectors.enable_banking import EnableBankingConnector
from .connectors.gdrive_statements import (
    commit_reviewed_statement,
    ingest_document_manifest,
    resolve_confined_path,
)
from .connectors.ibkr import IbkrFlexConnector, IbkrMcpConnector
from .connectors.market_data import MarketDataConnector
from .connectors.robinhood import RobinhoodMcpConnector
from .connectors.schwab import SchwabApiConnector, SchwabMcpConnector
from .connectors.sheets_bootstrap import import_net_worth_totals_json, import_tmoap_holdings_json
from .connectors.simplefin import SimpleFinConnector
from .connectors.teller import TellerConnector
from .db.repository import LedgerRepository
from .demo_seed import ensure_demo_profile_defaults, is_demo_seed_current, seed_demo_data
from .engines.accumulation import simulate_working_years_plan as compute_working_years_plan
from .engines.analyst import analyze_portfolio_performance as compute_portfolio_performance
from .engines.drawdown import simulate_retirement_drawdown as compute_retirement_drawdown
from .engines.net_worth import compute_net_worth_summary
from .engines.real_estate import get_real_estate_summary as compute_real_estate_summary
from .engines.rebalancer import compute_rebalancing_plan
from .engines.spending import analyze_spending as compute_spending_analysis
from .engines.tax_planner import (
    analyze_tax_loss_harvesting as compute_tax_loss_harvesting,
    simulate_tax_plan as compute_tax_plan_simulation,
)
from .profile import (
    AllocationTargetConfig,
    GDriveFolderConfig,
    PlanningAssumptions,
    UserProfile,
    ensure_private_dir,
    load_profile,
    parse_gdrive_folder_id,
    save_profile,
)
from .secrets import KeyringSecretStore, SecretStore

APP_URI = "ui://financial-planner/dashboard.html"
UI_DIST_HTML = Path(__file__).with_name("ui_dist") / "dashboard.html"

ALLOWED_CONNECTOR_TYPES = {
    "ibkr_flex",
    "ibkr_mcp",
    "schwab_api",
    "schwab_mcp",
    "robinhood_mcp",
    "enable_banking",
    "simplefin",
    "teller",
    "gdrive_folder",
    "browser_fallback",
    "sheets_bootstrap",
    "market_data",
    "manual",
}

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")

DASHBOARD_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Financial Planner"},
            {"type": "global", "title": "Financial Planner"},
        ]
    },
}

APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}

FALLBACK_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Financial Planner</title></head>
<body style="font-family:system-ui,sans-serif;padding:24px;">
  <h2>Financial Planner UI Not Built Yet</h2>
  <p>Run <code>cd ui &amp;&amp; npm install &amp;&amp; npm run build</code> to generate the single-file MCP App bundle.</p>
</body>
</html>
"""


def default_data_dir() -> Path:
    env_dir = (os.environ.get("FINANCIAL_PLANNER_DATA_DIR") or os.environ.get("PLUGIN_DATA") or "").strip()
    if env_dir:
        return Path(env_dir)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "financial-planner"
    return Path.home() / ".local" / "share" / "financial-planner"


def resolve_data_dir_arg(raw: str | Path | None) -> Path:
    """Resolve `--data-dir` safely, falling back to `default_data_dir()` if blank or inside the plugin repo.

    Guards against host environments where `${PLUGIN_DATA}` expands to `""`, unexpanded
    `"${PLUGIN_DATA}"`, or `"."` (which resolves to `plugin_root/server` via `uv --directory`).
    """
    if raw is None:
        return default_data_dir()
    cleaned = str(raw).strip()
    if cleaned in {"", ".", "./", ".\\", "${PLUGIN_DATA}", "$PLUGIN_DATA"}:
        return default_data_dir()
    candidate = Path(cleaned).resolve()
    plugin_root = Path(__file__).resolve().parents[3]
    if candidate == plugin_root or candidate.is_relative_to(plugin_root):
        return default_data_dir()
    return candidate


def _validate_portal_url(url: str | None) -> str | None:
    if not url:
        return None
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("portal_url must be a valid http:// or https:// URL")
    return cleaned


def _parse_non_negative_float(
    raw: Any,
    *,
    field: str,
    default: float,
    max_value: float | None = None,
) -> float:
    if raw is None:
        val = default
    else:
        if isinstance(raw, bool):
            raise ValueError(f"{field} must be a finite number, not a boolean.")
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be a valid number.") from exc
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"{field} must be a finite number >= 0.")
    if max_value is not None and val > max_value:
        raise ValueError(f"{field} must be <= {max_value}.")
    return val


def _parse_optional_tax_year(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("tax_year must be an integer between 1900 and 2100.")
    if isinstance(raw, str) and not raw.strip():
        return None
    if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
        raise ValueError("tax_year must be an integer between 1900 and 2100.")
    try:
        year = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("tax_year must be an integer between 1900 and 2100.") from exc
    if year < 1900 or year > 2100:
        raise ValueError("tax_year must be between 1900 and 2100.")
    return year


def _parse_finite_float(
    raw: Any,
    *,
    field: str,
    default: float,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    if raw is None:
        val = default
    else:
        if isinstance(raw, bool):
            raise ValueError(f"{field} must be a finite number, not a boolean.")
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be a valid number.") from exc
    if not math.isfinite(val):
        raise ValueError(f"{field} must be a finite number.")
    if min_val is not None and val < min_val:
        raise ValueError(f"{field} must be >= {min_val}.")
    if max_val is not None and val > max_val:
        raise ValueError(f"{field} must be <= {max_val}.")
    return val


def _parse_int_range(
    raw: Any,
    *,
    field: str,
    default: int,
    min_val: int,
    max_val: int,
) -> int:
    if raw is None:
        val = default
    else:
        if isinstance(raw, bool):
            raise ValueError(f"{field} must be an integer between {min_val} and {max_val}.")
        if isinstance(raw, str) and not raw.strip():
            val = default
        else:
            if isinstance(raw, float) and (not math.isfinite(raw) or not raw.is_integer()):
                raise ValueError(f"{field} must be an integer between {min_val} and {max_val}.")
            try:
                val = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{field} must be an integer between {min_val} and {max_val}.") from exc
    if val < min_val or val > max_val:
        raise ValueError(f"{field} must be between {min_val} and {max_val}.")
    return val


class AppRuntime:
    """Holds live + isolated demo SQLite repos, profile, and OS Keyring secret store."""

    def __init__(
        self,
        *,
        data_dir: Path,
        demo: bool = False,
        secret_store: SecretStore | None = None,
        ip_checker: IpCountryChecker | None = None,
        connector_overrides: list[BaseConnector] | None = None,
    ) -> None:
        self.data_dir = ensure_private_dir(Path(data_dir))
        self.imports_dir = ensure_private_dir(self.data_dir / "imports")
        self.secrets: SecretStore = secret_store or KeyringSecretStore()
        self._ip_checker = ip_checker
        self._connector_overrides = list(connector_overrides or [])

        # Live storage (never wiped by demo mode!)
        self.live_repo = LedgerRepository(self.data_dir / "ledger.db")
        self.live_profile: UserProfile = load_profile(self.data_dir)
        if not self.live_repo.list_allocation_targets() and self.live_profile.allocation_targets:
            self.live_repo.replace_allocation_targets([t.model_dump() for t in self.live_profile.allocation_targets])

        # Isolated demo storage (created lazily when demo mode is entered)
        self._demo_repo: LedgerRepository | None = None
        self._demo_profile: UserProfile | None = None
        self.demo = False

        self.ensure_default_global_sources(self.live_repo)

        if demo:
            self.activate_demo_mode(reset=False)

    @property
    def repo(self) -> LedgerRepository:
        if self.demo and self._demo_repo is not None:
            return self._demo_repo
        return self.live_repo

    @property
    def profile(self) -> UserProfile:
        if self.demo and self._demo_profile is not None:
            return self._demo_profile
        return self.live_profile

    @property
    def orchestrator(self) -> SyncOrchestrator:
        orch = SyncOrchestrator(
            self.repo,
            self.profile,
            ip_checker=self._ip_checker,
        )
        orch.register(MarketDataConnector())
        orch.register(IbkrFlexConnector(self.secrets))
        orch.register(IbkrMcpConnector(self.secrets))
        orch.register(RobinhoodMcpConnector(self.secrets))
        orch.register(SchwabApiConnector(self.secrets))
        orch.register(SchwabMcpConnector(self.secrets))
        orch.register(EnableBankingConnector(self.secrets))
        orch.register(SimpleFinConnector(self.secrets))
        orch.register(TellerConnector(self.secrets))
        for custom_conn in self._connector_overrides:
            orch.register(custom_conn)
        return orch

    def activate_demo_mode(self, *, reset: bool = True) -> dict[str, int]:
        """Switch active view to isolated `demo_ledger.db` without touching live data."""
        demo_repo = self._demo_repo or LedgerRepository(self.data_dir / "demo_ledger.db")
        created_profile = self._demo_profile is None
        with demo_repo.immediate_transaction():
            needs_seed = reset or not is_demo_seed_current(demo_repo)
            demo_profile = UserProfile() if (created_profile or needs_seed) else self._demo_profile
            assert demo_profile is not None
            if needs_seed:
                counts = seed_demo_data(demo_repo, demo_profile)
                self.ensure_default_global_sources(demo_repo)
            else:
                if created_profile:
                    ensure_demo_profile_defaults(demo_profile)
                self.ensure_default_global_sources(demo_repo)
                counts = {"institutions": len(demo_repo.list_institutions())}
        self._demo_repo = demo_repo
        self._demo_profile = demo_profile
        self.demo = True
        return counts

    def activate_live_mode(self) -> None:
        """Switch active view back to the user's private live `ledger.db`."""
        self.demo = False

    def save_active_profile(self) -> None:
        """Persist live profile.yaml (demo profile remains strictly in-memory)."""
        if not self.demo:
            save_profile(self.data_dir, self.live_profile)

    def ensure_default_global_sources(self, target_repo: LedgerRepository | None = None) -> None:
        r = target_repo or self.repo
        existing_ids = {i["id"] for i in r.list_institutions(enabled_only=False)}
        if "market_data_global" not in existing_ids:
            r.upsert_institution(
                {
                    "id": "market_data_global",
                    "name": "Daily Market Prices, FX & Benchmarks",
                    "connector_type": "market_data",
                    "country_group": "GLOBAL",
                    "require_vpn_match": False,
                    "sync_cadence_hours": 24,
                }
            )


def _load_dashboard_html() -> str:
    override = os.environ.get("FINANCIAL_PLANNER_UI_HTML")
    if override and Path(override).is_file():
        return Path(override).read_text(encoding="utf-8")
    if UI_DIST_HTML.is_file():
        return UI_DIST_HTML.read_text(encoding="utf-8")
    return FALLBACK_HTML


SPENDING_WINDOW_DAYS: dict[str, int | None] = {
    "30D": 30,
    "90D": 90,
    "6M": 183,
    "12M": 365,
    "ALL": None,
}


def _resolve_spending_window(
    window: str | None = None,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[str | None, str | None]:
    """Translate UI spending window ('30D','90D','6M','12M','ALL') or explicit ISO dates."""
    s_clean = str(start_date).strip() if isinstance(start_date, str) and start_date.strip() else None
    e_clean = str(end_date).strip() if isinstance(end_date, str) and end_date.strip() else None
    if s_clean is not None or e_clean is not None:
        return s_clean, e_clean
    win = str(window or "90D").strip().upper()
    if win not in SPENDING_WINDOW_DAYS:
        raise ValueError(
            f"Unsupported spending window '{win}'. Expected one of {list(SPENDING_WINDOW_DAYS.keys())}."
        )
    days = SPENDING_WINDOW_DAYS[win]
    if days is None:
        return None, None
    today = date.today()
    return (today - timedelta(days=days)).isoformat(), today.isoformat()


def _credentials_present(inst: dict[str, Any], secrets: SecretStore) -> bool:
    connector_type = str(inst["connector_type"])
    inst_id = str(inst["id"])
    cfg = inst.get("config") or {}
    if connector_type in {"market_data", "sheets_bootstrap", "manual", "browser_fallback"}:
        return True
    if connector_type == "simplefin":
        return secrets.has_secret(inst_id, "access_url") or secrets.has_secret(inst_id, "setup_token")
    key_map: dict[str, tuple[str, str]] = {
        "ibkr_flex": (inst_id, "token"),
        "ibkr_mcp": (inst_id, "oauth_token_json"),
        "robinhood_mcp": (inst_id, "oauth_token_json"),
        "schwab_api": (inst_id, "oauth_token_json"),
        "schwab_mcp": (inst_id, "oauth_token_json"),
        "enable_banking": (inst_id, "private_key_pem"),
        "teller": (inst_id, "access_token"),
        "gdrive_folder": ("gdrive_oauth", "token_json"),
    }
    pair = key_map.get(connector_type)
    if not pair or not secrets.has_secret(pair[0], pair[1]):
        return False
    if connector_type == "ibkr_flex":
        return bool(str(cfg.get("query_id") or "").strip())
    if connector_type == "schwab_mcp":
        return bool(str(cfg.get("mcp_url") or "").strip())
    if connector_type == "enable_banking":
        has_app_id = bool(str(cfg.get("application_id") or cfg.get("app_id") or "").strip()) or secrets.has_secret(
            inst_id, "app_id"
        )
        has_session = bool(str(cfg.get("session_id") or "").strip()) or secrets.has_secret(inst_id, "session_id")
        return has_app_id and has_session
    if connector_type == "teller":
        return secrets.has_secret(inst_id, "cert_pem") and secrets.has_secret(inst_id, "key_pem")
    return True


def create_server(
    *,
    data_dir: Path | None = None,
    demo: bool = False,
    secret_store: SecretStore | None = None,
    ip_checker: IpCountryChecker | None = None,
    connector_overrides: list[BaseConnector] | None = None,
) -> tuple[FastMCP, AppRuntime]:
    """Build and configure the FastMCP server and runtime state."""
    runtime = AppRuntime(
        data_dir=resolve_data_dir_arg(data_dir),
        demo=demo,
        secret_store=secret_store,
        ip_checker=ip_checker,
        connector_overrides=connector_overrides,
    )

    mcp = FastMCP("financial-planner")

    # ── UI Resource ───────────────────────────────────────────────────────

    @mcp.resource(
        APP_URI,
        name="Financial Planner Dashboard",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def dashboard_html() -> str:
        return _load_dashboard_html()

    # ── Helpers ───────────────────────────────────────────────────────────

    def _build_connections_payload(country: str | None = None) -> dict[str, Any]:
        institutions = runtime.repo.list_institutions(country_group=country)
        enriched = []
        for inst in institutions:
            enriched.append(
                {
                    **inst,
                    "is_fresh_24h": runtime.repo.is_institution_fresh(inst),
                    "has_credentials": _credentials_present(inst, runtime.secrets),
                }
            )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for inst in enriched:
            grouped.setdefault(inst["country_group"], []).append(inst)

        return {
            "data_mode": "demo" if runtime.demo else "live",
            "imports_dir": str(runtime.imports_dir),
            "ip_preflight_enabled": runtime.profile.ip_preflight_enabled,
            "country_groups": {k: v.model_dump() for k, v in runtime.profile.country_groups.items()},
            "institutions": enriched,
            "institutions_by_country": grouped,
            "gdrive_folders": [f.model_dump() for f in runtime.profile.gdrive_folders],
            "gdrive_standalone_oauth_configured": runtime.secrets.has_secret("gdrive_oauth", "token_json"),
            "recent_documents": runtime.repo.list_ingested_documents(limit=25, include_preview=False),
            "recent_sync_runs": runtime.repo.list_recent_sync_runs(limit=10),
        }

    # ── Model + App Tools (Phase 1) ───────────────────────────────────────

    @mcp.tool(name="open_financial_dashboard", title="Financial Planner", meta=DASHBOARD_META)
    def open_financial_dashboard(
        tab: str = "overview",
        currency: str | None = None,
    ) -> ToolResult:
        """Open or update the interactive Financial Planner side-pane / sidebar dashboard.

        All arguments are optional so Antigravity entrypoint launches work with `{}`.
        Returns a concise text summary for the LLM (`content`) and structured data for the UI.
        """
        active_ccy = (currency or runtime.profile.base_currency or "USD").upper()
        nw = compute_net_worth_summary(runtime.repo, currency=active_ccy)
        rebal = compute_rebalancing_plan(runtime.repo, contribution_usd=0.0, mode="cash_only")
        conns = _build_connections_payload()
        structured: dict[str, Any] = {
            "active_tab": tab,
            "currency": active_ccy,
            "data_mode": "demo" if runtime.demo else "live",
            "net_worth": nw,
            "rebalancing": rebal,
            "connections": conns,
        }
        if tab == "analyst":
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
            structured["spending"] = compute_spending_analysis(
                runtime.repo,
                start_date=s_start,
                end_date=s_end,
                currency=active_ccy,
                include_pending=False,
                run_pipeline=True,
                transaction_limit=100,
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
                retirement_age=int(pa.retirement_age),
                life_expectancy=int(pa.life_expectancy),
                annual_spend_usd=float(pa.annual_spend_usd),
                annual_spend_eur=float(pa.annual_spend_eur),
                strategy=pa.withdrawal_strategy,
                runs=2000,
                seed=42,
                fx_stress_pct=0.0,
            )
        totals = nw["totals"]
        summary_text = (
            f"Financial Planner ({structured['data_mode']} mode) opened on tab '{tab}' in {active_ccy}. "
            f"Net Worth: ${totals['total_usd']:,.0f} / €{totals['total_eur']:,.0f} "
            f"(FX EUR/USD {nw['fx_usd_per_eur']:.4f}); "
            f"Drift alerts: {len(rebal['drift_alerts'])}; "
            f"Linked institutions: {len(conns['institutions'])}, Drive folders: {len(conns['gdrive_folders'])}."
        )
        return ToolResult(
            content=[TextContent(type="text", text=summary_text)],
            structured_content=structured,
        )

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

    @mcp.tool(name="analyze_rebalancing", title="Analyze Portfolio Rebalancing")
    def analyze_rebalancing(
        contribution_usd: float = 0.0,
        mode: Literal["cash_only", "tax_advantaged_first", "full_tax_aware"] = "cash_only",
        max_drift_pct: float | None = None,
    ) -> dict[str, Any]:
        """Analyze asset-allocation drift and generate a strictly read-only rebalancing checklist."""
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
        )

    @mcp.tool(name="get_real_estate_summary", title="Get Real Estate & Mortgage Analytics")
    def get_real_estate_summary(
        property_id: str | None = None,
        currency: str = "USD",
    ) -> dict[str, Any]:
        """Analyze Primary Residence equity/payoff (excluded from rental NOI) and Managed/Self-Managed rental metrics."""
        return compute_real_estate_summary(
            runtime.repo,
            property_id=property_id,
            currency=currency,
        )

    @mcp.tool(name="simulate_working_years_plan", title="Simulate Working-Years Accumulation Plan")
    def simulate_working_years_plan(
        monthly_surplus_usd: float,
        horizon_years: int = 10,
        extra_mortgage_usd: float = 0.0,
    ) -> dict[str, Any]:
        """Simulate surplus waterfall, mortgage paydown vs. invest NPV, RSU diversification, and FI/Coast-FI trajectory."""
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

    @mcp.tool(name="get_connections_status", title="Get Financial Connections Status")
    def get_connections_status(country: str | None = None) -> dict[str, Any]:
        """List configured financial institutions, linked Google Drive folders, freshness, and consent status."""
        return _build_connections_payload(country=country)

    @mcp.tool(name="sync_sources", title="Sync Financial Sources (On-Demand)")
    async def sync_sources(
        country: str | None = None,
        institution_ids: list[str] | None = None,
        force: bool = False,
        skip_vpn_check: bool = False,
    ) -> dict[str, Any]:
        """Run VPN-safe, daily-cached read-only sync for a country group or specific institutions."""
        result = await runtime.orchestrator.run_sync(
            country=country,
            institution_ids=institution_ids,
            force=force,
            skip_vpn_check=skip_vpn_check,
        )
        if any(r["status"] == "ok" for r in result.get("results", [])):
            compute_net_worth_summary(runtime.repo, persist_snapshot=True)
        return result

    @mcp.tool(name="import_sheets_bootstrap", title="Import Google Sheets Bootstrap (Read-Only)")
    def import_sheets_bootstrap(
        net_worth_json_path: str | None = None,
        tmoap_json_path: str | None = None,
        rebalancing_json_path: str | None = None,
        dedup_tickers: list[str] | None = None,
    ) -> dict[str, Any]:
        """One-time strictly read-only migration from exported `gsheets readonly` JSON inside `${PLUGIN_DATA}/imports/`."""
        if not net_worth_json_path and not tmoap_json_path:
            raise ValueError("Provide at least one of net_worth_json_path or tmoap_json_path")
        summary: dict[str, Any] = {"status": "ok", "read_only": True}
        if net_worth_json_path:
            summary["net_worth"] = import_net_worth_totals_json(
                runtime.repo,
                Path(net_worth_json_path),
                allowed_root=runtime.imports_dir,
            )
        if tmoap_json_path:
            summary["portfolio"] = import_tmoap_holdings_json(
                runtime.repo,
                Path(tmoap_json_path),
                rebalancing_json_path=Path(rebalancing_json_path) if rebalancing_json_path else None,
                dedup_tickers=set(dedup_tickers or []),
                allowed_root=runtime.imports_dir,
            )
        compute_net_worth_summary(runtime.repo, persist_snapshot=True)
        return summary

    @mcp.tool(name="ingest_documents", title="Ingest Financial Statements")
    def ingest_documents(
        source: Literal["gdrive", "local_import", "browser_download"] = "gdrive",
        manifest: list[dict[str, Any]] | None = None,
        folder_path: str | None = None,
    ) -> dict[str, Any]:
        """Deduplicate and parse downloaded PDF/CSV/OFX statements strictly within `${PLUGIN_DATA}/imports/`."""
        items = list(manifest or [])
        if folder_path:
            confined_dir = resolve_confined_path(folder_path, runtime.imports_dir)
            if confined_dir.is_dir():
                for child in sorted(confined_dir.rglob("*")):
                    if child.is_file() and child.suffix.lower() in {".pdf", ".csv", ".ofx", ".qfx", ".xlsx"}:
                        items.append({"local_path": str(child), "filename": child.name})
        result = ingest_document_manifest(
            runtime.repo,
            source=source,
            manifest=items,
            allowed_root=runtime.imports_dir,
        )
        if result["parsed"] > 0:
            compute_net_worth_summary(runtime.repo, persist_snapshot=True)
        return result

    @mcp.tool(name="record_parsed_statement", title="Commit Verified Statement Data")
    def record_parsed_statement(
        document_id: int,
        record_type: Literal["property_cashflow", "mortgage_update", "holding_snapshot", "tax_document_summary"],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Commit user-verified structured fields extracted from a `needs_review` document."""
        res = commit_reviewed_statement(
            runtime.repo,
            document_id=document_id,
            record_type=record_type,
            payload=payload,
        )
        compute_net_worth_summary(runtime.repo, persist_snapshot=True)
        return res

    @mcp.tool(name="load_demo_data", title="Load Isolated Demo Dataset")
    def load_demo_data(reset: bool = True) -> dict[str, Any]:
        """Switch to an isolated anonymized demo ledger (`demo_ledger.db`) without touching live data."""
        counts = runtime.activate_demo_mode(reset=reset)
        nw = compute_net_worth_summary(runtime.repo, persist_snapshot=True)
        return {
            "status": "seeded",
            "data_mode": "demo",
            "live_ledger_untouched": True,
            "counts": counts,
            "total_usd": nw["totals"]["total_usd"],
        }

    @mcp.tool(name="switch_data_mode", title="Switch Between Live and Demo Ledger")
    def switch_data_mode(mode: Literal["live", "demo"]) -> dict[str, Any]:
        """Switch active ledger between private live `ledger.db` and isolated `demo_ledger.db`."""
        if mode == "demo":
            runtime.activate_demo_mode(reset=False)
        else:
            runtime.activate_live_mode()
        return {"status": "switched", "data_mode": "demo" if runtime.demo else "live"}

    # ── App-Only Tools (Hidden from LLM; Called Directly by MCP App UI) ───

    @mcp.tool(name="app_get_dashboard_state", meta=APP_ONLY_META)
    def app_get_dashboard_state(
        tab: str = "overview",
        currency: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return full interactive payload for the requested MCP App tab."""
        f = filters or {}
        req_ccy = (currency or runtime.profile.base_currency or "USD").upper()
        active_ccy = req_ccy if req_ccy in {"USD", "EUR"} else "USD"
        base_info: dict[str, Any] = {
            "tab": tab,
            "currency": active_ccy,
            "data_mode": "demo" if runtime.demo else "live",
            "profile": runtime.profile.model_dump(mode="json"),
        }
        if tab == "overview":
            base_info["net_worth"] = compute_net_worth_summary(runtime.repo, currency=active_ccy)
            base_info["holdings_count"] = len(runtime.repo.list_latest_holdings())
            base_info["properties"] = runtime.repo.list_properties_with_mortgages()
        elif tab == "allocation":
            base_info["rebalancing"] = compute_rebalancing_plan(
                runtime.repo,
                contribution_usd=float(f.get("contribution_usd", 0.0)),
                mode=f.get("mode", "cash_only"),
            )
            base_info["holdings"] = runtime.repo.list_latest_holdings()
        elif tab == "analyst":
            raw_tf = str(f.get("timeframe") or "1Y").upper()
            tf: Literal["1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"] = (
                raw_tf if raw_tf in {"1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"} else "1Y"  # type: ignore[assignment]
            )
            raw_bench = f.get("benchmarks")
            bench_list = (
                [str(b) for b in raw_bench]
                if isinstance(raw_bench, list) and raw_bench
                else ["^GSPC", "^NDX"]
            )
            base_info["analyst"] = compute_portfolio_performance(
                runtime.repo,
                timeframe=tf,
                benchmarks=bench_list,
                currency=active_ccy,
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
            s_start, s_end = _resolve_spending_window(
                raw_window,
                start_date=raw_start,
                end_date=raw_end,
            )
            base_info["spending"] = compute_spending_analysis(
                runtime.repo,
                start_date=s_start,
                end_date=s_end,
                currency=active_ccy,
                include_pending=include_pending,
                run_pipeline=True,
                transaction_limit=250,
            )
        elif tab == "real_estate":
            raw_prop_id = f.get("property_id")
            if raw_prop_id is not None and not isinstance(raw_prop_id, str):
                raise ValueError("property_id must be a string.")
            prop_id = raw_prop_id.strip() if isinstance(raw_prop_id, str) and raw_prop_id.strip() else None
            base_info["real_estate"] = compute_real_estate_summary(
                runtime.repo,
                property_id=prop_id,
                currency=active_ccy,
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
            retirement_age = _parse_int_range(
                f.get("retirement_age"),
                field="retirement_age",
                default=int(pa.retirement_age),
                min_val=18,
                max_val=109,
            )
            life_expectancy = _parse_int_range(
                f.get("life_expectancy"),
                field="life_expectancy",
                default=int(pa.life_expectancy),
                min_val=19,
                max_val=110,
            )
            annual_spend_usd = _parse_non_negative_float(
                f.get("annual_spend_usd"), field="annual_spend_usd", default=float(pa.annual_spend_usd)
            )
            annual_spend_eur = _parse_non_negative_float(
                f.get("annual_spend_eur"), field="annual_spend_eur", default=float(pa.annual_spend_eur)
            )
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
                annual_spend_usd=annual_spend_usd,
                annual_spend_eur=annual_spend_eur,
                strategy=strat_val,
                runs=runs,
                seed=seed,
                fx_stress_pct=fx_stress_pct,
            )
        elif tab == "connections":
            base_info["connections"] = _build_connections_payload()
        else:
            base_info["net_worth"] = compute_net_worth_summary(runtime.repo, currency=active_ccy)
            base_info["properties"] = runtime.repo.list_properties_with_mortgages()
            base_info["benchmarks_available"] = ["^GSPC", "^NDX", "VT", "VGK", "AGG"]
            base_info["tax_lots_count"] = len(runtime.repo.list_open_tax_lots())
        return base_info

    @mcp.tool(name="app_save_profile_settings", meta=APP_ONLY_META)
    def app_save_profile_settings(section: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist validated profile edits eagerly from the MCP App UI into `${PLUGIN_DATA}/profile.yaml`."""
        current_data = runtime.profile.model_dump(mode="json")
        if section == "general":
            for key in ("base_currency", "secondary_currency", "ip_preflight_enabled", "tax_residency_pack"):
                if key in payload:
                    val = str(payload[key]).upper() if key.endswith("currency") else payload[key]
                    current_data[key] = val
            validated = UserProfile.model_validate(current_data)
        elif section == "allocation_targets":
            targets = [AllocationTargetConfig.model_validate(item) for item in payload.get("targets", [])]
            current_data["allocation_targets"] = [t.model_dump(mode="json") for t in targets]
            validated = UserProfile.model_validate(current_data)
            runtime.repo.replace_allocation_targets([t.model_dump() for t in targets])
        elif section == "planning_assumptions":
            assumptions = PlanningAssumptions.model_validate(payload)
            current_data["planning_assumptions"] = assumptions.model_dump(mode="json")
            validated = UserProfile.model_validate(current_data)
        else:
            raise ValueError(f"Unsupported profile section: {section}")

        if runtime.demo:
            runtime._demo_profile = validated
        else:
            runtime.live_profile = validated
            runtime.save_active_profile()
        return {"status": "saved", "section": section}

    @mcp.tool(name="app_add_gdrive_folder", meta=APP_ONLY_META)
    def app_add_gdrive_folder(
        folder_url_or_id: str,
        label: str,
        parser_hint: Literal[
            "auto", "appfolio_pdf", "propertyware_pdf", "broker_csv_ofx", "bank_csv_ofx", "mortgage_pdf", "tax_doc_pdf"
        ] = "auto",
        recursive: bool = True,
    ) -> dict[str, Any]:
        """Link a private Google Drive statement folder in `${PLUGIN_DATA}/profile.yaml`."""
        folder_id = parse_gdrive_folder_id(folder_url_or_id)
        new_cfg = GDriveFolderConfig(
            folder_id=folder_id,
            label=label.strip() or f"Drive Folder {folder_id[:6]}",
            parser_hint=parser_hint,
            recursive=recursive,
        )
        runtime.profile.gdrive_folders = [
            f for f in runtime.profile.gdrive_folders if f.folder_id != folder_id
        ] + [new_cfg]
        runtime.save_active_profile()
        return {"status": "linked", "folder": new_cfg.model_dump()}

    @mcp.tool(name="app_remove_gdrive_folder", meta=APP_ONLY_META)
    def app_remove_gdrive_folder(folder_id: str) -> dict[str, Any]:
        """Unlink a Google Drive statement folder from `${PLUGIN_DATA}/profile.yaml`."""
        before = len(runtime.profile.gdrive_folders)
        runtime.profile.gdrive_folders = [
            f for f in runtime.profile.gdrive_folders if f.folder_id != folder_id
        ]
        runtime.save_active_profile()
        return {"status": "removed", "removed": before != len(runtime.profile.gdrive_folders)}

    @mcp.tool(name="app_add_institution", meta=APP_ONLY_META)
    def app_add_institution(payload: dict[str, Any]) -> dict[str, Any]:
        """Register or update a validated broker, bank, or portal institution in SQLite."""
        raw_id = str(payload.get("id") or "").strip().lower().replace(" ", "_")
        if not SLUG_RE.match(raw_id):
            raise ValueError("Institution id must be a 2-49 char lowercase slug (a-z, 0-9, _, -).")
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("Institution name cannot be empty.")
        connector_type = str(payload.get("connector_type") or "").strip()
        if connector_type not in ALLOWED_CONNECTOR_TYPES:
            raise ValueError(f"Unsupported connector_type '{connector_type}'.")
        portal_url = _validate_portal_url(payload.get("portal_url"))
        raw_cfg = payload.get("config") or {}
        if not isinstance(raw_cfg, dict):
            raise ValueError("Institution config must be a JSON object.")
        cleaned_cfg = dict(raw_cfg)
        for url_key in ("mcp_url", "base_url", "api_base_url", "oauth_token_url"):
            if cleaned_cfg.get(url_key):
                cleaned_cfg[url_key] = validate_secure_endpoint_url(
                    str(cleaned_cfg[url_key]), allow_localhost=True
                )
        country_group = str(payload.get("country_group") or "GLOBAL").strip().upper()
        require_vpn = False if country_group == "GLOBAL" else bool(payload.get("require_vpn_match", False))

        runtime.repo.upsert_institution(
            {
                "id": raw_id,
                "name": name,
                "connector_type": connector_type,
                "country_group": country_group,
                "require_vpn_match": require_vpn,
                "enabled": bool(payload.get("enabled", True)),
                "sync_cadence_hours": max(1, int(payload.get("sync_cadence_hours", 24))),
                "portal_url": portal_url,
                "config_json": json.dumps(cleaned_cfg),
            }
        )
        return {"status": "saved", "institution_id": raw_id}

    @mcp.tool(name="app_toggle_institution", meta=APP_ONLY_META)
    def app_toggle_institution(institution_id: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable a configured institution."""
        updated = runtime.repo.set_institution_enabled(institution_id, enabled)
        return {"status": "updated" if updated else "not_found", "institution_id": institution_id, "enabled": enabled}

    @mcp.tool(name="app_store_credential", meta=APP_ONLY_META)
    def app_store_credential(connector_id: str, field: str, value: str) -> dict[str, Any]:
        """Store an API key or OAuth token directly into OS Keyring (never exposed to the LLM)."""
        if not connector_id.strip() or not field.strip() or not value.strip():
            raise ValueError("connector_id, field, and value are all required.")
        runtime.secrets.set_secret(connector_id, field, value)
        return {"status": "stored", "connector_id": connector_id, "field": field, "has_credentials": True}

    @mcp.tool(name="app_update_category_rule", meta=APP_ONLY_META)
    def app_update_category_rule(pattern: str, category: str, tx_type: str | None = None) -> dict[str, Any]:
        """Persist a transaction categorization rule eagerly from the UI."""
        clean_pattern = pattern.strip()
        clean_category = category.strip()
        if not clean_pattern or not clean_category:
            raise ValueError("pattern and category cannot be empty.")
        if len(clean_pattern) > 200:
            raise ValueError("pattern must be <= 200 characters.")
        try:
            re.compile(clean_pattern, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid regex pattern '{clean_pattern}': {exc}") from exc
        allowed_rule_tx_types = {
            "spend",
            "income",
            "transfer",
            "fx_conversion",
            "fee",
            "tax",
            "property_expense",
            "rent",
        }
        clean_tx_type = tx_type.strip().lower() if isinstance(tx_type, str) and tx_type.strip() else None
        if clean_tx_type is not None and clean_tx_type not in allowed_rule_tx_types:
            raise ValueError(
                f"Unsupported tx_type '{clean_tx_type}' for category rule. "
                f"Allowed values: {sorted(allowed_rule_tx_types)}."
            )
        rule_id = runtime.repo.upsert_category_rule(
            pattern=clean_pattern,
            category=clean_category,
            tx_type=clean_tx_type,
        )
        return {"status": "saved", "rule_id": rule_id}

    return mcp, runtime


def cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Financial Planner strictly read-only MCP Server")
    parser.add_argument("--data-dir", type=str, default=None, help="Private data directory (${PLUGIN_DATA})")
    parser.add_argument("--demo", action="store_true", help="Launch with isolated anonymized demo ledger")
    args = parser.parse_args(argv)

    mcp, _ = create_server(data_dir=resolve_data_dir_arg(args.data_dir), demo=args.demo)
    mcp.run()


if __name__ == "__main__":
    cli()
