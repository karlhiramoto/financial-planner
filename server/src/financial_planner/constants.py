"""Shared constants for the MCP server: app identity, tool metas, host modes and config-key sets.

Stdlib-only leaf module: it must never import third-party packages or other `financial_planner`
modules, so every server module (including `backup`, `runtime`, `tools`, and `main`) can use it
without cycles. `main.py` re-exports these names for existing importers, and `backup.py` re-exports
`MAX_UPLOAD_ARCHIVE_BYTES`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

APP_URI = "ui://financial-planner/dashboard.html"
# Increment whenever app-only tool contracts or required dashboard payload fields change.
SERVER_API_VERSION = 18
MAX_UPLOAD_ARCHIVE_BYTES = 5 * 1024 * 1024  # 5 MiB raw (~6.7 MiB base64) for MCP App IPC upload
MAX_UPLOAD_ARCHIVE_B64_CHARS = ((MAX_UPLOAD_ARCHIVE_BYTES + 2) // 3) * 4 + 64
MAX_TICKER_CATEGORY_IMPORT_ROWS = 1000
MAX_TICKER_CATEGORY_TEXT_BYTES = 256 * 1024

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


@dataclass(frozen=True, slots=True)
class HostProfile:
    """Everything that differs between agent hosts. Add a field here instead of testing the mode name."""

    # Register the `ui://` dashboard and the app-only `app_*` tools.
    app_tools: bool
    # Hide and reject app-only tools and UI resource unless the client declared the MCP Apps extension.
    require_ui_capability: bool
    # `open_financial_dashboard` returns only headline totals; the UI fetches each tab itself.
    lean_dashboard: bool
    # Allow in-place self-updates when install_mode permits (False for host-managed extensions like `.mcpb`).
    allow_self_update: bool
    # Holdings per account in the `open_financial_dashboard(tab="accounts")` snapshot (None = all).
    holdings_limit_per_account: int | None
    # `_meta.ui` fields for the dashboard HTML content item.
    resource_ui_meta: dict[str, Any]
    dashboard_description: str
    # Formatted with `mode`, `tab`, and `currency`.
    dashboard_headline: str
    # Formatted with `mode`, `tab`, and `currency` when a live session does not declare MCP Apps support.
    text_only_dashboard_headline: str
    restart_hint: str
    managed_update_hint: str


_OPENED_HEADLINE = "Financial Planner ({mode} mode) opened on tab '{tab}' in {currency}."
_TEXT_ONLY_HEADLINE = (
    "Financial Planner ({mode} mode) summary for '{tab}' in {currency} "
    "(text only: the interactive dashboard needs Antigravity or the Claude Desktop extension)."
)

HOST_PROFILES: dict[str, HostProfile] = {
    "antigravity": HostProfile(
        app_tools=True,
        require_ui_capability=False,
        lean_dashboard=False,
        allow_self_update=True,
        holdings_limit_per_account=None,
        resource_ui_meta={"prefersBorder": False},
        dashboard_description=(
            "Open or update the interactive Financial Planner side-pane / sidebar dashboard. "
            "All arguments are optional so Antigravity entrypoint launches work with `{}`. "
            "Returns a concise text summary for the LLM (`content`) and structured data for the UI."
        ),
        dashboard_headline=_OPENED_HEADLINE,
        text_only_dashboard_headline=_TEXT_ONLY_HEADLINE,
        restart_hint="Restart 'financial-planner_planner' in Antigravity MCP Servers settings to activate it.",
        managed_update_hint="This installation is managed by Antigravity Marketplace, which updates automatically.",
    ),
    # Claude Code never renders a plugin server's MCP App, and would list `app_*` as ordinary tools.
    "claude-code": HostProfile(
        app_tools=False,
        require_ui_capability=False,
        lean_dashboard=False,
        allow_self_update=True,
        holdings_limit_per_account=25,
        resource_ui_meta={},
        dashboard_description=(
            "Return a Financial Planner dashboard summary (net worth, rebalancing drift, connections, "
            "and optional tab snapshot). The interactive dashboard does not render from the Claude Code plugin "
            "(it needs Antigravity or the Claude Desktop extension); this tool returns text and structured "
            "summary data only."
        ),
        dashboard_headline=_TEXT_ONLY_HEADLINE,
        text_only_dashboard_headline=_TEXT_ONLY_HEADLINE,
        restart_hint="Restart Claude Code (or reconnect the planner server with /mcp) to activate it.",
        managed_update_hint="Update the plugin with `claude plugin update financial-planner@financial-planner`.",
    ),
    "claude-desktop": HostProfile(
        app_tools=True,
        require_ui_capability=True,
        lean_dashboard=True,
        allow_self_update=False,
        holdings_limit_per_account=None,
        # `preferredDisplayMode` is a Claude extension to `_meta.ui`: open in the side panel.
        resource_ui_meta={"prefersBorder": False, "preferredDisplayMode": "fullscreen"},
        dashboard_description=(
            "Open or update the interactive Financial Planner dashboard beside the chat. All arguments are "
            "optional. Returns headline totals only; use the other Financial Planner tools for details."
        ),
        dashboard_headline=_OPENED_HEADLINE,
        text_only_dashboard_headline=_TEXT_ONLY_HEADLINE,
        restart_hint="Quit and reopen Claude Desktop to activate it.",
        managed_update_hint=(
            "Download the new `.mcpb` from the GitHub release and install it under Settings > Extensions."
        ),
    ),
}
HOST_MODES = frozenset(HOST_PROFILES)
PENDING_EB_AUTH_TTL_SECONDS = 1800.0
MAX_PENDING_EB_AUTH_ENTRIES = 64
PENDING_RH_AUTH_TTL_SECONDS = 1800.0
MAX_PENDING_RH_AUTH_ENTRIES = 64
PENDING_PLAID_AUTH_TTL_SECONDS = 1800.0
MAX_PENDING_PLAID_AUTH_ENTRIES = 64
NON_ASPSP_COUNTRY_GROUPS = frozenset({"EU", "US", "GLOBAL"})
MODEL_PUBLIC_CONFIG_KEYS = frozenset(
    {"aspsp_name", "aspsp_country", "query_id", "tx_lookback_days", "environment", "plaid_institution_name"}
)
UI_EDITABLE_CONFIG_KEYS = MODEL_PUBLIC_CONFIG_KEYS | frozenset(
    {"application_id", "app_id", "redirect_url", "mcp_url", "country_codes"}
)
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

SPENDING_WINDOW_DAYS: dict[str, int | None] = {
    "30D": 30,
    "90D": 90,
    "6M": 183,
    "12M": 365,
    "ALL": None,
}

# Series keys reserved by Analyst chart/matrix payloads (benchmark symbols cannot collide with these).
RESERVED_ANALYST_SERIES_KEYS = frozenset({"date", "portfolio", "drawdown_pct", "year"})
MAX_ANALYST_BENCHMARKS = 12
MAX_ANALYST_CUSTOM_COMPONENTS = 10
MAX_ANALYST_SYMBOL_LEN = 24

# Largest SQLite INTEGER (signed 64-bit); MCP tools reject row ids outside 1..SQLITE_MAX_INT64.
SQLITE_MAX_INT64 = (1 << 63) - 1
