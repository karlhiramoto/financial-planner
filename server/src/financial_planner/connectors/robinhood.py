"""Strictly Read-Only Robinhood Official MCP Connector (`robinhood_mcp`).

Connects strictly on demand to Robinhood's official remote MCP endpoint
(`https://agent.robinhood.com/mcp/trading`) using OAuth 2.1 + PKCE (`S256`) +
Dynamic Client Registration (RFC 7591) tokens persisted in OS Keyring, and
enforces the Double Read-Only Gate via `ReadOnlyMcpClient`.

Safety invariants (`design/01-security-and-readonly.md`, `design/03-connectors-and-sync.md#3.3`):
- Never calls any order, trade, review/preview, exercise, watchlist, alert, or
  settings mutation tool.
- Pins OAuth discovery, registration, authorization, token, and MCP URLs to
  official Robinhood hosts (`agent.robinhood.com`, `robinhood.com`,
  `api.robinhood.com`) unless `FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE=1`.
- Recommends keeping any Robinhood Agentic / MCP sub-account unfunded ($0) with
  Trade Approvals enabled in the Robinhood mobile app.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets as py_secrets
from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from ..db.repository import LedgerRepository, utc_now_iso
from ..secrets import SecretStore
from ..util.dates import ISO_DATE_RE
from ..util.numbers import safe_float as _safe_float
from ..util.text import CONTROL_CHAR_RE
from .asset_classification import extract_explicit_source_category, extract_generic_raw_asset_class
from .base import HealthStatus, SyncResult, redact_secrets, validate_secure_endpoint_url
from .broker_snapshot import extract_list as _extract_list
from .broker_snapshot import persist_broker_snapshot as _persist_broker_snapshot
from .ibkr import _map_ibkr_asset_category, _normalize_ibkr_date
from .market_data import normalize_ticker_for_yahoo
from .mcp_readonly_client import ReadOnlyMcpClient, SessionFactory, load_oauth_token_json
from .oauth import compute_expires_at as _compute_expires_at
from .oauth import expires_at_to_iso as _expires_at_to_iso
from .oauth import token_needs_refresh


def _parse_bool_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw == 1
    return str(raw or "").strip().lower() in {"true", "1", "yes"}


WRITE_SCOPE_RE = re.compile(r"(?:^|[:._-])(write|trade|trading|order|orders|execute|admin|transfer|payment|pis)(?:$|[:._-])", re.IGNORECASE)


def _select_readonly_scopes(scopes: list[str]) -> list[str]:
    """Filter discovered OAuth scopes to avoid auto-requesting future write/trading scopes."""
    cleaned = [s.strip() for s in scopes if s and s.strip()]
    if not cleaned:
        return [ROBINHOOD_DEFAULT_SCOPE]
    if ROBINHOOD_DEFAULT_SCOPE in cleaned and len(cleaned) == 1:
        return [ROBINHOOD_DEFAULT_SCOPE]
    safe = [s for s in cleaned if not WRITE_SCOPE_RE.search(s)]
    if safe:
        return safe
    return [ROBINHOOD_DEFAULT_SCOPE]

ROBINHOOD_MCP_DEFAULT_URL = "https://agent.robinhood.com/mcp/trading"
ROBINHOOD_DEFAULT_AUTHORIZATION_ENDPOINT = "https://robinhood.com/oauth"
ROBINHOOD_DEFAULT_REGISTRATION_ENDPOINT = "https://agent.robinhood.com/oauth/trading/register"
ROBINHOOD_DEFAULT_TOKEN_ENDPOINT = "https://api.robinhood.com/oauth2/token/"  # noqa: S105
ROBINHOOD_DEFAULT_ISSUER = "https://agent.robinhood.com/mcp/trading"
ROBINHOOD_DEFAULT_SCOPE = "internal"
ROBINHOOD_DEFAULT_REDIRECT_URI = "http://localhost:8766/callback"
ROBINHOOD_CLIENT_NAME = "Financial Planner (Read-Only)"

ROBINHOOD_MCP_ALLOWED_HOSTS: tuple[str, ...] = ("agent.robinhood.com",)
ROBINHOOD_OAUTH_ALLOWED_HOSTS: tuple[str, ...] = (
    "agent.robinhood.com",
    "robinhood.com",
    "api.robinhood.com",
)
LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
MAX_TAX_LOT_SYMBOL_QUERIES = 50
MAX_PER_ACCOUNT_QUERIES = 20
MAX_PAGINATION_PAGES = 20
_RH_CURSOR_PARAMS = ("cursor", "next_cursor", "page_token")
# inputSchema parameter names that scope a Robinhood MCP tool to one account, in preference order
_RH_ACCOUNT_PARAMS = ("account_number", "rhs_account_number", "account_id", "accountId", "card_id")

# Strictly read-only Robinhood Official MCP tool allowlist.
# Every entry MUST start with `get_` and carry zero mutating semantics.
# Includes both Robinhood's documented Trading MCP tool names and backward-compatible generic aliases.
ROBINHOOD_READONLY_ALLOWLIST: frozenset[str] = frozenset(
    {
        # Official Robinhood Trading MCP — Account, portfolio & P&L
        "get_accounts",
        "get_portfolio",
        "get_realized_pnl",
        "get_pnl_trade_history",
        # Official Robinhood Trading MCP — Equities & tax lots
        "get_equity_positions",
        "get_equity_tax_lots",
        "get_equity_orders",
        # Official Robinhood Trading MCP — Crypto & tax lots
        "get_crypto_positions",
        "get_crypto_tax_lots",
        "get_crypto_orders",
        # Official Robinhood Trading MCP — Options
        "get_option_positions",
        "get_option_orders",
        # Official Robinhood Trading MCP — Banking & Credit Card (read-only)
        "get_bank_accounts",
        "get_banking_transactions",
        "get_credit_card_account",
        "get_credit_transactions",
        # Backward-compatible generic read-only aliases
        "get_account",
        "get_balances",
        "get_positions",
        "get_holdings",
        "get_crypto_holdings",
        "get_order_history",
        "get_orders",
        "get_dividends",
        "get_transfers",
        "get_transactions",
    }
)

FILLED_ORDER_STATES: frozenset[str] = frozenset({"filled", "executed", "completed", "settled", "partially_filled"})
IGNORED_ORDER_STATES: frozenset[str] = frozenset(
    {
        "canceled",
        "cancelled",
        "rejected",
        "failed",
        "voided",
        "expired",
        "unconfirmed",
        "queued",
        "confirmed",
        "pending",
        "pending_cancel",
        "canceling",
        "open",
        "new",
        "placed",
        "working",
        "accepted",
        "payable",
    }
)


class RobinhoodTokenExchangeError(ValueError):
    """Raised when OAuth authorization-code exchange fails, tracking whether retry is safe."""

    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


class _RobinhoodConsentRequired(RuntimeError):
    """Raised when Robinhood OAuth tokens are missing, expired without refresh, or revoked."""


def _allow_local_robinhood_hosts() -> bool:
    return os.environ.get("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", "").strip() == "1"


def validate_robinhood_mcp_url(url: str | None) -> str:
    """Validate and host-pin the Robinhood remote MCP URL to `agent.robinhood.com`."""
    raw = str(url or ROBINHOOD_MCP_DEFAULT_URL).strip() or ROBINHOOD_MCP_DEFAULT_URL
    allow_local = _allow_local_robinhood_hosts()
    allowed = ROBINHOOD_MCP_ALLOWED_HOSTS + ("127.0.0.1", "localhost", "::1") if allow_local else ROBINHOOD_MCP_ALLOWED_HOSTS
    return validate_secure_endpoint_url(
        raw,
        allow_localhost=allow_local,
        allowed_host_suffixes=allowed,
    ).rstrip("/")


def validate_robinhood_oauth_url(url: str) -> str:
    """Validate and host-pin Robinhood OAuth endpoints (auth, DCR register, token)."""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("Robinhood OAuth endpoint URL is required.")
    allow_local = _allow_local_robinhood_hosts()
    allowed = (
        ROBINHOOD_OAUTH_ALLOWED_HOSTS + ("127.0.0.1", "localhost", "::1")
        if allow_local
        else ROBINHOOD_OAUTH_ALLOWED_HOSTS
    )
    return validate_secure_endpoint_url(
        raw,
        allow_localhost=allow_local,
        allowed_host_suffixes=allowed,
    )


def validate_robinhood_redirect_uri(url: str | None) -> str:
    """Validate a loopback OAuth redirect URI (RFC 8252) accepted by Robinhood Trading MCP."""
    raw = str(url or "").strip()
    if not raw:
        return ROBINHOOD_DEFAULT_REDIRECT_URI
    if CONTROL_CHAR_RE.search(raw):
        raise ValueError("Redirect URL cannot contain control characters.")
    parsed = urlparse(raw)
    if parsed.scheme != "http":
        raise ValueError("Robinhood MCP redirect URL must use loopback HTTP (e.g. http://localhost:8766/callback).")
    if parsed.username or parsed.password:
        raise ValueError("Redirect URL must not contain embedded credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("Redirect URL must not include query parameters or fragments.")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ValueError("Robinhood MCP redirect URL host must be localhost, 127.0.0.1, or ::1.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Redirect URL has an invalid port number.") from exc
    if port is None or port < 1 or port > 65535:
        raise ValueError("Robinhood MCP redirect URL must specify an explicit port (1-65535), e.g. http://localhost:8766/callback.")
    path = parsed.path or "/callback"
    if not path.startswith("/"):
        path = f"/{path}"
    formatted_host = f"[{host}]" if ":" in host else host
    return f"http://{formatted_host}:{port}{path}"


def generate_pkce_pair() -> tuple[str, str]:
    """Generate an RFC 7636 PKCE (code_verifier, S256 code_challenge) pair."""
    verifier = py_secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _origin_and_path(url: str) -> tuple[str, str]:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    return origin, path


async def _fetch_well_known_json(
    client: httpx.AsyncClient,
    urls: list[str],
) -> dict[str, Any] | None:
    for candidate in urls:
        try:
            resp = await client.get(candidate, headers={"Accept": "application/json"}, follow_redirects=False)
        except httpx.HTTPError:
            continue
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
    return None


async def discover_robinhood_oauth_metadata(
    mcp_url: str = ROBINHOOD_MCP_DEFAULT_URL,
    *,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Discover and host-pin Robinhood OAuth 2.1 metadata via RFC 9728 + RFC 8414."""
    clean_mcp = validate_robinhood_mcp_url(mcp_url)
    mcp_origin, mcp_path = _origin_and_path(clean_mcp)

    prm_urls: list[str] = []
    if mcp_path:
        prm_urls.append(f"{mcp_origin}/.well-known/oauth-protected-resource{mcp_path}")
    prm_urls.append(f"{mcp_origin}/.well-known/oauth-protected-resource")

    async with httpx.AsyncClient(timeout=15.0, transport=http_transport) as client:
        prm = await _fetch_well_known_json(client, prm_urls)

        resource = clean_mcp
        auth_server_url = clean_mcp
        prm_scopes: list[str] = []
        if prm:
            raw_res = str(prm.get("resource") or "").strip()
            if raw_res:
                resource = validate_robinhood_mcp_url(raw_res)
            raw_servers = prm.get("authorization_servers")
            if isinstance(raw_servers, list) and raw_servers:
                first_server = str(raw_servers[0] or "").strip()
                if first_server:
                    auth_server_url = validate_robinhood_oauth_url(first_server).rstrip("/")
            if isinstance(prm.get("scopes_supported"), list):
                prm_scopes = [str(s).strip() for s in prm["scopes_supported"] if str(s).strip()]

        as_origin, as_path = _origin_and_path(auth_server_url)
        asm_urls: list[str] = []
        if as_path:
            asm_urls.append(f"{as_origin}/.well-known/oauth-authorization-server{as_path}")
        asm_urls.append(f"{as_origin}/.well-known/oauth-authorization-server")
        asm = await _fetch_well_known_json(client, asm_urls)

    # Validate EVERY discovered endpoint against pinned Robinhood hosts (never swallow ValueError!)
    if asm:
        methods = asm.get("code_challenge_methods_supported")
        if isinstance(methods, list) and methods and "S256" not in [str(m) for m in methods]:
            raise ValueError("Robinhood OAuth server does not advertise PKCE S256 support.")
        auth_endpoint = validate_robinhood_oauth_url(
            str(asm.get("authorization_endpoint") or ROBINHOOD_DEFAULT_AUTHORIZATION_ENDPOINT)
        )
        reg_endpoint = validate_robinhood_oauth_url(
            str(asm.get("registration_endpoint") or ROBINHOOD_DEFAULT_REGISTRATION_ENDPOINT)
        )
        token_endpoint = validate_robinhood_oauth_url(
            str(asm.get("token_endpoint") or ROBINHOOD_DEFAULT_TOKEN_ENDPOINT)
        )
        issuer = validate_robinhood_oauth_url(
            str(asm.get("issuer") or auth_server_url or ROBINHOOD_DEFAULT_ISSUER)
        ).rstrip("/")
        asm_scopes = [str(s).strip() for s in (asm.get("scopes_supported") or []) if str(s).strip()]
        scopes = _select_readonly_scopes(asm_scopes or prm_scopes)
        iss_supported = _parse_bool_flag(asm.get("authorization_response_iss_parameter_supported", False))
    else:
        auth_endpoint = validate_robinhood_oauth_url(ROBINHOOD_DEFAULT_AUTHORIZATION_ENDPOINT)
        reg_endpoint = validate_robinhood_oauth_url(ROBINHOOD_DEFAULT_REGISTRATION_ENDPOINT)
        token_endpoint = validate_robinhood_oauth_url(ROBINHOOD_DEFAULT_TOKEN_ENDPOINT)
        issuer = validate_robinhood_oauth_url(ROBINHOOD_DEFAULT_ISSUER).rstrip("/")
        scopes = _select_readonly_scopes(prm_scopes)
        iss_supported = False

    return {
        "resource": resource,
        "issuer": issuer,
        "authorization_endpoint": auth_endpoint,
        "registration_endpoint": reg_endpoint,
        "token_endpoint": token_endpoint,
        "scope": " ".join(scopes),
        "authorization_response_iss_parameter_supported": iss_supported,
    }


async def register_robinhood_oauth_client(
    registration_endpoint: str,
    redirect_uri: str,
    *,
    client_name: str = ROBINHOOD_CLIENT_NAME,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Register a public PKCE OAuth client with Robinhood via RFC 7591 Dynamic Client Registration."""
    reg_url = validate_robinhood_oauth_url(registration_endpoint)
    clean_redirect = validate_robinhood_redirect_uri(redirect_uri)

    payload = {
        "client_name": client_name,
        "redirect_uris": [clean_redirect],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    try:
        async with httpx.AsyncClient(timeout=20.0, transport=http_transport) as client:
            resp = await client.post(
                reg_url,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                json=payload,
                follow_redirects=False,
            )
            resp.raise_for_status()
            body = resp.json()
    except httpx.HTTPStatusError as exc:
        raise ValueError(
            redact_secrets(
                f"Robinhood OAuth client registration returned HTTP {exc.response.status_code}: {exc.response.text[:250]}"
            )
            or f"Robinhood OAuth client registration returned HTTP {exc.response.status_code}"
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            redact_secrets(f"Robinhood OAuth client registration failed: {type(exc).__name__}: {exc}")
            or "Robinhood OAuth client registration failed"
        ) from exc

    if not isinstance(body, dict):
        raise ValueError("Robinhood OAuth client registration returned an unexpected payload.")
    client_id = str(body.get("client_id") or "").strip()
    if not client_id:
        raise ValueError("Robinhood OAuth client registration response did not contain a client_id.")
    return client_id


async def start_robinhood_oauth_auth(
    *,
    mcp_url: str = ROBINHOOD_MCP_DEFAULT_URL,
    redirect_uri: str | None = None,
    existing_client_id: str | None = None,
    existing_redirect_uri: str | None = None,
    token_endpoint_override: str | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Start a strictly read-only Robinhood MCP OAuth 2.1 PKCE + DCR handshake."""
    clean_mcp = validate_robinhood_mcp_url(mcp_url)
    clean_redirect = validate_robinhood_redirect_uri(redirect_uri)
    meta = await discover_robinhood_oauth_metadata(clean_mcp, http_transport=http_transport)
    token_endpoint = (
        validate_robinhood_oauth_url(token_endpoint_override)
        if token_endpoint_override and token_endpoint_override.strip()
        else meta["token_endpoint"]
    )

    reuse_client = (
        bool(existing_client_id and existing_client_id.strip())
        and bool(existing_redirect_uri and existing_redirect_uri.strip() == clean_redirect)
    )
    if reuse_client:
        client_id = str(existing_client_id).strip()
        registered_new_client = False
    else:
        client_id = await register_robinhood_oauth_client(
            meta["registration_endpoint"],
            clean_redirect,
            http_transport=http_transport,
        )
        registered_new_client = True

    code_verifier, code_challenge = generate_pkce_pair()
    state = py_secrets.token_urlsafe(24)

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": clean_redirect,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
        "scope": meta["scope"],
        "resource": meta["resource"],
    }
    sep = "&" if "?" in meta["authorization_endpoint"] else "?"
    auth_url = validate_robinhood_oauth_url(f"{meta['authorization_endpoint']}{sep}{urlencode(params)}")

    return {
        "auth_url": auth_url,
        "state": state,
        "code_verifier": code_verifier,
        "client_id": client_id,
        "registered_new_client": registered_new_client,
        "redirect_uri": clean_redirect,
        "token_endpoint": token_endpoint,
        "issuer": meta["issuer"],
        "resource": meta["resource"],
        "scope": meta["scope"],
        "iss_supported": bool(meta.get("authorization_response_iss_parameter_supported", False)),
    }


def parse_robinhood_callback(callback_url: str) -> tuple[str, str, str | None]:
    """Parse (code, state, iss) strictly from a full OAuth redirect URL.

    Rejects bare codes missing `state` so CSRF protection can never be bypassed.
    """
    raw = str(callback_url or "").strip()
    if not raw:
        raise ValueError("Paste the full redirect URL from your browser address bar.")
    if CONTROL_CHAR_RE.search(raw):
        raise ValueError("Callback URL contains invalid control characters.")
    if not re.match(r"^https?://", raw, re.IGNORECASE):
        raise ValueError(
            "Paste the full redirect URL (starting with http://localhost:...) including both 'code' and 'state' parameters."
        )
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query, keep_blank_values=False)

    err_vals = qs.get("error")
    if err_vals:
        err_code = str(err_vals[0]).strip()
        err_desc = str((qs.get("error_description") or [""])[0]).strip()
        detail = f"{err_code}: {err_desc}" if err_desc else err_code
        raise ValueError(redact_secrets(f"Robinhood OAuth returned an error ({detail}).") or "Robinhood OAuth error.")

    code_vals = qs.get("code") or []
    state_vals = qs.get("state") or []
    if len(code_vals) != 1 or not code_vals[0].strip():
        raise ValueError("Redirect URL must contain a single non-empty 'code' query parameter.")
    if len(state_vals) != 1 or not state_vals[0].strip():
        raise ValueError("Redirect URL must contain a single non-empty 'state' query parameter for CSRF verification.")

    iss_vals = qs.get("iss") or []
    if len(iss_vals) > 1:
        raise ValueError("Redirect URL contains duplicate 'iss' parameters.")
    iss = iss_vals[0].strip() if iss_vals and iss_vals[0].strip() else None
    return code_vals[0].strip(), state_vals[0].strip(), iss


async def exchange_robinhood_oauth_code(
    *,
    token_endpoint: str,
    code: str,
    code_verifier: str,
    client_id: str,
    redirect_uri: str,
    resource: str = ROBINHOOD_MCP_DEFAULT_URL,
    issuer: str = ROBINHOOD_DEFAULT_ISSUER,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Exchange an OAuth 2.1 authorization code + PKCE verifier for Robinhood MCP tokens."""
    tok_url = validate_robinhood_oauth_url(token_endpoint)
    clean_redirect = validate_robinhood_redirect_uri(redirect_uri)
    clean_resource = validate_robinhood_mcp_url(resource)
    clean_code = str(code or "").strip()
    clean_verifier = str(code_verifier or "").strip()
    clean_client_id = str(client_id or "").strip()
    if not clean_code or not clean_verifier or not clean_client_id:
        raise ValueError("Authorization code, PKCE verifier, and client_id are all required.")

    form_data = {
        "grant_type": "authorization_code",
        "code": clean_code,
        "redirect_uri": clean_redirect,
        "client_id": clean_client_id,
        "code_verifier": clean_verifier,
        "resource": clean_resource,
    }
    try:
        async with httpx.AsyncClient(timeout=20.0, transport=http_transport) as client:
            resp = await client.post(
                tok_url,
                headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
                data=form_data,
                follow_redirects=False,
            )
            resp.raise_for_status()
            body = resp.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        retryable = status == 429 or status >= 500
        raise RobinhoodTokenExchangeError(
            redact_secrets(
                f"Robinhood OAuth token exchange returned HTTP {status}: {exc.response.text[:250]}"
            )
            or f"Robinhood OAuth token exchange returned HTTP {status}",
            retryable=retryable,
            status_code=status,
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise RobinhoodTokenExchangeError(
            redact_secrets(f"Robinhood OAuth token exchange failed: {type(exc).__name__}: {exc}")
            or "Robinhood OAuth token exchange failed",
            retryable=True,
        ) from exc

    if not isinstance(body, dict):
        raise RobinhoodTokenExchangeError("Robinhood OAuth token endpoint returned an unexpected payload.", retryable=False)
    access_token = str(body.get("access_token") or "").strip()
    if not access_token:
        raise RobinhoodTokenExchangeError("Robinhood OAuth token response did not include an access_token.", retryable=False)

    refresh_token = str(body.get("refresh_token") or "").strip()
    expires_at = _compute_expires_at(body.get("expires_in"))
    bundle: dict[str, Any] = {
        "access_token": access_token,
        "token_type": str(body.get("token_type") or "Bearer").strip() or "Bearer",
        "scope": str(body.get("scope") or ROBINHOOD_DEFAULT_SCOPE).strip(),
        "client_id": clean_client_id,
        "redirect_uri": clean_redirect,
        "token_endpoint": tok_url,
        "resource": clean_resource,
        "issuer": str(issuer or ROBINHOOD_DEFAULT_ISSUER).strip(),
        "obtained_at": utc_now_iso(),
    }
    if refresh_token:
        bundle["refresh_token"] = refresh_token
    if expires_at is not None:
        bundle["expires_at"] = expires_at
    return bundle


async def refresh_robinhood_oauth_token(
    *,
    token_endpoint: str,
    refresh_token: str,
    client_id: str | None = None,
    resource: str = ROBINHOOD_MCP_DEFAULT_URL,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Refresh a Robinhood MCP OAuth access token using a stored refresh_token."""
    tok_url = validate_robinhood_oauth_url(token_endpoint)
    clean_refresh = str(refresh_token or "").strip()
    if not clean_refresh:
        raise _RobinhoodConsentRequired("Robinhood OAuth refresh_token is missing; re-authorize Robinhood OAuth.")

    form_data: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": clean_refresh,
    }
    if client_id and client_id.strip():
        form_data["client_id"] = client_id.strip()
    if resource and resource.strip():
        form_data["resource"] = validate_robinhood_mcp_url(resource)

    async with httpx.AsyncClient(timeout=20.0, transport=http_transport) as client:
        resp = await client.post(
            tok_url,
            headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
            data=form_data,
            follow_redirects=False,
        )
    if resp.status_code in {400, 401, 403}:
        raise _RobinhoodConsentRequired(
            f"Robinhood OAuth refresh rejected (HTTP {resp.status_code}); re-authorize Robinhood in Connections."
        )
    resp.raise_for_status()
    body = resp.json()
    if not isinstance(body, dict):
        raise RuntimeError("Robinhood OAuth refresh response was not a JSON object.")
    new_access = str(body.get("access_token") or "").strip()
    if not new_access:
        raise RuntimeError("Robinhood OAuth refresh response missing access_token.")

    out: dict[str, Any] = {
        "access_token": new_access,
        "refresh_token": str(body.get("refresh_token") or clean_refresh).strip(),
        "token_type": str(body.get("token_type") or "Bearer").strip() or "Bearer",
        "refreshed_at": utc_now_iso(),
    }
    if body.get("scope"):
        out["scope"] = str(body["scope"]).strip()
    expires_at = _compute_expires_at(body.get("expires_in"))
    if expires_at is not None:
        out["expires_at"] = expires_at
    return out


# ── Normalization Helpers for Robinhood Trading MCP Tool Payloads ───────────


def _is_unauthorized_error(exc: BaseException) -> bool:
    """Detect HTTP 401 / invalid_token errors even when wrapped inside an ExceptionGroup or httpx2."""
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) == 401:
        return True
    sub_excs = getattr(exc, "exceptions", None)
    if isinstance(sub_excs, tuple):
        if any(_is_unauthorized_error(sub) for sub in sub_excs):
            return True
    if exc.__cause__ is not None and _is_unauthorized_error(exc.__cause__):
        return True
    if exc.__context__ is not None and exc.__context__ is not exc.__cause__ and _is_unauthorized_error(exc.__context__):
        return True
    msg = str(exc).lower()
    # Deliberately exclude bare "unauthorized" so optional tool entitlement errors
    # (e.g. "User is unauthorized for Robinhood Banking") do not abort brokerage sync.
    return any(tok in msg for tok in ("401 unauthorized", "http 401", "status 401", "invalid_token", "token expired"))


def _mask_suffix(raw_id: str) -> str:
    digits = re.sub(r"[^A-Za-z0-9]", "", str(raw_id or ""))
    if len(digits) >= 4:
        return f"...{digits[-4:]}"
    return digits or "acct"


def _map_robinhood_account_type(raw_type: str | None, raw_name: str | None = None) -> tuple[str, str]:
    combined = f"{raw_type or ''} {raw_name or ''}".lower()
    if "credit" in combined and "card" in combined:
        return "credit_card", "debt"
    if "roth" in combined:
        return "roth_ira", "tax_free"
    if re.search(r"(?<!\d)401(?:[\s_-]*k|\s*\(\s*k\s*\))(?![a-z0-9])", combined):
        return "401k", "tax_deferred"
    if "ira" in combined or "retirement" in combined:
        return "traditional_ira", "tax_deferred"
    if "saving" in combined:
        return "savings", "cash"
    if "checking" in combined or "spending" in combined or "bank" in combined:
        return "checking", "cash"
    return "taxable", "taxable"


def _extract_uninvested_cash(row: dict[str, Any]) -> float | None:
    """Extract uninvested cash balance from a Robinhood account or portfolio object.

    Deliberately excludes total equity / portfolio_value / buying_power (which include
    holdings or margin) so `net_worth.py` never double-counts securities.
    """
    for key in (
        "cash_balance",
        "cash",
        "portfolio_cash",
        "uninvested_cash",
        "withdrawable_cash",
        "cash_available_for_withdrawal",
        "settled_cash",
        "unsettled_cash",
    ):
        val = row.get(key)
        if val is not None and val != "":
            if isinstance(val, dict):
                val = val.get("amount") if val.get("amount") is not None else val.get("value")
            if val is not None and val != "":
                return _safe_float(val)
    balances_nested = row.get("balances")
    if isinstance(balances_nested, dict):
        return _extract_uninvested_cash(balances_nested)
    return None


def _normalize_crypto_ticker(raw_symbol: str) -> str:
    cleaned = str(raw_symbol or "").strip().upper().replace("/", "-")
    if not cleaned:
        return ""
    if "-" not in cleaned and not cleaned.startswith(("CASH:", "MANUAL:")):
        return f"{cleaned}-USD"
    return normalize_ticker_for_yahoo(cleaned)


def _extract_option_kind(pos: dict[str, Any]) -> str:
    """Extract CALL/PUT type, checking option_type/put_call before generic `type` (which on Robinhood may be long/short)."""
    for key in ("option_type", "put_call", "contract_type", "type"):
        raw = str(pos.get(key) or "").strip().upper()
        if raw in {"CALL", "C", "PUT", "P"}:
            return "CALL" if raw.startswith("C") else "PUT"
    return ""


def _format_option_ticker(pos: dict[str, Any]) -> tuple[str, str, str]:
    """Return (ticker, normalized_ticker, display_name) for an option position."""
    occ = str(pos.get("occ_symbol") or pos.get("option_symbol") or "").strip().upper()
    underlying = str(
        pos.get("chain_symbol")
        or pos.get("underlying_symbol")
        or pos.get("symbol")
        or pos.get("ticker")
        or ""
    ).strip().upper()
    exp = str(pos.get("expiration_date") or pos.get("expiry") or "").strip()[:10]
    opt_type = _extract_option_kind(pos)
    opt_letter = "C" if opt_type == "CALL" else ("P" if opt_type == "PUT" else "")
    strike = _safe_float(pos.get("strike_price") or pos.get("strike"))
    if occ:
        label = str(pos.get("name") or pos.get("description") or f"{underlying or occ} {exp} {opt_type} {strike:g}".strip())
        return occ, occ, label
    if underlying:
        strike_tok = f"{strike:g}" if strike > 0 else "0"
        synth = f"OPT:{underlying}:{exp or 'NA'}:{opt_letter or 'O'}:{strike_tok}"
        label = f"{underlying} {exp} {opt_type or 'OPTION'} ${strike_tok}".strip()
        return synth, synth, label
    return "", "", ""


def _parse_money(raw: Any) -> float:
    if isinstance(raw, dict):
        raw = raw.get("amount") if raw.get("amount") is not None else raw.get("value")
    return _safe_float(raw)


def _unwrap_rh_payload(payload: Any) -> Any:
    """Unwrap Robinhood MCP `{"data": ..., "guide": ...}` response envelopes."""
    if isinstance(payload, dict) and "data" in payload:
        inner = payload.get("data")
        if isinstance(inner, (dict, list)):
            return inner
    return payload


def _extract_rh_list(payload: Any, *keys: str) -> list[dict[str, Any]]:
    """Extract a list of dicts from either a flat or `{"data": ...}`-wrapped Robinhood payload."""
    return _extract_list(_unwrap_rh_payload(payload), *keys)


_RH_CC_ROW_KEYS = ("account_id", "id", "current_balance", "balance", "statement_balance", "card_id")


def _extract_rh_credit_rows(payload: Any) -> list[dict[str, Any]]:
    """Extract credit-card account rows, including the live singular `{"data": {"credit_account": {...}}}` shape."""
    payload = _unwrap_rh_payload(payload)
    if isinstance(payload, dict):
        for key in ("credit_account", "credit_card_account", "credit_card"):
            single = payload.get(key)
            if isinstance(single, dict):
                return [single]
    rows = _extract_list(payload, "accounts", "credit_card_accounts", "credit_accounts", "cards", "data", "items")
    if not rows and isinstance(payload, dict) and any(k in payload for k in _RH_CC_ROW_KEYS):
        rows = [payload]
    return rows


def _activity_date(raw: str, max_date: date) -> str | None:
    """ISO `YYYY-MM-DD` from an order/activity timestamp, or `None` when it holds no plausible calendar date."""
    cleaned = raw.strip().split(";")[0].split("T")[0].split(" ")[0]
    if len(cleaned) == 8 and cleaned.isdigit():
        cleaned = f"{cleaned[0:4]}-{cleaned[4:6]}-{cleaned[6:8]}"
    if not ISO_DATE_RE.match(cleaned):
        return None
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError:
        return None
    # Sentinels (0001-01-01, 1970-01-01) and future stamps are placeholders, not executions
    if parsed <= date(1970, 1, 1) or parsed > max_date:
        return None
    return parsed.isoformat()


def _first_activity_date(row: dict[str, Any], keys: tuple[str, ...], max_date: date) -> str | None:
    """First of `keys` holding a plausible calendar date (a junk earlier field never hides a valid later one)."""
    for key in keys:
        val = row.get(key)
        if val and (parsed := _activity_date(str(val), max_date)) is not None:
            return parsed
    return None


def _normalize_robinhood_payloads(
    *,
    raw_accounts: Any,
    raw_portfolios: list[Any],
    raw_balances: Any,
    raw_equity_positions: list[Any],
    raw_crypto_positions: list[Any],
    raw_option_positions: list[Any],
    raw_equity_lots: list[Any],
    raw_crypto_lots: list[Any],
    raw_orders: list[Any],
    raw_bank_accounts: Any,
    raw_bank_transactions: list[Any],
    raw_credit_accounts: Any,
    raw_credit_transactions: list[Any],
) -> tuple[dict[str, Any], list[str]]:
    """Normalize all read-only Robinhood MCP payloads into canonical ledger records."""
    today_str = utc_now_iso()[:10]
    max_activity_date = date.fromisoformat(today_str) + timedelta(days=1)
    warnings: list[str] = []

    raw_accounts = _unwrap_rh_payload(raw_accounts)
    acct_rows = _extract_rh_list(raw_accounts, "accounts", "data", "items", "results")
    if isinstance(raw_accounts, dict) and not acct_rows and any(
        k in raw_accounts for k in ("account_number", "account_id", "id", "cash", "cash_balance")
    ):
        acct_rows = [raw_accounts]

    # Map portfolio / balance payloads by account_number/account_id (or "default")
    cash_by_acct: dict[str, float] = {}
    for bal_src in [raw_balances, *raw_portfolios]:
        bal_src = _unwrap_rh_payload(bal_src)
        if isinstance(bal_src, dict):
            nested_list = _extract_list(bal_src, "portfolios", "balances", "accounts", "data", "items")
            candidates = nested_list if nested_list else [bal_src]
        elif isinstance(bal_src, list):
            candidates = [x for x in bal_src if isinstance(x, dict)]
        else:
            candidates = []
        for item in candidates:
            cid = str(item.get("account_number") or item.get("account_id") or item.get("accountId") or "default").strip()
            cash_val = _extract_uninvested_cash(item)
            if cash_val is not None:
                cash_by_acct[cid] = cash_val

    accounts_by_ext: dict[str, dict[str, Any]] = {}
    agentic_detected = False
    agentic_funded = False

    for idx, row in enumerate(acct_rows):
        ext_id = str(
            row.get("account_number")
            or row.get("account_id")
            or row.get("accountId")
            or row.get("id")
            or f"rh_acct_{idx + 1}"
        ).strip()
        raw_type = str(row.get("brokerage_account_type") or row.get("account_type") or row.get("type") or "")
        raw_name = str(row.get("name") or row.get("nickname") or row.get("alias") or row.get("label") or "")
        acct_type, tax_bucket = _map_robinhood_account_type(raw_type, raw_name)

        row_cash = _extract_uninvested_cash(row)
        if row_cash is None:
            row_cash = cash_by_acct.get(ext_id, cash_by_acct.get("default", 0.0) if len(acct_rows) == 1 else 0.0)

        row_text = f"{raw_type} {raw_name} {row.get('subtype', '')}".lower()
        if "agentic" in row_text or "mcp" in re.split(r"[^a-z0-9]+", row_text) or _parse_bool_flag(row.get("is_agentic")):
            agentic_detected = True
            total_val = _parse_money(row.get("equity") or row.get("portfolio_value") or row.get("total_value"))
            if abs(row_cash) > 0.01 or abs(total_val) > 0.01:
                agentic_funded = True

        # Mask raw account numbers so full numbers are never echoed verbosely in display names
        if raw_name and ext_id not in raw_name:
            display_name = raw_name if raw_name.lower().startswith("robinhood") else f"Robinhood {raw_name}"
        else:
            type_label = raw_type.replace("_", " ").title() if raw_type else "Brokerage"
            display_name = f"Robinhood {type_label} ({_mask_suffix(ext_id)})"

        accounts_by_ext[ext_id] = {
            "external_id": ext_id,
            "name": display_name,
            "account_type": acct_type,
            "tax_bucket": tax_bucket,
            "currency": str(row.get("currency") or "USD").upper(),
            "balance_local": round(float(row_cash), 2),
            "balance_as_of": today_str,
        }

    default_broker_ext = next(iter(accounts_by_ext.keys()), "primary")

    # Optional Robinhood Banking accounts (`get_bank_accounts`)
    raw_bank_accounts = _unwrap_rh_payload(raw_bank_accounts)
    bank_rows = _extract_rh_list(raw_bank_accounts, "accounts", "bank_accounts", "data", "items", "results")
    if isinstance(raw_bank_accounts, dict) and not bank_rows and any(
        k in raw_bank_accounts for k in ("account_id", "id", "balance", "current_balance")
    ):
        bank_rows = [raw_bank_accounts]
    default_bank_ext: str | None = None
    for idx, brow in enumerate(bank_rows):
        bext_raw = str(brow.get("account_id") or brow.get("id") or brow.get("account_number") or f"rh_bank_{idx + 1}").strip()
        bext = bext_raw if bext_raw.startswith("bank_") else f"bank_{bext_raw}"
        if default_bank_ext is None:
            default_bank_ext = bext
        btype_raw = str(brow.get("account_type") or brow.get("type") or "checking").lower()
        b_acct_type = "savings" if "saving" in btype_raw else "checking"
        bal = _parse_money(
            brow.get("current_balance")
            if brow.get("current_balance") is not None
            else (brow.get("balance") if brow.get("balance") is not None else brow.get("available_balance"))
        )
        raw_bname = str(brow.get("name") or brow.get("nickname") or "").strip()
        # Mask raw account digits if echoed inside bank display name
        if raw_bname and (len(bext_raw) < 5 or bext_raw not in raw_bname):
            bname = f"{raw_bname} ({_mask_suffix(bext_raw)})" if _mask_suffix(bext_raw) not in raw_bname else raw_bname
        else:
            bname = f"Robinhood {b_acct_type.title()} ({_mask_suffix(bext_raw)})"
        accounts_by_ext[bext] = {
            "external_id": bext,
            "name": bname,
            "account_type": b_acct_type,
            "tax_bucket": "cash",
            "currency": str(brow.get("currency") or "USD").upper(),
            "balance_local": round(bal, 2),
            "balance_as_of": today_str,
        }

    # Optional Robinhood Credit Card account (`get_credit_card_account`)
    cc_rows = _extract_rh_credit_rows(raw_credit_accounts)
    default_cc_ext: str | None = None
    for idx, crow in enumerate(cc_rows):
        cext = str(crow.get("account_id") or crow.get("id") or crow.get("card_id") or f"rh_cc_{idx + 1}").strip()
        if not cext.startswith("cc_"):
            cext = f"cc_{cext}"
        if default_cc_ext is None:
            default_cc_ext = cext
        # Strictly use owed balance (current_balance / balance / statement_balance), NEVER available_credit/credit_limit.
        raw_owed = None
        for bkey in ("current_balance", "balance", "statement_balance", "amount_owed"):
            if crow.get(bkey) is not None and crow.get(bkey) != "":
                raw_owed = _parse_money(crow.get(bkey))
                break
        if raw_owed is None:
            warnings.append("Robinhood Credit Card returned no current/statement balance; recorded $0.00.")
            cc_balance = 0.0
        else:
            # Debt convention: negative local balance for credit_card owed balance
            cc_balance = -abs(raw_owed) if raw_owed != 0.0 else 0.0
        cname = str(crow.get("name") or "Robinhood Gold Card").strip()
        accounts_by_ext[cext] = {
            "external_id": cext,
            "name": cname,
            "account_type": "credit_card",
            "tax_bucket": "debt",
            "currency": str(crow.get("currency") or "USD").upper(),
            "balance_local": round(cc_balance, 2),
            "balance_as_of": today_str,
        }

    # Holdings aggregation by (account_external_id, normalized_ticker) to prevent UNIQUE collisions
    agg_holdings: dict[tuple[str, str], dict[str, Any]] = {}

    def _merge_holding(item: dict[str, Any]) -> None:
        key = (item["account_external_id"], item["normalized_ticker"])
        if key not in agg_holdings:
            agg_holdings[key] = item
            return
        prev = agg_holdings[key]
        prev["quantity"] = round(float(prev["quantity"]) + float(item["quantity"]), 8)
        prev["cost_basis_local"] = round(float(prev["cost_basis_local"]) + float(item["cost_basis_local"]), 2)
        prev["market_value_local"] = round(float(prev["market_value_local"]) + float(item["market_value_local"]), 2)
        if not prev.get("raw_asset_class") and item.get("raw_asset_class"):
            prev["raw_asset_class"] = item["raw_asset_class"]
        if not prev.get("source_category") and item.get("source_category"):
            prev["source_category"] = item["source_category"]
        if abs(prev["quantity"]) > 1e-9 and prev["market_value_local"] != 0.0:
            prev["market_price_local"] = round(prev["market_value_local"] / prev["quantity"], 6)

    # 1) Equity positions
    for pos in raw_equity_positions:
        sym = str(pos.get("symbol") or pos.get("ticker") or pos.get("instrument_symbol") or "").strip().upper()
        qty = _safe_float(
            pos.get("quantity")
            if pos.get("quantity") is not None
            else (pos.get("shares") if pos.get("shares") is not None else pos.get("position"))
        )
        if not sym or abs(qty) < 1e-9:
            continue
        ccy = str(pos.get("currency") or "USD").upper()
        price = _parse_money(
            pos.get("market_price")
            or pos.get("last_trade_price")
            or pos.get("current_price")
            or pos.get("price")
            or pos.get("mark_price")
        )
        mv = _parse_money(pos.get("market_value") or pos.get("equity") or pos.get("value")) or (qty * price)
        if price == 0.0 and abs(qty) > 1e-9:
            price = mv / qty
        cost_total = _parse_money(pos.get("cost_basis") or pos.get("total_cost") or pos.get("total_cost_basis"))
        avg_cost = _parse_money(pos.get("average_buy_price") or pos.get("avg_cost") or pos.get("average_cost"))
        if cost_total == 0.0 and avg_cost > 0.0:
            cost_total = avg_cost * qty
        ext_acct = str(pos.get("account_number") or pos.get("account_id") or pos.get("accountId") or default_broker_ext).strip()
        norm_sym = normalize_ticker_for_yahoo(sym)
        pos_desc = str(pos.get("description") or pos.get("name") or "").strip() or None
        explicit_raw_cls = str(pos.get("asset_class") or "").strip() or None
        existing_cat = pos.get("asset_category") if isinstance(pos.get("asset_category"), str) else None
        src_cat = extract_explicit_source_category(existing_cat)
        effective_raw_cls = explicit_raw_cls or extract_generic_raw_asset_class(existing_cat) or "STK"
        asset_cat = _map_ibkr_asset_category(
            effective_raw_cls,
            ccy,
            ticker=sym,
            description=pos_desc,
            existing_category=existing_cat,
        )
        _merge_holding(
            {
                "account_external_id": ext_acct,
                "as_of_date": today_str,
                "ticker": sym,
                "normalized_ticker": norm_sym,
                "name": str(pos.get("name") or pos.get("description") or sym).strip(),
                "asset_category": asset_cat,
                "raw_asset_class": effective_raw_cls,
                "source_category": src_cat,
                "currency": ccy,
                "quantity": qty,
                "cost_basis_local": round(cost_total, 2),
                "market_price_local": round(price, 6),
                "market_value_local": round(mv, 2),
            }
        )

    # 2) Crypto positions
    for pos in raw_crypto_positions:
        raw_sym = str(
            pos.get("symbol")
            or pos.get("currency_code")
            or pos.get("asset_code")
            or pos.get("currency_pair")
            or pos.get("ticker")
            or ""
        ).strip()
        qty = _safe_float(
            pos.get("quantity")
            if pos.get("quantity") is not None
            else (pos.get("quantity_available") if pos.get("quantity_available") is not None else pos.get("amount"))
        )
        if not raw_sym or abs(qty) < 1e-9:
            continue
        norm_sym = _normalize_crypto_ticker(raw_sym)
        ccy = str(pos.get("currency") or "USD").upper()
        price = _parse_money(pos.get("market_price") or pos.get("mark_price") or pos.get("price") or pos.get("current_price"))
        mv = _parse_money(pos.get("market_value") or pos.get("equity") or pos.get("value")) or (qty * price)
        if price == 0.0 and abs(qty) > 1e-9:
            price = mv / qty
        cost_total = _parse_money(pos.get("cost_basis") or pos.get("direct_cost_basis") or pos.get("total_cost"))
        avg_cost = _parse_money(pos.get("average_buy_price") or pos.get("avg_cost") or pos.get("average_cost"))
        if cost_total == 0.0 and avg_cost > 0.0:
            cost_total = avg_cost * qty
        ext_acct = str(pos.get("account_number") or pos.get("account_id") or pos.get("accountId") or default_broker_ext).strip()
        raw_crypto_cat = str(pos.get("asset_category") or "").strip() or None
        crypto_src_cat = extract_explicit_source_category(raw_crypto_cat)
        _merge_holding(
            {
                "account_external_id": ext_acct,
                "as_of_date": today_str,
                "ticker": norm_sym,
                "normalized_ticker": norm_sym,
                "name": str(pos.get("name") or pos.get("currency_name") or norm_sym).strip(),
                "asset_category": crypto_src_cat or "Crypto",
                "raw_asset_class": "CRYPTO",
                "source_category": crypto_src_cat,
                "currency": ccy,
                "quantity": qty,
                "cost_basis_local": round(cost_total, 2),
                "market_price_local": round(price, 6),
                "market_value_local": round(mv, 2),
            }
        )

    # 3) Options positions (open positions only; skip zero/closed)
    for pos in raw_option_positions:
        qty_raw = _safe_float(pos.get("quantity"))
        if abs(qty_raw) < 1e-9:
            continue
        raw_type_field = str(pos.get("type") or "").strip().lower()
        side = str(
            pos.get("position_type")
            or pos.get("side")
            or (raw_type_field if raw_type_field in {"long", "short"} else "long")
        ).lower()
        signed_qty = -abs(qty_raw) if "short" in side else qty_raw
        ticker, norm_ticker, label = _format_option_ticker(pos)
        if not ticker:
            continue
        mult = _safe_float(pos.get("trade_value_multiplier"), 100.0) or 100.0
        mark_px = _parse_money(pos.get("mark_price") or pos.get("market_price") or pos.get("price"))
        mv = _parse_money(pos.get("market_value") or pos.get("equity"))
        if mv == 0.0 and mark_px != 0.0:
            mv = signed_qty * mark_px * mult
        elif signed_qty < 0 and mv > 0:
            # Short option position represents a liability (negative net value)
            mv = -abs(mv)
        # Store per-contract market_price_local so `quantity * market_price_local == market_value_local`
        # stays exact across _merge_holding and daily MarketDataConnector carry-forward.
        contract_price = abs(mv / signed_qty) if mv != 0.0 else abs(mark_px * mult)
        avg_px = _parse_money(pos.get("average_price") or pos.get("average_open_price"))
        cost_total = _parse_money(pos.get("cost_basis") or pos.get("total_cost"))
        if cost_total == 0.0 and avg_px != 0.0:
            # Robinhood average_price may be per-contract ($100 multiplier already applied) or per-share;
            # pick the scaling closer to market_value magnitude when market_value is available.
            per_contract_cost = abs(avg_px) * abs(signed_qty)
            per_share_cost = abs(avg_px) * abs(signed_qty) * mult
            if mv != 0.0 and abs(per_share_cost - abs(mv)) < abs(per_contract_cost - abs(mv)):
                cost_total = per_share_cost
            else:
                cost_total = per_contract_cost
            if signed_qty < 0:
                cost_total = -cost_total
        ext_acct = str(pos.get("account_number") or pos.get("account_id") or pos.get("accountId") or default_broker_ext).strip()
        _merge_holding(
            {
                "account_external_id": ext_acct,
                "as_of_date": today_str,
                "ticker": ticker,
                "normalized_ticker": norm_ticker,
                "name": label,
                "asset_category": "Options",
                "raw_asset_class": "OPT",
                "source_category": None,
                "currency": str(pos.get("currency") or "USD").upper(),
                "quantity": signed_qty,
                "cost_basis_local": round(cost_total, 2),
                "market_price_local": round(contract_price, 6),
                "market_value_local": round(mv, 2),
            }
        )

    # Ensure primary brokerage account exists if positions were returned without get_accounts
    if not accounts_by_ext and (agg_holdings or cash_by_acct):
        accounts_by_ext[default_broker_ext] = {
            "external_id": default_broker_ext,
            "name": "Robinhood Primary Account",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": round(cash_by_acct.get("default", 0.0), 2),
            "balance_as_of": today_str,
        }

    # 4) Open Tax Lots (equities + crypto)
    tax_lots: list[dict[str, Any]] = []
    for is_crypto, lot_list in ((False, raw_equity_lots), (True, raw_crypto_lots)):
        for lot in lot_list:
            raw_sym = str(
                lot.get("symbol")
                or lot.get("ticker")
                or lot.get("asset_code")
                or lot.get("currency_code")
                or lot.get("currency_pair")
                or ""
            ).strip()
            qty = _safe_float(lot.get("quantity") if lot.get("quantity") is not None else lot.get("open_quantity"))
            if not raw_sym or qty <= 0:
                continue
            norm_sym = _normalize_crypto_ticker(raw_sym) if is_crypto else normalize_ticker_for_yahoo(raw_sym)
            acq_raw = str(
                lot.get("acquired_date")
                or lot.get("acquisition_date")
                or lot.get("open_date")
                or lot.get("purchase_date")
                or lot.get("created_at")
                or today_str
            )
            acq_date = _normalize_ibkr_date(acq_raw)
            cb_total = _parse_money(lot.get("cost_basis") or lot.get("total_cost_basis") or lot.get("cost_basis_total"))
            if cb_total == 0.0:
                unit_cost = _parse_money(lot.get("cost_basis_per_share") or lot.get("unit_cost") or lot.get("price"))
                cb_total = unit_cost * qty
            ext_acct = str(lot.get("account_number") or lot.get("account_id") or lot.get("accountId") or default_broker_ext).strip()
            tax_lots.append(
                {
                    "account_external_id": ext_acct,
                    "normalized_ticker": norm_sym,
                    "acquired_date": acq_date,
                    "quantity": qty,
                    "cost_basis_local": round(cb_total, 2),
                    "currency": str(lot.get("currency") or "USD").upper(),
                    "fx_rate_at_acquisition": 1.0,
                }
            )

    # 5) Transactions: filled brokerage/crypto/option orders + banking + credit card
    transactions: list[dict[str, Any]] = []
    seen_tx_ids: set[str] = set()

    def _add_tx(tx_row: dict[str, Any]) -> None:
        ext_tx_id = tx_row["external_tx_id"]
        if ext_tx_id in seen_tx_ids:
            return
        seen_tx_ids.add(ext_tx_id)
        transactions.append(tx_row)

    # Realized-P&L rows repeat filled orders under different IDs: read orders first, then only fill what they miss
    order_fills: set[tuple[str, str, str, str]] = set()
    undated_activity_rows: dict[str, int] = {}
    for order in sorted(raw_orders, key=lambda o: o.get("_source_tool") == "get_pnl_trade_history"):
        source_tool = str(order.get("_source_tool") or "").strip().lower()
        state = str(order.get("state") or order.get("status") or "").strip().lower()
        if state and state in IGNORED_ORDER_STATES and state not in FILLED_ORDER_STATES:
            continue
        dt = _first_activity_date(
            order,
            ("executed_at", "paid_at", "last_transaction_at", "updated_at", "created_at", "date", "booking_date"),
            max_activity_date,
        )
        if dt is None:
            # Stamping an undated row with the sync date re-imports an old trade as a new one on every sync
            # (its fallback ID hashes the date), and the P&L-vs-order match below can never pair it up.
            tool_key = source_tool or "unknown"
            undated_activity_rows[tool_key] = undated_activity_rows.get(tool_key, 0) + 1
            continue
        sym = str(
            order.get("symbol")
            or order.get("ticker")
            or order.get("chain_symbol")
            or order.get("currency_pair")
            or order.get("asset_code")
            or ""
        ).strip().upper()
        default_side = (
            "dividend"
            if source_tool == "get_dividends"
            else ("transfer" if source_tool == "get_transfers" else "trade")
        )
        side = str(
            order.get("side")
            or order.get("type")
            or order.get("tx_type")
            or order.get("direction")
            or default_side
        ).lower()
        qty = _safe_float(order.get("cumulative_quantity") or order.get("filled_quantity") or order.get("quantity"))
        avg_px = _parse_money(order.get("average_price") or order.get("executed_price") or order.get("price"))
        raw_amt = _parse_money(
            order.get("executed_notional")
            or order.get("rounded_executed_notional")
            or order.get("processed_premium")
            or order.get("premium")
            or order.get("net_amount")
            or order.get("total")
            or order.get("amount")
        )
        if raw_amt == 0.0 and qty != 0.0 and avg_px != 0.0:
            mult = 100.0 if source_tool == "get_option_orders" else 1.0
            raw_amt = qty * avg_px * mult

        if source_tool == "get_dividends" or "div" in side:
            tx_type, cat = "dividend", "Dividends"
            amt = abs(raw_amt)
        elif source_tool == "get_transfers" or any(k in side for k in ("deposit", "withdraw", "ach", "wire", "transfer")):
            tx_type = "withdrawal" if (raw_amt < 0 or "withdraw" in side) else "deposit"
            cat = "Transfer"
            amt = -abs(raw_amt) if tx_type == "withdrawal" else abs(raw_amt)
        elif "buy" in side or side == "debit":
            tx_type, cat = "buy", "Investment"
            amt = -abs(raw_amt)
        elif "sell" in side or side == "credit":
            tx_type, cat = "sell", "Investment"
            amt = abs(raw_amt)
        elif "interest" in side:
            tx_type, cat = "interest", "Interest"
            amt = abs(raw_amt)
        else:
            tx_type, cat = "trade", "Investment"
            amt = raw_amt

        ext_acct = str(order.get("account_number") or order.get("account_id") or order.get("accountId") or default_broker_ext).strip()
        raw_oid = str(order.get("id") or order.get("order_id") or order.get("transaction_id") or "").strip()
        if not raw_oid:
            raw_oid = hashlib.sha256(f"rh_order:{ext_acct}:{dt}:{sym}:{amt}:{tx_type}:{qty}".encode()).hexdigest()[:24]
        fallback_desc = f"{tx_type.upper()} {qty:g} {sym}".strip() if qty else f"{tx_type.upper()} {sym}".strip()
        tx_norm_sym: str | None = None
        if sym:
            if source_tool == "get_option_orders" or any(
                order.get(k) for k in ("occ_symbol", "option_symbol", "strike_price", "strike")
            ):
                # Contracts, not shares: the underlying's ticker would make history replay count them as stock
                tx_norm_sym = _format_option_ticker(order)[1]
            elif source_tool == "get_crypto_orders":
                tx_norm_sym = _normalize_crypto_ticker(sym)
            else:
                tx_norm_sym = normalize_ticker_for_yahoo(sym)
        if source_tool == "get_pnl_trade_history":
            # P&L rows may not name a side; they report closed positions, so compare those as sales
            fill_type = "sell" if tx_type == "trade" else tx_type
            same_symbol = {tx_norm_sym or "", _normalize_crypto_ticker(sym) if sym else ""}
            if any((ext_acct, s, dt, fill_type) in order_fills for s in same_symbol):
                continue
        elif tx_type in {"buy", "sell"}:
            order_fills.add((ext_acct, tx_norm_sym or "", dt, tx_type))
        _add_tx(
            {
                "account_external_id": ext_acct,
                "external_tx_id": f"robinhood_{raw_oid}",
                "booking_date": dt,
                "amount_local": round(amt, 2),
                "currency": str(order.get("currency") or "USD").upper(),
                "merchant": sym or "Robinhood Activity",
                "description": str(order.get("description") or fallback_desc),
                "category": cat,
                "tx_type": tx_type,
                "normalized_ticker": tx_norm_sym,
                "quantity": abs(qty) if abs(qty) > 1e-9 else None,
            }
        )

    for btx in raw_bank_transactions:
        bank_dt = _first_activity_date(btx, ("date", "booking_date", "posted_at", "created_at"), max_activity_date)
        if bank_dt is None:
            undated_activity_rows["get_banking_transactions"] = undated_activity_rows.get("get_banking_transactions", 0) + 1
            continue
        dt = bank_dt
        raw_amt = _parse_money(btx.get("amount"))
        direction = str(btx.get("direction") or btx.get("credit_debit") or btx.get("type") or "").lower()
        if "debit" in direction or "purchase" in direction or "withdraw" in direction or "fee" in direction:
            amt = -abs(raw_amt)
        elif "credit" in direction or "deposit" in direction or "refund" in direction:
            amt = abs(raw_amt)
        else:
            amt = raw_amt
        tx_kind = str(btx.get("type") or btx.get("category") or "").lower()
        if "transfer" in tx_kind or "ach" in tx_kind:
            tx_type = "transfer"
        elif "fee" in tx_kind:
            tx_type = "fee"
        elif amt > 0:
            tx_type = "income"
        else:
            tx_type = "spend"
        bext_raw = str(btx.get("account_id") or btx.get("account_number") or "").strip()
        bext = (bext_raw if bext_raw.startswith("bank_") else f"bank_{bext_raw}") if bext_raw else (default_bank_ext or default_broker_ext)
        merch = str(btx.get("merchant") or btx.get("merchant_name") or btx.get("description") or "Robinhood Banking").strip()
        raw_tid = str(btx.get("id") or btx.get("transaction_id") or "").strip()
        if not raw_tid:
            raw_tid = hashlib.sha256(f"rh_bank:{bext}:{dt}:{amt}:{merch}".encode()).hexdigest()[:24]
        _add_tx(
            {
                "account_external_id": bext,
                "external_tx_id": f"robinhood_bank_{raw_tid}",
                "booking_date": dt,
                "amount_local": round(amt, 2),
                "currency": str(btx.get("currency") or "USD").upper(),
                "merchant": merch,
                "description": str(btx.get("description") or merch).strip(),
                "category": str(btx.get("category") or "Uncategorized").strip(),
                "tx_type": tx_type,
            }
        )

    for ctx in raw_credit_transactions:
        cc_dt = _first_activity_date(ctx, ("date", "transaction_date", "posted_at", "created_at"), max_activity_date)
        if cc_dt is None:
            undated_activity_rows["get_credit_transactions"] = undated_activity_rows.get("get_credit_transactions", 0) + 1
            continue
        dt = cc_dt
        raw_amt = _parse_money(ctx.get("amount"))
        tx_kind = str(ctx.get("type") or ctx.get("transaction_type") or "").lower()
        # Credit card purchases are negative cashflow (spend); refunds/payments/rewards are positive
        if any(k in tx_kind for k in ("payment", "transfer")):
            tx_type, cat = "transfer", "Credit Card Payment"
            amt = abs(raw_amt)
        elif any(k in tx_kind for k in ("refund", "credit", "reward", "cashback")):
            tx_type, cat = "income", str(ctx.get("category") or "Refund / Reward")
            amt = abs(raw_amt)
        elif any(k in tx_kind for k in ("fee", "interest")):
            tx_type, cat = "fee", "Fees & Interest"
            amt = -abs(raw_amt)
        else:
            tx_type, cat = "spend", str(ctx.get("category") or "Uncategorized")
            amt = -abs(raw_amt) if raw_amt > 0 else raw_amt
        cext_raw = str(ctx.get("account_id") or ctx.get("card_id") or "").strip()
        cext = (cext_raw if cext_raw.startswith("cc_") else f"cc_{cext_raw}") if cext_raw else (default_cc_ext or default_broker_ext)
        merch = str(ctx.get("merchant") or ctx.get("merchant_name") or ctx.get("description") or "Robinhood Credit Card").strip()
        raw_tid = str(ctx.get("id") or ctx.get("transaction_id") or "").strip()
        if not raw_tid:
            raw_tid = hashlib.sha256(f"rh_cc:{cext}:{dt}:{amt}:{merch}".encode()).hexdigest()[:24]
        _add_tx(
            {
                "account_external_id": cext,
                "external_tx_id": f"robinhood_cc_{raw_tid}",
                "booking_date": dt,
                "amount_local": round(amt, 2),
                "currency": str(ctx.get("currency") or "USD").upper(),
                "merchant": merch,
                "description": str(ctx.get("description") or merch).strip(),
                "category": cat,
                "tx_type": tx_type,
            }
        )

    if undated_activity_rows:
        per_tool = ", ".join(f"{tool}: {cnt}" for tool, cnt in sorted(undated_activity_rows.items()))
        warnings.append(
            f"Skipped {sum(undated_activity_rows.values())} Robinhood order/activity row(s) without a valid execution "
            f"or booking date ({per_tool})."
        )

    if agentic_detected:
        if agentic_funded:
            warnings.append(
                "Funded Robinhood Agentic / MCP Account detected; Financial Planner enforces strictly read-only "
                "sync and strongly recommends keeping Agentic Accounts unfunded ($0) with Trade Approvals ON."
            )
        else:
            warnings.append(
                "Robinhood Agentic Account detected; Financial Planner enforces strictly read-only "
                "sync and recommends keeping Agentic Accounts unfunded ($0) with Trade Approvals ON."
            )

    parsed = {
        "accounts": list(accounts_by_ext.values()),
        "holdings": list(agg_holdings.values()),
        "tax_lots": tax_lots,
        "transactions": transactions,
    }
    return parsed, warnings


# ── Connector Class ─────────────────────────────────────────────────────────


class RobinhoodMcpConnector:
    """Strictly read-only Robinhood Official Remote MCP connector with OAuth 2.1 PKCE + refresh."""

    connector_type = "robinhood_mcp"

    def __init__(
        self,
        secrets: SecretStore,
        *,
        session_factory: SessionFactory | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.secrets = secrets
        self._session_factory = session_factory
        self._http_transport = http_transport

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        inst_id = institution["id"]
        token_data = load_oauth_token_json(self.secrets, inst_id)
        has_access = bool(str((token_data or {}).get("access_token") or "").strip())
        has_refresh = bool(str((token_data or {}).get("refresh_token") or "").strip())
        has_tok = has_access or has_refresh
        exp_iso = None if has_refresh else _expires_at_to_iso((token_data or {}).get("expires_at"))
        return HealthStatus(
            institution_id=inst_id,
            ok=has_tok,
            has_credentials=has_tok,
            consent_expires_at=exp_iso,
            message=(
                "Robinhood Official MCP ready (strict read-only allowlist; keep MCP/Agentic account unfunded with Trade Approvals ON)."
                if has_tok
                else "Click 'Authorize OAuth' in Connections (or store 'oauth_token_json' in OS Keyring)."
            ),
        )

    async def _ensure_access_token(
        self,
        inst_id: str,
        token_data: dict[str, Any],
        *,
        mcp_url: str,
        token_url_override: str | None = None,
        force_refresh: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        access_token = str(token_data.get("access_token") or "").strip()
        refresh_token = str(token_data.get("refresh_token") or "").strip()
        if not token_needs_refresh(token_data, force_refresh=force_refresh):
            return access_token, token_data

        if not refresh_token:
            if access_token and not force_refresh:
                return access_token, token_data
            raise _RobinhoodConsentRequired(
                "Robinhood OAuth access token expired and no refresh_token is stored; re-authorize Robinhood in Connections."
            )

        tok_endpoint = validate_robinhood_oauth_url(
            str(token_url_override or token_data.get("token_endpoint") or ROBINHOOD_DEFAULT_TOKEN_ENDPOINT)
        )
        client_id = str(token_data.get("client_id") or self.secrets.get_secret(inst_id, "client_id") or "").strip() or None
        resource = str(token_data.get("resource") or mcp_url)

        refreshed = await refresh_robinhood_oauth_token(
            token_endpoint=tok_endpoint,
            refresh_token=refresh_token,
            client_id=client_id,
            resource=resource,
            http_transport=self._http_transport,
        )
        updated_bundle = {
            **token_data,
            **refreshed,
            "token_endpoint": tok_endpoint,
            "resource": resource,
        }
        # Avoid preserving a stale expired expires_at if the refresh response omitted expires_in
        if "expires_at" not in refreshed:
            updated_bundle.pop("expires_at", None)
        if client_id:
            updated_bundle["client_id"] = client_id
        self.secrets.set_secret(inst_id, "oauth_token_json", json.dumps(updated_bundle))
        return str(updated_bundle["access_token"]), updated_bundle

    async def _call_tool_safely(
        self,
        client: ReadOnlyMcpClient,
        tool_name: str,
        arguments: dict[str, Any] | None,
        warnings: list[str],
        *,
        optional: bool = True,
    ) -> Any:
        try:
            return await client.call_readonly_tool(tool_name, arguments or {})
        except Exception as exc:  # noqa: BLE001
            if _is_unauthorized_error(exc) or not optional:
                raise
            warnings.append(f"Optional Robinhood tool '{tool_name}' skipped: {redact_secrets(str(exc))}")
            return None

    @staticmethod
    def _extract_next_cursor(payload: Any) -> str | None:
        """Extract a next-page cursor string from a flat or `{"data": ...}`-wrapped Robinhood payload."""
        for obj in (payload, _unwrap_rh_payload(payload)):
            if not isinstance(obj, dict):
                continue
            for key in ("next_cursor", "cursor", "next_page_token", "next"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            for nested_key in ("pagination", "page_info", "meta"):
                nested = obj.get(nested_key)
                if isinstance(nested, dict):
                    for key in ("next_cursor", "cursor", "next_page_token", "next"):
                        val = nested.get(key)
                        if isinstance(val, str) and val.strip():
                            return val.strip()
        return None

    async def _call_tool_paginated(
        self,
        client: ReadOnlyMcpClient,
        tool_name: str,
        base_args: dict[str, Any],
        warnings: list[str],
        *,
        optional: bool = True,
        paginate: bool = False,
    ) -> list[Any]:
        """Call a read-only tool, following bounded cursor pagination when supported."""
        first = await self._call_tool_safely(client, tool_name, base_args, warnings, optional=optional)
        if first is None:
            return []
        pages: list[Any] = [first]
        if not paginate:
            return pages
        props = client.tool_property_params(tool_name)
        cursor_param = next((p for p in _RH_CURSOR_PARAMS if p in props), None)
        if cursor_param is None:
            # Allow `cursor` if schema declares no properties at all and payload returned a cursor
            cursor_param = "cursor" if not props else None
        if cursor_param is None:
            return pages
        seen_cursors: set[str] = set()
        next_cursor = self._extract_next_cursor(first)
        while next_cursor and len(pages) < MAX_PAGINATION_PAGES:
            if next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            page_args = {**base_args, cursor_param: next_cursor}
            nxt = await self._call_tool_safely(client, tool_name, page_args, warnings, optional=True)
            if nxt is None:
                break
            pages.append(nxt)
            next_cursor = self._extract_next_cursor(nxt)
        return pages

    async def _call_per_account_or_global(
        self,
        client: ReadOnlyMcpClient,
        tool_name: str,
        account_numbers: list[str],
        warnings: list[str],
        *,
        optional: bool = True,
        rhs_to_acct: dict[str, str] | None = None,
        prefer_rhs: bool = False,
        default_param: str = "account_number",
        paginate: bool = False,
        extra_args: dict[str, Any] | None = None,
    ) -> list[tuple[str | None, Any]]:
        req = client.tool_required_params(tool_name)
        acct_param = next((p for p in _RH_ACCOUNT_PARAMS if p in req), None)
        extra = dict(extra_args or {})
        unmet_req = req - ({acct_param} if acct_param else set()) - set(extra.keys()) - {"limit", "cursor", "page", "offset"}
        if unmet_req:
            if optional:
                warnings.append(f"Skipped optional Robinhood tool '{tool_name}' (requires parameters: {sorted(req)}).")
                return []
        if acct_param and account_numbers:
            out: list[tuple[str | None, Any]] = []
            if acct_param == "rhs_account_number" and rhs_to_acct:
                targets = [(rhs_num, acct_num) for rhs_num, acct_num in list(rhs_to_acct.items())[:MAX_PER_ACCOUNT_QUERIES]]
            else:
                targets = [(acct_num, acct_num) for acct_num in account_numbers[:MAX_PER_ACCOUNT_QUERIES]]
            for query_num, canonical_acct in targets:
                for page in await self._call_tool_paginated(
                    client, tool_name, {**extra, acct_param: query_num}, warnings, optional=optional, paginate=paginate
                ):
                    out.append((canonical_acct, page))
            return out
        if acct_param and not account_numbers and optional:
            warnings.append(
                f"Skipped optional Robinhood tool '{tool_name}' (no account numbers discovered for required '{acct_param}')."
            )
            return []
        # Robinhood live MCP tools may omit `required` (and sometimes `properties`) from inputSchema even when they
        # scope by account. Use a declared optional account property when there is one; if the schema declares
        # properties but none scope by account, call globally; with no properties at all, fall back to `default_param`.
        if not acct_param and not req and account_numbers:
            props = client.tool_property_params(tool_name)
            prop_param = next((p for p in _RH_ACCOUNT_PARAMS if p in props), None)
            if not props or prop_param:
                loop_targets: list[tuple[str, str]] = []
                param = prop_param or default_param
                if rhs_to_acct and (prop_param == "rhs_account_number" or (prop_param is None and prefer_rhs)):
                    param = "rhs_account_number"
                    loop_targets = list(rhs_to_acct.items())[:MAX_PER_ACCOUNT_QUERIES]
                elif prop_param != "rhs_account_number" and (prop_param or len(account_numbers) > 1 or not prefer_rhs):
                    loop_targets = [(a, a) for a in account_numbers[:MAX_PER_ACCOUNT_QUERIES]]
                if loop_targets:
                    out = []
                    for query_num, canonical_acct in loop_targets:
                        for page in await self._call_tool_paginated(
                            client, tool_name, {**extra, param: query_num}, warnings, optional=optional, paginate=paginate
                        ):
                            out.append((canonical_acct, page))
                    return out
        pages = await self._call_tool_paginated(client, tool_name, extra, warnings, optional=optional, paginate=paginate)
        return [(None, page) for page in pages]

    @staticmethod
    def _tag_account_on_items(
        items: list[dict[str, Any]],
        fallback_acct: str | None,
        *,
        source_tool: str | None = None,
        known_accts: set[str] | None = None,
        aliases: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in items:
            enriched = dict(item)
            explicit_acct = str(
                enriched.get("account_number")
                or enriched.get("account_id")
                or enriched.get("accountId")
                or enriched.get("rhs_account_number")
                or enriched.get("card_id")
                or ""
            ).strip()
            canonical_explicit = (aliases or {}).get(explicit_acct, explicit_acct)
            if fallback_acct and explicit_acct:
                if canonical_explicit == fallback_acct:
                    # A known alias (`rhs_account_number`, internal `id`/UUID): re-key it to the canonical account
                    if explicit_acct != fallback_acct:
                        enriched["account_number"] = fallback_acct
                        enriched["account_id"] = fallback_acct
                elif known_accts and canonical_explicit in known_accts:
                    # The server ignored the per-account query param and returned a global list: skip rows that
                    # belong to another discovered account so multi-account loops do not double-count them.
                    continue
                # Otherwise the ID is in an unrecognised format (e.g. an internal UUID): keep the row unchanged.
            if fallback_acct and not explicit_acct:
                enriched["account_number"] = fallback_acct
                enriched["account_id"] = fallback_acct
            if source_tool:
                enriched["_source_tool"] = source_tool
            out.append(enriched)
        return out

    async def _call_tax_lots_tool(
        self,
        client: ReadOnlyMcpClient,
        tool_name: str,
        account_symbol_pairs: list[tuple[str | None, str]],
        account_numbers: list[str],
        warnings: list[str],
        *,
        rhs_to_acct: dict[str, str] | None = None,
        aliases: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        req = client.tool_required_params(tool_name)
        sym_param = next((p for p in ("symbol", "ticker", "currency_pair", "asset_code") if p in req), None)
        acct_param = next(
            (p for p in ("account_number", "rhs_account_number", "account_id", "accountId") if p in req),
            None,
        )
        unmet_req = req - ({sym_param} if sym_param else set()) - ({acct_param} if acct_param else set()) - {"limit", "cursor", "page", "offset"}
        if unmet_req:
            warnings.append(f"Skipped optional Robinhood tool '{tool_name}' (requires parameters: {sorted(req)}).")
            return []

        # Pairs/account lists carry canonical account numbers; translate them when the tool scopes by rhs_account_number.
        acct_to_rhs = {acct: rhs for rhs, acct in (rhs_to_acct or {}).items()}
        missing_rhs: set[str] = set()

        def query_value(canonical_acct: str) -> str | None:
            if acct_param != "rhs_account_number":
                return canonical_acct
            rhs = acct_to_rhs.get(canonical_acct)
            if rhs is None:
                missing_rhs.add(canonical_acct)
            return rhs

        raw_batches: list[tuple[str | None, str | None, Any]] = []
        if sym_param and acct_param:
            # Query only the actual (account_number, symbol) pairs held instead of a Cartesian product
            queried_pairs: list[tuple[str, str]] = []
            seen_pairs: set[tuple[str, str]] = set()
            for acct_num, sym in account_symbol_pairs:
                if acct_num and sym and (acct_num, sym) not in seen_pairs:
                    seen_pairs.add((acct_num, sym))
                    queried_pairs.append((acct_num, sym))
                elif not acct_num and sym and account_numbers:
                    for fallback_a in account_numbers[:MAX_PER_ACCOUNT_QUERIES]:
                        if (fallback_a, sym) not in seen_pairs:
                            seen_pairs.add((fallback_a, sym))
                            queried_pairs.append((fallback_a, sym))
            for acct_num, sym in queried_pairs[:MAX_TAX_LOT_SYMBOL_QUERIES]:
                q_acct = query_value(acct_num)
                if q_acct is None:
                    continue
                for page in await self._call_tool_paginated(
                    client, tool_name, {sym_param: sym, acct_param: q_acct}, warnings, optional=True, paginate=True
                ):
                    raw_batches.append((sym, acct_num, page))
        elif sym_param:
            unique_syms = sorted({sym for _, sym in account_symbol_pairs if sym})
            for sym in unique_syms[:MAX_TAX_LOT_SYMBOL_QUERIES]:
                for page in await self._call_tool_paginated(
                    client, tool_name, {sym_param: sym}, warnings, optional=True, paginate=True
                ):
                    raw_batches.append((sym, None, page))
        elif acct_param and account_numbers:
            for acct_num in account_numbers[:MAX_PER_ACCOUNT_QUERIES]:
                q_acct = query_value(acct_num)
                if q_acct is None:
                    continue
                for page in await self._call_tool_paginated(
                    client, tool_name, {acct_param: q_acct}, warnings, optional=True, paginate=True
                ):
                    raw_batches.append((None, acct_num, page))
        elif not acct_param:
            for page in await self._call_tool_paginated(client, tool_name, {}, warnings, optional=True, paginate=True):
                raw_batches.append((None, None, page))
        if missing_rhs:
            warnings.append(
                f"Skipped {len(missing_rhs)} account(s) for Robinhood tool '{tool_name}' "
                "(no rhs_account_number discovered for the account)."
            )

        lots: list[dict[str, Any]] = []
        for fallback_sym, fallback_acct, payload in raw_batches:
            for item in _extract_rh_list(payload, "tax_lots", "lots", "open_lots", "data", "items", "results"):
                enriched = dict(item)
                if fallback_sym and not (
                    enriched.get("symbol") or enriched.get("ticker") or enriched.get("asset_code") or enriched.get("currency_code")
                ):
                    enriched["symbol"] = fallback_sym
                explicit_acct = str(
                    enriched.get("account_number") or enriched.get("account_id") or enriched.get("rhs_account_number") or ""
                ).strip()
                if explicit_acct and aliases and explicit_acct in aliases:
                    # Re-key lots tagged with an rhs_account_number / internal id alias to the canonical account
                    enriched["account_number"] = aliases[explicit_acct]
                    enriched["account_id"] = aliases[explicit_acct]
                elif fallback_acct and not (enriched.get("account_number") or enriched.get("account_id")):
                    enriched["account_number"] = fallback_acct
                lots.append(enriched)
        return lots

    async def _pull_remote_snapshot(
        self,
        *,
        endpoint: str,
        access_token: str,
    ) -> tuple[dict[str, Any], list[str]]:
        warnings: list[str] = []
        async with ReadOnlyMcpClient(
            endpoint_url=endpoint,
            allowed_tools=ROBINHOOD_READONLY_ALLOWLIST,
            access_token=access_token,
            session_factory=self._session_factory,
        ) as client:
            await client.discover_readonly_tools()
            available = client.discovered_normalized_tools
            if not available:
                raise RuntimeError(
                    "Robinhood MCP server exposed zero allowlisted read-only tools; verify the MCP URL and authorization scopes."
                )

            # 1. Accounts
            acct_tool = next((t for t in ("get_accounts", "get_account") if t in available), None)
            raw_accounts: Any = _unwrap_rh_payload(
                await self._call_tool_safely(client, acct_tool, {}, warnings, optional=False) if acct_tool else []
            )
            discovered_acct_rows = _extract_rh_list(raw_accounts, "accounts", "data", "items", "results")
            if isinstance(raw_accounts, dict) and not discovered_acct_rows and any(
                k in raw_accounts for k in ("account_number", "account_id", "id")
            ):
                discovered_acct_rows = [raw_accounts]
            if acct_tool and not discovered_acct_rows:
                warnings.append(
                    "Robinhood MCP 'get_accounts' returned 0 accounts; verify OAuth authorization or account state."
                )
            account_numbers = [
                str(r.get("account_number") or r.get("account_id") or r.get("accountId") or r.get("id")).strip()
                for r in discovered_acct_rows
                if r.get("account_number") or r.get("account_id") or r.get("accountId") or r.get("id")
            ]
            rhs_to_acct: dict[str, str] = {}
            for r in discovered_acct_rows:
                acct_num = str(r.get("account_number") or r.get("account_id") or r.get("accountId") or r.get("id") or "").strip()
                rhs_num = str(r.get("rhs_account_number") or "").strip()
                if acct_num and rhs_num:
                    rhs_to_acct[rhs_num] = acct_num

            broker_known = set(account_numbers)
            # Secondary identifiers from `get_accounts` (rhs number, internal id/UUID) map back to the canonical
            # account number, so rows tagged with them are re-keyed (or filtered in per-account loops) correctly.
            acct_aliases: dict[str, str] = {}
            for r in discovered_acct_rows:
                acct_num = str(r.get("account_number") or r.get("account_id") or r.get("accountId") or r.get("id") or "").strip()
                if not acct_num:
                    continue
                for alias_key in ("rhs_account_number", "account_id", "accountId", "id", "uuid"):
                    alias = str(r.get(alias_key) or "").strip()
                    if alias and alias != acct_num and alias not in broker_known:
                        acct_aliases[alias] = acct_num

            def tag_broker(
                items: list[dict[str, Any]], acct: str | None, source_tool: str | None = None
            ) -> list[dict[str, Any]]:
                return self._tag_account_on_items(
                    items, acct, source_tool=source_tool, known_accts=broker_known, aliases=acct_aliases
                )

            # 2. Portfolio & Balances (cash only; inject queried account_number if omitted in payload)
            raw_portfolios: list[Any] = []
            if "get_portfolio" in available:
                for fallback_acct, batch in await self._call_per_account_or_global(
                    client, "get_portfolio", account_numbers, warnings, optional=True
                ):
                    batch_unwrapped = _unwrap_rh_payload(batch)
                    if isinstance(batch_unwrapped, dict):
                        nested = _extract_list(batch_unwrapped, "portfolios", "balances", "accounts", "data", "items")
                        if nested:
                            raw_portfolios.extend(tag_broker(nested, fallback_acct))
                        else:
                            raw_portfolios.extend(tag_broker([batch_unwrapped], fallback_acct))
                    elif isinstance(batch_unwrapped, list):
                        raw_portfolios.extend(
                            tag_broker([x for x in batch_unwrapped if isinstance(x, dict)], fallback_acct)
                        )
            raw_balances: Any = _unwrap_rh_payload(
                await self._call_tool_safely(client, "get_balances", {}, warnings, optional=True)
                if "get_balances" in available
                else {}
            )

            # 3. Equity positions
            eq_tool = next((t for t in ("get_equity_positions", "get_positions", "get_holdings") if t in available), None)
            raw_equity_positions: list[dict[str, Any]] = []
            if eq_tool:
                for fallback_acct, batch in await self._call_per_account_or_global(
                    client, eq_tool, account_numbers, warnings, optional=True
                ):
                    extracted = _extract_rh_list(batch, "positions", "equity_positions", "holdings", "data", "items", "results")
                    raw_equity_positions.extend(tag_broker(extracted, fallback_acct))

            # 4. Crypto positions
            crypto_tool = next((t for t in ("get_crypto_positions", "get_crypto_holdings") if t in available), None)
            raw_crypto_positions: list[dict[str, Any]] = []
            if crypto_tool:
                for fallback_acct, batch in await self._call_per_account_or_global(
                    client,
                    crypto_tool,
                    account_numbers,
                    warnings,
                    optional=True,
                    rhs_to_acct=rhs_to_acct,
                    prefer_rhs=True,
                ):
                    extracted = _extract_rh_list(batch, "positions", "crypto_positions", "holdings", "data", "items", "results")
                    raw_crypto_positions.extend(tag_broker(extracted, fallback_acct))

            # 5. Options positions
            raw_option_positions: list[dict[str, Any]] = []
            if "get_option_positions" in available:
                for fallback_acct, batch in await self._call_per_account_or_global(
                    client, "get_option_positions", account_numbers, warnings, optional=True
                ):
                    extracted = _extract_rh_list(batch, "positions", "option_positions", "data", "items", "results")
                    raw_option_positions.extend(tag_broker(extracted, fallback_acct))

            # 6. Open Tax Lots (equities + crypto) — query actual held (account, symbol) pairs only
            eq_pairs: list[tuple[str | None, str]] = [
                (
                    str(p.get("account_number") or p.get("account_id") or p.get("accountId") or "").strip() or None,
                    str(p.get("symbol") or p.get("ticker") or p.get("instrument_symbol") or "").strip().upper(),
                )
                for p in raw_equity_positions
                if p.get("symbol") or p.get("ticker") or p.get("instrument_symbol")
            ]
            crypto_pairs: list[tuple[str | None, str]] = [
                (
                    str(p.get("account_number") or p.get("account_id") or p.get("accountId") or "").strip() or None,
                    str(
                        p.get("symbol")
                        or p.get("currency_code")
                        or p.get("asset_code")
                        or p.get("currency_pair")
                        or p.get("ticker")
                        or ""
                    ).strip().upper(),
                )
                for p in raw_crypto_positions
                if p.get("symbol") or p.get("currency_code") or p.get("asset_code") or p.get("currency_pair") or p.get("ticker")
            ]
            raw_equity_lots = (
                await self._call_tax_lots_tool(
                    client, "get_equity_tax_lots", eq_pairs, account_numbers, warnings, aliases=acct_aliases
                )
                if "get_equity_tax_lots" in available
                else []
            )
            raw_crypto_lots = (
                await self._call_tax_lots_tool(
                    client,
                    "get_crypto_tax_lots",
                    crypto_pairs,
                    account_numbers,
                    warnings,
                    rhs_to_acct=rhs_to_acct,
                    aliases=acct_aliases,
                )
                if "get_crypto_tax_lots" in available
                else []
            )

            # 7. Orders / Activity (filled orders, dividends, transfers, realized PnL trade history)
            raw_orders: list[dict[str, Any]] = []
            order_tools = [
                t
                for t in (
                    "get_equity_orders",
                    "get_crypto_orders",
                    "get_option_orders",
                    "get_pnl_trade_history",
                    "get_transactions",
                    "get_dividends",
                    "get_transfers",
                    "get_order_history",
                    "get_orders",
                )
                if t in available
            ]
            # Avoid redundant generic aliases when official order tools are present
            if any(t in order_tools for t in ("get_equity_orders", "get_crypto_orders", "get_option_orders")):
                order_tools = [t for t in order_tools if t not in {"get_order_history", "get_orders"}]
            for otool in order_tools:
                extra_tool_args: dict[str, Any] = {}
                if otool == "get_pnl_trade_history" and "span" in client.tool_property_params(otool):
                    extra_tool_args["span"] = "all"
                for fallback_acct, batch in await self._call_per_account_or_global(
                    client,
                    otool,
                    account_numbers,
                    warnings,
                    optional=True,
                    rhs_to_acct=rhs_to_acct if otool == "get_crypto_orders" else None,
                    prefer_rhs=otool == "get_crypto_orders",
                    paginate=True,
                    extra_args=extra_tool_args or None,
                ):
                    extracted = _extract_rh_list(
                        batch, "orders", "trades", "transactions", "dividends", "transfers", "data", "items", "results"
                    )
                    raw_orders.extend(tag_broker(extracted, fallback_acct, otool))

            # 8. Optional Robinhood Banking & Credit Card accounts + transactions
            raw_bank_accounts: Any = None
            raw_bank_txs: list[dict[str, Any]] = []
            if "get_bank_accounts" in available:
                raw_bank_accounts = _unwrap_rh_payload(
                    await self._call_tool_safely(client, "get_bank_accounts", {}, warnings, optional=True)
                )
            if "get_banking_transactions" in available and raw_bank_accounts:
                bank_list = _extract_rh_list(raw_bank_accounts, "accounts", "bank_accounts", "data", "items", "results") or (
                    [raw_bank_accounts] if isinstance(raw_bank_accounts, dict) else []
                )
                bank_ids = [
                    str(b.get("account_id") or b.get("id") or b.get("account_number")).strip()
                    for b in bank_list
                    if isinstance(b, dict) and (b.get("account_id") or b.get("id") or b.get("account_number"))
                ]
                for fallback_acct, batch in await self._call_per_account_or_global(
                    client, "get_banking_transactions", bank_ids, warnings, optional=True, default_param="account_id"
                ):
                    extracted = _extract_rh_list(batch, "transactions", "data", "items", "results")
                    raw_bank_txs.extend(self._tag_account_on_items(extracted, fallback_acct, known_accts=set(bank_ids)))

            raw_cc_accounts: Any = None
            raw_cc_txs: list[dict[str, Any]] = []
            if "get_credit_card_account" in available:
                raw_cc_accounts = _unwrap_rh_payload(
                    await self._call_tool_safely(client, "get_credit_card_account", {}, warnings, optional=True)
                )
            if "get_credit_transactions" in available and raw_cc_accounts:
                cc_list = _extract_rh_credit_rows(raw_cc_accounts)
                cc_ids = [
                    str(c.get("account_id") or c.get("id") or c.get("card_id")).strip()
                    for c in cc_list
                    if isinstance(c, dict) and (c.get("account_id") or c.get("id") or c.get("card_id"))
                ]
                for fallback_acct, batch in await self._call_per_account_or_global(
                    client, "get_credit_transactions", cc_ids, warnings, optional=True, default_param="account_id"
                ):
                    extracted = _extract_rh_list(batch, "transactions", "data", "items", "results")
                    raw_cc_txs.extend(self._tag_account_on_items(extracted, fallback_acct, known_accts=set(cc_ids)))

        parsed, norm_warnings = _normalize_robinhood_payloads(
            raw_accounts=raw_accounts,
            raw_portfolios=raw_portfolios,
            raw_balances=raw_balances,
            raw_equity_positions=raw_equity_positions,
            raw_crypto_positions=raw_crypto_positions,
            raw_option_positions=raw_option_positions,
            raw_equity_lots=raw_equity_lots,
            raw_crypto_lots=raw_crypto_lots,
            raw_orders=raw_orders,
            raw_bank_accounts=raw_bank_accounts,
            raw_bank_transactions=raw_bank_txs,
            raw_credit_accounts=raw_cc_accounts,
            raw_credit_transactions=raw_cc_txs,
        )
        return parsed, [*warnings, *norm_warnings]

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        del force
        inst_id = institution["id"]
        token_data = load_oauth_token_json(self.secrets, inst_id)
        if not token_data or not (
            str(token_data.get("access_token") or "").strip() or str(token_data.get("refresh_token") or "").strip()
        ):
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                warnings=[
                    "Robinhood Official MCP requires OAuth authorization. Click 'Authorize OAuth' in Connections "
                    "(or store 'oauth_token_json' in OS Keyring). Safety reminder: keep any Robinhood MCP / Agentic "
                    "account unfunded ($0) with Trade Approvals ON."
                ],
            )

        cfg = institution.get("config") or {}
        try:
            endpoint = validate_robinhood_mcp_url(cfg.get("mcp_url"))
            token_url_override = (
                validate_robinhood_oauth_url(str(cfg["oauth_token_url"])) if cfg.get("oauth_token_url") else None
            )
            access_token, active_bundle = await self._ensure_access_token(
                inst_id,
                token_data,
                mcp_url=endpoint,
                token_url_override=token_url_override,
            )

            try:
                parsed, warnings = await self._pull_remote_snapshot(endpoint=endpoint, access_token=access_token)
            except Exception as first_exc:  # noqa: BLE001
                if _is_unauthorized_error(first_exc) and str(active_bundle.get("refresh_token") or "").strip():
                    access_token, active_bundle = await self._ensure_access_token(
                        inst_id,
                        active_bundle,
                        mcp_url=endpoint,
                        token_url_override=token_url_override,
                        force_refresh=True,
                    )
                    try:
                        parsed, warnings = await self._pull_remote_snapshot(
                            endpoint=endpoint, access_token=access_token
                        )
                    except Exception as retry_exc:  # noqa: BLE001
                        if _is_unauthorized_error(retry_exc):
                            raise _RobinhoodConsentRequired(
                                "Robinhood MCP returned HTTP 401 after token refresh; re-authorize Robinhood in Connections."
                            ) from retry_exc
                        raise
                elif _is_unauthorized_error(first_exc):
                    raise _RobinhoodConsentRequired(
                        "Robinhood MCP returned HTTP 401 Unauthorized; re-authorize Robinhood in Connections."
                    ) from first_exc
                else:
                    raise

            # Only set consent_expires_at when no refresh_token exists; short-lived access tokens
            # with a refresh_token renew automatically and should not show false "Consent Expired" warnings.
            has_refresh = bool(str(active_bundle.get("refresh_token") or "").strip())
            exp_iso = None if has_refresh else _expires_at_to_iso(active_bundle.get("expires_at"))
            with repo.connect() as conn:
                conn.execute(
                    "UPDATE institutions SET consent_expires_at = ? WHERE id = ?",
                    (exp_iso, inst_id),
                )

            return _persist_broker_snapshot(
                repo,
                inst_id=inst_id,
                source_tag="robinhood_mcp",
                parsed=parsed,
                extra_warnings=warnings,
            )
        except _RobinhoodConsentRequired as exc:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error=redact_secrets(str(exc)),
                warnings=[redact_secrets(str(exc)) or "Re-authorize Robinhood OAuth in Connections."],
            )
        except Exception as exc:  # noqa: BLE001
            return SyncResult(
                institution_id=inst_id,
                status="error",
                error=redact_secrets(f"{type(exc).__name__}: {exc}"),
            )
