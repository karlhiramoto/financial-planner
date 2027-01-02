"""Shared institution / connector configuration contract.

Single source of truth for the connector allowlist, per-connector config keys, slug rules, reserved
shared-credential slugs, and property-portal validation used by both the MCP tools (`main.py`) and
backup import/export (`backup.py`). Both modules re-export these names for backward compatibility.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from .connectors.enable_banking import SHARED_ENABLE_BANKING_SECRET_ID
from .connectors.plaid import SHARED_PLAID_SECRET_ID
from .util.text import CONTROL_CHAR_RE

ALLOWED_CONNECTOR_TYPES: frozenset[str] = frozenset(
    {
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
)

# Connectors that do not store per-institution sessions or credentials in the OS Keyring.
CREDENTIAL_FREE_CONNECTOR_TYPES: frozenset[str] = frozenset(
    {
        "gdrive_folder",
        "browser_fallback",
        "sheets_bootstrap",
        "market_data",
        "manual",
    }
)

# Connectors that sync current positions for every account they report: an account of theirs with no holdings
# snapshot holds no shares, so a trade replay leaving shares behind is missing outflows (net worth history guard).
POSITION_SYNC_CONNECTOR_TYPES: frozenset[str] = frozenset(
    {"ibkr_flex", "ibkr_mcp", "schwab_api", "schwab_mcp", "robinhood_mcp", "plaid"}
)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}\Z")

ALLOWED_CONFIG_KEYS_BY_CONNECTOR: dict[str, frozenset[str]] = {
    "enable_banking": frozenset(
        {"application_id", "app_id", "aspsp_name", "aspsp_country", "redirect_url", "tx_lookback_days", "api_base_url"}
    ),
    "ibkr_flex": frozenset({"query_id", "base_url", "api_base_url"}),
    "ibkr_mcp": frozenset({"mcp_url", "oauth_token_url"}),
    "robinhood_mcp": frozenset({"mcp_url", "oauth_token_url", "redirect_url"}),
    "schwab_api": frozenset({"base_url", "api_base_url", "oauth_token_url", "tx_lookback_days"}),
    "schwab_mcp": frozenset({"mcp_url", "oauth_token_url"}),
    "simplefin": frozenset({"lookback_days", "tx_lookback_days"}),
    "plaid": frozenset({"environment", "api_base_url", "country_codes"}),
    "teller": frozenset({"base_url", "api_base_url", "tx_lookback_days", "tx_count"}),
    "gdrive_folder": frozenset({"folder_id", "parser_hint"}),
    "browser_fallback": frozenset({"parser_hint", "include_account_types", "exclude_account_types"}),
    "sheets_bootstrap": frozenset({"spreadsheet_label"}),
    "market_data": frozenset(),
    "manual": frozenset(),
}

SHARED_GDRIVE_OAUTH_SLUG = "gdrive_oauth"
RESERVED_SHARED_CREDENTIAL_SLUGS: frozenset[str] = frozenset(
    {SHARED_ENABLE_BANKING_SECRET_ID, SHARED_PLAID_SECRET_ID, SHARED_GDRIVE_OAUTH_SLUG}
)

ALLOWED_PORTAL_PARSER_HINTS: frozenset[str] = frozenset(
    {"auto", "appfolio_pdf", "propertyware_pdf", "mortgage_pdf", "hoa_statement", "tax_doc_pdf"}
)
PORTAL_COUNTRY_GROUP_RE = re.compile(r"^[A-Z0-9_-]{2,16}\Z")


def validate_portal_url(url: object) -> str | None:
    """Return a cleaned http(s) institution or property-portal URL, `None` for blank input, or raise `ValueError`."""
    if url is None:
        return None
    if not isinstance(url, str):
        raise ValueError("portal_url must be a string.")
    cleaned = url.strip()
    if not cleaned:
        return None
    if len(cleaned) > 2048:
        raise ValueError("portal_url must be <= 2048 characters.")
    if CONTROL_CHAR_RE.search(cleaned) or any(ch.isspace() for ch in cleaned):
        raise ValueError("portal_url cannot contain whitespace or control characters.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("portal_url must be a valid http:// or https:// URL.")
    if parsed.username or parsed.password:
        raise ValueError("portal_url must not contain embedded username or password credentials.")
    return cleaned
