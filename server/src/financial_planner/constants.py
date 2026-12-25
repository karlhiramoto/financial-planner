"""Shared constants for the MCP server: app identity, tool metas, host modes and config-key sets.

Stdlib-only leaf module: it must never import third-party packages or other `financial_planner`
modules, so every server module (including `backup`, `runtime`, `tools`, and `main`) can use it
without cycles. `main.py` re-exports these names for existing importers, and `backup.py` re-exports
`MAX_UPLOAD_ARCHIVE_BYTES`.
"""

from __future__ import annotations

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
HOST_MODES = frozenset({"antigravity", "claude-code"})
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
