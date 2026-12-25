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
import logging
import os
import signal
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.resources import ResourceContent, ResourceResult

from .app_capability_gate import AppCapabilityGate

# Shared connector_config contract objects that `main` keeps re-exporting for existing importers.
from .connector_config import ALLOWED_CONFIG_KEYS_BY_CONNECTOR as ALLOWED_CONFIG_KEYS_BY_CONNECTOR
from .connector_config import ALLOWED_CONNECTOR_TYPES as ALLOWED_CONNECTOR_TYPES
from .connector_config import ALLOWED_PORTAL_PARSER_HINTS as ALLOWED_PORTAL_PARSER_HINTS
from .connector_config import PORTAL_COUNTRY_GROUP_RE as PORTAL_COUNTRY_GROUP_RE
from .connector_config import RESERVED_SHARED_CREDENTIAL_SLUGS as RESERVED_SHARED_CREDENTIAL_SLUGS
from .connector_config import SLUG_RE as SLUG_RE
from .connector_config import validate_portal_url as _validate_portal_url  # noqa: F401  # compat alias (tools moved to tools/)
from .connections_payload import _credentials_present as _credentials_present  # noqa: F401  # compat alias (moved to connections_payload)
from .connections_payload import make_connections_payload_builder
from .connectors.base import BaseConnector, IpCountryChecker
from .constants import (
    APP_ONLY_META,
    APP_URI,
    FALLBACK_HTML,
    HOST_MODES,
    HOST_PROFILES,
)
# Dashboard constants are used by `tools/dashboard.py`; read-only re-exports for existing importers.
from .constants import DASHBOARD_META as DASHBOARD_META
from .constants import MAX_TICKER_CATEGORY_IMPORT_ROWS as MAX_TICKER_CATEGORY_IMPORT_ROWS
from .constants import MAX_TICKER_CATEGORY_TEXT_BYTES as MAX_TICKER_CATEGORY_TEXT_BYTES
from .constants import SERVER_API_VERSION as SERVER_API_VERSION
# Analyst input-validation constants are used by `tool_args.py` and `engines/analyst.py`.
from .constants import MAX_ANALYST_BENCHMARKS as MAX_ANALYST_BENCHMARKS
from .constants import MAX_ANALYST_CUSTOM_COMPONENTS as MAX_ANALYST_CUSTOM_COMPONENTS
from .constants import MAX_ANALYST_SYMBOL_LEN as MAX_ANALYST_SYMBOL_LEN
from .constants import RESERVED_ANALYST_SERIES_KEYS as RESERVED_ANALYST_SERIES_KEYS
# Connections-payload allowlists are used by `connections_payload.py`; read-only re-exports for existing importers.
from .constants import MODEL_PUBLIC_CONFIG_KEYS as MODEL_PUBLIC_CONFIG_KEYS
from .constants import UI_EDITABLE_CONFIG_KEYS as UI_EDITABLE_CONFIG_KEYS
# Spending window map is used by `tool_args.py`; read-only re-export for existing importers.
from .constants import SPENDING_WINDOW_DAYS as SPENDING_WINDOW_DAYS
# Upload caps are used by `tools/backup.py`; read-only re-exports for existing importers
# (tests patching these values must target `financial_planner.tools.backup` and `financial_planner.backup`, not `main`).
from .constants import MAX_UPLOAD_ARCHIVE_B64_CHARS as MAX_UPLOAD_ARCHIVE_B64_CHARS
from .constants import MAX_UPLOAD_ARCHIVE_BYTES as MAX_UPLOAD_ARCHIVE_BYTES
# Secret-field list is used by `tools/institutions.py`; read-only re-export for existing importers.
from .constants import KNOWN_INSTITUTION_SECRET_FIELDS as KNOWN_INSTITUTION_SECRET_FIELDS
# Non-ASPSP country groups are used by `tools/auth_flows.py`; read-only re-export for existing importers.
from .constants import NON_ASPSP_COUNTRY_GROUPS as NON_ASPSP_COUNTRY_GROUPS
from .constants import SQLITE_MAX_INT64 as SQLITE_MAX_INT64
# Pending-auth limits are used by `runtime.AppRuntime`; read-only re-exports for existing importers
# (tests patching these values must target `financial_planner.runtime`, not `main`).
from .constants import MAX_PENDING_EB_AUTH_ENTRIES as MAX_PENDING_EB_AUTH_ENTRIES
from .constants import MAX_PENDING_PLAID_AUTH_ENTRIES as MAX_PENDING_PLAID_AUTH_ENTRIES
from .constants import MAX_PENDING_RH_AUTH_ENTRIES as MAX_PENDING_RH_AUTH_ENTRIES
from .constants import PENDING_EB_AUTH_TTL_SECONDS as PENDING_EB_AUTH_TTL_SECONDS
from .constants import PENDING_PLAID_AUTH_TTL_SECONDS as PENDING_PLAID_AUTH_TTL_SECONDS
from .constants import PENDING_RH_AUTH_TTL_SECONDS as PENDING_RH_AUTH_TTL_SECONDS
from .runtime import AppRuntime as AppRuntime
from .runtime import default_data_dir as default_data_dir
from .runtime import resolve_data_dir_arg as resolve_data_dir_arg
from .secrets import SecretStore
# Former private `main` names for the shared tool-argument parsers; compat aliases (all callers moved to `tools/`).
from .tool_args import parse_analyst_benchmarks as _parse_analyst_benchmarks  # noqa: F401
from .tool_args import parse_analyst_custom_benchmark as _parse_analyst_custom_benchmark  # noqa: F401
from .tool_args import parse_analyst_primary_benchmark as _parse_analyst_primary_benchmark  # noqa: F401
from .tool_args import parse_finite_float as _parse_finite_float  # noqa: F401
from .tool_args import parse_int_range as _parse_int_range  # noqa: F401
from .tool_args import parse_non_negative_float as _parse_non_negative_float  # noqa: F401
from .tool_args import parse_optional_tax_year as _parse_optional_tax_year  # noqa: F401
from .tool_args import parse_signed_float as _parse_signed_float  # noqa: F401
from .tool_args import parse_strict_bool as _parse_strict_bool  # noqa: F401
from .tool_args import resolve_spending_window as _resolve_spending_window  # noqa: F401
from .tools import ToolContext
from .tools import analytics as analytics_tools
from .tools import auth_flows as auth_flows_tools
from .tools import backup as backup_tools
from .tools import categories as categories_tools
from .tools import dashboard as dashboard_tools
from .tools import institutions as institutions_tools
from .tools import real_estate as real_estate_tools
from .tools import sync as sync_tools
from .tools import updates as updates_tools

UI_DIST_HTML = Path(__file__).with_name("ui_dist") / "dashboard.html"


def _load_dashboard_html() -> str:
    override = os.environ.get("FINANCIAL_PLANNER_UI_HTML")
    if override and Path(override).is_file():
        return Path(override).read_text(encoding="utf-8")
    if UI_DIST_HTML.is_file():
        return UI_DIST_HTML.read_text(encoding="utf-8")
    return FALLBACK_HTML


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

    Every host difference comes from `HOST_PROFILES[host_mode]` (see `constants.HostProfile`).
    """
    if host_mode not in HOST_MODES:
        raise ValueError(f"Unsupported host_mode '{host_mode}'. Expected one of {sorted(HOST_MODES)}.")
    host = HOST_PROFILES[host_mode]
    runtime = AppRuntime(
        data_dir=resolve_data_dir_arg(data_dir),
        demo=demo,
        secret_store=secret_store,
        ip_checker=ip_checker,
        connector_overrides=connector_overrides,
        host=host,
    )

    mcp = FastMCP("financial-planner")
    registered_app_tools: list[str] = []

    def _app_tool(name: str) -> Any:
        if not host.app_tools:
            return lambda fn: fn
        if name not in registered_app_tools:
            registered_app_tools.append(name)
        return mcp.tool(name=name, meta=APP_ONLY_META)

    # ── UI Resource ───────────────────────────────────────────────────────

    if host.require_ui_capability:
        mcp.add_middleware(AppCapabilityGate(registered_app_tools, app_resource_uris=(APP_URI,)))

    if host.app_tools:

        @mcp.resource(
            APP_URI,
            name="Financial Planner Dashboard",
            mime_type="text/html;profile=mcp-app",
            meta={"ui": {"prefersBorder": False}},
        )
        def dashboard_html() -> ResourceResult:
            return ResourceResult(
                contents=[
                    ResourceContent(
                        _load_dashboard_html(),
                        mime_type="text/html;profile=mcp-app",
                        meta={"ui": host.resource_ui_meta},
                    )
                ]
            )

    # ── Tool Groups (tools/*.py) ──────────────────────────────────────────

    _build_connections_payload = make_connections_payload_builder(runtime)

    tool_ctx = ToolContext(
        mcp=mcp,
        runtime=runtime,
        app_tool=_app_tool,
        host=host,
        build_connections_payload=_build_connections_payload,
        registered_app_tools=registered_app_tools,
    )
    dashboard_tools.register(tool_ctx)
    sync_tools.register(tool_ctx)
    auth_flows_tools.register(tool_ctx)
    institutions_tools.register(tool_ctx)
    analytics_tools.register(tool_ctx)
    categories_tools.register(tool_ctx)
    backup_tools.register(tool_ctx)
    real_estate_tools.register(tool_ctx)
    updates_tools.register(tool_ctx)

    return mcp, runtime


def _install_clean_shutdown_handlers() -> Any:
    """Install a POSIX SIGTERM handler that exits 0 immediately, returning the prior handler (if any).

    FastMCP's stdio transport reads `stdin` from a background worker thread blocked in `read(0)`, which
    prevents `SystemExit(0)` from completing interpreter shutdown if the host sends SIGTERM before closing stdin.
    All SQLite operations in `LedgerRepository` use short-lived WAL transactions, and FastMCP flushes each
    complete JSON-RPC frame as it is written, so calling `os._exit(0)` directly (without calling buffered
    Python `stream.flush()` inside signal context, which risks `RuntimeError` reentrancy or blocking) is safe
    and deterministic.
    """
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            os._exit(0)

        return signal.signal(signal.SIGTERM, _handle_sigterm)
    return None


def cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Financial Planner strictly read-only MCP Server", allow_abbrev=False)
    parser.add_argument("--data-dir", type=str, default=None, help="Private data directory (${PLUGIN_DATA})")
    parser.add_argument("--demo", action="store_true", help="Launch with isolated anonymized demo ledger")
    parser.add_argument(
        "--host-mode",
        choices=sorted(HOST_MODES),
        default="antigravity",
        help=(
            "Agent host: 'antigravity' or 'claude-desktop' (MCP App dashboard + app_* tools), "
            "or 'claude-code' (text only, no app_* tools)"
        ),
    )
    args = parser.parse_args(argv)

    uv_env = os.environ.get("UV_PROJECT_ENVIRONMENT", "")
    if "${" in uv_env:
        logging.getLogger(__name__).warning(
            "UV_PROJECT_ENVIRONMENT contains an unexpanded placeholder (%r); "
            "launch via scripts/launch_mcp.py or fix any custom/legacy UV_PROJECT_ENVIRONMENT override.",
            uv_env,
        )

    try:
        resolved_data_dir = resolve_data_dir_arg(args.data_dir)
    except (ValueError, RuntimeError) as exc:
        print("financial-planner-mcp: " + str(exc), file=sys.stderr)
        raise SystemExit(2) from None

    clean_exit = False
    prev_sigterm = _install_clean_shutdown_handlers()
    try:
        mcp, _ = create_server(
            data_dir=resolved_data_dir,
            demo=args.demo,
            host_mode=args.host_mode,
        )
        try:
            mcp.run()
        except KeyboardInterrupt:
            pass
        clean_exit = True
    finally:
        if prev_sigterm is not None and hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
            if clean_exit and argv is None:
                # Keep SIGTERM ignored at the kernel level through Py_FinalizeEx so a host's
                # close(stdin) -> SIGTERM shutdown sequence cannot kill interpreter teardown with
                # -15 (translated by `uv` into exit status 143).
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            else:
                signal.signal(signal.SIGTERM, prev_sigterm)


if __name__ == "__main__":
    cli()
