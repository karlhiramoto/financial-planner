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
import base64
import hmac
import json
import math
import os
import re
import secrets as py_secrets
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from keyring.errors import PasswordDeleteError
from mcp.types import TextContent
from pydantic import StrictBool, StrictInt

from .backup import (
    MAX_UPLOAD_ARCHIVE_BYTES,
    build_credential_setup_checklist,
    create_backup_archive,
    import_backup_source,
    inspect_backup_source,
    list_available_backups,
    summarize_credential_checklist,
)
from .connectors.asset_classification import (
    canonicalize_investment_category,
    validate_investment_category_label,
)
from .connectors.base import BaseConnector, IpCountryChecker, SyncOrchestrator, redact_secrets, validate_secure_endpoint_url
from .connectors.enable_banking import (
    MAX_PSD2_CONSENT_DAYS,
    SHARED_ENABLE_BANKING_SECRET_ID,
    EnableBankingConnector,
    EnableBankingSessionExchangeError,
    exchange_enable_banking_session,
    list_enable_banking_aspsps,
    parse_enable_banking_callback,
    resolve_enable_banking_credentials,
    start_enable_banking_ais_auth,
    validate_enable_banking_api_base,
    validate_enable_banking_app_id,
    validate_enable_banking_aspsp_name,
)
from .connectors.gdrive_statements import (
    commit_reviewed_statement,
    ingest_document_manifest,
    resolve_confined_path,
)
from .connectors.ibkr import IbkrFlexConnector, IbkrMcpConnector
from .connectors.market_data import (
    KnownPriceSnapshot,
    MarketDataConnector,
    apply_last_known_price_fallback,
    is_market_quoteable_holding,
    is_unpriced_holding,
    normalize_ticker_for_yahoo,
)
from .connectors.mcp_readonly_client import load_oauth_token_json
from .connectors.plaid import (
    DEFAULT_PLAID_ENVIRONMENT,
    SHARED_PLAID_SECRET_ID,
    PlaidConnector,
    PlaidLinkCompletionError,
    exchange_plaid_public_token,
    get_shared_plaid_status,
    is_canonical_plaid_origin,
    plaid_access_token_matches_environment,
    poll_plaid_hosted_link,
    resolve_plaid_credentials,
    start_plaid_hosted_link,
    validate_plaid_api_base,
    validate_plaid_client_id,
    validate_plaid_country_codes,
    validate_plaid_environment,
    validate_plaid_public_token,
    validate_plaid_secret,
)
from .connectors.robinhood import (
    ROBINHOOD_DEFAULT_REDIRECT_URI,
    RobinhoodMcpConnector,
    RobinhoodTokenExchangeError,
    exchange_robinhood_oauth_code,
    parse_robinhood_callback,
    start_robinhood_oauth_auth,
    validate_robinhood_mcp_url,
    validate_robinhood_oauth_url,
    validate_robinhood_redirect_uri,
)
from .connectors.schwab import SchwabApiConnector, SchwabMcpConnector
from .connectors.sheets_bootstrap import (
    import_net_worth_totals_json,
    import_tmoap_holdings_json,
    import_tmoap_setup_json,
    parse_rebalancing_targets_with_warnings,
    parse_ticker_category_text,
)
from .connectors.simplefin import SimpleFinConnector
from .connectors.teller import TellerConnector
from .db.enums import AccountType, TaxBucket
from .db.migrations import CURRENT_SCHEMA_VERSION
from .db.repository import (
    ALLOWED_HOA_BILLING_FREQUENCIES,
    ALLOWED_HOA_PAID_BY,
    ALLOWED_PORTAL_KINDS,
    ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES,
    ALLOWED_PROPERTY_ROLES,
    ALLOWED_TAX_INS_PAID_BY,
    LedgerRepository,
    normalize_iso_utc,
    normalize_loan_suffix,
    normalize_property_aliases,
)
from .demo_seed import DEMO_SEED_VERSION, ensure_demo_profile_defaults, is_demo_seed_current, seed_demo_data
from .engines.accounts import _mask_external_id, compute_accounts_overview
from .engines.accumulation import simulate_working_years_plan as compute_working_years_plan
from .engines.analyst import analyze_portfolio_performance as compute_portfolio_performance
from .engines.drawdown import simulate_retirement_drawdown as compute_retirement_drawdown
from .engines.net_worth import compute_net_worth_summary
from .engines.real_estate import _normalize_period as normalize_real_estate_period
from .engines.real_estate import get_real_estate_summary as compute_real_estate_summary
from .engines.rebalancer import compute_rebalancing_plan
from .engines.spending import (
    ALLOWED_RULE_TX_TYPES,
    BANKING_ACCOUNT_TYPES,
    BROKERAGE_PROTECTED_TX_TYPES,
    analyze_spending as compute_spending_analysis,
    apply_categorization_and_dedup,
    compile_safe_category_regex,
    preview_category_rule as compute_category_rule_preview,
    reset_rule_matched_transactions,
)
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
    parse_profile_bytes,
    save_profile_with_bytes,
)
from .secrets import KeyringSecretStore, MemorySecretStore, SecretStore

APP_URI = "ui://financial-planner/dashboard.html"
UI_DIST_HTML = Path(__file__).with_name("ui_dist") / "dashboard.html"
# Increment whenever app-only tool contracts or required dashboard payload fields change.
SERVER_API_VERSION = 9
MAX_UPLOAD_ARCHIVE_B64_CHARS = ((MAX_UPLOAD_ARCHIVE_BYTES + 2) // 3) * 4 + 64
MAX_TICKER_CATEGORY_IMPORT_ROWS = 1000
MAX_TICKER_CATEGORY_TEXT_BYTES = 256 * 1024

ALLOWED_CONNECTOR_TYPES = {
    "ibkr_flex",
    "ibkr_mcp",
    "schwab_api",
    "schwab_mcp",
    "robinhood_mcp",
    "enable_banking",
    "simplefin",
    "plaid",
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
HOST_MODES = frozenset({"antigravity", "claude-code"})
PENDING_EB_AUTH_TTL_SECONDS = 1800.0
MAX_PENDING_EB_AUTH_ENTRIES = 64
PENDING_RH_AUTH_TTL_SECONDS = 1800.0
MAX_PENDING_RH_AUTH_ENTRIES = 64
PENDING_PLAID_AUTH_TTL_SECONDS = 1800.0
MAX_PENDING_PLAID_AUTH_ENTRIES = 64
NON_ASPSP_COUNTRY_GROUPS = frozenset({"EU", "US", "GLOBAL"})
RESERVED_SHARED_CREDENTIAL_SLUGS = frozenset(
    {SHARED_ENABLE_BANKING_SECRET_ID, SHARED_PLAID_SECRET_ID, "gdrive_oauth"}
)
MODEL_PUBLIC_CONFIG_KEYS = frozenset(
    {"aspsp_name", "aspsp_country", "query_id", "tx_lookback_days", "environment", "plaid_institution_name"}
)
UI_EDITABLE_CONFIG_KEYS = MODEL_PUBLIC_CONFIG_KEYS | frozenset(
    {"application_id", "app_id", "redirect_url", "mcp_url", "country_codes"}
)
ALLOWED_CONFIG_KEYS_BY_CONNECTOR: dict[str, frozenset[str]] = {
    "enable_banking": frozenset(
        {"application_id", "app_id", "aspsp_name", "aspsp_country", "redirect_url", "tx_lookback_days", "api_base_url"}
    ),
    "ibkr_flex": frozenset({"query_id", "base_url", "api_base_url"}),
    "ibkr_mcp": frozenset({"mcp_url", "oauth_token_url"}),
    "robinhood_mcp": frozenset({"mcp_url", "oauth_token_url", "redirect_url"}),
    "schwab_api": frozenset({"base_url", "api_base_url", "oauth_token_url"}),
    "schwab_mcp": frozenset({"mcp_url", "oauth_token_url"}),
    "simplefin": frozenset({"lookback_days", "tx_lookback_days"}),
    "plaid": frozenset({"environment", "api_base_url", "country_codes"}),
    "teller": frozenset({"base_url", "api_base_url", "tx_lookback_days"}),
    "gdrive_folder": frozenset({"folder_id", "parser_hint"}),
    "browser_fallback": frozenset({"parser_hint", "include_account_types", "exclude_account_types"}),
    "sheets_bootstrap": frozenset({"spreadsheet_label"}),
    "market_data": frozenset(),
    "manual": frozenset(),
}
KNOWN_INSTITUTION_SECRET_FIELDS: tuple[str, ...] = (
    "token",
    "private_key_pem",
    "app_id",
    "session_id",
    "cert_pem",
    "key_pem",
    "access_token",
    "access_url",
    "setup_token",
    "client_id",
    "client_secret",
    "secret",
    "sandbox_secret",
    "oauth_token_json",
    "redirect_url",
)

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


def _validate_portal_url(url: Any) -> str | None:
    if url is None:
        return None
    if not isinstance(url, str):
        raise ValueError("portal_url must be a string.")
    cleaned = url.strip()
    if not cleaned:
        return None
    if len(cleaned) > 2048:
        raise ValueError("portal_url must be <= 2048 characters.")
    if re.search(r"[\x00-\x20\x7f-\x9f]", cleaned):
        raise ValueError("portal_url cannot contain whitespace or control characters.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("portal_url must be a valid http:// or https:// URL.")
    if parsed.username or parsed.password:
        raise ValueError("portal_url must not contain embedded username or password credentials.")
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


def _parse_signed_float(
    raw: Any,
    *,
    field: str,
    min_value: float = -1e12,
    max_value: float = 1e12,
) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"{field} must be a finite number, not a boolean.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid number.") from exc
    if not math.isfinite(val) or val < min_value or val > max_value:
        raise ValueError(f"{field} must be a finite number between {min_value} and {max_value}.")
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


def _parse_strict_bool(raw: Any, *, field: str) -> bool:
    if isinstance(raw, bool):
        return raw
    raise ValueError(f"{field} must be a boolean (true or false).")


def _read_profile_bytes(data_dir: Path) -> bytes | None:
    path = data_dir / "profile.yaml"
    try:
        return path.read_bytes()
    except OSError:
        return None


class AppRuntime:
    """Holds live + isolated demo SQLite repos, profile, and OS Keyring secret store."""

    def __init__(
        self,
        *,
        data_dir: Path,
        demo: bool = False,
        secret_store: SecretStore | None = None,
        ip_checker: IpCountryChecker | None = None,
        connector_overrides: Sequence[BaseConnector] | None = None,
    ) -> None:
        self.data_dir = ensure_private_dir(Path(data_dir))
        self.imports_dir = ensure_private_dir(self.data_dir / "imports")
        self.backups_dir = ensure_private_dir(self.data_dir / "backups")
        self.live_secrets: SecretStore = secret_store or KeyringSecretStore()
        # Demo mode uses an isolated in-memory SecretStore so demo actions NEVER mutate live OS Keyring.
        # When tests explicitly instantiate demo=True with a MemorySecretStore, reuse that injected store.
        self._demo_secrets: SecretStore = (
            secret_store if (demo and isinstance(secret_store, MemorySecretStore)) else MemorySecretStore()
        )
        self._ip_checker = ip_checker
        self._connector_overrides = list(connector_overrides or [])
        self._pending_eb_auth_lock = threading.Lock()
        self._pending_rh_auth_lock = threading.Lock()
        self._pending_plaid_auth_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._profile_lock = threading.Lock()
        # Mode-scoped DB restore/reset epoch (False=live, True=demo): incremented on DB restore or Demo reset
        # so in-flight async auth/sync tasks abort stale writes if their target DB was replaced underneath them,
        # without breaking Demo <-> Live mode-switch isolation.
        self._restore_epoch: dict[bool, int] = {False: 0, True: 0}
        self._active_sync_count = 0
        # Maps (demo_mode, institution_id) -> (state, valid_until, expires_monotonic, in_flight_lease_token)
        self._pending_eb_auth: dict[tuple[bool, str], tuple[str, str | None, float, str | None]] = {}
        # Maps (demo_mode, institution_id) -> pending Robinhood OAuth PKCE/DCR state dict
        self._pending_rh_auth: dict[tuple[bool, str], dict[str, Any]] = {}
        # Maps (demo_mode, institution_id) -> pending Plaid Hosted Link state dict
        self._pending_plaid_auth: dict[tuple[bool, str], dict[str, Any]] = {}

        # Live storage (never wiped by demo mode!)
        self.live_repo = LedgerRepository(self.data_dir / "ledger.db")
        self.live_profile: UserProfile = load_profile(self.data_dir)
        self._live_profile_bytes: bytes | None = _read_profile_bytes(self.data_dir)
        self._last_profile_reload_warning: str | None = None
        if not self.live_repo.list_allocation_targets() and self.live_profile.allocation_targets:
            self.live_repo.replace_allocation_targets([t.model_dump() for t in self.live_profile.allocation_targets])

        # Isolated demo storage (created lazily when demo mode is entered)
        self._demo_repo: LedgerRepository | None = None
        self._demo_profile: UserProfile | None = None
        self._live_sessions_migrated = False
        self.demo = False

        self.ensure_default_global_sources(self.live_repo)

        if demo:
            self.activate_demo_mode(reset=False)
        else:
            self._migrate_legacy_eb_sessions(self.live_repo, self.live_secrets)
            self._live_sessions_migrated = True

    @property
    def secrets(self) -> SecretStore:
        if self.demo:
            return self._demo_secrets
        return self.live_secrets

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
            is_demo=self.demo,
        )
        orch.register(MarketDataConnector())
        orch.register(IbkrFlexConnector(self.secrets))
        orch.register(IbkrMcpConnector(self.secrets))
        orch.register(RobinhoodMcpConnector(self.secrets))
        orch.register(SchwabApiConnector(self.secrets))
        orch.register(SchwabMcpConnector(self.secrets))
        orch.register(EnableBankingConnector(self.secrets))
        orch.register(SimpleFinConnector(self.secrets))
        orch.register(PlaidConnector(self.secrets))
        orch.register(TellerConnector(self.secrets))
        for custom_conn in self._connector_overrides:
            orch.register(custom_conn)
        return orch

    async def resolve_unpriced_holdings_after_write(
        self,
        *,
        repo: LedgerRepository,
        orchestrator: SyncOrchestrator,
        is_demo: bool,
        pre_snapshot: KnownPriceSnapshot,
        pre_unpriced_keys: set[tuple[str, str, str]],
        explicit_keys: set[tuple[str, str, str]] | None = None,
        explicit_account_ids: set[str] | None = None,
        explicit_sources: set[str] | None = None,
        strict_explicit: bool = False,
    ) -> dict[str, Any] | None:
        """Unblock newly or explicitly written unpriced holdings via `market_data_global` or offline fallback.

        Uses the caller-pinned `repo`, `orchestrator`, and `is_demo` throughout async execution so
        concurrent mode switches or restores can never contaminate the wrong ledger. Never invokes
        the live Yahoo Finance network fetcher while in Demo Mode.
        """
        current_unpriced = [
            h
            for h in repo.list_latest_holdings(primary_only=False)
            if is_unpriced_holding(h)
        ]

        def _is_in_scope(h: dict[str, Any]) -> bool:
            key = (str(h["account_id"]), str(h["as_of_date"]), str(h["normalized_ticker"]))
            if strict_explicit:
                return bool(explicit_keys and key in explicit_keys)
            if explicit_keys and key in explicit_keys:
                return True
            if explicit_account_ids and str(h["account_id"]) in explicit_account_ids:
                return True
            if explicit_sources and str(h.get("source") or "") in explicit_sources:
                return True
            return key not in pre_unpriced_keys

        target_unpriced = [h for h in current_unpriced if _is_in_scope(h)]
        if not target_unpriced:
            return None

        has_quoteable = any(is_market_quoteable_holding(h) for h in target_unpriced)
        all_insts = repo.list_institutions(enabled_only=False)
        md_inst = next(
            (i for i in all_insts if i["id"] == "market_data_global"),
            next((i for i in all_insts if i["connector_type"] == "market_data"), None),
        )
        md_connector = orchestrator.connectors.get("market_data")
        demo_blocks_live_network = bool(is_demo and getattr(md_connector, "uses_live_network", False))
        if (
            has_quoteable
            and md_inst
            and bool(md_inst.get("enabled", True))
            and md_connector is not None
            and not demo_blocks_live_network
        ):
            md_id = str(md_inst["id"])
            try:
                if hasattr(md_connector, "resolve_unpriced_holdings"):
                    md_res = await md_connector.resolve_unpriced_holdings(
                        md_inst,
                        repo,
                        unpriced_holdings=target_unpriced,
                        fallback_prices=pre_snapshot,
                    )
                else:
                    md_res = await md_connector.sync(md_inst, repo, force=True)
                    still_unpriced_keys = {
                        (str(h["account_id"]), str(h["normalized_ticker"]))
                        for h in target_unpriced
                    }
                    still_unpriced = [
                        h
                        for h in repo.list_latest_holdings(primary_only=False)
                        if is_unpriced_holding(h)
                        and (str(h["account_id"]), str(h["normalized_ticker"])) in still_unpriced_keys
                    ]
                    if still_unpriced:
                        fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                            repo,
                            still_unpriced,
                            pre_snapshot=pre_snapshot,
                            reason="market_data_global returned no quote",
                        )
                        merged_warnings = list(md_res.warnings)
                        for w in fb_warnings:
                            if w not in merged_warnings:
                                merged_warnings.append(w)
                        md_res = md_res.model_copy(
                            update={
                                "holdings_updated": md_res.holdings_updated + fb_updated,
                                "warnings": merged_warnings,
                            }
                        )
                payload: dict[str, Any] = {
                    "source": md_id,
                    "status": md_res.status,
                    "holdings_updated": md_res.holdings_updated,
                    "warnings": [redact_secrets(w) or w for w in md_res.warnings],
                }
                if md_res.error:
                    payload["error"] = redact_secrets(md_res.error)
                return payload
            except Exception as exc:  # noqa: BLE001
                err_msg = redact_secrets(f"{type(exc).__name__}: {exc}") or "market_data_global error"
                # Re-query SQLite so holdings already priced before the exception are never overwritten
                # with stale fallback prices from the pre-call `target_unpriced` list.
                target_keys = {
                    (str(h["account_id"]), str(h["normalized_ticker"]))
                    for h in target_unpriced
                }
                still_unpriced_after_crash = [
                    h
                    for h in repo.list_latest_holdings(primary_only=False)
                    if (str(h["account_id"]), str(h["normalized_ticker"])) in target_keys
                    and is_unpriced_holding(h)
                ]
                fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                    repo,
                    still_unpriced_after_crash,
                    pre_snapshot=pre_snapshot,
                    reason=f"market_data_global error: {err_msg}",
                )
                fully_recovered = bool(still_unpriced_after_crash and fb_updated >= len(still_unpriced_after_crash))
                err_payload: dict[str, Any] = {
                    "source": "last_known_price",
                    "status": "ok" if fully_recovered else "error",
                    "holdings_updated": fb_updated,
                    "warnings": [f"market_data_global failed ({err_msg}); fell back to last known prices.", *fb_warnings],
                }
                if not fully_recovered:
                    err_payload["error"] = err_msg
                return err_payload

        reason = (
            "non-market holding"
            if not has_quoteable
            else (
                "demo mode offline fallback"
                if demo_blocks_live_network
                else (
                    "market_data_global disabled"
                    if md_inst and not bool(md_inst.get("enabled", True))
                    else "market_data_global unavailable"
                )
            )
        )
        fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
            repo,
            target_unpriced,
            pre_snapshot=pre_snapshot,
            reason=reason,
        )
        return {
            "source": "last_known_price",
            "status": "ok",
            "holdings_updated": fb_updated,
            "warnings": fb_warnings,
        }

    def activate_demo_mode(self, *, reset: bool = True) -> dict[str, int]:
        """Switch active view to isolated `demo_ledger.db` without touching live data or OS Keyring."""
        demo_repo = self._demo_repo or LedgerRepository(self.data_dir / "demo_ledger.db")
        created_profile = self._demo_profile is None
        with demo_repo.immediate_transaction():
            needs_seed = reset or not is_demo_seed_current(demo_repo)
            demo_profile = UserProfile() if (created_profile or needs_seed or self._demo_profile is None) else self._demo_profile
            if needs_seed:
                counts = seed_demo_data(demo_repo, demo_profile)
                self.ensure_default_global_sources(demo_repo)
            else:
                if created_profile:
                    ensure_demo_profile_defaults(demo_profile)
                self.ensure_default_global_sources(demo_repo)
                counts = {"institutions": len(demo_repo.list_institutions())}
        if reset:
            self._demo_secrets = MemorySecretStore()
            with self._pending_eb_auth_lock:
                for k in [k for k in self._pending_eb_auth if k[0]]:
                    self._pending_eb_auth.pop(k, None)
            with self._pending_rh_auth_lock:
                for k in [k for k in self._pending_rh_auth if k[0]]:
                    self._pending_rh_auth.pop(k, None)
            with self._pending_plaid_auth_lock:
                for k in [k for k in self._pending_plaid_auth if k[0]]:
                    self._pending_plaid_auth.pop(k, None)
        self._demo_repo = demo_repo
        self._demo_profile = demo_profile
        self.demo = True
        if reset:
            self._restore_epoch[True] += 1
        return counts

    def activate_live_mode(self) -> None:
        """Switch active view back to the user's private live `ledger.db`."""
        self.demo = False
        if not self._live_sessions_migrated:
            self._migrate_legacy_eb_sessions(self.live_repo, self.live_secrets)
            self._live_sessions_migrated = True

    def assert_no_active_sync(self, operation: str) -> None:
        """Reject mode switches or database restores while an institution sync is running."""
        with self._lifecycle_lock:
            if self._active_sync_count > 0:
                raise RuntimeError(
                    f"Cannot run {operation} while an institution sync is in progress. "
                    "Wait for sync_sources to finish and try again."
                )

    @property
    def last_profile_reload_warning(self) -> str | None:
        if self.demo:
            return None
        return self._last_profile_reload_warning

    def _reload_live_profile_locked(self, *, strict: bool = False) -> bool:
        """Reload live profile.yaml inside `_profile_lock` if modified externally."""
        raw_bytes = _read_profile_bytes(self.data_dir)
        if raw_bytes is None:
            return False
        if raw_bytes == self._live_profile_bytes:
            self._last_profile_reload_warning = None
            return False
        try:
            reloaded = parse_profile_bytes(raw_bytes, allow_empty=False)
        except Exception as exc:  # noqa: BLE001
            self._last_profile_reload_warning = (
                f"Could not reload profile.yaml ({type(exc).__name__}: {exc}); keeping last valid profile."
            )
            if strict:
                raise ValueError(
                    f"profile.yaml on disk was modified but is currently invalid or empty ({exc}). "
                    "Fix or finish saving profile.yaml before updating settings from the UI."
                ) from exc
            return False

        prev_targets = [t.model_dump() for t in self.live_profile.allocation_targets]
        new_targets = [t.model_dump() for t in reloaded.allocation_targets]
        self.live_profile = reloaded
        self._live_profile_bytes = raw_bytes
        self._last_profile_reload_warning = None
        if new_targets != prev_targets and new_targets:
            self.live_repo.replace_allocation_targets(new_targets)
        return True

    def replace_active_profile(self, new_profile: UserProfile) -> UserProfile:
        """Atomically replace the active profile (live disk + memory, or demo in-memory)."""
        validated = UserProfile.model_validate(new_profile.model_dump(mode="json"))
        with self._profile_lock:
            if self.demo:
                self._demo_profile = validated
                return validated
            _, written_bytes = save_profile_with_bytes(self.data_dir, validated)
            self.live_profile = validated
            self._live_profile_bytes = written_bytes
            self._last_profile_reload_warning = None
            return validated

    def clear_all_pending_auth(self, *, demo: bool | None = None) -> None:
        """Clear all pending OAuth/SCA/Plaid auth leases for the specified mode."""
        mode_demo = self.demo if demo is None else demo
        with self._pending_eb_auth_lock:
            for k in [k for k in self._pending_eb_auth if k[0] == mode_demo]:
                self._pending_eb_auth.pop(k, None)
        with self._pending_rh_auth_lock:
            for k in [k for k in self._pending_rh_auth if k[0] == mode_demo]:
                self._pending_rh_auth.pop(k, None)
        with self._pending_plaid_auth_lock:
            for k in [k for k in self._pending_plaid_auth if k[0] == mode_demo]:
                self._pending_plaid_auth.pop(k, None)

    def save_active_profile(self) -> None:
        """Persist live profile.yaml (demo profile remains strictly in-memory)."""
        if not self.demo:
            with self._profile_lock:
                _, written_bytes = save_profile_with_bytes(self.data_dir, self.live_profile)
                self._live_profile_bytes = written_bytes
                self._last_profile_reload_warning = None

    def validate_live_profile_on_disk(self) -> None:
        """Validate live profile.yaml readability/schema without mutating memory, disk, or SQLite."""
        with self._profile_lock:
            if self.demo:
                return
            path = self.data_dir / "profile.yaml"
            try:
                raw_bytes = path.read_bytes()
            except FileNotFoundError:
                return
            except OSError as exc:
                raise ValueError(
                    f"profile.yaml on disk is currently unreadable ({exc}). "
                    "Fix file permissions before updating settings."
                ) from exc
            if raw_bytes == self._live_profile_bytes:
                return
            try:
                parse_profile_bytes(raw_bytes, allow_empty=False)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(
                    f"profile.yaml on disk was modified but is currently invalid or empty ({exc}). "
                    "Fix or finish saving profile.yaml before updating settings."
                ) from exc

    def reload_live_profile_if_changed(self) -> bool:
        """Reload live profile.yaml from disk if modified externally (strictly local)."""
        if self.demo:
            return False
        with self._profile_lock:
            return self._reload_live_profile_locked(strict=False)

    def mutate_active_profile(
        self,
        mutator: Callable[[UserProfile], UserProfile],
        *,
        force_sync_targets: bool = False,
    ) -> UserProfile:
        """Atomically reload (in live mode), apply mutator, sync targets inside lock, and persist."""
        with self._profile_lock:
            if self.demo:
                current = self._demo_profile or UserProfile()
                prev_targets = [t.model_dump() for t in current.allocation_targets]
                updated = mutator(current)
                new_targets = [t.model_dump() for t in updated.allocation_targets]
                self._demo_profile = updated
                if force_sync_targets or new_targets != prev_targets:
                    self.repo.replace_allocation_targets(new_targets)
                return updated
            self._reload_live_profile_locked(strict=True)
            prev_targets = [t.model_dump() for t in self.live_profile.allocation_targets]
            updated = mutator(self.live_profile)
            new_targets = [t.model_dump() for t in updated.allocation_targets]
            _, written_bytes = save_profile_with_bytes(self.data_dir, updated)
            self.live_profile = updated
            self._live_profile_bytes = written_bytes
            self._last_profile_reload_warning = None
            if force_sync_targets or (new_targets != prev_targets and new_targets):
                self.live_repo.replace_allocation_targets(new_targets)
            return updated

    def _migrate_legacy_eb_sessions(self, target_repo: LedgerRepository, target_secrets: SecretStore) -> None:
        """Best-effort one-time migration of legacy SQLite `config.session_id` into OS Keyring."""
        for inst in target_repo.list_institutions(enabled_only=False):
            if inst.get("connector_type") != "enable_banking":
                continue
            cfg = dict(inst.get("config") or {})
            legacy_sess = str(cfg.get("session_id") or "").strip()
            if not legacy_sess:
                continue
            inst_id = str(inst["id"])
            try:
                if not target_secrets.has_secret(inst_id, "session_id"):
                    target_secrets.set_secret(inst_id, "session_id", legacy_sess)
            except Exception:  # noqa: BLE001, S112
                # Leave legacy config_json intact if OS Keyring is unavailable on this host.
                continue
            cfg.pop("session_id", None)
            with target_repo.connect() as conn:
                conn.execute(
                    "UPDATE institutions SET config_json = ? WHERE id = ?",
                    (json.dumps(cfg), inst_id),
                )

    def get_enable_banking_transport(self) -> Any | None:
        for custom_conn in self._connector_overrides:
            if isinstance(custom_conn, EnableBankingConnector) and custom_conn.http_transport is not None:
                return custom_conn.http_transport
        return None

    def store_pending_eb_auth(
        self,
        institution_id: str,
        state: str,
        valid_until: str | None = None,
    ) -> None:
        now = time.monotonic()
        key = (self.demo, institution_id)
        with self._pending_eb_auth_lock:
            expired = [k for k, (_, _, exp, _) in self._pending_eb_auth.items() if exp <= now]
            for k in expired:
                self._pending_eb_auth.pop(k, None)
            if len(self._pending_eb_auth) >= MAX_PENDING_EB_AUTH_ENTRIES and key not in self._pending_eb_auth:
                oldest = min(self._pending_eb_auth.items(), key=lambda kv: kv[1][2])[0]
                self._pending_eb_auth.pop(oldest, None)
            self._pending_eb_auth[key] = (state, valid_until, now + PENDING_EB_AUTH_TTL_SECONDS, None)

    def acquire_pending_eb_auth(self, institution_id: str, received_state: str) -> tuple[str | None, str]:
        """Verify CSRF state and lease the pending auth entry in-flight (blocks concurrent replay while allowing retry on timeout)."""
        now = time.monotonic()
        key = (self.demo, institution_id)
        with self._pending_eb_auth_lock:
            expired = [k for k, (_, _, exp, _) in self._pending_eb_auth.items() if exp <= now]
            for k in expired:
                self._pending_eb_auth.pop(k, None)
            entry = self._pending_eb_auth.get(key)
            if entry is None:
                raise ValueError(
                    "No active Enable Banking authorization session found for this institution "
                    "(or it expired after 30 minutes). Generate a fresh bank login link and try again."
                )
            expected_state, valid_until, expires_at, active_lease = entry
            if not received_state or not hmac.compare_digest(received_state, expected_state):
                raise ValueError(
                    "Callback 'state' mismatch — make sure you pasted the redirect URL for this institution."
                )
            if active_lease is not None:
                raise ValueError("Authorization completion is already in progress for this institution.")
            lease_token = py_secrets.token_hex(8)
            self._pending_eb_auth[key] = (expected_state, valid_until, expires_at, lease_token)
            return valid_until, lease_token

    def commit_pending_eb_auth(self, institution_id: str, lease_token: str) -> None:
        key = (self.demo, institution_id)
        with self._pending_eb_auth_lock:
            entry = self._pending_eb_auth.get(key)
            if entry is not None and entry[3] == lease_token:
                self._pending_eb_auth.pop(key, None)

    def release_pending_eb_auth(self, institution_id: str, lease_token: str) -> None:
        key = (self.demo, institution_id)
        with self._pending_eb_auth_lock:
            entry = self._pending_eb_auth.get(key)
            if entry is not None and entry[3] == lease_token:
                self._pending_eb_auth[key] = (entry[0], entry[1], entry[2], None)

    def consume_pending_eb_auth(self, institution_id: str, received_state: str) -> str | None:
        valid_until, lease = self.acquire_pending_eb_auth(institution_id, received_state)
        self.commit_pending_eb_auth(institution_id, lease)
        return valid_until

    def clear_pending_eb_auth(self, institution_id: str) -> None:
        with self._pending_eb_auth_lock:
            self._pending_eb_auth.pop((self.demo, institution_id), None)

    def get_robinhood_http_transport(self) -> Any | None:
        for custom_conn in self._connector_overrides:
            if isinstance(custom_conn, RobinhoodMcpConnector) and custom_conn._http_transport is not None:
                return custom_conn._http_transport
        return None

    def store_pending_rh_auth(
        self,
        institution_id: str,
        *,
        state: str,
        code_verifier: str,
        client_id: str,
        redirect_uri: str,
        token_endpoint: str,
        issuer: str,
        resource: str,
        iss_supported: bool = False,
        demo: bool | None = None,
    ) -> None:
        now = time.monotonic()
        mode_demo = self.demo if demo is None else demo
        key = (mode_demo, institution_id)
        with self._pending_rh_auth_lock:
            expired = [k for k, v in self._pending_rh_auth.items() if v["expires_monotonic"] <= now]
            for k in expired:
                self._pending_rh_auth.pop(k, None)
            if len(self._pending_rh_auth) >= MAX_PENDING_RH_AUTH_ENTRIES and key not in self._pending_rh_auth:
                oldest = min(self._pending_rh_auth.items(), key=lambda kv: kv[1]["expires_monotonic"])[0]
                self._pending_rh_auth.pop(oldest, None)
            self._pending_rh_auth[key] = {
                "state": state,
                "code_verifier": code_verifier,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "token_endpoint": token_endpoint,
                "issuer": issuer,
                "resource": resource,
                "iss_supported": bool(iss_supported),
                "expires_monotonic": now + PENDING_RH_AUTH_TTL_SECONDS,
                "in_flight_lease_token": None,
            }

    def acquire_pending_rh_auth(
        self,
        institution_id: str,
        received_state: str,
        received_iss: str | None = None,
        *,
        demo: bool | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Verify CSRF state + RFC 9207 issuer and lease the pending Robinhood OAuth session."""
        now = time.monotonic()
        mode_demo = self.demo if demo is None else demo
        key = (mode_demo, institution_id)
        with self._pending_rh_auth_lock:
            expired = [k for k, v in self._pending_rh_auth.items() if v["expires_monotonic"] <= now]
            for k in expired:
                self._pending_rh_auth.pop(k, None)
            entry = self._pending_rh_auth.get(key)
            if entry is None:
                raise ValueError(
                    "No active Robinhood OAuth session found for this institution "
                    "(or it expired after 30 minutes). Generate a fresh Robinhood login link and try again."
                )
            if not received_state or not hmac.compare_digest(received_state, str(entry["state"])):
                raise ValueError(
                    "Callback 'state' mismatch — make sure you pasted the redirect URL from this Robinhood login session."
                )
            expected_iss = str(entry.get("issuer") or "").rstrip("/")
            if entry.get("iss_supported") and expected_iss and not received_iss:
                raise ValueError(
                    "Callback URL is missing required 'iss' parameter advertised by Robinhood OAuth metadata. "
                    "Make sure you copied the full redirect URL without truncating query parameters."
                )
            if received_iss and expected_iss:
                if not hmac.compare_digest(received_iss.rstrip("/"), expected_iss):
                    raise ValueError(
                        "Callback 'iss' (issuer) mismatch — refusing authorization response from unexpected issuer."
                    )
            if entry["in_flight_lease_token"] is not None:
                raise ValueError("Robinhood authorization completion is already in progress for this institution.")
            lease_token = py_secrets.token_hex(8)
            entry["in_flight_lease_token"] = lease_token
            return dict(entry), lease_token

    def commit_pending_rh_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        key = (mode_demo, institution_id)
        with self._pending_rh_auth_lock:
            entry = self._pending_rh_auth.get(key)
            if entry is not None and entry.get("in_flight_lease_token") == lease_token:
                self._pending_rh_auth.pop(key, None)

    def release_pending_rh_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        key = (mode_demo, institution_id)
        with self._pending_rh_auth_lock:
            entry = self._pending_rh_auth.get(key)
            if entry is not None and entry.get("in_flight_lease_token") == lease_token:
                entry["in_flight_lease_token"] = None

    def clear_pending_rh_auth(self, institution_id: str) -> None:
        with self._pending_rh_auth_lock:
            self._pending_rh_auth.pop((self.demo, institution_id), None)

    def get_plaid_http_transport(self) -> Any | None:
        for custom_conn in self._connector_overrides:
            if isinstance(custom_conn, PlaidConnector) and custom_conn.http_transport is not None:
                return custom_conn.http_transport
        return None

    def store_pending_plaid_auth(
        self,
        institution_id: str,
        *,
        link_token: str,
        environment: str,
        api_base: str,
        country_codes: list[str],
        update_mode: bool,
        demo: bool | None = None,
    ) -> None:
        now = time.monotonic()
        mode_demo = self.demo if demo is None else demo
        key = (mode_demo, institution_id)
        with self._pending_plaid_auth_lock:
            expired = [k for k, v in self._pending_plaid_auth.items() if v["expires_monotonic"] <= now]
            for k in expired:
                self._pending_plaid_auth.pop(k, None)
            if len(self._pending_plaid_auth) >= MAX_PENDING_PLAID_AUTH_ENTRIES and key not in self._pending_plaid_auth:
                oldest = min(self._pending_plaid_auth.items(), key=lambda kv: kv[1]["expires_monotonic"])[0]
                self._pending_plaid_auth.pop(oldest, None)
            self._pending_plaid_auth[key] = {
                "link_token": link_token,
                "environment": environment,
                "api_base": api_base,
                "country_codes": list(country_codes),
                "update_mode": bool(update_mode),
                "expires_monotonic": now + PENDING_PLAID_AUTH_TTL_SECONDS,
                "in_flight_lease_token": None,
            }

    def acquire_pending_plaid_auth(
        self,
        institution_id: str,
        *,
        demo: bool | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Lease an active Plaid Hosted Link session in-flight (prevents double-completion while staying retryable)."""
        now = time.monotonic()
        mode_demo = self.demo if demo is None else demo
        key = (mode_demo, institution_id)
        with self._pending_plaid_auth_lock:
            expired = [k for k, v in self._pending_plaid_auth.items() if v["expires_monotonic"] <= now]
            for k in expired:
                self._pending_plaid_auth.pop(k, None)
            entry = self._pending_plaid_auth.get(key)
            if entry is None:
                raise ValueError(
                    "No active Plaid Hosted Link session found for this institution "
                    "(or it expired after 30 minutes). Click '1. Generate Plaid Link' and try again."
                )
            if entry["in_flight_lease_token"] is not None:
                raise ValueError("Plaid Link completion is already in progress for this institution.")
            lease_token = py_secrets.token_hex(8)
            entry["in_flight_lease_token"] = lease_token
            return dict(entry), lease_token

    def commit_pending_plaid_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        key = (mode_demo, institution_id)
        with self._pending_plaid_auth_lock:
            entry = self._pending_plaid_auth.get(key)
            if entry is not None and entry.get("in_flight_lease_token") == lease_token:
                self._pending_plaid_auth.pop(key, None)

    def release_pending_plaid_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        key = (mode_demo, institution_id)
        with self._pending_plaid_auth_lock:
            entry = self._pending_plaid_auth.get(key)
            if entry is not None and entry.get("in_flight_lease_token") == lease_token:
                entry["in_flight_lease_token"] = None

    def clear_pending_plaid_auth(self, institution_id: str, *, demo: bool | None = None) -> None:
        mode_demo = self.demo if demo is None else demo
        with self._pending_plaid_auth_lock:
            self._pending_plaid_auth.pop((mode_demo, institution_id), None)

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
    win = ((str(window).strip() if window is not None else "") or "90D").upper()
    if win not in SPENDING_WINDOW_DAYS:
        raise ValueError(
            f"Unsupported spending window '{win}'. Expected one of {list(SPENDING_WINDOW_DAYS.keys())}."
        )
    days = SPENDING_WINDOW_DAYS[win]
    if days is None:
        return None, None
    today = date.today()
    return (today - timedelta(days=days)).isoformat(), today.isoformat()


def _credentials_present(
    inst: dict[str, Any],
    secrets: SecretStore,
    *,
    shared_eb_has_key: bool | None = None,
    shared_eb_app_id: str | None = None,
    has_eb_session: bool | None = None,
    shared_plaid_client_id: str | None = None,
    shared_plaid_secret: str | None = None,
    shared_plaid_sandbox_secret: str | None = None,
) -> bool:
    connector_type = str(inst["connector_type"])
    inst_id = str(inst["id"])
    cfg = inst.get("config") or {}
    if connector_type in {"market_data", "sheets_bootstrap", "manual", "browser_fallback"}:
        return True
    if connector_type == "simplefin":
        return secrets.has_secret(inst_id, "access_url") or secrets.has_secret(inst_id, "setup_token")
    if connector_type == "plaid":
        try:
            env = validate_plaid_environment(cfg.get("environment"))
            cid, sec, access_tok = resolve_plaid_credentials(
                secrets,
                inst_id,
                cfg,
                environment=env,
                shared_client_id=shared_plaid_client_id,
                shared_secret=shared_plaid_secret,
                shared_sandbox_secret=shared_plaid_sandbox_secret,
            )
            if not plaid_access_token_matches_environment(access_tok, env):
                return False
            validate_plaid_client_id(cid)
            validate_plaid_secret(sec)
        except ValueError:
            return False
        return True
    if connector_type == "enable_banking":
        is_shared = inst_id == SHARED_ENABLE_BANKING_SECRET_ID
        sess_ok = (
            has_eb_session
            if has_eb_session is not None
            else bool(secrets.has_secret(inst_id, "session_id") or str(cfg.get("session_id") or "").strip())
        )
        if not sess_ok:
            return False
        shared_key_ok = (
            shared_eb_has_key
            if shared_eb_has_key is not None
            else secrets.has_secret(SHARED_ENABLE_BANKING_SECRET_ID, "private_key_pem")
        )
        key_ok = shared_key_ok if is_shared else (secrets.has_secret(inst_id, "private_key_pem") or shared_key_ok)
        if not key_ok:
            return False
        cfg_app_id = str(cfg.get("application_id") or cfg.get("app_id") or "").strip()
        if cfg_app_id:
            app_id = cfg_app_id
        elif is_shared:
            app_id = (
                shared_eb_app_id
                if shared_eb_app_id is not None
                else str(secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "app_id") or "").strip()
            )
        else:
            per_inst_app = str(secrets.get_secret(inst_id, "app_id") or "").strip()
            if per_inst_app:
                app_id = per_inst_app
            else:
                app_id = (
                    shared_eb_app_id
                    if shared_eb_app_id is not None
                    else str(secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "app_id") or "").strip()
                )
        try:
            validate_enable_banking_app_id(app_id)
        except ValueError:
            return False
        return True
    key_map: dict[str, tuple[str, str]] = {
        "ibkr_flex": (inst_id, "token"),
        "ibkr_mcp": (inst_id, "oauth_token_json"),
        "robinhood_mcp": (inst_id, "oauth_token_json"),
        "schwab_api": (inst_id, "oauth_token_json"),
        "schwab_mcp": (inst_id, "oauth_token_json"),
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
    if connector_type == "teller":
        return secrets.has_secret(inst_id, "cert_pem") and secrets.has_secret(inst_id, "key_pem")
    return True


def create_server(
    *,
    data_dir: Path | None = None,
    demo: bool = False,
    secret_store: SecretStore | None = None,
    ip_checker: IpCountryChecker | None = None,
    connector_overrides: Sequence[BaseConnector] | None = None,
    host_mode: str = "antigravity",
) -> tuple[FastMCP, AppRuntime]:
    """Build and configure the FastMCP server and runtime state.

    `host_mode="claude-code"` skips registering the MCP App-only `app_*` tools: Claude Code
    does not render MCP Apps and would otherwise expose them to the model as ordinary tools.
    """
    if host_mode not in HOST_MODES:
        raise ValueError(f"Unsupported host_mode '{host_mode}'. Expected one of {sorted(HOST_MODES)}.")
    register_app_tools = host_mode == "antigravity"
    runtime = AppRuntime(
        data_dir=resolve_data_dir_arg(data_dir),
        demo=demo,
        secret_store=secret_store,
        ip_checker=ip_checker,
        connector_overrides=connector_overrides,
    )

    mcp = FastMCP("financial-planner")
    registered_app_tools: list[str] = []

    def _app_tool(name: str) -> Any:
        if not register_app_tools:
            return lambda fn: fn
        if name not in registered_app_tools:
            registered_app_tools.append(name)
        return mcp.tool(name=name, meta=APP_ONLY_META)

    # ── UI Resource ───────────────────────────────────────────────────────

    if register_app_tools:

        @mcp.resource(
            APP_URI,
            name="Financial Planner Dashboard",
            mime_type="text/html;profile=mcp-app",
            meta={"ui": {"prefersBorder": False}},
        )
        def dashboard_html() -> str:
            return _load_dashboard_html()

    # ── Helpers ───────────────────────────────────────────────────────────

    def _build_connections_payload(
        country: str | None = None,
        *,
        include_ui_config: bool = False,
    ) -> dict[str, Any]:
        institutions = runtime.repo.list_institutions(country_group=country)
        account_counts = runtime.repo.count_accounts_by_institution()
        # Resolve shared Enable Banking credentials ONCE per payload to avoid O(N) chunked keyring reads.
        shared_eb_has_key = runtime.secrets.has_secret(SHARED_ENABLE_BANKING_SECRET_ID, "private_key_pem")
        shared_eb_app_id = str(runtime.secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "app_id") or "").strip()
        shared_eb_app_valid = False
        if shared_eb_app_id:
            try:
                validate_enable_banking_app_id(shared_eb_app_id)
                shared_eb_app_valid = True
            except ValueError:
                shared_eb_app_valid = False
        shared_eb_status = {
            "has_private_key": shared_eb_has_key,
            "has_app_id": bool(shared_eb_app_id),
            "ready": shared_eb_has_key and shared_eb_app_valid,
        }
        # Resolve shared Plaid app credentials ONCE per payload (no duplicate OS Keyring reads).
        shared_plaid_client_id = str(runtime.secrets.get_secret(SHARED_PLAID_SECRET_ID, "client_id") or "").strip()
        shared_plaid_secret = str(runtime.secrets.get_secret(SHARED_PLAID_SECRET_ID, "secret") or "").strip()
        shared_plaid_sandbox_secret = str(
            runtime.secrets.get_secret(SHARED_PLAID_SECRET_ID, "sandbox_secret") or ""
        ).strip()
        shared_plaid_status = get_shared_plaid_status(
            runtime.secrets,
            raw_client_id=shared_plaid_client_id,
            raw_secret=shared_plaid_secret,
            raw_sandbox_secret=shared_plaid_sandbox_secret,
        )

        allowed_cfg_keys = UI_EDITABLE_CONFIG_KEYS if include_ui_config else MODEL_PUBLIC_CONFIG_KEYS
        enriched = []
        for inst in institutions:
            raw_cfg = dict(inst.get("config") or {})
            inst_id = str(inst["id"])
            is_eb = inst.get("connector_type") == "enable_banking"
            has_session = (
                bool(str(raw_cfg.get("session_id") or "").strip() or runtime.secrets.has_secret(inst_id, "session_id"))
                if is_eb
                else False
            )
            # Allowlist non-secret config keys; model-facing tools never see redirect_url/application_id/unknown keys.
            safe_cfg = {k: v for k, v in raw_cfg.items() if k in allowed_cfg_keys}
            enriched.append(
                {
                    **inst,
                    "config": safe_cfg,
                    "config_json": json.dumps(safe_cfg),
                    "accounts_count": account_counts.get(inst_id, 0),
                    "has_session_id": has_session,
                    "is_fresh_24h": runtime.repo.is_institution_fresh(inst),
                    "has_credentials": _credentials_present(
                        inst,
                        runtime.secrets,
                        shared_eb_has_key=shared_eb_has_key,
                        shared_eb_app_id=shared_eb_app_id,
                        has_eb_session=has_session if is_eb else None,
                        shared_plaid_client_id=shared_plaid_client_id,
                        shared_plaid_secret=shared_plaid_secret,
                        shared_plaid_sandbox_secret=shared_plaid_sandbox_secret,
                    ),
                }
            )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for inst in enriched:
            grouped.setdefault(inst["country_group"], []).append(inst)

        payload: dict[str, Any] = {
            "data_mode": "demo" if runtime.demo else "live",
            "imports_dir": str(runtime.imports_dir),
            "backups_dir": str(runtime.backups_dir),
            "current_schema_version": CURRENT_SCHEMA_VERSION,
            "ip_preflight_enabled": runtime.profile.ip_preflight_enabled,
            "country_groups": {k: v.model_dump() for k, v in runtime.profile.country_groups.items()},
            "institutions": enriched,
            "institutions_by_country": grouped,
            "shared_enable_banking": shared_eb_status,
            "shared_plaid": shared_plaid_status,
            "gdrive_folders": [f.model_dump() for f in runtime.profile.gdrive_folders],
            "gdrive_standalone_oauth_configured": runtime.secrets.has_secret("gdrive_oauth", "token_json"),
            "recent_documents": runtime.repo.list_ingested_documents(limit=25, include_preview=False),
            "recent_sync_runs": runtime.repo.list_recent_sync_runs(limit=10),
        }
        if include_ui_config:
            gdrive_dump = [f.model_dump(mode="json") for f in runtime.profile.gdrive_folders]
            checklist = build_credential_setup_checklist(institutions, gdrive_dump, runtime.secrets)
            payload["credential_setup_checklist"] = checklist
            payload["credential_setup_summary"] = summarize_credential_checklist(checklist)
            payload["backups"] = list_available_backups(runtime.backups_dir, runtime.imports_dir)
        return payload

    # ── Model + App Tools (Phase 1) ───────────────────────────────────────

    dashboard_tool_description = (
        "Open or update the interactive Financial Planner side-pane / sidebar dashboard. "
        "All arguments are optional so Antigravity entrypoint launches work with `{}`. "
        "Returns a concise text summary for the LLM (`content`) and structured data for the UI."
        if register_app_tools
        else (
            "Return a Financial Planner dashboard summary (net worth, rebalancing drift, connections, "
            "and optional tab snapshot). Interactive dashboard UI rendering is Antigravity-only; "
            "in Claude Code this tool returns text and structured summary data only."
        )
    )

    @mcp.tool(
        name="open_financial_dashboard",
        title="Financial Planner",
        description=dashboard_tool_description,
        meta=DASHBOARD_META if register_app_tools else None,
    )
    def open_financial_dashboard(
        tab: str = "overview",
        currency: str | None = None,
    ) -> ToolResult:
        """Open or update the Financial Planner dashboard (or return a text/structured summary in chat-only hosts)."""
        runtime.reload_live_profile_if_changed()
        req_ccy = (currency or runtime.profile.base_currency or "USD").strip().upper()
        active_ccy = req_ccy if req_ccy in {"USD", "EUR"} else "USD"
        nw = compute_net_worth_summary(runtime.repo, currency=active_ccy)
        rebal = compute_rebalancing_plan(runtime.repo, contribution_usd=0.0, mode="cash_only")
        conns = _build_connections_payload()
        structured: dict[str, Any] = {
            "active_tab": tab,
            "currency": active_ccy,
            "data_mode": "demo" if runtime.demo else "live",
            "server_api_version": SERVER_API_VERSION,
            "net_worth": nw,
            "rebalancing": rebal,
            "connections": conns,
            "ticker_categories": runtime.repo.list_ticker_categories(),
            "available_categories": runtime.repo.list_available_investment_categories(),
        }
        if tab == "accounts":
            structured["accounts_overview"] = compute_accounts_overview(
                runtime.repo,
                currency=active_ccy,
                include_holdings=True,
                include_zero_balance=True,
                holdings_limit_per_account=None if register_app_tools else 25,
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
        headline = (
            f"Financial Planner ({structured['data_mode']} mode) opened on tab '{tab}' in {active_ccy}."
            if register_app_tools
            else (
                f"Financial Planner ({structured['data_mode']} mode) summary for '{tab}' in {active_ccy} "
                "(interactive dashboard UI is Antigravity-only)."
            )
        )
        summary_text = (
            f"{headline} "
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

    @mcp.tool(name="get_real_estate_summary", title="Get Real Estate & Mortgage Analytics")
    def get_real_estate_summary(
        property_id: str | None = None,
        currency: str = "USD",
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Analyze Primary Residence equity/payoff (excluded from rental NOI) and Managed/Self-Managed rental metrics across TTM, YTD, YYYY, or ALL."""
        return compute_real_estate_summary(
            runtime.repo,
            property_id=property_id,
            currency=currency,
            period=period,
        )

    def _validate_clean_slug(raw: Any, label: str) -> str:
        if not isinstance(raw, str):
            raise ValueError(f"{label} must be a 2-49 char lowercase slug (a-z, 0-9, _, -).")
        slug = raw.strip().lower().replace(" ", "_")
        if not SLUG_RE.match(slug):
            raise ValueError(f"{label} must be a 2-49 char lowercase slug (a-z, 0-9, _, -).")
        return slug

    def _validate_opt_text(raw: Any, label: str, *, max_len: int = 120) -> str | None:
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise ValueError(f"{label} must be a string or null.")
        if re.search(r"[\x00-\x1f\x7f-\x9f]", raw):
            raise ValueError(f"{label} cannot contain control characters.")
        cleaned = raw.strip()
        if not cleaned:
            return None
        if len(cleaned) > max_len:
            raise ValueError(f"{label} must be <= {max_len} characters.")
        return cleaned

    def _validate_opt_iso_date(raw: Any, label: str) -> str | None:
        cleaned = _validate_opt_text(raw, label, max_len=32)
        if cleaned is None:
            return None
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", cleaned):
            raise ValueError(f"{label} must be YYYY-MM-DD.")
        try:
            date.fromisoformat(cleaned)
        except ValueError as exc:
            raise ValueError(f"{label} must be a valid YYYY-MM-DD calendar date.") from exc
        return cleaned

    def _validate_portal_upsert(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Portal payload must be an object.")
        portal_id = _validate_clean_slug(payload.get("id"), "Portal id")
        allowed_hints = {"auto", "appfolio_pdf", "propertyware_pdf", "mortgage_pdf", "hoa_statement", "tax_doc_pdf"}

        linked_prop_ids: list[str] | None = None
        if "linked_property_ids" in payload and payload["linked_property_ids"] is not None:
            raw_linked = payload["linked_property_ids"]
            if not isinstance(raw_linked, list) or not all(isinstance(x, str) for x in raw_linked):
                raise ValueError("linked_property_ids must be a list of property ID strings.")
            linked_prop_ids = [x.strip() for x in raw_linked if x.strip()]

        with runtime.repo.immediate_transaction() as conn:
            existing = runtime.repo.get_property_portal(portal_id, conn=conn)

            if existing is None or payload.get("name") is not None:
                name = _validate_opt_text(payload.get("name"), "Portal name", max_len=120)
                if not name:
                    raise ValueError("Portal name cannot be empty.")
            else:
                name = str(existing["name"])

            if existing is None or payload.get("portal_kind") is not None:
                raw_kind = payload.get("portal_kind")
                portal_kind = (
                    "property_manager"
                    if (existing is None and raw_kind is None)
                    else str(raw_kind).strip().lower()
                )
                if portal_kind not in ALLOWED_PORTAL_KINDS:
                    raise ValueError(
                        f"Unsupported portal_kind '{portal_kind}'. Expected one of {sorted(ALLOWED_PORTAL_KINDS)}."
                    )
            else:
                portal_kind = str(existing["portal_kind"])

            if existing is None or payload.get("portal_url") is not None:
                portal_url = _validate_portal_url(payload.get("portal_url"))
                if not portal_url:
                    raise ValueError("portal_url is required and must be a valid http:// or https:// URL.")
            else:
                portal_url = str(existing["portal_url"])

            data: dict[str, Any] = {
                "id": portal_id,
                "name": name,
                "portal_kind": portal_kind,
                "portal_url": portal_url,
                "active": True,
            }

            platform: str | None = existing.get("platform") if existing else None
            if "platform" in payload or existing is None:
                raw_plat = _validate_opt_text(payload.get("platform"), "platform", max_len=40)
                platform = raw_plat.lower() if raw_plat else None
                data["platform"] = platform

            eff_country = str(existing.get("country_group") or "US") if existing else "US"
            if existing is None or payload.get("country_group") is not None:
                raw_cg = payload.get("country_group")
                country_group = "US" if (existing is None and raw_cg is None) else str(raw_cg).strip().upper()
                if not re.match(r"^[A-Z0-9_-]{2,16}$", country_group):
                    raise ValueError("country_group must be a 2-16 char uppercase code (e.g. 'US', 'ES', 'GLOBAL').")
                eff_country = country_group
                data["country_group"] = country_group
                if country_group == "GLOBAL":
                    data["require_vpn_match"] = False

            if existing is None or payload.get("require_vpn_match") is not None:
                data["require_vpn_match"] = (
                    False
                    if eff_country == "GLOBAL"
                    else (
                        _parse_strict_bool(payload["require_vpn_match"], field="require_vpn_match")
                        if payload.get("require_vpn_match") is not None
                        else True
                    )
                )

            if existing is None or payload.get("parser_hint") is not None:
                raw_hint = payload.get("parser_hint")
                parser_hint = "auto" if (existing is None and raw_hint is None) else str(raw_hint).strip().lower()
                if parser_hint not in allowed_hints:
                    raise ValueError(f"Unsupported parser_hint '{parser_hint}'. Expected one of {sorted(allowed_hints)}.")
                data["parser_hint"] = parser_hint

            if "notes" in payload:
                data["notes"] = _validate_opt_text(payload.get("notes"), "notes", max_len=300)

            # Clear stale cross-kind FKs if portal_kind changed on an existing portal
            if existing is not None and str(existing["portal_kind"]) != portal_kind:
                if existing["portal_kind"] == "property_manager":
                    conn.execute("UPDATE properties SET pm_portal_id = NULL WHERE pm_portal_id = ?", (portal_id,))
                elif existing["portal_kind"] == "hoa":
                    conn.execute("UPDATE properties SET hoa_portal_id = NULL WHERE hoa_portal_id = ?", (portal_id,))
                elif (
                    existing["portal_kind"] in {"mortgage_servicer", "other"}
                    and portal_kind not in {"mortgage_servicer", "other"}
                ):
                    conn.execute("UPDATE mortgages SET portal_id = NULL WHERE portal_id = ?", (portal_id,))

            portal = runtime.repo.upsert_property_portal(data, conn=conn)

            if linked_prop_ids is not None and portal_kind in {"property_manager", "hoa"}:
                for pid in linked_prop_ids:
                    prow = conn.execute(
                        "SELECT property_role FROM properties WHERE id = ? AND active = 1",
                        (pid,),
                    ).fetchone()
                    if prow is None:
                        raise ValueError(f"Linked property '{pid}' not found.")
                    if portal_kind == "property_manager" and str(prow["property_role"]).lower() == "primary_residence":
                        raise ValueError(f"Primary residence '{pid}' cannot be linked to a property manager portal.")
                if portal_kind == "property_manager":
                    conn.execute("UPDATE properties SET pm_portal_id = NULL WHERE pm_portal_id = ?", (portal_id,))
                    for pid in linked_prop_ids:
                        conn.execute("UPDATE properties SET pm_portal_id = ? WHERE id = ?", (portal_id, pid))
                        if platform:
                            conn.execute(
                                "UPDATE properties SET property_manager = COALESCE(NULLIF(TRIM(property_manager), ''), ?) WHERE id = ?",
                                (platform, pid),
                            )
                else:
                    conn.execute("UPDATE properties SET hoa_portal_id = NULL WHERE hoa_portal_id = ?", (portal_id,))
                    for pid in linked_prop_ids:
                        conn.execute("UPDATE properties SET hoa_portal_id = ? WHERE id = ?", (portal_id, pid))
        return portal

    def _validate_property_upsert(
        payload: dict[str, Any],
        *,
        persist_net_worth: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Property payload must be an object.")
        prop_id = _validate_clean_slug(payload.get("id"), "Property id")

        with runtime.repo.immediate_transaction() as conn:
            existing = runtime.repo.get_property(prop_id, conn=conn)

            if existing is None or payload.get("name") is not None:
                name = _validate_opt_text(payload.get("name"), "Property name", max_len=120)
                if not name:
                    raise ValueError("Property name cannot be empty.")
            else:
                name = str(existing["name"])

            if existing is None or payload.get("property_role") is not None:
                raw_role = payload.get("property_role")
                role = "managed_rental" if (existing is None and raw_role is None) else str(raw_role).strip().lower()
                if role not in ALLOWED_PROPERTY_ROLES:
                    raise ValueError(
                        f"Unsupported property_role '{role}'. Expected one of {sorted(ALLOWED_PROPERTY_ROLES)}."
                    )
            else:
                role = str(existing["property_role"])

            if existing is None or payload.get("country") is not None:
                raw_country = payload.get("country")
                country = "US" if (existing is None and raw_country is None) else str(raw_country).strip().upper()
                if len(country) != 2 or not country.isalpha():
                    raise ValueError("country must be a 2-letter ISO-3166 code (e.g. 'US', 'ES').")
            else:
                country = str(existing["country"])

            data: dict[str, Any] = {
                "id": prop_id,
                "name": name,
                "property_role": role,
                "country": country,
                "active": True,
            }

            if existing is None or payload.get("currency") is not None:
                raw_ccy = payload.get("currency")
                ccy = "USD" if (existing is None and raw_ccy is None) else str(raw_ccy).strip().upper()
                if len(ccy) != 3 or not ccy.isalpha():
                    raise ValueError("currency must be a 3-letter ISO-4217 code (e.g. 'USD', 'EUR').")
                data["currency"] = ccy

            if payload.get("estimated_value") is not None:
                data["estimated_value"] = _parse_non_negative_float(
                    payload.get("estimated_value"), field="estimated_value", default=0.0, max_value=1e12
                )
            if payload.get("monthly_rent_target") is not None:
                data["monthly_rent_target"] = _parse_non_negative_float(
                    payload.get("monthly_rent_target"), field="monthly_rent_target", default=0.0, max_value=1e12
                )
            if payload.get("annual_property_tax") is not None:
                data["annual_property_tax"] = _parse_non_negative_float(
                    payload.get("annual_property_tax"), field="annual_property_tax", default=0.0, max_value=1e12
                )
            if payload.get("annual_insurance") is not None:
                data["annual_insurance"] = _parse_non_negative_float(
                    payload.get("annual_insurance"), field="annual_insurance", default=0.0, max_value=1e12
                )
            if payload.get("monthly_hoa") is not None:
                data["monthly_hoa"] = _parse_non_negative_float(
                    payload.get("monthly_hoa"), field="monthly_hoa", default=0.0, max_value=1e12
                )
            if "valuation_as_of" in payload:
                data["valuation_as_of"] = _validate_opt_iso_date(payload.get("valuation_as_of"), "valuation_as_of")
            if "property_manager" in payload:
                data["property_manager"] = _validate_opt_text(payload.get("property_manager"), "property_manager", max_len=80)
            if "hoa_name" in payload:
                data["hoa_name"] = _validate_opt_text(payload.get("hoa_name"), "hoa_name", max_len=120)

            if payload.get("hoa_billing_frequency") is not None:
                hoa_freq = str(payload.get("hoa_billing_frequency")).strip().lower()
                if hoa_freq not in ALLOWED_HOA_BILLING_FREQUENCIES:
                    raise ValueError(f"Unsupported hoa_billing_frequency '{hoa_freq}'.")
                data["hoa_billing_frequency"] = hoa_freq
            if payload.get("hoa_paid_by") is not None:
                hoa_paid_by = str(payload.get("hoa_paid_by")).strip().lower()
                if hoa_paid_by not in ALLOWED_HOA_PAID_BY:
                    raise ValueError(f"Unsupported hoa_paid_by '{hoa_paid_by}'.")
                data["hoa_paid_by"] = hoa_paid_by
            if payload.get("tax_insurance_paid_by") is not None:
                tax_ins_paid_by = str(payload.get("tax_insurance_paid_by")).strip().lower()
                if tax_ins_paid_by not in ALLOWED_TAX_INS_PAID_BY:
                    raise ValueError(f"Unsupported tax_insurance_paid_by '{tax_ins_paid_by}'.")
                data["tax_insurance_paid_by"] = tax_ins_paid_by

            if "pm_portal_id" in payload:
                pm_portal_id = _validate_opt_text(payload.get("pm_portal_id"), "pm_portal_id", max_len=60)
                if pm_portal_id:
                    if role == "primary_residence":
                        raise ValueError("Primary residences cannot be linked to a property manager portal.")
                    pt = runtime.repo.get_property_portal(pm_portal_id, conn=conn)
                    if pt is None or not pt.get("active"):
                        raise ValueError(f"Property manager portal '{pm_portal_id}' not found.")
                    if pt["portal_kind"] != "property_manager":
                        raise ValueError(
                            f"Portal '{pm_portal_id}' has kind '{pt['portal_kind']}', expected 'property_manager'."
                        )
                data["pm_portal_id"] = pm_portal_id

            switched_to_primary = (
                role == "primary_residence"
                and existing is not None
                and str(existing.get("property_role") or "").strip().lower() != "primary_residence"
            )
            if switched_to_primary:
                # Switching rental -> primary_residence clears stale PM & rent-target fields cleanly
                if "pm_portal_id" not in data:
                    data["pm_portal_id"] = None
                if "property_manager" not in payload:
                    data["property_manager"] = None
                if payload.get("monthly_rent_target") is None:
                    data["monthly_rent_target"] = 0.0

            if "hoa_portal_id" in payload:
                hoa_portal_id = _validate_opt_text(payload.get("hoa_portal_id"), "hoa_portal_id", max_len=60)
                if hoa_portal_id:
                    pt = runtime.repo.get_property_portal(hoa_portal_id, conn=conn)
                    if pt is None or not pt.get("active"):
                        raise ValueError(f"HOA portal '{hoa_portal_id}' not found.")
                    if pt["portal_kind"] != "hoa":
                        raise ValueError(f"Portal '{hoa_portal_id}' has kind '{pt['portal_kind']}', expected 'hoa'.")
                data["hoa_portal_id"] = hoa_portal_id

            if "statement_match_aliases" in payload:
                data["statement_match_aliases"] = normalize_property_aliases(payload.get("statement_match_aliases"))

            saved = runtime.repo.upsert_property(data, conn=conn)
        if persist_net_worth:
            compute_net_worth_summary(runtime.repo, persist_snapshot=True)
        return saved

    def _validate_mortgage_upsert(
        payload: dict[str, Any],
        *,
        persist_net_worth: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Mortgage payload must be an object.")
        mtg_id = _validate_clean_slug(payload.get("id"), "Mortgage id")

        with runtime.repo.immediate_transaction() as conn:
            existing = runtime.repo.get_mortgage(mtg_id, conn=conn)

            if existing is None or payload.get("property_id") is not None:
                prop_id = _validate_opt_text(payload.get("property_id"), "property_id", max_len=60)
                if not prop_id:
                    raise ValueError("property_id is required.")
                if existing is not None and str(existing["property_id"]) != prop_id:
                    raise ValueError(
                        f"Mortgage '{mtg_id}' belongs to property '{existing['property_id']}', "
                        f"and cannot be reassigned to '{prop_id}'."
                    )
            else:
                prop_id = str(existing["property_id"])

            prop_row = runtime.repo.get_property(prop_id, conn=conn)
            if prop_row is None or not prop_row.get("active", True):
                raise ValueError(f"Property '{prop_id}' not found.")

            data: dict[str, Any] = {
                "id": mtg_id,
                "property_id": prop_id,
                "active": True,
            }

            if "servicer" in payload:
                data["servicer"] = _validate_opt_text(payload.get("servicer"), "servicer", max_len=120)
            if "portal_id" in payload:
                portal_id = _validate_opt_text(payload.get("portal_id"), "portal_id", max_len=60)
                if portal_id:
                    pt = runtime.repo.get_property_portal(portal_id, conn=conn)
                    if pt is None or not pt.get("active"):
                        raise ValueError(f"Mortgage portal '{portal_id}' not found.")
                    if pt["portal_kind"] not in {"mortgage_servicer", "other"}:
                        raise ValueError(
                            f"Portal '{portal_id}' has kind '{pt['portal_kind']}', expected 'mortgage_servicer'."
                        )
                data["portal_id"] = portal_id
            if existing is None or payload.get("currency") is not None:
                raw_ccy = payload.get("currency")
                default_prop_ccy = str(prop_row.get("currency") or "USD").strip().upper()
                ccy = default_prop_ccy if (existing is None and raw_ccy is None) else str(raw_ccy).strip().upper()
                if len(ccy) != 3 or not ccy.isalpha():
                    raise ValueError("currency must be a 3-letter ISO-4217 code.")
                data["currency"] = ccy
            if payload.get("principal_balance") is not None:
                data["principal_balance"] = _parse_non_negative_float(
                    payload.get("principal_balance"), field="principal_balance", default=0.0, max_value=1e12
                )
            if payload.get("interest_rate_pct") is not None:
                data["interest_rate_pct"] = _parse_non_negative_float(
                    payload.get("interest_rate_pct"), field="interest_rate_pct", default=0.0, max_value=50.0
                )
            if payload.get("monthly_pi") is not None:
                data["monthly_pi"] = _parse_non_negative_float(
                    payload.get("monthly_pi"), field="monthly_pi", default=0.0, max_value=1e12
                )
            if payload.get("monthly_escrow") is not None:
                data["monthly_escrow"] = _parse_non_negative_float(
                    payload.get("monthly_escrow"), field="monthly_escrow", default=0.0, max_value=1e12
                )
            if "escrow_balance" in payload:
                data["escrow_balance"] = (
                    _parse_signed_float(payload.get("escrow_balance"), field="escrow_balance", min_value=-1e12, max_value=1e12)
                    if payload.get("escrow_balance") not in (None, "")
                    else None
                )
            if "maturity_date" in payload:
                data["maturity_date"] = _validate_opt_iso_date(payload.get("maturity_date"), "maturity_date")
            if "balance_as_of" in payload:
                data["balance_as_of"] = _validate_opt_iso_date(payload.get("balance_as_of"), "balance_as_of")
            if "loan_suffix" in payload:
                data["loan_suffix"] = (
                    normalize_loan_suffix(payload.get("loan_suffix"))
                    if payload.get("loan_suffix") not in (None, "")
                    else None
                )
            if payload.get("escrow_includes_tax") is not None:
                data["escrow_includes_tax"] = _parse_strict_bool(
                    payload["escrow_includes_tax"], field="escrow_includes_tax"
                )
            if payload.get("escrow_includes_insurance") is not None:
                data["escrow_includes_insurance"] = _parse_strict_bool(
                    payload["escrow_includes_insurance"], field="escrow_includes_insurance"
                )

            runtime.repo.upsert_mortgage(data, conn=conn)
            saved = runtime.repo.get_mortgage(mtg_id, conn=conn)
            if saved is None:
                raise RuntimeError(f"Mortgage {mtg_id!r} missing after upsert.")
        if persist_net_worth:
            compute_net_worth_summary(runtime.repo, persist_snapshot=True)
        return saved

    def _validate_ledger_entries_upsert(payload: dict[str, Any]) -> list[int]:
        if not isinstance(payload, dict):
            raise ValueError("Ledger entry payload must be an object.")
        if "entries" in payload and payload["entries"] is not None:
            if not isinstance(payload["entries"], list):
                raise ValueError("entries must be a list of ledger entry objects.")
            raw_items = payload["entries"]
        else:
            raw_items = [payload]
        if not raw_items:
            raise ValueError("Provide at least one property ledger entry.")
        if len(raw_items) > 500:
            raise ValueError("Cannot record more than 500 property ledger entries per call.")

        saved_ids: list[int] = []
        with runtime.repo.immediate_transaction() as conn:
            for item in raw_items:
                if not isinstance(item, dict):
                    raise ValueError("Each ledger entry must be an object.")
                prop_id = _validate_opt_text(item.get("property_id"), "property_id", max_len=60)
                prop_row = runtime.repo.get_property(prop_id, conn=conn) if prop_id else None
                if not prop_id or prop_row is None or not prop_row.get("active", True):
                    raise ValueError(f"Property '{prop_id}' not found.")
                mtg_id = _validate_opt_text(item.get("mortgage_id"), "mortgage_id", max_len=60)
                if mtg_id:
                    mtg_row = runtime.repo.get_mortgage(mtg_id, conn=conn)
                    if mtg_row is None or not mtg_row.get("active", True):
                        raise ValueError(f"Mortgage '{mtg_id}' not found.")
                    if str(mtg_row["property_id"]) != prop_id:
                        raise ValueError(
                            f"Mortgage '{mtg_id}' belongs to property '{mtg_row['property_id']}', not '{prop_id}'."
                        )
                entry_date = _validate_opt_iso_date(item.get("entry_date"), "entry_date")
                if not entry_date:
                    raise ValueError("entry_date (YYYY-MM-DD) is required.")
                raw_pm = item.get("period_month")
                if raw_pm is not None and str(raw_pm).strip():
                    period_month = str(raw_pm).strip()
                    if not re.match(r"^(?:19|20)\d{2}-(?:0[1-9]|1[0-2])$", period_month):
                        raise ValueError("period_month must be YYYY-MM with month 01..12.")
                else:
                    period_month = entry_date[:7]
                entry_type = str(item.get("entry_type") or "").strip().lower()
                if entry_type not in ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES:
                    raise ValueError(f"Unsupported entry_type '{entry_type}'.")
                if entry_type == "rent_credit" and str(prop_row.get("property_role") or "").strip().lower() == "primary_residence":
                    raise ValueError(
                        f"Property '{prop_id}' is a primary_residence and cannot record rental 'rent_credit' entries."
                    )
                default_prop_ccy = str(prop_row.get("currency") or "USD").strip().upper()
                ccy = str(item.get("currency") or default_prop_ccy).strip().upper()
                if len(ccy) != 3 or not ccy.isalpha():
                    raise ValueError("currency must be a 3-letter ISO-4217 code.")
                amt_total = _parse_non_negative_float(
                    item.get("amount_total"), field="amount_total", default=0.0, max_value=1e12
                )
                if amt_total <= 0.0:
                    raise ValueError("amount_total must be > 0.")
                p_amt = _parse_non_negative_float(
                    item.get("principal_amount"), field="principal_amount", default=0.0, max_value=1e12
                )
                i_amt = _parse_non_negative_float(
                    item.get("interest_amount"), field="interest_amount", default=0.0, max_value=1e12
                )
                e_amt = _parse_non_negative_float(
                    item.get("escrow_amount"), field="escrow_amount", default=0.0, max_value=1e12
                )
                f_amt = _parse_non_negative_float(
                    item.get("fee_amount"), field="fee_amount", default=0.0, max_value=1e12
                )
                end_bal = (
                    _parse_signed_float(
                        item.get("ending_balance"), field="ending_balance", min_value=-1e12, max_value=1e12
                    )
                    if item.get("ending_balance") not in (None, "")
                    else None
                )
                payee = _validate_opt_text(item.get("payee"), "payee", max_len=120)
                desc = _validate_opt_text(item.get("description"), "description", max_len=240)
                ext_ref = _validate_opt_text(item.get("external_ref"), "external_ref", max_len=120)
                src = _validate_opt_text(item.get("source"), "source", max_len=40) or "manual"
                entry_id = runtime.repo.upsert_property_ledger_entry(
                    {
                        "property_id": prop_id,
                        "mortgage_id": mtg_id,
                        "entry_date": entry_date,
                        "period_month": period_month,
                        "entry_type": entry_type,
                        "currency": ccy,
                        "amount_total": amt_total,
                        "principal_amount": p_amt,
                        "interest_amount": i_amt,
                        "escrow_amount": e_amt,
                        "fee_amount": f_amt,
                        "ending_balance": end_bal,
                        "payee": payee,
                        "description": desc,
                        "external_ref": ext_ref,
                        "source": src,
                    },
                    conn=conn,
                )
                saved_ids.append(entry_id)
        return saved_ids

    @mcp.tool(name="manage_real_estate_asset", title="Manage Local Real Estate Records")
    def manage_real_estate_asset(
        action: Literal["upsert_property", "upsert_mortgage", "upsert_portal", "record_ledger_entries"],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Strictly local SQLite upsert for properties, mortgages, real estate portals, and verified HOA/mortgage ledger entries."""
        if action == "upsert_portal":
            portal = _validate_portal_upsert(payload)
            return {"status": "saved", "action": action, "portal": portal}
        if action == "upsert_property":
            prop = _validate_property_upsert(payload)
            return {"status": "saved", "action": action, "property": prop}
        if action == "upsert_mortgage":
            mtg = _validate_mortgage_upsert(payload)
            return {"status": "saved", "action": action, "mortgage": mtg}
        if action == "record_ledger_entries":
            ids = _validate_ledger_entries_upsert(payload)
            return {"status": "saved", "action": action, "recorded_count": len(ids), "entry_ids": ids}
        raise ValueError(f"Unsupported action '{action}'.")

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

    @mcp.tool(name="get_connections_status", title="Get Financial Connections Status")
    def get_connections_status(country: str | None = None) -> dict[str, Any]:
        """List configured financial institutions, linked Google Drive folders, freshness, and consent status."""
        runtime.reload_live_profile_if_changed()
        return _build_connections_payload(country=country)

    @mcp.tool(name="sync_sources", title="Sync Financial Sources (On-Demand)")
    async def sync_sources(
        country: str | None = None,
        institution_ids: list[str] | None = None,
        force: bool = False,
        skip_vpn_check: bool = False,
    ) -> dict[str, Any]:
        """Run VPN-safe, daily-cached read-only sync for a country group or specific institutions."""
        with runtime._lifecycle_lock:
            runtime.reload_live_profile_if_changed()
            runtime._active_sync_count += 1
            mode_demo = runtime.demo
            start_epoch = runtime._restore_epoch[mode_demo]
            target_repo = runtime.repo
            orch = runtime.orchestrator
        try:
            result = await orch.run_sync(
                country=country,
                institution_ids=institution_ids,
                force=force,
                skip_vpn_check=skip_vpn_check,
            )
            if any(r["status"] == "ok" for r in result.get("results", [])):
                with runtime._lifecycle_lock:
                    if runtime._restore_epoch[mode_demo] == start_epoch:
                        compute_net_worth_summary(target_repo, persist_snapshot=True)
            return result
        finally:
            with runtime._lifecycle_lock:
                runtime._active_sync_count = max(0, runtime._active_sync_count - 1)

    @mcp.tool(name="import_sheets_bootstrap", title="Import Google Sheets Bootstrap (Read-Only)")
    async def import_sheets_bootstrap(
        net_worth_json_path: str | None = None,
        tmoap_json_path: str | None = None,
        setup_json_path: str | None = None,
        rebalancing_json_path: str | None = None,
        dedup_tickers: list[str] | None = None,
    ) -> dict[str, Any]:
        """One-time strictly read-only migration from exported `gsheets readonly` JSON inside the planner's `imports_dir` (reported by `get_connections_status`)."""
        nw_path = (
            net_worth_json_path.strip()
            if isinstance(net_worth_json_path, str) and net_worth_json_path.strip()
            else None
        )
        tmoap_path = (
            tmoap_json_path.strip()
            if isinstance(tmoap_json_path, str) and tmoap_json_path.strip()
            else None
        )
        setup_path = (
            setup_json_path.strip()
            if isinstance(setup_json_path, str) and setup_json_path.strip()
            else None
        )
        rebal_path = (
            rebalancing_json_path.strip()
            if isinstance(rebalancing_json_path, str) and rebalancing_json_path.strip()
            else None
        )
        if not any((nw_path, tmoap_path, setup_path, rebal_path)):
            raise ValueError(
                "Provide at least one of net_worth_json_path, tmoap_json_path, "
                "setup_json_path, or rebalancing_json_path"
            )

        # Pre-validate confinement, file existence, and JSON readability for ALL paths before mutating state
        def _precheck_json(raw_p: str | None, label: str) -> Path | None:
            if raw_p is None:
                return None
            resolved = resolve_confined_path(raw_p, runtime.imports_dir)
            if not resolved.is_file():
                raise ValueError(f"{label} file not found inside imports directory: '{resolved.name}'.")
            try:
                parsed_json = json.loads(resolved.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"{label} is not a readable UTF-8 JSON file: {exc}") from exc
            if not (
                isinstance(parsed_json, list)
                or (isinstance(parsed_json, dict) and isinstance(parsed_json.get("values"), list))
            ):
                raise ValueError(f"Unsupported JSON sheet export format in {resolved.name}")
            return resolved

        rebal_resolved = _precheck_json(rebal_path, "rebalancing_json_path")
        nw_resolved = _precheck_json(nw_path, "net_worth_json_path")
        setup_resolved = _precheck_json(setup_path, "setup_json_path")
        tmoap_resolved = _precheck_json(tmoap_path, "tmoap_json_path")

        with runtime._lifecycle_lock:
            runtime._active_sync_count += 1
            mode_demo = runtime.demo
            start_epoch = runtime._restore_epoch[mode_demo]
            target_repo = runtime.repo
            orch = runtime.orchestrator
        try:
            # Parse & validate rebalancing targets upfront (without mutating SQLite or profile.yaml yet)
            # and fail fast if live profile.yaml on disk is corrupt before running any SQLite imports.
            validated_targets: list[AllocationTargetConfig] = []
            rebal_warnings: list[str] = []
            if rebal_resolved is not None:
                rebal_parsed = parse_rebalancing_targets_with_warnings(
                    rebal_resolved,
                    allowed_root=runtime.imports_dir,
                    known_categories=target_repo.list_available_investment_categories(),
                )
                imported_targets = list(rebal_parsed.get("targets") or [])
                rebal_warnings = list(rebal_parsed.get("warnings") or [])
                if imported_targets:
                    validated_targets = [AllocationTargetConfig.model_validate(t) for t in imported_targets]
                    runtime.validate_live_profile_on_disk()

            pre_prices: KnownPriceSnapshot = {}
            pre_unpriced_keys: set[tuple[str, str, str]] = set()
            if tmoap_resolved is not None:
                pre_prices = target_repo.snapshot_known_holding_prices()
                pre_unpriced_keys = {
                    (str(h["account_id"]), str(h["as_of_date"]), str(h["normalized_ticker"]))
                    for h in target_repo.list_latest_holdings(primary_only=False)
                    if is_unpriced_holding(h)
                }

            summary: dict[str, Any] = {"status": "ok", "read_only": True}
            if nw_resolved is not None:
                summary["net_worth"] = import_net_worth_totals_json(
                    target_repo,
                    nw_resolved,
                    allowed_root=runtime.imports_dir,
                )
            if setup_resolved is not None:
                summary["setup"] = import_tmoap_setup_json(
                    target_repo,
                    setup_resolved,
                    allowed_root=runtime.imports_dir,
                )
            if tmoap_resolved is not None:
                portfolio_res = import_tmoap_holdings_json(
                    target_repo,
                    tmoap_resolved,
                    rebalancing_json_path=None,
                    dedup_tickers=set(dedup_tickers or []),
                    allowed_root=runtime.imports_dir,
                )
                if rebal_resolved is not None:
                    portfolio_res["targets_imported"] = len(validated_targets)
                summary["portfolio"] = portfolio_res

            # Commit allocation targets LAST, strictly after net_worth/setup/tmoap imports succeed,
            # so any failure in earlier imports leaves existing targets in profile.yaml & SQLite untouched.
            if rebal_resolved is not None:
                if validated_targets:
                    if setup_resolved is not None or tmoap_resolved is not None:
                        post_known = target_repo.list_available_investment_categories()
                        validated_targets = [
                            t.model_copy(
                                update={
                                    "category": canonicalize_investment_category(
                                        t.category, known_categories=post_known
                                    )
                                }
                            )
                            for t in validated_targets
                        ]

                    def _sync_imported_targets(profile: UserProfile) -> UserProfile:
                        data = profile.model_dump(mode="json")
                        data["allocation_targets"] = [t.model_dump(mode="json") for t in validated_targets]
                        return UserProfile.model_validate(data)

                    runtime.mutate_active_profile(_sync_imported_targets, force_sync_targets=True)
                rebal_summary: dict[str, Any] = {
                    "targets_imported": len(validated_targets),
                    "warnings": list(rebal_warnings),
                }
                summary["rebalancing_targets"] = rebal_summary
                summary["targets_imported"] = len(validated_targets)
                if rebal_warnings:
                    summary["rebalancing_warnings"] = list(rebal_warnings)

            combined_warnings = [*(summary.get("setup", {}).get("warnings") or []), *rebal_warnings]
            if combined_warnings:
                summary["warnings"] = combined_warnings
            elif rebal_resolved is not None:
                summary["warnings"] = []

            if tmoap_resolved is not None:
                price_res = await runtime.resolve_unpriced_holdings_after_write(
                    repo=target_repo,
                    orchestrator=orch,
                    is_demo=mode_demo,
                    pre_snapshot=pre_prices,
                    pre_unpriced_keys=pre_unpriced_keys,
                    explicit_sources={"sheets_bootstrap"},
                )
                if price_res is not None:
                    summary["price_resolution"] = price_res
                    if price_res.get("warnings"):
                        combined_warnings = [*combined_warnings, *price_res["warnings"]]
                        summary["warnings"] = combined_warnings

            if nw_resolved is not None or tmoap_resolved is not None:
                with runtime._lifecycle_lock:
                    if runtime._restore_epoch[mode_demo] == start_epoch:
                        compute_net_worth_summary(target_repo, persist_snapshot=True)
            return summary
        finally:
            with runtime._lifecycle_lock:
                runtime._active_sync_count = max(0, runtime._active_sync_count - 1)

    @mcp.tool(name="ingest_documents", title="Ingest Financial Statements")
    async def ingest_documents(
        source: Literal["gdrive", "local_import", "browser_download"] = "gdrive",
        manifest: list[dict[str, Any]] | None = None,
        folder_path: str | None = None,
        portal_id: str | None = None,
        property_id: str | None = None,
        parser_hint: str | None = None,
        reprocess_needs_review: StrictBool = False,
    ) -> dict[str, Any]:
        """Deduplicate and parse downloaded PDF/CSV/OFX/XLSX statements strictly within the planner's `imports_dir` (reported by `get_connections_status`)."""
        if not isinstance(reprocess_needs_review, bool):
            raise ValueError("reprocess_needs_review must be a boolean.")
        if manifest is not None and len(manifest) > 200:
            raise ValueError("manifest cannot exceed 200 items per call.")
        items: list[dict[str, Any]] = []
        for raw_entry in manifest or []:
            if not isinstance(raw_entry, dict):
                raise ValueError("Every manifest entry must be a JSON object.")
            items.append(dict(raw_entry))
        if folder_path:
            confined_dir = resolve_confined_path(folder_path, runtime.imports_dir)
            if confined_dir.is_dir():
                scanned = 0
                for child in sorted(confined_dir.rglob("*")):
                    if child.is_file() and child.suffix.lower() in {".pdf", ".csv", ".tsv", ".ofx", ".qfx", ".xlsx"}:
                        scanned += 1
                        if scanned > 200:
                            break
                        items.append({"local_path": str(child), "filename": child.name})
        for entry in items:
            if portal_id and "portal_id" not in entry:
                entry["portal_id"] = portal_id
            if property_id and "property_id" not in entry:
                entry["property_id"] = property_id
            if parser_hint and "parser_hint" not in entry:
                entry["parser_hint"] = parser_hint
        with runtime._lifecycle_lock:
            runtime._active_sync_count += 1
            mode_demo = runtime.demo
            start_epoch = runtime._restore_epoch[mode_demo]
            target_repo = runtime.repo
            orch = runtime.orchestrator
        try:
            pre_prices = target_repo.snapshot_known_holding_prices()
            pre_unpriced_keys = {
                (str(h["account_id"]), str(h["as_of_date"]), str(h["normalized_ticker"]))
                for h in target_repo.list_latest_holdings(primary_only=False)
                if is_unpriced_holding(h)
            }
            parsed_doc_ids: list[int] = []
            result = ingest_document_manifest(
                target_repo,
                source=source,
                manifest=items,
                allowed_root=runtime.imports_dir,
                reprocess_needs_review=reprocess_needs_review,
                out_parsed_doc_ids=parsed_doc_ids,
            )
            if result["parsed"] > 0:
                touched_holding_keys: set[tuple[str, str, str]] = set()
                if parsed_doc_ids:
                    placeholders = ",".join("?" for _ in parsed_doc_ids)
                    with target_repo.connect() as conn:
                        touched_rows = conn.execute(
                            f"SELECT account_id, as_of_date, normalized_ticker FROM holdings "  # noqa: S608
                            f"WHERE source_document_id IN ({placeholders})",
                            parsed_doc_ids,
                        ).fetchall()
                    touched_holding_keys = {
                        (str(r["account_id"]), str(r["as_of_date"]), str(r["normalized_ticker"]))
                        for r in touched_rows
                    }
                if touched_holding_keys:
                    price_res = await runtime.resolve_unpriced_holdings_after_write(
                        repo=target_repo,
                        orchestrator=orch,
                        is_demo=mode_demo,
                        pre_snapshot=pre_prices,
                        pre_unpriced_keys=pre_unpriced_keys,
                        explicit_keys=touched_holding_keys,
                        strict_explicit=True,
                    )
                    if price_res is not None:
                        result["price_resolution"] = price_res
                with runtime._lifecycle_lock:
                    if runtime._restore_epoch[mode_demo] == start_epoch:
                        compute_net_worth_summary(target_repo, persist_snapshot=True)
            return result
        finally:
            with runtime._lifecycle_lock:
                runtime._active_sync_count = max(0, runtime._active_sync_count - 1)

    @mcp.tool(name="record_parsed_statement", title="Commit Verified Statement Data")
    async def record_parsed_statement(
        document_id: StrictInt,
        record_type: Literal[
            "property_cashflow",
            "mortgage_update",
            "property_ledger_entry",
            "holding_snapshot",
            "tax_document_summary",
        ],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Commit user-verified structured fields extracted from a `needs_review` document."""
        if isinstance(document_id, bool) or not isinstance(document_id, int) or not (1 <= document_id <= _SQLITE_MAX_INT64):
            raise ValueError("document_id must be a positive 64-bit integer.")
        with runtime._lifecycle_lock:
            runtime._active_sync_count += 1
            mode_demo = runtime.demo
            start_epoch = runtime._restore_epoch[mode_demo]
            target_repo = runtime.repo
            orch = runtime.orchestrator
        try:
            pre_prices: KnownPriceSnapshot = {}
            pre_unpriced_keys: set[tuple[str, str, str]] = set()
            if record_type == "holding_snapshot":
                pre_prices = target_repo.snapshot_known_holding_prices()
                pre_unpriced_keys = {
                    (str(h["account_id"]), str(h["as_of_date"]), str(h["normalized_ticker"]))
                    for h in target_repo.list_latest_holdings(primary_only=False)
                    if is_unpriced_holding(h)
                }
            res = commit_reviewed_statement(
                target_repo,
                document_id=document_id,
                record_type=record_type,
                payload=payload,
            )
            if record_type == "holding_snapshot":
                snap_summary = res.get("summary") or {}
                explicit_snap_keys: set[tuple[str, str, str]] = set()
                snap_key: tuple[str, str, str] | None = None
                if snap_summary.get("account_id") and snap_summary.get("as_of_date") and snap_summary.get("ticker"):
                    snap_key = (
                        str(snap_summary["account_id"]),
                        str(snap_summary["as_of_date"]),
                        normalize_ticker_for_yahoo(str(snap_summary["ticker"])),
                    )
                    explicit_snap_keys.add(snap_key)
                price_res = await runtime.resolve_unpriced_holdings_after_write(
                    repo=target_repo,
                    orchestrator=orch,
                    is_demo=mode_demo,
                    pre_snapshot=pre_prices,
                    pre_unpriced_keys=pre_unpriced_keys,
                    explicit_keys=explicit_snap_keys,
                    strict_explicit=bool(explicit_snap_keys),
                )
                if price_res is not None:
                    res["price_resolution"] = price_res
                    if price_res.get("holdings_updated", 0) > 0 and snap_key is not None:
                        with target_repo.connect() as conn:
                            refreshed_row = conn.execute(
                                """
                                SELECT market_price_local, market_value_local
                                FROM holdings
                                WHERE account_id = ? AND as_of_date = ? AND normalized_ticker = ?
                                """,
                                snap_key,
                            ).fetchone()
                        if refreshed_row is not None and isinstance(res.get("summary"), dict):
                            res["summary"]["market_price_local"] = float(refreshed_row["market_price_local"])
                            res["summary"]["market_value_local"] = float(refreshed_row["market_value_local"])
                            with runtime._lifecycle_lock:
                                if runtime._restore_epoch[mode_demo] == start_epoch:
                                    target_repo.update_ingested_document_status(
                                        document_id,
                                        status="parsed",
                                        parser_used=f"verified_{record_type}",
                                        extracted_summary=res["summary"],
                                    )
            with runtime._lifecycle_lock:
                if runtime._restore_epoch[mode_demo] == start_epoch:
                    compute_net_worth_summary(target_repo, persist_snapshot=True)
            return res
        finally:
            with runtime._lifecycle_lock:
                runtime._active_sync_count = max(0, runtime._active_sync_count - 1)

    @mcp.tool(name="load_demo_data", title="Load Isolated Demo Dataset")
    def load_demo_data(reset: bool = True) -> dict[str, Any]:
        """Switch to an isolated anonymized demo ledger (`demo_ledger.db`) without touching live data."""
        with runtime._lifecycle_lock:
            runtime.assert_no_active_sync("load_demo_data")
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
        with runtime._lifecycle_lock:
            runtime.assert_no_active_sync("switch_data_mode")
            if mode == "demo":
                runtime.activate_demo_mode(reset=False)
            else:
                runtime.activate_live_mode()
        return {"status": "switched", "data_mode": "demo" if runtime.demo else "live"}

    @mcp.tool(name="export_database_backup", title="Export Database & Connections Backup (Secret-Free)")
    def export_database_backup(
        scope: Literal["full", "connections_config"] = "full",
        label: str | None = None,
    ) -> dict[str, Any]:
        """Export a strictly secret-free portable `.zip` backup to the planner's `backups_dir` (reported by `inspect_database_backup`).

        Includes `ledger.db` (WAL-safe snapshot, when `scope='full'`), `profile.yaml` (country groups,
        Google Drive folders, targets, planning assumptions), and `manifest.json` with SHA-256 checksums
        plus a Required Keys inventory for importing on another computer. For an optional passphrase-encrypted
        OS Keyring bundle (`credentials.enc`), use the Connections tab UI directly (bypasses chat).
        """
        with runtime._lifecycle_lock:
            runtime.reload_live_profile_if_changed()
            mode: Literal["live", "demo"] = "demo" if runtime.demo else "live"
            res = create_backup_archive(
                repo=runtime.repo,
                profile=runtime.profile,
                source_secrets=runtime.secrets,
                backups_dir=runtime.backups_dir,
                data_mode=mode,
                scope=scope,
                label=label,
                include_encrypted_credentials=False,
                passphrase=None,
            )
        res["encrypted_keyring_note"] = (
            "This chat export is strictly secret-free. To create a backup that also includes "
            "passphrase-encrypted OS Keyring credentials, use the Connections tab in Financial Planner."
        )
        return res

    @mcp.tool(name="inspect_database_backup", title="Inspect or List Financial Planner Backups")
    def inspect_database_backup(backup_path: str | None = None) -> dict[str, Any]:
        """List backups in the planner's `backups_dir` & `imports_dir`, or inspect a `.zip`/`.db` backup read-only.

        Reports schema version, required migrations (`v0`/`v1`/`v2`/`v3`/`v4`/`v5` -> `v6`), row & connection counts,
        whether an encrypted `credentials.enc` bundle is present, and a live Required Keys Setup Checklist
        compared against this computer's OS Keyring.
        """
        with runtime._lifecycle_lock:
            mode: Literal["live", "demo"] = "demo" if runtime.demo else "live"
            if not backup_path or not backup_path.strip():
                return {
                    "status": "listed",
                    "data_mode": mode,
                    "backups_dir": str(runtime.backups_dir),
                    "imports_dir": str(runtime.imports_dir),
                    "current_schema_version": CURRENT_SCHEMA_VERSION,
                    "backups": list_available_backups(runtime.backups_dir, runtime.imports_dir),
                }
            return inspect_backup_source(
                target_secrets=runtime.secrets,
                backups_dir=runtime.backups_dir,
                imports_dir=runtime.imports_dir,
                active_data_mode=mode,
                backup_path=backup_path,
            )

    @mcp.tool(name="import_database_backup", title="Import Database or Connections Backup (Secret-Free)")
    def import_database_backup(
        backup_path: str,
        import_mode: Literal["full", "connections_only"] = "full",
        confirm_replace: StrictBool = False,
        allow_demo_into_live: StrictBool = False,
    ) -> dict[str, Any]:
        """Import a `.zip` backup or raw legacy SQLite `.db` from the planner's `backups_dir` or `imports_dir` (reported by `inspect_database_backup`).

        Automatically upgrades older schema versions (`v0`..`v5` -> `v6`) and saves a `pre-import-*.zip`
        safety snapshot before modifying local data. Strictly secret-free (never accepts passphrases or
        decrypts `credentials.enc` via chat; unlock encrypted credentials in the Connections tab UI).
        For `import_mode='full'`, requires `confirm_replace=True` (otherwise returns a dry-run preview).
        """
        if not isinstance(confirm_replace, bool):
            raise ValueError("confirm_replace must be a boolean.")
        if not isinstance(allow_demo_into_live, bool):
            raise ValueError("allow_demo_into_live must be a boolean.")
        with runtime._lifecycle_lock:
            runtime.assert_no_active_sync("import_database_backup")
            runtime.reload_live_profile_if_changed()
            if import_mode == "connections_only" and not runtime.demo:
                runtime.validate_live_profile_on_disk()
            mode: Literal["live", "demo"] = "demo" if runtime.demo else "live"
            if import_mode == "full" and not confirm_replace:
                preview = inspect_backup_source(
                    target_secrets=runtime.secrets,
                    backups_dir=runtime.backups_dir,
                    imports_dir=runtime.imports_dir,
                    active_data_mode=mode,
                    backup_path=backup_path,
                )
                return {
                    "status": "confirmation_required",
                    "message": (
                        "Full restore replaces the active local ledger.db and profile.yaml "
                        "(after saving an automatic pre-import safety backup). Review the preview below "
                        "and re-run with confirm_replace=True to proceed, or use import_mode='connections_only'."
                    ),
                    "preview": preview,
                }
            res = import_backup_source(
                target_repo=runtime.repo,
                current_profile=runtime.profile,
                replace_profile_fn=runtime.replace_active_profile,
                target_secrets=runtime.secrets,
                backups_dir=runtime.backups_dir,
                imports_dir=runtime.imports_dir,
                active_data_mode=mode,
                ensure_default_global_fn=runtime.ensure_default_global_sources,
                backup_path=backup_path,
                import_mode=import_mode,
                passphrase=None,
                overwrite_existing_credentials=False,
                allow_demo_into_live=allow_demo_into_live,
                credentials_only=False,
                demo_seed_version=DEMO_SEED_VERSION if runtime.demo else None,
            )
            runtime._restore_epoch[runtime.demo] += 1
            runtime.clear_all_pending_auth(demo=runtime.demo)
            if import_mode == "full":
                compute_net_worth_summary(runtime.repo, persist_snapshot=True)
            return res

    # ── App-Only Tools (Hidden from LLM; Called Directly by MCP App UI) ───

    def _resolve_strict_currency(currency: str | None) -> str:
        if currency is not None and not isinstance(currency, str):
            raise ValueError("currency must be 'USD' or 'EUR'.")
        clean_ccy = currency.strip().upper() if isinstance(currency, str) else ""
        req_ccy = clean_ccy or (runtime.profile.base_currency or "USD").strip().upper()
        if req_ccy not in {"USD", "EUR"}:
            raise ValueError(f"Unsupported currency '{req_ccy}'. Expected 'USD' or 'EUR'.")
        return req_ccy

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
        if re.search(r"[\x00-\x1f\x7f-\x9f]", raw):
            raise ValueError("ticker cannot contain control characters.")
        clean = raw.strip()
        if not clean:
            raise ValueError("ticker cannot be empty.")
        if len(clean) > 64:
            raise ValueError("ticker must be <= 64 characters.")
        if not normalize_ticker_for_yahoo(clean):
            raise ValueError(f"Invalid ticker '{clean}'.")
        return clean

    @_app_tool("app_get_dashboard_state")
    def app_get_dashboard_state(
        tab: str = "overview",
        currency: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return full interactive payload for the requested MCP App tab."""
        runtime.reload_live_profile_if_changed()
        f = filters or {}
        req_ccy = (currency or runtime.profile.base_currency or "USD").upper()
        active_ccy = req_ccy if req_ccy in {"USD", "EUR"} else "USD"
        base_info: dict[str, Any] = {
            "tab": tab,
            "currency": active_ccy,
            "data_mode": "demo" if runtime.demo else "live",
            "server_api_version": SERVER_API_VERSION,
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
                group_val: Literal["all", "brokers", "banks", "debt"] = "all"
            elif isinstance(raw_group, str) and raw_group.strip().lower() in {"all", "brokers", "banks", "debt"}:
                group_val = raw_group.strip().lower()  # type: ignore[assignment]
            else:
                raise ValueError(
                    f"Unsupported group '{raw_group}'. Expected one of ['all', 'brokers', 'banks', 'debt']."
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
            base_info["connections"] = _build_connections_payload(include_ui_config=True)
        else:
            base_info["net_worth"] = compute_net_worth_summary(runtime.repo, currency=active_ccy)
            base_info["properties"] = runtime.repo.list_properties_with_mortgages()
            base_info["benchmarks_available"] = ["^GSPC", "^NDX", "VT", "VGK", "AGG"]
            base_info["tax_lots_count"] = len(runtime.repo.list_open_tax_lots())
        return base_info

    @_app_tool("app_save_profile_settings")
    def app_save_profile_settings(section: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist validated profile edits eagerly from the MCP App UI into `${PLUGIN_DATA}/profile.yaml`."""
        if section not in {"general", "allocation_targets", "planning_assumptions"}:
            raise ValueError(f"Unsupported profile section: {section}")
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object.")

        validated_targets_list: list[AllocationTargetConfig] | None = None
        alloc_contrib = 0.0
        alloc_mode: Literal["cash_only", "tax_advantaged_first", "full_tax_aware"] = "cash_only"
        alloc_max_drift: float | None = None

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
                    if re.search(r"[\x00-\x1f\x7f-\x9f]", raw_pref):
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

        def _apply(profile: UserProfile) -> UserProfile:
            current_data = profile.model_dump(mode="json")
            if section == "general":
                for key in ("base_currency", "secondary_currency", "ip_preflight_enabled", "tax_residency_pack"):
                    if key in payload:
                        val = str(payload[key]).upper() if key.endswith("currency") else payload[key]
                        current_data[key] = val
                return UserProfile.model_validate(current_data)
            if section == "allocation_targets":
                if validated_targets_list is None:
                    raise RuntimeError("allocation_targets were not validated before profile mutation.")
                current_data["allocation_targets"] = [t.model_dump(mode="json") for t in validated_targets_list]
                return UserProfile.model_validate(current_data)
            assumptions = PlanningAssumptions.model_validate(payload)
            current_data["planning_assumptions"] = assumptions.model_dump(mode="json")
            return UserProfile.model_validate(current_data)

        runtime.mutate_active_profile(
            _apply,
            force_sync_targets=(section == "allocation_targets"),
        )
        if section == "allocation_targets":
            return {
                "status": "saved",
                "section": section,
                "rebalancing": compute_rebalancing_plan(
                    runtime.repo,
                    contribution_usd=alloc_contrib,
                    mode=alloc_mode,
                    max_drift_pct=alloc_max_drift,
                ),
                "available_categories": runtime.repo.list_available_investment_categories(),
                "ticker_categories": runtime.repo.list_ticker_categories(),
            }
        return {"status": "saved", "section": section}

    @_app_tool("app_set_ticker_category")
    def app_set_ticker_category(
        ticker: str,
        category: str | None = None,
        reset_to_auto: StrictBool = False,
        currency: str | None = None,
        allocation_filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Set or reset a sync-safe ticker -> investment category override and refresh Accounts & Allocation."""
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
            "status": "ok",
            "mapping": res,
            "accounts_overview": overview,
            "rebalancing": rebal,
            "ticker_categories": runtime.repo.list_ticker_categories(),
            "available_categories": runtime.repo.list_available_investment_categories(),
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
            "status": "ok",
            "imported_count": int(bulk_res["imported_count"]),
            "holdings_updated": int(bulk_res["holdings_updated"]),
            "skipped_rows": skipped_rows,
            "warnings": warnings,
            "reclassified_count": reclassified_count,
            "accounts_overview": overview,
            "rebalancing": rebal,
            "ticker_categories": runtime.repo.list_ticker_categories(),
            "available_categories": runtime.repo.list_available_investment_categories(),
        }

    @_app_tool("app_reclassify_holdings")
    def app_reclassify_holdings(
        currency: str | None = None,
        allocation_filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Re-apply sync-safe overrides and built-in taxonomy classification across all latest active holdings."""
        runtime.reload_live_profile_if_changed()
        req_ccy = _resolve_strict_currency(currency)
        alloc_contrib, alloc_mode, alloc_max_drift = _parse_allocation_filters(allocation_filters)

        res = runtime.repo.reclassify_unlocked_holdings()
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
            "status": "ok",
            "updated_count": int(res["updated_count"]),
            "unchanged_count": int(res["unchanged_count"]),
            "locked_count": int(res["locked_count"]),
            "changes": list(res["changes"]),
            "accounts_overview": overview,
            "rebalancing": rebal,
            "ticker_categories": runtime.repo.list_ticker_categories(),
            "available_categories": runtime.repo.list_available_investment_categories(),
        }

    @_app_tool("app_add_gdrive_folder")
    def app_add_gdrive_folder(
        folder_url_or_id: str,
        label: str,
        parser_hint: Literal[
            "auto",
            "appfolio_pdf",
            "propertyware_pdf",
            "broker_csv_ofx",
            "bank_csv_ofx",
            "mortgage_pdf",
            "hoa_statement",
            "tax_doc_pdf",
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

        def _add_folder(profile: UserProfile) -> UserProfile:
            data = profile.model_dump(mode="json")
            existing = [f for f in profile.gdrive_folders if f.folder_id != folder_id]
            data["gdrive_folders"] = [f.model_dump(mode="json") for f in existing] + [new_cfg.model_dump(mode="json")]
            return UserProfile.model_validate(data)

        runtime.mutate_active_profile(_add_folder)
        return {"status": "linked", "folder": new_cfg.model_dump()}

    @_app_tool("app_remove_gdrive_folder")
    def app_remove_gdrive_folder(folder_id: str) -> dict[str, Any]:
        """Unlink a Google Drive statement folder from `${PLUGIN_DATA}/profile.yaml`."""
        removed = False

        def _remove_folder(profile: UserProfile) -> UserProfile:
            nonlocal removed
            remaining = [f for f in profile.gdrive_folders if f.folder_id != folder_id]
            removed = len(remaining) != len(profile.gdrive_folders)
            data = profile.model_dump(mode="json")
            data["gdrive_folders"] = [f.model_dump(mode="json") for f in remaining]
            return UserProfile.model_validate(data)

        runtime.mutate_active_profile(_remove_folder)
        return {"status": "removed", "removed": removed}

    @_app_tool("app_add_institution")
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

        mode = payload.get("mode")
        if mode is not None and mode not in {"create", "update"}:
            raise ValueError("mode must be 'create' or 'update'.")

        portal_url = _validate_portal_url(payload.get("portal_url"))
        raw_cfg = payload.get("config")
        if raw_cfg is None:
            raw_cfg = {}
        if not isinstance(raw_cfg, dict):
            raise ValueError("Institution config must be a JSON object.")

        allowed_keys = ALLOWED_CONFIG_KEYS_BY_CONNECTOR.get(connector_type, frozenset())
        allowed_input_keys = allowed_keys | ({"session_id"} if connector_type == "enable_banking" else set())
        unknown_keys = sorted(str(k) for k in raw_cfg if k not in allowed_input_keys)
        if unknown_keys:
            raise ValueError(
                f"Unsupported config key(s) for connector '{connector_type}': {', '.join(unknown_keys)}."
            )
        from .connectors.statement_parsers.troweprice_csv import sanitize_account_type_filter_list

        for filter_key in ("include_account_types", "exclude_account_types"):
            if filter_key in raw_cfg and raw_cfg[filter_key] is not None:
                raw_cfg[filter_key] = sanitize_account_type_filter_list(raw_cfg[filter_key], field=filter_key)

        country_group = str(payload.get("country_group") or "GLOBAL").strip().upper()
        if "sync_cadence_hours" in payload:
            raw_cadence = payload["sync_cadence_hours"]
            if isinstance(raw_cadence, str):
                raise ValueError("sync_cadence_hours must be an integer between 1 and 8760.")
            explicit_cadence: int | None = _parse_int_range(
                raw_cadence, field="sync_cadence_hours", default=24, min_val=1, max_val=8760
            )
        else:
            explicit_cadence = None

        explicit_vpn = (
            False
            if country_group == "GLOBAL"
            else (_parse_strict_bool(payload["require_vpn_match"], field="require_vpn_match") if "require_vpn_match" in payload else None)
        )
        explicit_enabled = (
            _parse_strict_bool(payload["enabled"], field="enabled") if "enabled" in payload else None
        )

        # Atomic read-merge-validate-write inside BEGIN IMMEDIATE (prevents concurrent clobber with start_auth/edits)
        with runtime.repo.immediate_transaction() as conn:
            existing = runtime.repo.get_institution(raw_id, conn=conn)
            if mode == "create" and existing is not None:
                raise ValueError(f"Institution '{raw_id}' already exists. Use Edit to update it or pick a different slug.")
            if mode == "update" and existing is None:
                raise ValueError(f"Institution '{raw_id}' not found.")
            if existing is None and raw_id in RESERVED_SHARED_CREDENTIAL_SLUGS:
                raise ValueError(
                    f"Slug '{raw_id}' is reserved for shared OS Keyring credentials. "
                    "Use a per-bank slug (e.g. 'chase_us', 'amex_us', 'openbank_es')."
                )
            if existing is not None and connector_type != existing["connector_type"]:
                raise ValueError(
                    f"Cannot change connector_type of existing institution '{raw_id}' "
                    f"from '{existing['connector_type']}' to '{connector_type}'."
                )

            eb_session_to_store: str | None = None
            if existing is not None:
                cleaned_cfg: dict[str, Any] = dict(existing.get("config") or {})
                if existing["connector_type"] == "enable_banking":
                    legacy_sess = str(cleaned_cfg.pop("session_id", "") or "").strip()
                    if legacy_sess and not runtime.secrets.has_secret(raw_id, "session_id"):
                        eb_session_to_store = legacy_sess
                for k, v in raw_cfg.items():
                    if connector_type == "enable_banking" and k == "session_id":
                        sess_val = str(v or "").strip()
                        if sess_val:
                            eb_session_to_store = sess_val
                        continue
                    if v is None or (isinstance(v, str) and not v.strip()):
                        cleaned_cfg.pop(k, None)
                    else:
                        cleaned_cfg[k] = v
            else:
                cleaned_cfg = {}
                for k, v in raw_cfg.items():
                    if connector_type == "enable_banking" and k == "session_id":
                        sess_val = str(v or "").strip()
                        if sess_val:
                            eb_session_to_store = sess_val
                        continue
                    if v is not None and not (isinstance(v, str) and not v.strip()):
                        cleaned_cfg[k] = v

            # Validate per-key types, URLs, and host constraints eagerly at save time
            plaid_env_changed = False
            plaid_env_for_url = DEFAULT_PLAID_ENVIRONMENT
            if connector_type == "plaid":
                plaid_env_for_url = validate_plaid_environment(cleaned_cfg.get("environment"))
                if existing is not None:
                    prev_raw_env = (
                        str((existing.get("config") or {}).get("environment") or DEFAULT_PLAID_ENVIRONMENT)
                        .strip()
                        .lower()
                        or DEFAULT_PLAID_ENVIRONMENT
                    )
                    plaid_env_changed = prev_raw_env != plaid_env_for_url
                    if plaid_env_changed:
                        if "api_base_url" not in raw_cfg and is_canonical_plaid_origin(cleaned_cfg.get("api_base_url")):
                            cleaned_cfg.pop("api_base_url", None)
                        cleaned_cfg.pop("transactions_cursor", None)
                        cleaned_cfg.pop("plaid_item_id", None)
                        cleaned_cfg.pop("plaid_institution_name", None)
                        cleaned_cfg.pop("pending_residual_cash_reconcile", None)
            for url_key in ("mcp_url", "base_url", "api_base_url", "oauth_token_url", "redirect_url"):
                if cleaned_cfg.get(url_key):
                    if connector_type == "enable_banking" and url_key == "api_base_url":
                        cleaned_cfg[url_key] = validate_enable_banking_api_base(str(cleaned_cfg[url_key]))
                    elif connector_type == "plaid" and url_key == "api_base_url":
                        cleaned_cfg[url_key] = validate_plaid_api_base(
                            str(cleaned_cfg[url_key]), environment=plaid_env_for_url
                        )
                    elif connector_type == "robinhood_mcp" and url_key == "mcp_url":
                        cleaned_cfg[url_key] = validate_robinhood_mcp_url(str(cleaned_cfg[url_key]))
                    elif connector_type == "robinhood_mcp" and url_key == "oauth_token_url":
                        cleaned_cfg[url_key] = validate_robinhood_oauth_url(str(cleaned_cfg[url_key]))
                    elif connector_type == "robinhood_mcp" and url_key == "redirect_url":
                        cleaned_cfg[url_key] = validate_robinhood_redirect_uri(str(cleaned_cfg[url_key]))
                    else:
                        cleaned_cfg[url_key] = validate_secure_endpoint_url(
                            str(cleaned_cfg[url_key]), allow_localhost=True
                        )
                elif url_key in cleaned_cfg:
                    cleaned_cfg.pop(url_key, None)

            for days_key in ("tx_lookback_days", "lookback_days"):
                if days_key in cleaned_cfg:
                    raw_days = cleaned_cfg[days_key]
                    if isinstance(raw_days, str) and not raw_days.strip():
                        cleaned_cfg.pop(days_key, None)
                    else:
                        cleaned_cfg[days_key] = _parse_int_range(
                            raw_days, field=days_key, default=90, min_val=1, max_val=730
                        )

            if "query_id" in cleaned_cfg:
                qid = str(cleaned_cfg["query_id"]).strip()
                if not qid or len(qid) > 64 or re.search(r"[\x00-\x1f\x7f-\x9f]", qid):
                    raise ValueError("query_id must be a non-empty string (<= 64 chars, no control characters).")
                cleaned_cfg["query_id"] = qid

            if connector_type == "enable_banking":
                for app_key in ("application_id", "app_id"):
                    if cleaned_cfg.get(app_key):
                        cleaned_cfg[app_key] = validate_enable_banking_app_id(str(cleaned_cfg[app_key]))
                    elif app_key in cleaned_cfg:
                        cleaned_cfg.pop(app_key, None)
                if cleaned_cfg.get("aspsp_country"):
                    cc = str(cleaned_cfg["aspsp_country"]).strip().upper()
                    if len(cc) != 2 or not cc.isalpha():
                        raise ValueError("aspsp_country must be a 2-letter ISO-3166 country code (e.g. 'ES').")
                    cleaned_cfg["aspsp_country"] = cc
                elif "aspsp_country" in cleaned_cfg:
                    cleaned_cfg.pop("aspsp_country", None)
                if cleaned_cfg.get("aspsp_name"):
                    cleaned_cfg["aspsp_name"] = validate_enable_banking_aspsp_name(str(cleaned_cfg["aspsp_name"]))
                elif "aspsp_name" in cleaned_cfg:
                    cleaned_cfg.pop("aspsp_name", None)
                cleaned_cfg.pop("session_id", None)

            if connector_type == "plaid":
                cleaned_cfg["environment"] = plaid_env_for_url
                if "country_codes" in cleaned_cfg:
                    raw_cc = cleaned_cfg["country_codes"]
                    if isinstance(raw_cc, str):
                        parsed_cc = [c.strip() for c in raw_cc.split(",") if c.strip()]
                        cleaned_cfg["country_codes"] = validate_plaid_country_codes(parsed_cc)
                    else:
                        cleaned_cfg["country_codes"] = validate_plaid_country_codes(raw_cc)

            require_vpn = (
                explicit_vpn
                if explicit_vpn is not None
                else (bool(existing["require_vpn_match"]) if existing is not None else False)
            )
            enabled_val = (
                explicit_enabled
                if explicit_enabled is not None
                else (bool(existing["enabled"]) if existing is not None else True)
            )
            cadence_val = (
                explicit_cadence
                if explicit_cadence is not None
                else (int(existing["sync_cadence_hours"]) if existing is not None else 24)
            )

            # Persist keyring session before stripping/overwriting config_json so legacy sessions are never lost.
            if eb_session_to_store:
                runtime.secrets.set_secret(raw_id, "session_id", eb_session_to_store)

            runtime.repo.upsert_institution(
                {
                    "id": raw_id,
                    "name": name,
                    "connector_type": connector_type,
                    "country_group": country_group,
                    "require_vpn_match": require_vpn,
                    "enabled": enabled_val,
                    "sync_cadence_hours": cadence_val,
                    "portal_url": portal_url,
                    "config_json": json.dumps(cleaned_cfg),
                },
                conn=conn,
                preserve_null_portal_url=("portal_url" not in payload),
            )
            if plaid_env_changed:
                conn.execute(
                    """
                    UPDATE institutions
                    SET last_synced_at = NULL,
                        last_sync_status = NULL,
                        last_sync_error = NULL
                    WHERE id = ?
                    """,
                    (raw_id,),
                )
        if plaid_env_changed:
            runtime.clear_pending_plaid_auth(raw_id, demo=runtime.demo)
        return {"status": "saved", "institution_id": raw_id}

    @_app_tool("app_toggle_institution")
    def app_toggle_institution(institution_id: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable a configured institution."""
        updated = runtime.repo.set_institution_enabled(institution_id, enabled)
        return {"status": "updated" if updated else "not_found", "institution_id": institution_id, "enabled": enabled}

    @_app_tool("app_delete_institution")
    def app_delete_institution(
        institution_id: str,
        delete_credentials: bool = False,
    ) -> dict[str, Any]:
        """Delete a configured institution (and its cascaded accounts) from the local SQLite ledger."""
        clean_id = str(institution_id or "").strip()
        if not clean_id:
            raise ValueError("institution_id is required.")
        if clean_id == "market_data_global":
            raise ValueError("Built-in 'market_data_global' cannot be deleted; disable it instead.")

        existing = runtime.repo.get_institution(clean_id)
        if existing is None:
            return {
                "status": "not_found",
                "institution_id": clean_id,
                "deleted_accounts": 0,
                "session_cleared": False,
                "credentials_deleted": False,
                "custom_fields_not_enumerated": False,
                "warnings": [],
            }

        # H6: Refuse deleting shared OS Keyring credentials for reserved slugs while dependent rows exist.
        if delete_credentials and clean_id == SHARED_ENABLE_BANKING_SECRET_ID:
            other_eb = [
                i["id"]
                for i in runtime.repo.list_institutions(enabled_only=False)
                if i["connector_type"] == "enable_banking" and i["id"] != clean_id
            ]
            if other_eb:
                raise ValueError(
                    "Cannot delete shared 'enable_banking' OS Keyring credentials while other Enable Banking "
                    f"institutions still exist ({', '.join(other_eb[:5])}). Uncheck 'Also delete credentials' "
                    "or remove those institutions first."
                )
        if delete_credentials and clean_id == SHARED_PLAID_SECRET_ID:
            other_plaid = [
                i["id"]
                for i in runtime.repo.list_institutions(enabled_only=False)
                if i["connector_type"] == "plaid" and i["id"] != clean_id
            ]
            if other_plaid:
                raise ValueError(
                    "Cannot delete shared 'plaid' OS Keyring credentials while other Plaid "
                    f"institutions still exist ({', '.join(other_plaid[:5])}). Uncheck 'Also delete credentials' "
                    "or remove those institutions first."
                )
        if delete_credentials and clean_id == "gdrive_oauth":
            runtime.reload_live_profile_if_changed()
            if runtime.profile.gdrive_folders:
                raise ValueError(
                    "Cannot delete shared 'gdrive_oauth' OS Keyring credentials while Google Drive folders are linked."
                )

        # M7: Clear per-institution session_id BEFORE committing DB deletion so re-creating the slug
        # never silently inherits an old session (and track honestly whether session cleanup succeeded).
        warnings: list[str] = []
        session_cleared = True
        try:
            runtime.secrets.delete_secret(clean_id, "session_id")
        except PasswordDeleteError:
            pass
        except Exception as exc:  # noqa: BLE001
            session_cleared = False
            warnings.append(f"Could not delete keyring entry '{clean_id}:session_id': {type(exc).__name__}")

        deleted, deleted_accounts = runtime.repo.delete_institution(clean_id)
        runtime.clear_pending_eb_auth(clean_id)
        runtime.clear_pending_rh_auth(clean_id)
        runtime.clear_pending_plaid_auth(clean_id)

        if deleted and delete_credentials:
            for field_name in KNOWN_INSTITUTION_SECRET_FIELDS:
                if field_name == "session_id":
                    continue
                try:
                    runtime.secrets.delete_secret(clean_id, field_name)
                except PasswordDeleteError:
                    pass
                except Exception as exc:  # noqa: BLE001
                    warnings.append(
                        f"Could not delete keyring entry '{clean_id}:{field_name}': {type(exc).__name__}"
                    )
        if deleted and deleted_accounts > 0:
            compute_net_worth_summary(runtime.repo, persist_snapshot=True)
        return {
            "status": "deleted" if deleted else "not_found",
            "institution_id": clean_id,
            "deleted_accounts": deleted_accounts,
            "session_cleared": bool(deleted and session_cleared),
            "credentials_deleted": bool(deleted and delete_credentials and not warnings),
            "custom_fields_not_enumerated": bool(deleted and delete_credentials),
            "warnings": warnings,
        }

    @_app_tool("app_update_account")
    def app_update_account(
        account_id: str,
        display_name: str | None = None,
        account_type: AccountType | None = None,
        tax_bucket: TaxBucket | None = None,
        institution_id: str | None = None,
        include_in_net_worth: StrictBool | None = None,
        reset_overrides: StrictBool = False,
        currency: str | None = None,
    ) -> dict[str, Any]:
        """Update sync-safe account nickname, classification, institution, or net-worth inclusion from the UI."""
        runtime.reload_live_profile_if_changed()
        if include_in_net_worth is not None and not isinstance(include_in_net_worth, bool):
            raise ValueError("include_in_net_worth must be a boolean.")
        if not isinstance(reset_overrides, bool):
            raise ValueError("reset_overrides must be a boolean.")
        if currency is not None and not isinstance(currency, str):
            raise ValueError("currency must be 'USD' or 'EUR'.")
        clean_ccy = currency.strip().upper() if isinstance(currency, str) else ""
        req_ccy = clean_ccy or (runtime.profile.base_currency or "USD").strip().upper()
        if req_ccy not in {"USD", "EUR"}:
            raise ValueError(f"Unsupported currency '{req_ccy}'. Expected 'USD' or 'EUR'.")

        updated_account = runtime.repo.update_account_metadata(
            account_id,
            display_name=display_name,
            account_type=account_type,
            tax_bucket=tax_bucket,
            institution_id=institution_id,
            include_in_net_worth=include_in_net_worth,
            reset_overrides=reset_overrides,
        )
        updated_account["external_id"] = _mask_external_id(updated_account.get("external_id"))
        nw = compute_net_worth_summary(runtime.repo, currency=req_ccy, persist_snapshot=True)
        overview = compute_accounts_overview(
            runtime.repo,
            currency=req_ccy,
            include_holdings=True,
            include_zero_balance=True,
            holdings_limit_per_account=None,
        )
        return {
            "status": "ok",
            "account": updated_account,
            "accounts_overview": overview,
            "net_worth": nw,
        }

    @_app_tool("app_enable_banking_list_aspsps")
    async def app_enable_banking_list_aspsps(
        country: str = "ES",
        institution_id: str | None = None,
    ) -> dict[str, Any]:
        """List available Enable Banking AIS banks (ASPSPs) for a 2-letter EU country code."""
        inst_slug = str(institution_id or SHARED_ENABLE_BANKING_SECRET_ID).strip()
        inst = runtime.repo.get_institution(inst_slug) if institution_id else None
        if inst is not None and inst["connector_type"] != "enable_banking":
            raise ValueError(f"Institution '{inst_slug}' uses connector '{inst['connector_type']}', not 'enable_banking'.")
        cfg = (inst.get("config") or {}) if inst else {}
        app_id, private_key_pem, _ = resolve_enable_banking_credentials(runtime.secrets, inst_slug, cfg)
        if not private_key_pem or not app_id:
            raise ValueError(
                "Enable Banking 'private_key_pem' and 'app_id' are required in OS Keyring "
                "(store once under slug 'enable_banking' to share across all EU banks)."
            )
        api_base = validate_enable_banking_api_base(cfg.get("api_base_url"))
        aspsps = await list_enable_banking_aspsps(
            app_id,
            private_key_pem,
            country=country,
            api_base_url=api_base,
            http_transport=runtime.get_enable_banking_transport(),
        )
        return {"country": str(country or "ES").strip().upper(), "aspsps": aspsps}

    @_app_tool("app_enable_banking_start_auth")
    async def app_enable_banking_start_auth(
        institution_id: str,
        aspsp_name: str | None = None,
        aspsp_country: str | None = None,
        redirect_url: str | None = None,
        valid_days: int = MAX_PSD2_CONSENT_DAYS,
        psu_type: Literal["personal", "business"] = "personal",
    ) -> dict[str, Any]:
        """Start a strictly read-only Enable Banking AIS bank authorization (POST /auth)."""
        clean_id = str(institution_id or "").strip()
        inst = runtime.repo.get_institution(clean_id)
        if not inst:
            raise ValueError(f"Institution '{clean_id}' not found.")
        if inst["connector_type"] != "enable_banking":
            raise ValueError(f"Institution '{clean_id}' uses connector '{inst['connector_type']}', not 'enable_banking'.")

        cfg = dict(inst.get("config") or {})
        app_id, private_key_pem, _ = resolve_enable_banking_credentials(runtime.secrets, clean_id, cfg)
        if not private_key_pem or not app_id:
            raise ValueError(
                "Enable Banking 'private_key_pem' and 'app_id' are missing. "
                "Store them once under slug 'enable_banking' (or this institution's slug) in OS Keyring."
            )

        resolved_aspsp = str(aspsp_name or cfg.get("aspsp_name") or "").strip()
        if not resolved_aspsp:
            raise ValueError("Bank / ASPSP name is required (e.g. 'Openbank', 'Kutxabank', 'Revolut', 'N26', 'ING').")
        cg = str(inst["country_group"] or "").strip().upper()
        default_cc = cg if (len(cg) == 2 and cg.isalpha() and cg not in NON_ASPSP_COUNTRY_GROUPS) else "ES"
        resolved_country = str(aspsp_country or cfg.get("aspsp_country") or default_cc).strip().upper()

        explicit_redirect = str(redirect_url or "").strip()
        cfg_redirect = str(cfg.get("redirect_url") or "").strip()
        resolved_redirect = (
            explicit_redirect
            or cfg_redirect
            or str(runtime.secrets.get_secret(clean_id, "redirect_url") or "").strip()
            or str(runtime.secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "redirect_url") or "").strip()
        )
        if not resolved_redirect:
            raise ValueError(
                "Enable Banking Allowed Redirect URL (https://...) is required "
                "(must match the Redirect URL registered in Enable Banking Control Panel)."
            )

        bounded_days = _parse_int_range(valid_days, field="valid_days", default=MAX_PSD2_CONSENT_DAYS, min_val=1, max_val=MAX_PSD2_CONSENT_DAYS)
        api_base = validate_enable_banking_api_base(cfg.get("api_base_url"))
        auth_res = await start_enable_banking_ais_auth(
            app_id,
            private_key_pem,
            resolved_aspsp,
            resolved_country,
            resolved_redirect,
            valid_days=bounded_days,
            psu_type=psu_type,
            api_base_url=api_base,
            http_transport=runtime.get_enable_banking_transport(),
        )

        # Re-read latest config_json inside an immediate write transaction so concurrent institution
        # edits or deletions made during the network request are respected without leaving orphan state.
        validated_explicit_redirect = (
            validate_secure_endpoint_url(explicit_redirect, allow_localhost=True) if explicit_redirect else None
        )
        with runtime.repo.immediate_transaction() as conn:
            row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
            if row is None:
                raise ValueError(f"Institution '{clean_id}' was deleted while starting authorization.")
            latest_cfg = json.loads(row["config_json"] or "{}")
            latest_cfg["aspsp_name"] = auth_res["aspsp_name"]
            latest_cfg["aspsp_country"] = auth_res["aspsp_country"]
            if validated_explicit_redirect is not None:
                latest_cfg["redirect_url"] = validated_explicit_redirect
            latest_cfg.pop("session_id", None)
            conn.execute(
                "UPDATE institutions SET config_json = ? WHERE id = ?",
                (json.dumps(latest_cfg), clean_id),
            )
            runtime.store_pending_eb_auth(clean_id, auth_res["state"], normalize_iso_utc(auth_res["valid_until"]))

        return {
            "institution_id": clean_id,
            "auth_url": auth_res["auth_url"],
            "aspsp_name": auth_res["aspsp_name"],
            "aspsp_country": auth_res["aspsp_country"],
            "valid_until": normalize_iso_utc(auth_res["valid_until"]) or auth_res["valid_until"],
            "effective_valid_days": auth_res["effective_valid_days"],
            "max_consent_days": auth_res["max_consent_days"],
        }

    @_app_tool("app_enable_banking_complete_auth")
    async def app_enable_banking_complete_auth(
        institution_id: str,
        callback_url_or_code: str,
    ) -> dict[str, Any]:
        """Complete an Enable Banking AIS consent handshake (POST /sessions) and store session_id in OS Keyring."""
        clean_id = str(institution_id or "").strip()
        inst = runtime.repo.get_institution(clean_id)
        if not inst:
            raise ValueError(f"Institution '{clean_id}' not found.")
        if inst["connector_type"] != "enable_banking":
            raise ValueError(f"Institution '{clean_id}' uses connector '{inst['connector_type']}', not 'enable_banking'.")

        cfg = dict(inst.get("config") or {})
        app_id, private_key_pem, _ = resolve_enable_banking_credentials(runtime.secrets, clean_id, cfg)
        if not private_key_pem or not app_id:
            raise ValueError("Enable Banking 'private_key_pem' and 'app_id' are missing.")

        code, received_state = parse_enable_banking_callback(callback_url_or_code)
        mode_demo = runtime.demo
        start_epoch = runtime._restore_epoch[mode_demo]
        target_repo = runtime.repo
        target_secrets = runtime.secrets
        fallback_valid_until, lease_token = runtime.acquire_pending_eb_auth(clean_id, received_state)

        api_base = validate_enable_banking_api_base(cfg.get("api_base_url"))
        try:
            session_res = await exchange_enable_banking_session(
                app_id,
                private_key_pem,
                code,
                api_base_url=api_base,
                http_transport=runtime.get_enable_banking_transport(),
            )
        except EnableBankingSessionExchangeError as exc:
            if exc.retryable:
                runtime.release_pending_eb_auth(clean_id, lease_token)
            else:
                runtime.commit_pending_eb_auth(clean_id, lease_token)
            raise ValueError(str(exc)) from exc
        except Exception:
            runtime.release_pending_eb_auth(clean_id, lease_token)
            raise

        runtime.commit_pending_eb_auth(clean_id, lease_token)

        effective_valid_until = normalize_iso_utc(session_res["valid_until"]) or normalize_iso_utc(fallback_valid_until)
        with runtime._lifecycle_lock:
            if runtime._restore_epoch[mode_demo] != start_epoch:
                raise RuntimeError(
                    "Active database or data mode changed while completing Enable Banking authorization; "
                    "aborted saving stale session. Please re-authorize."
                )
            with target_repo.immediate_transaction() as conn:
                # Verify institution still exists before writing session_id to keyring (prevents orphan secrets)
                row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                if row is None:
                    raise ValueError(f"Institution '{clean_id}' was deleted while completing authorization.")
                target_secrets.set_secret(clean_id, "session_id", session_res["session_id"])
                latest_cfg = json.loads(row["config_json"] or "{}")
                if "session_id" in latest_cfg:
                    latest_cfg.pop("session_id", None)
                    conn.execute(
                        "UPDATE institutions SET config_json = ? WHERE id = ?",
                        (json.dumps(latest_cfg), clean_id),
                    )
                conn.execute(
                    """
                    UPDATE institutions
                    SET consent_expires_at = COALESCE(?, consent_expires_at),
                        last_sync_error = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_error END,
                        last_sync_status = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_status END
                    WHERE id = ?
                    """,
                    (effective_valid_until, clean_id),
                )

        return {
            "status": "authorized",
            "institution_id": clean_id,
            "accounts_authorized": session_res["accounts_count"],
            "accounts_summary": session_res["accounts_summary"],
            "consent_expires_at": effective_valid_until,
            "has_credentials": True,
        }

    @_app_tool("app_robinhood_start_auth")
    async def app_robinhood_start_auth(
        institution_id: str,
        redirect_url: str | None = None,
    ) -> dict[str, Any]:
        """Start a strictly read-only Robinhood Official MCP OAuth 2.1 PKCE + DCR handshake."""
        clean_id = str(institution_id or "").strip()
        # Snapshot mode-scoped handles before any await so Demo <-> Live switches never cross boundaries.
        mode_demo = runtime.demo
        target_repo = runtime.repo
        target_secrets = runtime.secrets

        inst = target_repo.get_institution(clean_id)
        if not inst:
            raise ValueError(f"Institution '{clean_id}' not found.")
        if inst["connector_type"] != "robinhood_mcp":
            raise ValueError(
                f"Institution '{clean_id}' uses connector '{inst['connector_type']}', not 'robinhood_mcp'."
            )

        cfg = dict(inst.get("config") or {})
        mcp_url = validate_robinhood_mcp_url(cfg.get("mcp_url"))
        token_url_override = (
            validate_robinhood_oauth_url(str(cfg["oauth_token_url"])) if cfg.get("oauth_token_url") else None
        )
        explicit_redirect = str(redirect_url or "").strip()
        raw_redirect = explicit_redirect or str(cfg.get("redirect_url") or "").strip() or ROBINHOOD_DEFAULT_REDIRECT_URI
        validated_redirect = validate_robinhood_redirect_uri(raw_redirect)

        # Reuse a dynamically registered client_id ONLY when the bundle explicitly proves which redirect_uri it was bound to.
        existing_bundle = load_oauth_token_json(target_secrets, clean_id) or {}
        existing_client_id = str(existing_bundle.get("client_id") or "").strip()
        existing_redirect = str(existing_bundle.get("redirect_uri") or "").strip()

        auth_res = await start_robinhood_oauth_auth(
            mcp_url=mcp_url,
            redirect_uri=validated_redirect,
            existing_client_id=existing_client_id or None,
            existing_redirect_uri=existing_redirect or None,
            token_endpoint_override=token_url_override,
            http_transport=runtime.get_robinhood_http_transport(),
        )

        # Verify institution still exists in the originating mode and atomically persist optional redirect_url + PKCE state
        with target_repo.immediate_transaction() as conn:
            row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
            if row is None:
                raise ValueError(f"Institution '{clean_id}' was deleted while starting Robinhood authorization.")
            if explicit_redirect:
                latest_cfg = json.loads(row["config_json"] or "{}")
                latest_cfg["redirect_url"] = validated_redirect
                conn.execute(
                    "UPDATE institutions SET config_json = ? WHERE id = ?",
                    (json.dumps(latest_cfg), clean_id),
                )
            runtime.store_pending_rh_auth(
                clean_id,
                state=auth_res["state"],
                code_verifier=auth_res["code_verifier"],
                client_id=auth_res["client_id"],
                redirect_uri=auth_res["redirect_uri"],
                token_endpoint=auth_res["token_endpoint"],
                issuer=auth_res["issuer"],
                resource=auth_res["resource"],
                iss_supported=bool(auth_res.get("iss_supported", False)),
                demo=mode_demo,
            )

        return {
            "institution_id": clean_id,
            "auth_url": auth_res["auth_url"],
            "redirect_uri": auth_res["redirect_uri"],
            "mcp_url": auth_res["resource"],
            "registered_new_client": bool(auth_res["registered_new_client"]),
            "safety_reminder": (
                "During Robinhood onboarding, leave any Robinhood MCP / Agentic account unfunded ($0) "
                "and turn Trade Approvals ON in the Robinhood app under MCP account -> Agent Settings -> Safety Controls."
            ),
        }

    @_app_tool("app_robinhood_complete_auth")
    async def app_robinhood_complete_auth(
        institution_id: str,
        callback_url: str,
    ) -> dict[str, Any]:
        """Complete a Robinhood Official MCP OAuth 2.1 PKCE exchange and store tokens in OS Keyring."""
        clean_id = str(institution_id or "").strip()
        # Snapshot mode-scoped handles before any await so Demo <-> Live switches never leak secrets or leases.
        mode_demo = runtime.demo
        target_repo = runtime.repo
        target_secrets = runtime.secrets

        inst = target_repo.get_institution(clean_id)
        if not inst:
            raise ValueError(f"Institution '{clean_id}' not found.")
        if inst["connector_type"] != "robinhood_mcp":
            raise ValueError(
                f"Institution '{clean_id}' uses connector '{inst['connector_type']}', not 'robinhood_mcp'."
            )

        code, received_state, received_iss = parse_robinhood_callback(callback_url)
        start_epoch = runtime._restore_epoch[mode_demo]
        pending, lease_token = runtime.acquire_pending_rh_auth(
            clean_id, received_state, received_iss, demo=mode_demo
        )

        try:
            token_bundle = await exchange_robinhood_oauth_code(
                token_endpoint=str(pending["token_endpoint"]),
                code=code,
                code_verifier=str(pending["code_verifier"]),
                client_id=str(pending["client_id"]),
                redirect_uri=str(pending["redirect_uri"]),
                resource=str(pending["resource"]),
                issuer=str(pending["issuer"]),
                http_transport=runtime.get_robinhood_http_transport(),
            )
        except RobinhoodTokenExchangeError as exc:
            if exc.retryable:
                runtime.release_pending_rh_auth(clean_id, lease_token, demo=mode_demo)
            else:
                runtime.commit_pending_rh_auth(clean_id, lease_token, demo=mode_demo)
            raise ValueError(str(exc)) from exc
        except Exception:
            runtime.release_pending_rh_auth(clean_id, lease_token, demo=mode_demo)
            raise

        runtime.commit_pending_rh_auth(clean_id, lease_token, demo=mode_demo)

        has_refresh = bool(str(token_bundle.get("refresh_token") or "").strip())
        raw_exp = token_bundle.get("expires_at")
        exp_iso = (
            datetime.fromtimestamp(float(raw_exp), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if isinstance(raw_exp, (int, float))
            and not isinstance(raw_exp, bool)
            and math.isfinite(float(raw_exp))
            and float(raw_exp) > 0
            else None
        )
        # Only track consent_expires_at in DB when no refresh_token is available
        consent_exp_for_db = None if has_refresh else exp_iso

        with runtime._lifecycle_lock:
            if runtime._restore_epoch[mode_demo] != start_epoch:
                raise RuntimeError(
                    "Active database or data mode changed while completing Robinhood authorization; "
                    "aborted saving stale OAuth tokens. Please re-authorize."
                )
            with target_repo.immediate_transaction() as conn:
                row = conn.execute("SELECT id FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                if row is None:
                    raise ValueError(f"Institution '{clean_id}' was deleted while completing Robinhood authorization.")
                target_secrets.set_secret(clean_id, "oauth_token_json", json.dumps(token_bundle))
                target_secrets.set_secret(clean_id, "client_id", str(pending["client_id"]))
                conn.execute(
                    """
                    UPDATE institutions
                    SET consent_expires_at = ?,
                        last_sync_error = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_error END,
                        last_sync_status = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_status END
                    WHERE id = ?
                    """,
                    (consent_exp_for_db, clean_id),
                )

        return {
            "status": "authorized",
            "institution_id": clean_id,
            "has_credentials": True,
            "has_refresh_token": has_refresh,
            "expires_at": exp_iso,
        }

    @_app_tool("app_plaid_start_link")
    async def app_plaid_start_link(
        institution_id: str,
        environment: str | None = None,
        update_mode: bool = False,
        country_codes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Start a strictly read-only Plaid Hosted Link session (new bank link or Update Mode repair)."""
        clean_id = str(institution_id or "").strip()
        mode_demo = runtime.demo
        target_repo = runtime.repo
        target_secrets = runtime.secrets

        inst = target_repo.get_institution(clean_id)
        if not inst:
            raise ValueError(f"Institution '{clean_id}' not found.")
        if inst["connector_type"] != "plaid":
            raise ValueError(f"Institution '{clean_id}' uses connector '{inst['connector_type']}', not 'plaid'.")

        cfg = dict(inst.get("config") or {})
        env = validate_plaid_environment(environment or cfg.get("environment"))
        raw_api_base = cfg.get("api_base_url")
        if is_canonical_plaid_origin(raw_api_base):
            raw_api_base = None
        api_base = validate_plaid_api_base(raw_api_base, environment=env)
        cg = str(inst.get("country_group") or "US").strip().upper()
        default_codes = ["CA"] if cg == "CA" else ["US"]
        resolved_codes = validate_plaid_country_codes(
            country_codes if country_codes is not None else (cfg.get("country_codes") or default_codes)
        )

        client_id, secret, existing_access_token = resolve_plaid_credentials(
            target_secrets, clean_id, cfg, environment=env
        )
        if not client_id or not secret:
            raise ValueError(
                "Plaid 'client_id' and 'secret' are missing. Store them once under shared slug 'plaid' "
                "(or this institution's slug) in OS Keyring."
            )
        if update_mode:
            if not existing_access_token:
                raise ValueError(
                    f"Cannot run Plaid Update Mode for '{clean_id}': no linked access_token exists yet. "
                    "Start a standard new bank link instead."
                )
            existing_env = validate_plaid_environment(cfg.get("environment"))
            if env != existing_env:
                raise ValueError(
                    f"Cannot run Plaid Update Mode in '{env}': '{clean_id}' is currently linked in '{existing_env}'. "
                    "Switch back to the linked environment or uncheck Update Mode to link a new Item."
                )
            if not plaid_access_token_matches_environment(existing_access_token, env):
                raise ValueError(
                    f"Stored access_token for '{clean_id}' does not match Plaid environment '{env}' "
                    "(or uses Plaid's retired 'development' environment). "
                    "Switch to the matching environment or uncheck Update Mode to link a new Item."
                )

        link_res = await start_plaid_hosted_link(
            client_id,
            secret,
            institution_id=clean_id,
            environment=env,
            api_base_url=api_base,
            access_token=existing_access_token if update_mode else None,
            country_codes=resolved_codes,
            http_transport=runtime.get_plaid_http_transport(),
        )

        # Do NOT mutate `institutions.config_json` before Hosted Link completes so an abandoned
        # link attempt (e.g. toggling environment and closing) never corrupts an active connection.
        with target_repo.immediate_transaction() as conn:
            row = conn.execute("SELECT id FROM institutions WHERE id = ?", (clean_id,)).fetchone()
            if row is None:
                raise ValueError(f"Institution '{clean_id}' was deleted while starting Plaid Link.")
            runtime.store_pending_plaid_auth(
                clean_id,
                link_token=link_res["link_token"],
                environment=link_res["environment"],
                api_base=link_res["api_base"],
                country_codes=resolved_codes,
                update_mode=bool(link_res["update_mode"]),
                demo=mode_demo,
            )

        return {
            "institution_id": clean_id,
            "hosted_link_url": link_res["hosted_link_url"],
            "environment": link_res["environment"],
            "update_mode": bool(link_res["update_mode"]),
            "expiration": link_res["expiration"],
            "optional_products_skipped": bool(link_res["optional_products_skipped"]),
        }

    @_app_tool("app_plaid_complete_link")
    async def app_plaid_complete_link(
        institution_id: str,
        public_token: str | None = None,
    ) -> dict[str, Any]:
        """Complete a Plaid Hosted Link session (via /link/token/get) or exchange a manual public_token into OS Keyring."""
        clean_id = str(institution_id or "").strip()
        with runtime._lifecycle_lock:
            mode_demo = runtime.demo
            target_repo = runtime.repo
            target_secrets = runtime.secrets
            start_epoch = runtime._restore_epoch[mode_demo]

        inst = target_repo.get_institution(clean_id)
        if not inst:
            raise ValueError(f"Institution '{clean_id}' not found.")
        if inst["connector_type"] != "plaid":
            raise ValueError(f"Institution '{clean_id}' uses connector '{inst['connector_type']}', not 'plaid'.")

        cfg = dict(inst.get("config") or {})
        manual_pub = str(public_token or "").strip()

        if manual_pub:
            validated_pub = validate_plaid_public_token(manual_pub)
            if validated_pub.startswith("public-sandbox-"):
                inferred_env = "sandbox"
            elif validated_pub.startswith("public-production-"):
                inferred_env = "production"
            else:
                inferred_env = validate_plaid_environment(cfg.get("environment"))
            raw_api_base = cfg.get("api_base_url")
            if is_canonical_plaid_origin(raw_api_base):
                raw_api_base = None
            api_base = validate_plaid_api_base(raw_api_base, environment=inferred_env)
            client_id, secret, _ = resolve_plaid_credentials(
                target_secrets, clean_id, cfg, environment=inferred_env
            )
            if not client_id or not secret:
                raise ValueError("Plaid 'client_id' and 'secret' are missing in OS Keyring.")
            try:
                exchanged = await exchange_plaid_public_token(
                    client_id,
                    secret,
                    validated_pub,
                    environment=inferred_env,
                    api_base_url=api_base,
                    http_transport=runtime.get_plaid_http_transport(),
                )
            except PlaidLinkCompletionError as exc:
                raise ValueError(str(exc)) from exc

            runtime.clear_pending_plaid_auth(clean_id, demo=mode_demo)
            with runtime._lifecycle_lock:
                if runtime._restore_epoch[mode_demo] != start_epoch:
                    raise RuntimeError(
                        "Active database or data mode changed while completing Plaid Link; "
                        "aborted saving stale access_token. Please re-link."
                    )
                with target_repo.immediate_transaction() as conn:
                    row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                    if row is None:
                        raise ValueError(f"Institution '{clean_id}' was deleted while completing Plaid Link.")
                    target_secrets.set_secret(clean_id, "access_token", exchanged["access_token"])
                    latest_cfg = json.loads(row["config_json"] or "{}")
                    prev_item_id = str(latest_cfg.get("plaid_item_id") or "").strip()
                    prev_env = (
                        str(latest_cfg.get("environment") or DEFAULT_PLAID_ENVIRONMENT).strip().lower()
                        or DEFAULT_PLAID_ENVIRONMENT
                    )
                    new_item_id = str(exchanged.get("item_id") or "").strip()
                    item_changed = (not new_item_id) or (new_item_id != prev_item_id) or (inferred_env != prev_env)
                    latest_cfg["environment"] = inferred_env
                    if new_item_id:
                        latest_cfg["plaid_item_id"] = new_item_id
                    elif item_changed:
                        latest_cfg.pop("plaid_item_id", None)
                    if item_changed:
                        latest_cfg.pop("transactions_cursor", None)
                        latest_cfg.pop("plaid_institution_name", None)
                        latest_cfg.pop("pending_residual_cash_reconcile", None)
                    if inferred_env != prev_env and is_canonical_plaid_origin(latest_cfg.get("api_base_url")):
                        latest_cfg.pop("api_base_url", None)
                    conn.execute(
                        """
                        UPDATE institutions
                        SET config_json = ?,
                            last_synced_at = CASE WHEN ? = 1 THEN NULL ELSE last_synced_at END,
                            last_sync_error = CASE WHEN ? = 1 OR last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_error END,
                            last_sync_status = CASE WHEN ? = 1 OR last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_status END
                        WHERE id = ?
                        """,
                        (json.dumps(latest_cfg), int(item_changed), int(item_changed), int(item_changed), clean_id),
                    )
            return {
                "status": "linked",
                "institution_id": clean_id,
                "update_mode": False,
                "plaid_institution_name": None,
                "accounts_linked": 0,
                "has_credentials": True,
            }

        pending, lease_token = runtime.acquire_pending_plaid_auth(clean_id, demo=mode_demo)
        try:
            pending_env = str(pending["environment"])
            pending_api_base = str(pending["api_base"])
            pending_update_mode = bool(pending["update_mode"])
            client_id, secret, _ = resolve_plaid_credentials(
                target_secrets, clean_id, cfg, environment=pending_env
            )
            if not client_id or not secret:
                raise ValueError("Plaid 'client_id' and 'secret' are missing in OS Keyring.")

            poll_res = await poll_plaid_hosted_link(
                client_id,
                secret,
                str(pending["link_token"]),
                update_mode=pending_update_mode,
                environment=pending_env,
                api_base_url=pending_api_base,
                http_transport=runtime.get_plaid_http_transport(),
            )
            if pending_update_mode:
                runtime.commit_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
                with runtime._lifecycle_lock:
                    if runtime._restore_epoch[mode_demo] != start_epoch:
                        raise RuntimeError(
                            "Active database or data mode changed while completing Plaid repair; please retry."
                        )
                    with target_repo.immediate_transaction() as conn:
                        row = conn.execute("SELECT id FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                        if row is None:
                            raise ValueError(f"Institution '{clean_id}' was deleted while completing Plaid repair.")
                        conn.execute(
                            """
                            UPDATE institutions
                            SET last_sync_error = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_error END,
                                last_sync_status = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_status END
                            WHERE id = ?
                            """,
                            (clean_id,),
                        )
                return {
                    "status": "updated",
                    "institution_id": clean_id,
                    "update_mode": True,
                    "plaid_institution_name": cfg.get("plaid_institution_name"),
                    "accounts_linked": 0,
                    "has_credentials": True,
                }

            exchanged = await exchange_plaid_public_token(
                client_id,
                secret,
                str(poll_res["public_token"]),
                environment=pending_env,
                api_base_url=pending_api_base,
                http_transport=runtime.get_plaid_http_transport(),
            )
        except PlaidLinkCompletionError as exc:
            if exc.retryable:
                runtime.release_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
            else:
                runtime.commit_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
            raise ValueError(str(exc)) from exc
        except Exception:
            runtime.release_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
            raise

        runtime.commit_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
        linked_bank_name = poll_res.get("plaid_institution_name")

        with runtime._lifecycle_lock:
            if runtime._restore_epoch[mode_demo] != start_epoch:
                raise RuntimeError(
                    "Active database or data mode changed while completing Plaid Link; "
                    "aborted saving stale access_token. Please re-link."
                )
            with target_repo.immediate_transaction() as conn:
                row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                if row is None:
                    raise ValueError(f"Institution '{clean_id}' was deleted while completing Plaid Link.")
                target_secrets.set_secret(clean_id, "access_token", exchanged["access_token"])
                latest_cfg = json.loads(row["config_json"] or "{}")
                prev_item_id = str(latest_cfg.get("plaid_item_id") or "").strip()
                prev_env = (
                    str(latest_cfg.get("environment") or DEFAULT_PLAID_ENVIRONMENT).strip().lower()
                    or DEFAULT_PLAID_ENVIRONMENT
                )
                new_item_id = str(exchanged.get("item_id") or "").strip()
                item_changed = (not new_item_id) or (new_item_id != prev_item_id) or (pending_env != prev_env)
                latest_cfg["environment"] = pending_env
                if pending.get("country_codes"):
                    latest_cfg["country_codes"] = list(pending["country_codes"])
                if new_item_id:
                    latest_cfg["plaid_item_id"] = new_item_id
                elif item_changed:
                    latest_cfg.pop("plaid_item_id", None)
                if linked_bank_name:
                    latest_cfg["plaid_institution_name"] = linked_bank_name
                elif item_changed:
                    latest_cfg.pop("plaid_institution_name", None)
                if item_changed:
                    latest_cfg.pop("transactions_cursor", None)
                    latest_cfg.pop("pending_residual_cash_reconcile", None)
                if pending_env != prev_env and is_canonical_plaid_origin(latest_cfg.get("api_base_url")):
                    latest_cfg.pop("api_base_url", None)
                conn.execute(
                    """
                    UPDATE institutions
                    SET config_json = ?,
                        last_synced_at = CASE WHEN ? = 1 THEN NULL ELSE last_synced_at END,
                        last_sync_error = CASE WHEN ? = 1 OR last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_error END,
                        last_sync_status = CASE WHEN ? = 1 OR last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_status END
                    WHERE id = ?
                    """,
                    (json.dumps(latest_cfg), int(item_changed), int(item_changed), int(item_changed), clean_id),
                )

        return {
            "status": "linked",
            "institution_id": clean_id,
            "update_mode": False,
            "plaid_institution_name": linked_bank_name,
            "accounts_linked": int(poll_res.get("accounts_count") or 0),
            "has_credentials": True,
        }

    @_app_tool("app_store_credential")
    def app_store_credential(connector_id: str, field: str, value: str) -> dict[str, Any]:
        """Store an API key or OAuth token directly into OS Keyring (never exposed to the LLM)."""
        clean_conn = connector_id.strip()
        clean_field = field.strip()
        clean_val = value.strip()
        if not clean_conn or not clean_field or not clean_val:
            raise ValueError("connector_id, field, and value are all required.")
        field_l = clean_field.lower()
        if field_l == "app_id":
            clean_val = validate_enable_banking_app_id(clean_val)
        elif field_l == "redirect_url":
            clean_val = validate_secure_endpoint_url(clean_val, allow_localhost=True)
        else:
            existing_inst = runtime.repo.get_institution(clean_conn) if clean_conn != SHARED_PLAID_SECRET_ID else None
            is_plaid_target = clean_conn == SHARED_PLAID_SECRET_ID or (
                existing_inst is not None and existing_inst["connector_type"] == "plaid"
            )
            if is_plaid_target and field_l == "client_id":
                clean_val = validate_plaid_client_id(clean_val)
            elif is_plaid_target and field_l in {"secret", "sandbox_secret"}:
                clean_val = validate_plaid_secret(clean_val)
        runtime.secrets.set_secret(clean_conn, clean_field, clean_val)
        return {"status": "stored", "connector_id": clean_conn, "field": clean_field, "has_credentials": True}

    _SQLITE_MAX_INT64 = (1 << 63) - 1

    def _validate_category_label(raw: str) -> str:
        if not isinstance(raw, str):
            raise ValueError("category must be a string.")
        clean = raw.strip()
        if not clean:
            raise ValueError("category cannot be empty.")
        if len(clean) > 80:
            raise ValueError("category must be <= 80 characters.")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
            raise ValueError("category cannot contain control characters.")
        if clean.lower() == "__custom__":
            raise ValueError("category '__custom__' is reserved.")
        if clean.lower() == "uncategorized":
            return "Uncategorized"
        return clean

    def _validate_rule_tx_type(tx_type: str | None) -> str | None:
        if tx_type is None:
            return None
        if not isinstance(tx_type, str):
            raise ValueError("tx_type must be a string or null.")
        clean = tx_type.strip().lower()
        if not clean:
            return None
        if clean not in ALLOWED_RULE_TX_TYPES:
            raise ValueError(
                f"Unsupported tx_type '{clean}' for category rule. "
                f"Allowed values: {sorted(ALLOWED_RULE_TX_TYPES)}."
            )
        return clean

    @_app_tool("app_update_category_rule")
    def app_update_category_rule(
        pattern: str,
        category: str,
        tx_type: str | None = None,
        rule_id: StrictInt | None = None,
        priority: StrictInt | None = None,
        enabled: StrictBool = True,
        property_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist or edit a transaction categorization rule eagerly from the UI and re-categorize banking rows."""
        if not isinstance(pattern, str):
            raise ValueError("pattern must be a string.")
        clean_pattern = pattern.strip()
        if not clean_pattern:
            raise ValueError("pattern and category cannot be empty.")
        clean_category = _validate_category_label(category)
        if clean_category == "Uncategorized":
            raise ValueError("Category rules cannot target 'Uncategorized'. Delete or disable conflicting rules instead.")
        compile_safe_category_regex(clean_pattern)
        clean_tx_type = _validate_rule_tx_type(tx_type)
        prop_supplied = property_id is not None
        clean_prop_id: str | None = None
        if prop_supplied:
            if not isinstance(property_id, str):
                raise ValueError("property_id must be a string or null.")
            clean_prop_id = property_id.strip() or None

        if rule_id is not None and (
            isinstance(rule_id, bool) or not isinstance(rule_id, int) or not (1 <= rule_id <= _SQLITE_MAX_INT64)
        ):
            raise ValueError("rule_id must be a positive 64-bit integer.")
        if priority is not None and (
            isinstance(priority, bool) or not isinstance(priority, int) or not (1 <= priority <= 10000)
        ):
            raise ValueError("priority must be an integer between 1 and 10000.")
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean.")

        target_repo = runtime.repo
        with target_repo.immediate_transaction() as conn:
            saved_id, prev = target_repo.save_category_rule(
                pattern=clean_pattern,
                category=clean_category,
                tx_type=clean_tx_type,
                property_id=clean_prop_id,
                property_id_supplied=prop_supplied,
                priority=priority,
                rule_id=rule_id,
                enabled=enabled,
                conn=conn,
            )
            eff_priority = (
                int(prev["priority"])
                if (prev is not None and priority is None)
                else (priority if priority is not None else 100)
            )
            eff_property_id = (
                (clean_prop_id if prop_supplied else (prev.get("property_id") if prev is not None else None))
                if clean_tx_type in {"property_expense", "rent"}
                else None
            )
            if prev is not None and bool(prev.get("enabled", 1)) and (
                str(prev.get("pattern") or "") != clean_pattern
                or str(prev.get("category") or "") != clean_category
                or prev.get("tx_type") != clean_tx_type
                or prev.get("property_id") != eff_property_id
                or int(prev.get("priority") or 100) != eff_priority
                or not enabled
            ):
                reset_rule_matched_transactions(
                    target_repo,
                    old_pattern=str(prev["pattern"]),
                    old_category=str(prev["category"]),
                    old_tx_type=prev.get("tx_type"),
                    old_property_id=prev.get("property_id"),
                )
            if prev is not None:
                for dup in prev.get("_replaced_duplicates") or []:
                    if bool(dup.get("enabled", 1)):
                        reset_rule_matched_transactions(
                            target_repo,
                            old_pattern=str(dup["pattern"]),
                            old_category=str(dup["category"]),
                            old_tx_type=dup.get("tx_type"),
                            old_property_id=dup.get("property_id"),
                        )
            stats = apply_categorization_and_dedup(target_repo)
        return {
            "status": "saved",
            "rule_id": saved_id,
            "categorized_count": stats["categorized"],
        }

    @_app_tool("app_delete_category_rule")
    def app_delete_category_rule(rule_id: StrictInt, recategorize: StrictBool = True) -> dict[str, Any]:
        """Delete a category rule from the UI and optionally re-evaluate non-locked matching banking rows."""
        if isinstance(rule_id, bool) or not isinstance(rule_id, int) or not (1 <= rule_id <= _SQLITE_MAX_INT64):
            raise ValueError("rule_id must be a positive 64-bit integer.")
        if not isinstance(recategorize, bool):
            raise ValueError("recategorize must be a boolean.")

        target_repo = runtime.repo
        with target_repo.immediate_transaction() as conn:
            deleted = target_repo.delete_category_rule(rule_id, conn=conn)
            if deleted is None:
                raise ValueError(f"Category rule {rule_id} not found.")
            reset_count = 0
            recategorized_count = 0
            if recategorize and bool(deleted.get("enabled", 1)):
                reset_count = reset_rule_matched_transactions(
                    target_repo,
                    old_pattern=str(deleted["pattern"]),
                    old_category=str(deleted["category"]),
                    old_tx_type=deleted.get("tx_type"),
                    old_property_id=deleted.get("property_id"),
                )
                stats = apply_categorization_and_dedup(target_repo)
                recategorized_count = stats["categorized"]
        return {
            "status": "deleted",
            "rule_id": rule_id,
            "reset_count": reset_count,
            "recategorized_count": recategorized_count,
        }

    @_app_tool("app_categorize_transactions")
    def app_categorize_transactions(
        transaction_ids: list[StrictInt],
        category: str,
        tx_type: str | None = None,
        lock: StrictBool = True,
        property_id: str | None = None,
    ) -> dict[str, Any]:
        """Directly categorize one or more banking transactions with manual-override protection."""
        if not isinstance(transaction_ids, list) or not transaction_ids:
            raise ValueError("transaction_ids must be a non-empty list of transaction IDs.")
        if len(transaction_ids) > 500:
            raise ValueError("transaction_ids cannot exceed 500 items per call.")
        validated_ids: list[int] = []
        for raw_id in transaction_ids:
            if isinstance(raw_id, bool) or not isinstance(raw_id, int) or not (1 <= raw_id <= _SQLITE_MAX_INT64):
                raise ValueError("Every transaction_id must be a positive 64-bit integer.")
            validated_ids.append(raw_id)

        clean_category = _validate_category_label(category)
        clean_tx_type = _validate_rule_tx_type(tx_type)
        prop_supplied = property_id is not None
        clean_prop_id: str | None = None
        if prop_supplied:
            if not isinstance(property_id, str):
                raise ValueError("property_id must be a string or null.")
            clean_prop_id = property_id.strip() or None
        if not isinstance(lock, bool):
            raise ValueError("lock must be a boolean.")
        if clean_category == "Uncategorized" and lock:
            raise ValueError(
                "Cannot lock 'Uncategorized'; pass lock=False to unlock for automatic rules, or pick a category such as 'Other'."
            )

        target_repo = runtime.repo
        with target_repo.immediate_transaction() as conn:
            res = target_repo.categorize_transactions(
                validated_ids,
                clean_category,
                tx_type=clean_tx_type,
                property_id=clean_prop_id,
                property_id_supplied=prop_supplied,
                lock=lock,
                banking_account_types=BANKING_ACCOUNT_TYPES,
                protected_tx_types=BROKERAGE_PROTECTED_TX_TYPES,
                conn=conn,
            )
            recategorized_count = 0
            if not lock and clean_category == "Uncategorized":
                stats = apply_categorization_and_dedup(target_repo)
                recategorized_count = stats["categorized"]
        return {
            "status": "updated",
            "updated_count": res["updated_count"],
            "skipped_pending_tx_type_count": res["skipped_pending_tx_type_count"],
            "skipped_internal_transfer_tx_type_count": res["skipped_internal_transfer_tx_type_count"],
            "recategorized_count": recategorized_count,
            "category": clean_category,
            "tx_type": clean_tx_type,
            "property_id": (
                clean_prop_id
                if (prop_supplied and (clean_tx_type is None or clean_tx_type in {"property_expense", "rent"}))
                else None
            ),
            "locked": lock,
        }

    @_app_tool("app_preview_category_rule")
    def app_preview_category_rule(
        pattern: str,
        window: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        include_pending: StrictBool = False,
    ) -> dict[str, Any]:
        """Dry-run a regex category rule against banking transactions in the selected spending window."""
        if not isinstance(include_pending, bool):
            raise ValueError("include_pending must be a boolean.")
        if start_date is not None and not isinstance(start_date, str):
            raise ValueError("start_date must be a YYYY-MM-DD string.")
        if end_date is not None and not isinstance(end_date, str):
            raise ValueError("end_date must be a YYYY-MM-DD string.")
        if window is not None and not isinstance(window, str):
            raise ValueError("window must be a string.")
        s_start, s_end = _resolve_spending_window(window, start_date=start_date, end_date=end_date)
        return compute_category_rule_preview(
            runtime.repo,
            pattern=pattern,
            start_date=s_start,
            end_date=s_end,
            include_pending=include_pending,
        )

    def _decode_archive_base64(raw_b64: str | None) -> bytes | None:
        if raw_b64 is None:
            return None
        if not isinstance(raw_b64, str):
            raise ValueError("archive_base64 must be a base64 string.")
        if len(raw_b64) > MAX_UPLOAD_ARCHIVE_B64_CHARS * 2:
            raise ValueError(
                f"Uploaded archive exceeds direct upload limit ({MAX_UPLOAD_ARCHIVE_BYTES // (1024 * 1024)} MiB). "
                f"Copy it into '{runtime.backups_dir}' and open it in Saved Local Backups instead."
            )
        compact = "".join(raw_b64.split())
        if not compact:
            raise ValueError("archive_base64 cannot be empty.")
        if len(compact) > MAX_UPLOAD_ARCHIVE_B64_CHARS:
            raise ValueError(
                f"Uploaded archive exceeds direct upload limit ({MAX_UPLOAD_ARCHIVE_BYTES // (1024 * 1024)} MiB). "
                f"Copy it into '{runtime.backups_dir}' and open it in Saved Local Backups instead."
            )
        try:
            decoded = base64.b64decode(compact.encode("ascii"), validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("Invalid base64 encoding for uploaded archive.") from exc
        if len(decoded) > MAX_UPLOAD_ARCHIVE_BYTES:
            raise ValueError(
                f"Uploaded archive exceeds direct upload limit ({MAX_UPLOAD_ARCHIVE_BYTES // (1024 * 1024)} MiB)."
            )
        return decoded

    @_app_tool("app_list_backups")
    def app_list_backups() -> dict[str, Any]:
        """List saved `.zip`/`.db` backups and live credential readiness for the Connections tab UI."""
        with runtime._lifecycle_lock:
            runtime.reload_live_profile_if_changed()
            mode: Literal["live", "demo"] = "demo" if runtime.demo else "live"
            insts = runtime.repo.list_institutions(enabled_only=False)
            gdrive_dump = [f.model_dump(mode="json") for f in runtime.profile.gdrive_folders]
            checklist = build_credential_setup_checklist(insts, gdrive_dump, runtime.secrets)
            return {
                "data_mode": mode,
                "backups_dir": str(runtime.backups_dir),
                "imports_dir": str(runtime.imports_dir),
                "current_schema_version": CURRENT_SCHEMA_VERSION,
                "max_upload_bytes": MAX_UPLOAD_ARCHIVE_BYTES,
                "backups": list_available_backups(runtime.backups_dir, runtime.imports_dir),
                "credential_setup_checklist": checklist,
                "credential_setup_summary": summarize_credential_checklist(checklist),
            }

    @_app_tool("app_export_backup")
    def app_export_backup(
        scope: Literal["full", "connections_config"] = "full",
        label: str | None = None,
        include_encrypted_credentials: StrictBool = False,
        passphrase: str | None = None,
    ) -> dict[str, Any]:
        """Export a portable `.zip` backup (with optional passphrase-encrypted keyring bundle; bypasses LLM)."""
        if not isinstance(include_encrypted_credentials, bool):
            raise ValueError("include_encrypted_credentials must be a boolean.")
        with runtime._lifecycle_lock:
            runtime.reload_live_profile_if_changed()
            mode: Literal["live", "demo"] = "demo" if runtime.demo else "live"
            res = create_backup_archive(
                repo=runtime.repo,
                profile=runtime.profile,
                source_secrets=runtime.secrets,
                backups_dir=runtime.backups_dir,
                data_mode=mode,
                scope=scope,
                label=label,
                include_encrypted_credentials=include_encrypted_credentials,
                passphrase=passphrase if include_encrypted_credentials else None,
            )
            res["backups"] = list_available_backups(runtime.backups_dir, runtime.imports_dir)
            return res

    @_app_tool("app_inspect_backup")
    def app_inspect_backup(
        backup_path: str | None = None,
        archive_base64: str | None = None,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Inspect a local backup file or UI-uploaded `.zip`/`.db` read-only with live Required Keys Checklist."""
        decoded = _decode_archive_base64(archive_base64)
        with runtime._lifecycle_lock:
            mode: Literal["live", "demo"] = "demo" if runtime.demo else "live"
            return inspect_backup_source(
                target_secrets=runtime.secrets,
                backups_dir=runtime.backups_dir,
                imports_dir=runtime.imports_dir,
                active_data_mode=mode,
                backup_path=backup_path,
                archive_bytes=decoded,
                filename=filename,
            )

    @_app_tool("app_import_backup")
    def app_import_backup(
        backup_path: str | None = None,
        archive_base64: str | None = None,
        filename: str | None = None,
        import_mode: Literal["full", "connections_only"] = "full",
        passphrase: str | None = None,
        overwrite_existing_credentials: StrictBool = False,
        allow_demo_into_live: StrictBool = False,
        credentials_only: StrictBool = False,
    ) -> dict[str, Any]:
        """Import a `.zip` backup or raw legacy `.db` (and optionally unlock `credentials.enc`; bypasses LLM)."""
        if not isinstance(overwrite_existing_credentials, bool):
            raise ValueError("overwrite_existing_credentials must be a boolean.")
        if not isinstance(allow_demo_into_live, bool):
            raise ValueError("allow_demo_into_live must be a boolean.")
        if not isinstance(credentials_only, bool):
            raise ValueError("credentials_only must be a boolean.")
        decoded = _decode_archive_base64(archive_base64)
        clean_pass = passphrase if (isinstance(passphrase, str) and passphrase != "") else None
        with runtime._lifecycle_lock:
            if not credentials_only:
                runtime.assert_no_active_sync("app_import_backup")
            runtime.reload_live_profile_if_changed()
            if (not credentials_only) and import_mode == "connections_only" and not runtime.demo:
                runtime.validate_live_profile_on_disk()
            mode: Literal["live", "demo"] = "demo" if runtime.demo else "live"
            res = import_backup_source(
                target_repo=runtime.repo,
                current_profile=runtime.profile,
                replace_profile_fn=runtime.replace_active_profile,
                target_secrets=runtime.secrets,
                backups_dir=runtime.backups_dir,
                imports_dir=runtime.imports_dir,
                active_data_mode=mode,
                ensure_default_global_fn=runtime.ensure_default_global_sources,
                backup_path=backup_path,
                archive_bytes=decoded,
                filename=filename,
                import_mode=import_mode,
                passphrase=clean_pass,
                overwrite_existing_credentials=overwrite_existing_credentials,
                allow_demo_into_live=allow_demo_into_live,
                credentials_only=credentials_only,
                demo_seed_version=DEMO_SEED_VERSION if runtime.demo else None,
            )
            if not credentials_only:
                runtime._restore_epoch[runtime.demo] += 1
            runtime.clear_all_pending_auth(demo=runtime.demo)
            if (not credentials_only) and import_mode == "full":
                compute_net_worth_summary(runtime.repo, persist_snapshot=True)
            res["connections"] = _build_connections_payload(include_ui_config=True)
            res["backups"] = list_available_backups(runtime.backups_dir, runtime.imports_dir)
            return res

    def _real_estate_refresh_bundle(
        currency: str | None,
        period: str = "TTM",
        *,
        persist_snapshot: bool = False,
    ) -> dict[str, Any]:
        runtime.reload_live_profile_if_changed()
        req_ccy = (currency or runtime.profile.base_currency or "USD").strip().upper()
        active_ccy = req_ccy if req_ccy in {"USD", "EUR"} else "USD"
        return {
            "real_estate": compute_real_estate_summary(runtime.repo, currency=active_ccy, period=period),
            "net_worth": compute_net_worth_summary(runtime.repo, currency=active_ccy, persist_snapshot=persist_snapshot),
        }

    @_app_tool("app_upsert_property")
    def app_upsert_property(
        payload: dict[str, Any],
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Create or update a property from the Real Estate tab and return refreshed real_estate + net_worth."""
        period = normalize_real_estate_period(period)  # validate before mutating
        prop = _validate_property_upsert(payload, persist_net_worth=False)
        return {"status": "saved", "property": prop, **_real_estate_refresh_bundle(currency, period, persist_snapshot=True)}

    @_app_tool("app_delete_property")
    def app_delete_property(
        property_id: str,
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Delete a property and its cascaded mortgages/cashflows/ledger entries from the local ledger."""
        period = normalize_real_estate_period(period)  # validate before mutating
        clean_id = str(property_id or "").strip()
        if not clean_id:
            raise ValueError("property_id is required.")
        deleted = runtime.repo.delete_property(clean_id)
        return {
            "status": "deleted" if deleted else "not_found",
            "property_id": clean_id,
            **_real_estate_refresh_bundle(currency, period, persist_snapshot=deleted),
        }

    @_app_tool("app_upsert_mortgage")
    def app_upsert_mortgage(
        payload: dict[str, Any],
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Create or update a mortgage linked to a property and return refreshed real_estate + net_worth."""
        period = normalize_real_estate_period(period)  # validate before mutating
        mtg = _validate_mortgage_upsert(payload, persist_net_worth=False)
        return {"status": "saved", "mortgage": mtg, **_real_estate_refresh_bundle(currency, period, persist_snapshot=True)}

    @_app_tool("app_delete_mortgage")
    def app_delete_mortgage(
        mortgage_id: str,
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Delete a mortgage from the local SQLite ledger."""
        period = normalize_real_estate_period(period)  # validate before mutating
        clean_id = str(mortgage_id or "").strip()
        if not clean_id:
            raise ValueError("mortgage_id is required.")
        deleted = runtime.repo.delete_mortgage(clean_id)
        return {
            "status": "deleted" if deleted else "not_found",
            "mortgage_id": clean_id,
            **_real_estate_refresh_bundle(currency, period, persist_snapshot=deleted),
        }

    @_app_tool("app_upsert_property_portal")
    def app_upsert_property_portal(
        payload: dict[str, Any],
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Create or update a real estate portal (PM, Mortgage Servicer, or HOA) with optional multi-property links."""
        period = normalize_real_estate_period(period)  # validate before mutating
        portal = _validate_portal_upsert(payload)
        return {"status": "saved", "portal": portal, **_real_estate_refresh_bundle(currency, period)}

    @_app_tool("app_delete_property_portal")
    def app_delete_property_portal(
        portal_id: str,
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Delete a real estate portal from the local SQLite ledger (unlinking properties/mortgages cleanly)."""
        period = normalize_real_estate_period(period)  # validate before mutating
        clean_id = str(portal_id or "").strip()
        if not clean_id:
            raise ValueError("portal_id is required.")
        deleted = runtime.repo.delete_property_portal(clean_id)
        return {
            "status": "deleted" if deleted else "not_found",
            "portal_id": clean_id,
            **_real_estate_refresh_bundle(currency, period),
        }

    @_app_tool("app_upsert_property_ledger_entry")
    def app_upsert_property_ledger_entry(
        payload: dict[str, Any],
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Create or update a mortgage, HOA, or direct property expense entry from the Real Estate tab."""
        period = normalize_real_estate_period(period)  # validate before mutating
        ids = _validate_ledger_entries_upsert(payload)
        return {
            "status": "saved",
            "entry_id": ids[0],
            "recorded_count": len(ids),
            **_real_estate_refresh_bundle(currency, period),
        }

    @_app_tool("app_delete_property_ledger_entry")
    def app_delete_property_ledger_entry(
        entry_id: StrictInt,
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Delete a property ledger entry by ID from the Real Estate tab."""
        period = normalize_real_estate_period(period)  # validate before mutating
        if isinstance(entry_id, bool) or not isinstance(entry_id, int) or not (1 <= entry_id <= _SQLITE_MAX_INT64):
            raise ValueError("entry_id must be a positive 64-bit integer.")
        deleted = runtime.repo.delete_property_ledger_entry(entry_id)
        return {
            "status": "deleted" if deleted else "not_found",
            "entry_id": entry_id,
            **_real_estate_refresh_bundle(currency, period),
        }

    return mcp, runtime


def cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Financial Planner strictly read-only MCP Server")
    parser.add_argument("--data-dir", type=str, default=None, help="Private data directory (${PLUGIN_DATA})")
    parser.add_argument("--demo", action="store_true", help="Launch with isolated anonymized demo ledger")
    parser.add_argument(
        "--host-mode",
        choices=sorted(HOST_MODES),
        default="antigravity",
        help="Agent host: 'antigravity' (MCP App dashboard + app_* tools) or 'claude-code' (no app_* tools)",
    )
    args = parser.parse_args(argv)

    mcp, _ = create_server(
        data_dir=resolve_data_dir_arg(args.data_dir),
        demo=args.demo,
        host_mode=args.host_mode,
    )
    mcp.run()


if __name__ == "__main__":
    cli()
