"""Strictly Read-Only Plaid Connector (`plaid`) for US/CA Banks, Credit Cards & Investments.

- Authentication: Shared app credentials (`plaid:client_id` + `plaid:secret`, or optional
  `plaid:sandbox_secret` for sandbox testing, with per-institution overrides) plus per-institution
  Plaid Item token (`<inst_id>:access_token`) stored strictly in OS Keyring.
- Link Flow: Uses Plaid **Hosted Link** (`POST /link/token/create` with `hosted_link`, polled via
  `POST /link/token/get` and exchanged via `POST /item/public_token/exchange`) so Plaid natively
  handles bank OAuth redirects (Chase, Bank of America, Wells Fargo, Amex, etc.) on
  `https://hosted.plaid.com` without requiring a local HTTPS server or exposing secrets in the UI.
  Supports **Update Mode** (`access_token` passed to `/link/token/create`) so users can repair
  `ITEM_LOGIN_REQUIRED` without consuming another slot of Plaid's 10-Item free Trial cap.
- Scope: Strictly allowlisted read-only endpoints only (`/link/token/create`, `/link/token/get`,
  `/item/public_token/exchange`, `/accounts/get`, `/transactions/sync`, `/investments/holdings/get`).
  API base URLs are pinned strictly to canonical origin matching the selected environment (zero
  path/query/fragment injection). ZERO `/transfer/*`, `/payment_initiation/*`, or `/bank_transfer/*`
  code exists in this module.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from ..db.repository import LedgerRepository, normalize_iso_utc, utc_now_iso
from ..secrets import SecretStore
from .asset_classification import infer_asset_category
from .base import HealthStatus, SyncResult, redact_secrets, validate_secure_endpoint_url
from .market_data import is_unpriced_holding, normalize_ticker_for_yahoo

SHARED_PLAID_SECRET_ID = "plaid"  # noqa: S105
DEFAULT_PLAID_ENVIRONMENT = "production"
PLAID_ENVIRONMENTS: dict[str, str] = {
    "production": "https://production.plaid.com",
    "sandbox": "https://sandbox.plaid.com",
}
PLAID_ENV_HOSTS: dict[str, str] = {
    "production": "production.plaid.com",
    "sandbox": "sandbox.plaid.com",
}
PLAID_ALLOWED_HOSTED_LINK_HOSTS: tuple[str, ...] = (".plaid.com",)

# Strictly read-only + Link lifecycle endpoint allowlist (zero transfer / payment_initiation routes).
PLAID_ALLOWED_PATHS: frozenset[str] = frozenset(
    {
        "/link/token/create",
        "/link/token/get",
        "/item/public_token/exchange",
        "/accounts/get",
        "/transactions/sync",
        "/investments/holdings/get",
    }
)

PLAID_NEEDS_CONSENT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "ITEM_LOGIN_REQUIRED",
        "INVALID_ACCESS_TOKEN",
        "ITEM_LOCKED",
        "USER_PERMISSION_REVOKED",
        "PENDING_EXPIRATION",
        "INVALID_CREDENTIALS",
        "INVALID_UPDATED_USERNAME",
        "MFA_NOT_SUPPORTED",
        "NO_ACCOUNTS",
    }
)

PLAID_NONFATAL_PRODUCT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "PRODUCTS_NOT_SUPPORTED",
        "NO_INVESTMENT_ACCOUNTS",
        "ADDITIONAL_CONSENT_REQUIRED",
        "PRODUCT_NOT_READY",
        "CONSENT_NOT_GRANTED",
    }
)

PLAID_OPTIONAL_PRODUCT_FALLBACK_CODES: frozenset[str] = frozenset(
    {
        "INVALID_PRODUCT",
        "PRODUCT_NOT_ENABLED",
        "PRODUCTS_NOT_SUPPORTED",
    }
)

DEFAULT_HOSTED_LINK_LIFETIME_SECONDS = 1800
DEFAULT_TX_PAGE_COUNT = 500
MAX_PAGINATION_PAGES = 50
MAX_MUTATION_RESTARTS = 2

PLAID_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{6,128}\Z")
PLAID_SECRET_RE = re.compile(r"^[A-Za-z0-9._-]{6,256}\Z")
PLAID_PUBLIC_TOKEN_RE = re.compile(r"^public-(?:production|sandbox)-[A-Za-z0-9._-]{6,256}\Z")
LONG_DIGITS_RE = re.compile(r"\b\d{6,}\b")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class PlaidLinkCompletionError(ValueError):
    """Raised when completing a Plaid Hosted Link session or exchanging a public_token fails."""

    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


def _safe_float(raw: Any, default: float = 0.0) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(str(raw).replace(",", "").strip())
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return val


def _safe_optional_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).replace(",", "").strip())
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val


def _mask_digits(text: str) -> str:
    return LONG_DIGITS_RE.sub(lambda m: f"****{m.group(0)[-4:]}", text).strip()


def _scrub_plaid_error(
    message: str,
    *,
    secrets_to_scrub: tuple[str | None, ...] = (),
) -> str:
    cleaned = redact_secrets(message) or "Plaid API error"
    for secret in secrets_to_scrub:
        if secret and len(secret) >= 3:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def validate_plaid_environment(env: str | None) -> str:
    """Validate Plaid environment ('production' for Live & Free Trial Plan, or 'sandbox')."""
    cleaned = str(env or DEFAULT_PLAID_ENVIRONMENT).strip().lower() or DEFAULT_PLAID_ENVIRONMENT
    if cleaned == "development":
        raise ValueError(
            "Plaid retired its legacy 'development' environment. Use 'production' (which includes Plaid's "
            "free Trial plan up to 10 live connections) or 'sandbox' for mock test data."
        )
    if cleaned not in PLAID_ENVIRONMENTS:
        raise ValueError(f"Unsupported Plaid environment '{env}'. Expected 'production' or 'sandbox'.")
    return cleaned


def is_canonical_plaid_origin(url: Any) -> bool:
    """Return True if `url` is one of Plaid's built-in canonical environment origins."""
    cleaned = str(url or "").strip().rstrip("/").lower()
    return cleaned in {
        "https://production.plaid.com",
        "https://sandbox.plaid.com",
        "https://development.plaid.com",
    }


def plaid_access_token_matches_environment(access_token: str | None, environment: str | None) -> bool:
    """Return True if `access_token` is non-empty and compatible with the target Plaid environment."""
    tok = str(access_token or "").strip()
    if not tok:
        return False
    env = validate_plaid_environment(environment)
    tok_l = tok.lower()
    if tok_l.startswith("access-development-"):
        return False
    if env == "production" and tok_l.startswith("access-sandbox-"):
        return False
    if env == "sandbox" and tok_l.startswith("access-production-"):
        return False
    return True


def validate_plaid_api_base(url: str | None = None, *, environment: str | None = None) -> str:
    """Validate Plaid API base URL as a canonical origin pinned strictly to the matching environment host.

    Rejects any non-empty path, params, query, or fragment so endpoint allowlisting in `_plaid_post`
    cannot be bypassed via URL path/query/fragment injection. Localhost is allowed ONLY when
    `FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE=1` is explicitly set.
    """
    env = validate_plaid_environment(environment)
    raw = str(url or "").strip() or PLAID_ENVIRONMENTS[env]
    if CONTROL_CHAR_RE.search(raw):
        raise ValueError("Plaid api_base_url must not contain control characters.")
    allow_local = os.environ.get("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", "").strip() == "1"
    env_host = PLAID_ENV_HOSTS[env]
    allowed_hosts: tuple[str, ...] = (
        (env_host, "127.0.0.1", "localhost", "::1") if allow_local else (env_host,)
    )
    validated = validate_secure_endpoint_url(
        raw,
        allow_localhost=allow_local,
        allowed_host_suffixes=allowed_hosts,
    )
    parsed = urlparse(validated)
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        raise ValueError(
            "Plaid api_base_url must be a bare origin (e.g. 'https://production.plaid.com') "
            "with no path, query string, or fragment."
        )
    return f"{parsed.scheme}://{parsed.netloc}"


def validate_plaid_hosted_link_url(url: str) -> str:
    """Ensure Hosted Link URLs returned by Plaid are strictly HTTPS on hosted.plaid.com / *.plaid.com."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Plaid did not return a hosted_link_url.")
    if CONTROL_CHAR_RE.search(cleaned):
        raise ValueError("Plaid hosted_link_url must not contain control characters.")
    return validate_secure_endpoint_url(
        cleaned,
        allow_localhost=False,
        allowed_host_suffixes=PLAID_ALLOWED_HOSTED_LINK_HOSTS,
    )


def validate_plaid_client_id(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise ValueError("Plaid client_id is required.")
    if PLAID_CLIENT_ID_RE.fullmatch(cleaned) is None or CONTROL_CHAR_RE.search(cleaned):
        raise ValueError("Invalid Plaid client_id: contains unexpected characters or whitespace.")
    return cleaned


def validate_plaid_secret(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise ValueError("Plaid secret is required.")
    if PLAID_SECRET_RE.fullmatch(cleaned) is None or CONTROL_CHAR_RE.search(cleaned):
        raise ValueError("Invalid Plaid secret: contains unexpected characters or whitespace.")
    return cleaned


def validate_plaid_public_token(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise ValueError("Plaid public_token cannot be empty.")
    if PLAID_PUBLIC_TOKEN_RE.fullmatch(cleaned) is None:
        raise ValueError(
            "Invalid Plaid public_token format (expected 'public-production-...' or 'public-sandbox-...')."
        )
    return cleaned


def validate_plaid_country_codes(raw_codes: list[str] | tuple[str, ...] | None) -> list[str]:
    if raw_codes is None:
        return ["US"]
    if not isinstance(raw_codes, (list, tuple)):
        raise ValueError("country_codes must be a list of 2-letter ISO country codes (e.g. ['US']).")
    cleaned: list[str] = []
    for item in raw_codes:
        cc = str(item or "").strip().upper()
        if len(cc) != 2 or not cc.isalpha():
            raise ValueError(f"Invalid country code '{item}': expected 2-letter ISO-3166 code (e.g. 'US', 'CA').")
        if cc not in cleaned:
            cleaned.append(cc)
    if not cleaned:
        return ["US"]
    if len(cleaned) > 10:
        raise ValueError("country_codes cannot exceed 10 entries.")
    return cleaned


def resolve_plaid_credentials(
    secrets: SecretStore,
    inst_id: str,
    cfg: dict[str, Any] | None = None,
    *,
    environment: str | None = None,
    shared_client_id: str | None = None,
    shared_secret: str | None = None,
    shared_sandbox_secret: str | None = None,
) -> tuple[str, str, str]:
    """Resolve (client_id, secret, access_token) with shared `plaid` app credential fallback.

    - `client_id`: per-institution `<inst_id>:client_id` first, else shared `plaid:client_id`.
    - `secret`: for `sandbox`, checks `<inst_id>:sandbox_secret` -> `<inst_id>:secret` ->
      shared `plaid:sandbox_secret` -> shared `plaid:secret`; for `production`, checks
      `<inst_id>:secret` -> shared `plaid:secret`.
    - `access_token`: strictly per-institution `<inst_id>:access_token` (never shared).
    """
    cfg_dict = cfg or {}
    env = validate_plaid_environment(environment or cfg_dict.get("environment"))
    is_shared = inst_id == SHARED_PLAID_SECRET_ID

    client_id = str(secrets.get_secret(inst_id, "client_id") or "").strip()
    if not client_id and not is_shared:
        client_id = (
            shared_client_id.strip()
            if shared_client_id is not None
            else str(secrets.get_secret(SHARED_PLAID_SECRET_ID, "client_id") or "").strip()
        )

    secret = ""
    if env == "sandbox":
        candidates: list[str] = [
            str(secrets.get_secret(inst_id, "sandbox_secret") or "").strip(),
            str(secrets.get_secret(inst_id, "secret") or "").strip(),
        ]
        if not is_shared:
            candidates.append(
                shared_sandbox_secret.strip()
                if shared_sandbox_secret is not None
                else str(secrets.get_secret(SHARED_PLAID_SECRET_ID, "sandbox_secret") or "").strip()
            )
            candidates.append(
                shared_secret.strip()
                if shared_secret is not None
                else str(secrets.get_secret(SHARED_PLAID_SECRET_ID, "secret") or "").strip()
            )
        for candidate in candidates:
            if candidate:
                secret = candidate
                break
    else:
        secret = str(secrets.get_secret(inst_id, "secret") or "").strip()
        if not secret and not is_shared:
            secret = (
                shared_secret.strip()
                if shared_secret is not None
                else str(secrets.get_secret(SHARED_PLAID_SECRET_ID, "secret") or "").strip()
            )

    access_token = str(secrets.get_secret(inst_id, "access_token") or "").strip()
    return client_id, secret, access_token


def get_shared_plaid_status(
    secrets: SecretStore,
    *,
    raw_client_id: str | None = None,
    raw_secret: str | None = None,
    raw_sandbox_secret: str | None = None,
) -> dict[str, bool]:
    """Report validated readiness of shared `plaid` app credentials without returning secret values."""
    raw_cid = (
        raw_client_id.strip()
        if raw_client_id is not None
        else str(secrets.get_secret(SHARED_PLAID_SECRET_ID, "client_id") or "").strip()
    )
    raw_sec = (
        raw_secret.strip()
        if raw_secret is not None
        else str(secrets.get_secret(SHARED_PLAID_SECRET_ID, "secret") or "").strip()
    )
    raw_sbox = (
        raw_sandbox_secret.strip()
        if raw_sandbox_secret is not None
        else str(secrets.get_secret(SHARED_PLAID_SECRET_ID, "sandbox_secret") or "").strip()
    )

    cid_valid = False
    if raw_cid:
        try:
            validate_plaid_client_id(raw_cid)
            cid_valid = True
        except ValueError:
            cid_valid = False

    sec_valid = False
    if raw_sec:
        try:
            validate_plaid_secret(raw_sec)
            sec_valid = True
        except ValueError:
            sec_valid = False

    sbox_valid = False
    if raw_sbox:
        try:
            validate_plaid_secret(raw_sbox)
            sbox_valid = True
        except ValueError:
            sbox_valid = False

    production_ready = cid_valid and sec_valid
    sandbox_ready = cid_valid and (sbox_valid or sec_valid)
    return {
        "has_client_id": bool(raw_cid),
        "has_secret": bool(raw_sec),
        "has_sandbox_secret": bool(raw_sbox),
        "client_id_valid": cid_valid,
        "secret_valid": sec_valid,
        "sandbox_secret_valid": sbox_valid,
        "production_ready": production_ready,
        "sandbox_ready": sandbox_ready,
        # `ready` tracks Production / Trial Plan readiness strictly so sandbox-only keys are never misreported as Production-ready.
        "ready": production_ready,
    }


def _parse_plaid_error_body(resp: httpx.Response) -> tuple[str, str, str]:
    """Extract (error_type, error_code, error_message) from a Plaid JSON error response."""
    try:
        parsed = resp.json()
    except Exception:  # noqa: BLE001
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    err_type = str(parsed.get("error_type") or "").strip()
    err_code = str(parsed.get("error_code") or "").strip()
    err_msg = str(parsed.get("display_message") or parsed.get("error_message") or "").strip()
    return err_type, err_code, err_msg


def _parse_plaid_json_body(resp: httpx.Response, *, endpoint: str, secrets_to_scrub: tuple[str | None, ...]) -> Any:
    try:
        return resp.json()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            _scrub_plaid_error(
                f"Plaid {endpoint} returned invalid JSON (HTTP {resp.status_code}): {type(exc).__name__}",
                secrets_to_scrub=secrets_to_scrub,
            )
        ) from None


async def _plaid_post(
    client: httpx.AsyncClient,
    api_base: str,
    path: str,
    payload: dict[str, Any],
) -> httpx.Response:
    """POST to an explicitly allowlisted read-only / Link Plaid endpoint."""
    if path not in PLAID_ALLOWED_PATHS:
        raise ValueError(f"Plaid read-only guard blocked non-allowlisted endpoint '{path}'.")
    parsed_base = urlparse(api_base)
    if parsed_base.path not in {"", "/"} or parsed_base.params or parsed_base.query or parsed_base.fragment:
        raise ValueError("Plaid read-only guard rejected api_base with embedded path, query, or fragment.")
    return await client.post(
        f"{parsed_base.scheme}://{parsed_base.netloc}{path}",
        json=payload,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )


def _client_user_id_for_institution(institution_id: str) -> str:
    digest = hashlib.sha256(f"financial-planner:{institution_id}".encode("utf-8")).hexdigest()[:24]
    return f"fp-{digest}"


async def start_plaid_hosted_link(
    client_id: str,
    secret: str,
    *,
    institution_id: str,
    environment: str = DEFAULT_PLAID_ENVIRONMENT,
    api_base_url: str | None = None,
    access_token: str | None = None,
    country_codes: list[str] | None = None,
    include_optional_products: bool = True,
    url_lifetime_seconds: int = DEFAULT_HOSTED_LINK_LIFETIME_SECONDS,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Create a Plaid Hosted Link token (`POST /link/token/create`) for new-bank link or Update Mode."""
    clean_cid = validate_plaid_client_id(client_id)
    clean_secret = validate_plaid_secret(secret)
    env = validate_plaid_environment(environment)
    api_base = validate_plaid_api_base(api_base_url, environment=env)
    codes = validate_plaid_country_codes(country_codes)
    lifetime = max(300, min(int(url_lifetime_seconds), 86400))
    clean_access_token = str(access_token or "").strip()
    update_mode = bool(clean_access_token)
    scrub_list = (clean_cid, clean_secret, clean_access_token)

    base_payload: dict[str, Any] = {
        "client_id": clean_cid,
        "secret": clean_secret,
        "client_name": "Financial Planner",
        "language": "en",
        "country_codes": codes,
        "user": {"client_user_id": _client_user_id_for_institution(institution_id)},
        "hosted_link": {"url_lifetime_seconds": lifetime},
    }

    if update_mode:
        # Per Plaid Update Mode docs: supply `access_token` and omit `products` so the existing Item is repaired
        # without consuming another connection slot on Plaid's 10-Item Trial cap.
        request_payload = {**base_payload, "access_token": clean_access_token}
    else:
        request_payload = {
            **base_payload,
            "products": ["transactions"],
        }
        if include_optional_products:
            request_payload["optional_products"] = ["investments", "liabilities"]

    optional_products_skipped = False
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, transport=http_transport) as client:
            resp = await _plaid_post(client, api_base, "/link/token/create", request_payload)
            if resp.status_code >= 400 and not update_mode and "optional_products" in request_payload:
                _, err_code, _ = _parse_plaid_error_body(resp)
                if err_code in PLAID_OPTIONAL_PRODUCT_FALLBACK_CODES:
                    fallback_payload = dict(request_payload)
                    fallback_payload.pop("optional_products", None)
                    resp = await _plaid_post(client, api_base, "/link/token/create", fallback_payload)
                    optional_products_skipped = True

            if resp.status_code >= 300:
                err_type, err_code, err_msg = _parse_plaid_error_body(resp)
                detail = f"{err_code}: {err_msg}" if err_code and err_msg else (err_code or err_msg or f"HTTP {resp.status_code}")
                if err_type == "INVALID_INPUT" and err_code in {"INVALID_API_KEYS", "INVALID_FIELD"}:
                    detail = f"{detail} (check your Plaid client_id, secret, and selected '{env}' environment)"
                raise ValueError(
                    _scrub_plaid_error(f"Plaid /link/token/create failed: {detail}", secrets_to_scrub=scrub_list)
                )

            body = _parse_plaid_json_body(resp, endpoint="/link/token/create", secrets_to_scrub=scrub_list)
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            _scrub_plaid_error(
                f"Plaid /link/token/create error: {type(exc).__name__}: {exc}",
                secrets_to_scrub=scrub_list,
            )
        ) from None

    if not isinstance(body, dict):
        raise ValueError("Plaid /link/token/create returned an unexpected non-object response.")

    link_token = str(body.get("link_token") or "").strip()
    raw_hosted_url = str(body.get("hosted_link_url") or "").strip()
    expiration = normalize_iso_utc(body.get("expiration")) or str(body.get("expiration") or "").strip() or None

    if not link_token:
        raise ValueError("Plaid /link/token/create did not return a link_token.")
    if not raw_hosted_url:
        raise ValueError(
            "Plaid /link/token/create did not return a hosted_link_url. Ensure Hosted Link is enabled for your Plaid team."
        )
    hosted_link_url = validate_plaid_hosted_link_url(raw_hosted_url)

    return {
        "link_token": link_token,
        "hosted_link_url": hosted_link_url,
        "expiration": expiration,
        "environment": env,
        "api_base": api_base,
        "update_mode": update_mode,
        "optional_products_skipped": optional_products_skipped,
    }


def _session_events_show_abandoned_exit(events: Any) -> bool:
    """Return True if a Link session's event list shows an EXIT without a HANDOFF completion."""
    if not isinstance(events, list) or not events:
        return False
    names = {
        str(ev.get("event_name") or "").strip().upper()
        for ev in events
        if isinstance(ev, dict) and ev.get("event_name")
    }
    return "EXIT" in names and "HANDOFF" not in names


async def poll_plaid_hosted_link(
    client_id: str,
    secret: str,
    link_token: str,
    *,
    update_mode: bool = False,
    environment: str = DEFAULT_PLAID_ENVIRONMENT,
    api_base_url: str | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Poll `POST /link/token/get` to retrieve a completed Hosted Link public_token or update-mode confirmation."""
    clean_cid = validate_plaid_client_id(client_id)
    clean_secret = validate_plaid_secret(secret)
    clean_lt = str(link_token or "").strip()
    if not clean_lt:
        raise PlaidLinkCompletionError("Missing Plaid link_token for Hosted Link completion.", retryable=False)

    env = validate_plaid_environment(environment)
    api_base = validate_plaid_api_base(api_base_url, environment=env)
    scrub_list = (clean_cid, clean_secret, clean_lt)

    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, transport=http_transport) as client:
            resp = await _plaid_post(
                client,
                api_base,
                "/link/token/get",
                {"client_id": clean_cid, "secret": clean_secret, "link_token": clean_lt},
            )
            if resp.status_code >= 300:
                _, err_code, err_msg = _parse_plaid_error_body(resp)
                retryable = resp.status_code in {429, 500, 502, 503, 504}
                detail = f"{err_code}: {err_msg}" if err_code and err_msg else (err_code or err_msg or f"HTTP {resp.status_code}")
                raise PlaidLinkCompletionError(
                    _scrub_plaid_error(f"Plaid /link/token/get failed: {detail}", secrets_to_scrub=scrub_list),
                    retryable=retryable,
                    status_code=resp.status_code,
                )
            body = _parse_plaid_json_body(resp, endpoint="/link/token/get", secrets_to_scrub=scrub_list)
    except PlaidLinkCompletionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PlaidLinkCompletionError(
            _scrub_plaid_error(
                f"Plaid /link/token/get network error: {type(exc).__name__}: {exc}",
                secrets_to_scrub=scrub_list,
            ),
            retryable=True,
        ) from None

    sessions = body.get("link_sessions") if isinstance(body, dict) else None
    if not isinstance(sessions, list) or not sessions:
        raise PlaidLinkCompletionError(
            "Plaid Link has not finished yet. Complete bank login in the browser tab, then click Complete again.",
            retryable=True,
        )

    # Evaluate newest sessions first.
    last_exit_reason: str | None = None
    has_unfinished_session = False

    for session in reversed(sessions):
        if not isinstance(session, dict):
            continue
        finished_at = str(session.get("finished_at") or "").strip()
        exit_obj = session.get("exit") if session.get("exit") is not None else session.get("on_exit")
        raw_results = session.get("results")
        results_obj: dict[str, Any] = raw_results if isinstance(raw_results, dict) else {}
        raw_on_success = session.get("on_success")
        on_success_obj: dict[str, Any] = raw_on_success if isinstance(raw_on_success, dict) else {}

        if not update_mode:
            item_adds = results_obj.get("item_add_results")
            if isinstance(item_adds, list):
                for added in reversed(item_adds):
                    if not isinstance(added, dict):
                        continue
                    pub_tok = str(added.get("public_token") or "").strip()
                    if pub_tok:
                        raw_inst_meta = added.get("institution")
                        inst_meta: dict[str, Any] = raw_inst_meta if isinstance(raw_inst_meta, dict) else {}
                        raw_accts = added.get("accounts")
                        accts: list[Any] = raw_accts if isinstance(raw_accts, list) else []
                        return {
                            "status": "ready",
                            "public_token": pub_tok,
                            "plaid_institution_name": str(inst_meta.get("name") or "").strip() or None,
                            "plaid_institution_id": str(inst_meta.get("institution_id") or "").strip() or None,
                            "accounts_count": len(accts),
                        }
            # Fallback for older Link session payload shapes
            legacy_pub = str(on_success_obj.get("public_token") or "").strip()
            if legacy_pub:
                raw_meta = on_success_obj.get("metadata")
                meta_dict = raw_meta if isinstance(raw_meta, dict) else {}
                raw_inst = meta_dict.get("institution")
                inst_meta = raw_inst if isinstance(raw_inst, dict) else {}
                return {
                    "status": "ready",
                    "public_token": legacy_pub,
                    "plaid_institution_name": str(inst_meta.get("name") or "").strip() or None,
                    "plaid_institution_id": str(inst_meta.get("institution_id") or "").strip() or None,
                    "accounts_count": 0,
                }
        else:
            # Update mode succeeds when a session finishes cleanly with no exit/on_exit abandonment or EXIT-only events.
            abandoned_by_events = _session_events_show_abandoned_exit(session.get("events"))
            if finished_at and exit_obj is None and not abandoned_by_events:
                return {"status": "updated"}
            if abandoned_by_events and exit_obj is None:
                last_exit_reason = "closed before completing login repair"

        if isinstance(exit_obj, dict) and exit_obj:
            raw_err = exit_obj.get("error")
            err_obj: dict[str, Any] = raw_err if isinstance(raw_err, dict) else {}
            err_msg = str(err_obj.get("display_message") or err_obj.get("error_message") or err_obj.get("error_code") or "").strip()
            raw_exit_meta = exit_obj.get("metadata")
            meta_obj: dict[str, Any] = raw_exit_meta if isinstance(raw_exit_meta, dict) else {}
            exit_status = str(meta_obj.get("status") or exit_obj.get("status") or "").strip()
            if err_msg:
                last_exit_reason = err_msg
            elif exit_status:
                last_exit_reason = f"exited at step '{exit_status}'"
            else:
                last_exit_reason = "closed before completing bank login"
        elif not finished_at:
            has_unfinished_session = True

    if last_exit_reason and not has_unfinished_session:
        raise PlaidLinkCompletionError(
            _scrub_plaid_error(
                f"Plaid Link did not complete ({last_exit_reason}). Re-open the Hosted Link URL or generate a fresh link and try again.",
                secrets_to_scrub=scrub_list,
            ),
            retryable=True,
        )

    raise PlaidLinkCompletionError(
        "Plaid Link is still in progress. Finish connecting your bank in the browser window, then click Complete again.",
        retryable=True,
    )


async def exchange_plaid_public_token(
    client_id: str,
    secret: str,
    public_token: str,
    *,
    environment: str = DEFAULT_PLAID_ENVIRONMENT,
    api_base_url: str | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Exchange a short-lived Plaid `public_token` for a persistent Item `access_token`."""
    clean_cid = validate_plaid_client_id(client_id)
    clean_secret = validate_plaid_secret(secret)
    clean_pub = validate_plaid_public_token(public_token)
    env = validate_plaid_environment(environment)
    api_base = validate_plaid_api_base(api_base_url, environment=env)
    scrub_list = (clean_cid, clean_secret, clean_pub)

    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, transport=http_transport) as client:
            resp = await _plaid_post(
                client,
                api_base,
                "/item/public_token/exchange",
                {"client_id": clean_cid, "secret": clean_secret, "public_token": clean_pub},
            )
            if resp.status_code >= 300:
                _, err_code, err_msg = _parse_plaid_error_body(resp)
                retryable = resp.status_code in {429, 500, 502, 503, 504}
                detail = f"{err_code}: {err_msg}" if err_code and err_msg else (err_code or err_msg or f"HTTP {resp.status_code}")
                raise PlaidLinkCompletionError(
                    _scrub_plaid_error(
                        f"Plaid /item/public_token/exchange failed: {detail}",
                        secrets_to_scrub=scrub_list,
                    ),
                    retryable=retryable,
                    status_code=resp.status_code,
                )
            body = _parse_plaid_json_body(resp, endpoint="/item/public_token/exchange", secrets_to_scrub=scrub_list)
    except PlaidLinkCompletionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PlaidLinkCompletionError(
            _scrub_plaid_error(
                f"Plaid /item/public_token/exchange network error: {type(exc).__name__}: {exc}",
                secrets_to_scrub=scrub_list,
            ),
            retryable=True,
        ) from None

    if not isinstance(body, dict):
        raise PlaidLinkCompletionError(
            "Plaid /item/public_token/exchange returned an unexpected non-object response.",
            retryable=False,
        )
    access_token = str(body.get("access_token") or "").strip()
    item_id = str(body.get("item_id") or "").strip()
    if not access_token:
        raise PlaidLinkCompletionError(
            "Plaid /item/public_token/exchange did not return an access_token.",
            retryable=False,
        )
    return {
        "access_token": access_token,
        "item_id": item_id or None,
    }


def _classify_plaid_account(raw_acct: dict[str, Any]) -> tuple[str, str]:
    """Map Plaid account `type` + `subtype` (US & CA) to Financial Planner `(account_type, tax_bucket)`."""
    acct_type = str(raw_acct.get("type") or "").strip().lower()
    subtype = str(raw_acct.get("subtype") or "").strip().lower()

    if acct_type == "credit" or "credit card" in subtype:
        return "credit_card", "debt"
    if acct_type == "loan":
        if "mortgage" in subtype or "home equity" in subtype:
            return "mortgage", "debt"
        return "loan", "debt"
    if acct_type == "investment":
        if "roth" in subtype:
            return "roth_ira", "tax_free"
        if re.search(r"(?<!\d)401(?:[\s_-]*k|\s*\(\s*k\s*\))(?![a-z0-9])", subtype):
            return "401k", "tax_deferred"
        if any(
            tok in subtype
            for tok in (
                "ira",
                "401a",
                "403b",
                "457b",
                "pension",
                "sarsep",
                "rollover",
                "retirement",
                "rrsp",
                "rrif",
                "lira",
                "lif",
                "lrsp",
            )
        ):
            return "traditional_ira", "tax_deferred"
        if any(tok in subtype for tok in ("hsa", "529", "esa", "tfsa", "fhsa")):
            return "taxable", "tax_free"
        return "taxable", "taxable"
    if acct_type == "depository":
        if any(tok in subtype for tok in ("saving", "money market", "cd", "hsa")):
            return "savings", "cash"
        return "checking", "cash"
    return "other", "taxable"


def _format_plaid_category(raw_tx: dict[str, Any]) -> str:
    pfc = raw_tx.get("personal_finance_category")
    if isinstance(pfc, dict):
        primary = str(pfc.get("primary") or "").strip()
        if primary:
            return primary.replace("_", " ").title()
    legacy_cats = raw_tx.get("category")
    if isinstance(legacy_cats, list) and legacy_cats:
        first = str(legacy_cats[0] or "").strip()
        if first:
            return first
    return "Uncategorized"


def _stable_plaid_account_ids(inst_id: str, plaid_account_id: str) -> tuple[str, str]:
    """Build deterministic PII-safe `(local_account_id, external_id)` from Plaid's stable `account_id`."""
    acct_hash = hashlib.sha256(plaid_account_id.encode("utf-8")).hexdigest()[:12]
    ext_id = f"plaid:{acct_hash}"
    local_id = f"{inst_id}:plaid_{acct_hash}"
    return local_id, ext_id


def _convert_amount_between_currencies(
    repo: LedgerRepository,
    amount: float,
    from_ccy: str,
    to_ccy: str,
    warnings: list[str],
) -> float:
    """Convert `amount` from `from_ccy` into `to_ccy` via USD, recording any missing-FX warnings once."""
    src = from_ccy.upper()
    dst = to_ccy.upper()
    if src == dst or abs(amount) <= 1e-12:
        return amount
    amt_usd, warn_src = repo.convert_to_usd(amount, src)
    if warn_src and warn_src not in warnings:
        warnings.append(warn_src)
    if dst == "USD":
        return amt_usd
    dst_usd_per_unit, warn_dst = repo.convert_to_usd(1.0, dst)
    if warn_dst and warn_dst not in warnings:
        warnings.append(warn_dst)
    if dst_usd_per_unit <= 0:
        return amt_usd
    return amt_usd / dst_usd_per_unit


class PlaidConnector:
    """Strictly read-only Plaid connector (accounts, incremental transactions sync, optional holdings)."""

    connector_type = "plaid"

    def __init__(
        self,
        secrets: SecretStore,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.secrets = secrets
        self.http_transport = http_transport

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        inst_id = str(institution["id"])
        cfg = institution.get("config") or {}
        try:
            env = validate_plaid_environment(cfg.get("environment"))
        except ValueError as exc:
            return HealthStatus(institution_id=inst_id, ok=False, has_credentials=False, message=str(exc))

        client_id, secret, access_token = resolve_plaid_credentials(self.secrets, inst_id, cfg, environment=env)
        has_app_creds = bool(client_id and secret)
        if has_app_creds:
            try:
                validate_plaid_client_id(client_id)
                validate_plaid_secret(secret)
            except ValueError as exc:
                return HealthStatus(institution_id=inst_id, ok=False, has_credentials=False, message=str(exc))
        token_matches_env = plaid_access_token_matches_environment(access_token, env)
        ok = has_app_creds and token_matches_env
        if ok:
            msg = f"Plaid read-only credentials ready ({env})."
        elif not has_app_creds:
            msg = "Store shared 'client_id' and 'secret' under slug 'plaid' in OS Keyring, then connect via Plaid Link."
        elif access_token and not token_matches_env:
            msg = (
                f"Stored Plaid access_token for '{inst_id}' belongs to a different environment than '{env}'. "
                "Click 'Connect Plaid' to link a new Item in this environment."
            )
        else:
            msg = "Shared Plaid API keys ready; click 'Connect Plaid' to link your bank and obtain an access_token."
        return HealthStatus(
            institution_id=inst_id,
            ok=ok,
            has_credentials=ok,
            message=msg,
        )

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        _ = force
        inst_id = str(institution["id"])
        cfg = dict(institution.get("config") or {})
        try:
            env = validate_plaid_environment(cfg.get("environment"))
            api_base = validate_plaid_api_base(cfg.get("api_base_url"), environment=env)
        except ValueError as exc:
            return SyncResult(institution_id=inst_id, status="error", error=str(exc))

        client_id, secret, access_token = resolve_plaid_credentials(self.secrets, inst_id, cfg, environment=env)
        scrub_list = (client_id, secret, access_token)

        if not client_id or not secret:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error="Plaid API credentials missing ('client_id' and 'secret' required under shared slug 'plaid' in OS Keyring).",
            )
        if not access_token:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error=f"Plaid bank not linked yet for '{inst_id}'. Click 'Connect Plaid' in Connections to link via Plaid Hosted Link.",
            )
        if not plaid_access_token_matches_environment(access_token, env):
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error=(
                    f"Stored Plaid access_token for '{inst_id}' does not match environment '{env}'. "
                    "Click 'Connect Plaid' in Connections to link a new Item in this environment."
                ),
            )

        try:
            validate_plaid_client_id(client_id)
            validate_plaid_secret(secret)
        except ValueError as exc:
            return SyncResult(
                institution_id=inst_id,
                status="error",
                error=_scrub_plaid_error(str(exc), secrets_to_scrub=scrub_list),
            )

        auth_body = {
            "client_id": client_id,
            "secret": secret,
            "access_token": access_token,
        }
        fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
        as_of_today = utc_now_iso()[:10]
        warnings: list[str] = []

        existing_accounts_by_id = {
            acc["id"]: acc
            for acc in repo.list_accounts(active_only=False)
            if acc["institution_id"] == inst_id
        }
        prior_holding_account_ids: set[str] = set()
        if existing_accounts_by_id:
            with repo.connect() as conn:
                placeholders = ",".join("?" for _ in existing_accounts_by_id)
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT h.account_id
                    FROM holdings h
                    JOIN (
                        SELECT account_id, MAX(as_of_date) AS max_date
                        FROM holdings
                        WHERE account_id IN ({placeholders})
                        GROUP BY account_id
                    ) latest
                      ON h.account_id = latest.account_id
                     AND h.as_of_date = latest.max_date
                    WHERE ABS(h.quantity) > 1e-9
                    """,  # noqa: S608
                    list(existing_accounts_by_id.keys()),
                ).fetchall()
                prior_holding_account_ids = {str(r["account_id"]) for r in rows}

        expected_item_id = str(cfg.get("plaid_item_id") or "").strip()
        accounts_by_plaid_id: dict[str, dict[str, Any]] = {}
        raw_balance_by_local_id: dict[str, float | None] = {}
        investment_plaid_ids: set[str] = set()
        holdings_to_persist: list[dict[str, Any]] = []
        synced_tickers_by_acct: dict[str, set[str]] = {}
        residual_cash_unpriced_accts: list[str] = []
        pending_reconcile_by_acct: dict[str, dict[str, Any]] = {}
        investments_holdings_succeeded = False
        txs_to_persist: list[dict[str, Any]] = []
        tx_ids_to_remove: set[str] = set()
        superseded_pending_by_posted: dict[tuple[str, str], str] = {}
        initial_cursor = str(cfg.get("transactions_cursor") or "").strip()
        final_cursor = initial_cursor
        cursor_updated = False

        try:
            async with httpx.AsyncClient(timeout=25.0, follow_redirects=False, transport=self.http_transport) as client:
                # 1. Fetch Accounts & Balances (`POST /accounts/get`)
                acct_resp = await _plaid_post(client, api_base, "/accounts/get", dict(auth_body))
                if acct_resp.status_code >= 300:
                    _, err_code, err_msg = _parse_plaid_error_body(acct_resp)
                    if acct_resp.status_code in {401, 403} or err_code in PLAID_NEEDS_CONSENT_ERROR_CODES:
                        return SyncResult(
                            institution_id=inst_id,
                            status="needs_consent",
                            error=_scrub_plaid_error(
                                f"Plaid requires re-authentication ({err_code or f'HTTP {acct_resp.status_code}'}). "
                                "Click 'Repair / Re-Link' in Update Mode to restore access without using another Trial Item slot.",
                                secrets_to_scrub=scrub_list,
                            ),
                        )
                    detail = f"{err_code}: {err_msg}" if err_code and err_msg else (err_code or err_msg or f"HTTP {acct_resp.status_code}")
                    return SyncResult(
                        institution_id=inst_id,
                        status="error",
                        error=_scrub_plaid_error(f"Plaid /accounts/get failed: {detail}", secrets_to_scrub=scrub_list),
                    )

                acct_body = _parse_plaid_json_body(acct_resp, endpoint="/accounts/get", secrets_to_scrub=scrub_list)
                raw_accounts = acct_body.get("accounts") if isinstance(acct_body, dict) else []
                if not isinstance(raw_accounts, list):
                    raw_accounts = []

                for raw_acct in raw_accounts:
                    if not isinstance(raw_acct, dict):
                        continue
                    plaid_acct_id = str(raw_acct.get("account_id") or "").strip()
                    if not plaid_acct_id:
                        continue
                    local_acct_id, ext_id = _stable_plaid_account_ids(inst_id, plaid_acct_id)
                    account_type, tax_bucket = _classify_plaid_account(raw_acct)
                    plaid_type_l = str(raw_acct.get("type") or "").strip().lower()
                    if plaid_type_l == "investment":
                        investment_plaid_ids.add(plaid_acct_id)

                    base_name = _mask_digits(
                        str(raw_acct.get("official_name") or raw_acct.get("name") or f"Plaid {account_type.title()}")
                    )
                    mask = str(raw_acct.get("mask") or "").strip()
                    if mask and mask.isdigit() and mask not in base_name:
                        safe_name = f"{base_name} (••••{mask[-4:]})"
                    else:
                        safe_name = base_name

                    raw_balances = raw_acct.get("balances")
                    balances: dict[str, Any] = raw_balances if isinstance(raw_balances, dict) else {}
                    ccy = str(
                        balances.get("iso_currency_code") or balances.get("unofficial_currency_code") or "USD"
                    ).strip().upper()
                    current_bal = _safe_optional_float(balances.get("current"))
                    avail_bal = _safe_optional_float(balances.get("available"))

                    if account_type in {"credit_card", "loan", "mortgage"}:
                        # For credit cards & loans, Plaid `balances.current` is positive when owed.
                        # NEVER fall back to `available` credit limit!
                        if current_bal is None:
                            prev = existing_accounts_by_id.get(local_acct_id)
                            balance_local = float(prev["balance_local"]) if prev else 0.0
                            warnings.append(
                                f"Plaid omitted 'current' balance for debt account '{safe_name}'; "
                                f"{'preserved previous balance' if prev else 'defaulted to 0.00'} "
                                "(skipped 'available' credit limit)."
                            )
                        else:
                            balance_local = 0.0 if abs(current_bal) < 1e-9 else round(-current_bal, 2)
                    else:
                        raw_asset_bal = current_bal if current_bal is not None else avail_bal
                        if raw_asset_bal is None:
                            prev = existing_accounts_by_id.get(local_acct_id)
                            balance_local = float(prev["balance_local"]) if prev else 0.0
                            warnings.append(
                                f"Plaid omitted balance for '{safe_name}'; "
                                f"{'preserved previous balance' if prev else 'defaulted to 0.00'}."
                            )
                        else:
                            balance_local = round(raw_asset_bal, 2)

                    acct_record = {
                        "id": local_acct_id,
                        "institution_id": inst_id,
                        "external_id": ext_id,
                        "name": safe_name,
                        "account_type": account_type,
                        "tax_bucket": tax_bucket,
                        "currency": ccy,
                        "balance_local": balance_local,
                        "balance_as_of": as_of_today,
                        "active": True,
                    }
                    accounts_by_plaid_id[plaid_acct_id] = acct_record
                    raw_balance_by_local_id[local_acct_id] = current_bal

                # 2. Fetch Incremental Transactions (`POST /transactions/sync`)
                if accounts_by_plaid_id:
                    restart_attempts = 0
                    while True:
                        cursor_curr = initial_cursor
                        page_added: list[dict[str, Any]] = []
                        page_modified: list[dict[str, Any]] = []
                        page_removed: list[dict[str, Any]] = []
                        restarted = False
                        tx_sync_failed_nonfatal = False
                        pagination_completed = False
                        pages_fetched = 0

                        while pages_fetched < MAX_PAGINATION_PAGES:
                            tx_payload: dict[str, Any] = {
                                **auth_body,
                                "count": DEFAULT_TX_PAGE_COUNT,
                            }
                            if cursor_curr:
                                tx_payload["cursor"] = cursor_curr
                            tx_resp = await _plaid_post(client, api_base, "/transactions/sync", tx_payload)
                            if tx_resp.status_code >= 300:
                                _, err_code, err_msg = _parse_plaid_error_body(tx_resp)
                                if tx_resp.status_code in {401, 403} or err_code in PLAID_NEEDS_CONSENT_ERROR_CODES:
                                    return SyncResult(
                                        institution_id=inst_id,
                                        status="needs_consent",
                                        error=_scrub_plaid_error(
                                            f"Plaid transactions sync requires re-authentication ({err_code or f'HTTP {tx_resp.status_code}'}). "
                                            "Click 'Repair / Re-Link' in Update Mode.",
                                            secrets_to_scrub=scrub_list,
                                        ),
                                    )
                                if err_code == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                                    if restart_attempts < MAX_MUTATION_RESTARTS:
                                        restart_attempts += 1
                                        restarted = True
                                        break
                                    warnings.append(
                                        "Plaid transactions mutated repeatedly during pagination; skipped transaction update this run."
                                    )
                                    tx_sync_failed_nonfatal = True
                                    break
                                if err_code in PLAID_NONFATAL_PRODUCT_ERROR_CODES:
                                    warnings.append(
                                        f"Plaid transactions unavailable for '{inst_id}' ({err_code}); synced balances only."
                                    )
                                    tx_sync_failed_nonfatal = True
                                    break
                                detail = f"{err_code}: {err_msg}" if err_code and err_msg else (err_code or err_msg or f"HTTP {tx_resp.status_code}")
                                return SyncResult(
                                    institution_id=inst_id,
                                    status="error",
                                    error=_scrub_plaid_error(
                                        f"Plaid /transactions/sync failed: {detail}",
                                        secrets_to_scrub=scrub_list,
                                    ),
                                )

                            tx_body = _parse_plaid_json_body(
                                tx_resp, endpoint="/transactions/sync", secrets_to_scrub=scrub_list
                            )
                            if not isinstance(tx_body, dict):
                                tx_body = {}
                            if isinstance(tx_body.get("added"), list):
                                page_added.extend(t for t in tx_body["added"] if isinstance(t, dict))
                            if isinstance(tx_body.get("modified"), list):
                                page_modified.extend(t for t in tx_body["modified"] if isinstance(t, dict))
                            if isinstance(tx_body.get("removed"), list):
                                page_removed.extend(r for r in tx_body["removed"] if isinstance(r, dict))

                            prev_cursor = cursor_curr
                            next_cursor = str(tx_body.get("next_cursor") or "").strip()
                            if next_cursor:
                                cursor_curr = next_cursor
                            pages_fetched += 1
                            has_more = bool(tx_body.get("has_more"))
                            if not has_more:
                                pagination_completed = True
                                break
                            if not next_cursor or next_cursor == prev_cursor:
                                warnings.append(
                                    "Plaid /transactions/sync indicated has_more=true without advancing next_cursor; "
                                    "deferred cursor update to avoid corrupting pagination state."
                                )
                                break
                        else:
                            warnings.append(
                                f"Plaid /transactions/sync hit {MAX_PAGINATION_PAGES}-page cap before has_more=false; "
                                "deferred cursor update so future syncs can complete cleanly."
                            )

                        if restarted:
                            continue

                        # Per Plaid /transactions/sync contract, ONLY commit cursor + delta when has_more reached False.
                        if pagination_completed and not tx_sync_failed_nonfatal:
                            if cursor_curr:
                                final_cursor = cursor_curr
                                cursor_updated = True
                            for rem in page_removed:
                                rem_id = str(rem.get("transaction_id") or "").strip()
                                if rem_id:
                                    tx_ids_to_remove.add(rem_id)

                            for raw_tx in (*page_added, *page_modified):
                                plaid_acct_id = str(raw_tx.get("account_id") or "").strip()
                                acct_rec = accounts_by_plaid_id.get(plaid_acct_id)
                                if acct_rec is None:
                                    continue
                                local_acct_id = acct_rec["id"]
                                booking_date = str(
                                    raw_tx.get("date") or raw_tx.get("authorized_date") or as_of_today
                                )[:10]
                                # Plaid sign convention: positive = outflow (spend), negative = inflow (income).
                                # Financial Planner convention: negative = spend, positive = income.
                                raw_amt = _safe_float(raw_tx.get("amount"), 0.0)
                                amt_local = 0.0 if abs(raw_amt) < 1e-9 else round(-raw_amt, 2)
                                is_pending = bool(raw_tx.get("pending"))
                                pending_tx_id = str(raw_tx.get("pending_transaction_id") or "").strip()

                                tx_ccy = str(
                                    raw_tx.get("iso_currency_code")
                                    or raw_tx.get("unofficial_currency_code")
                                    or acct_rec["currency"]
                                    or "USD"
                                ).strip().upper()

                                merchant = _mask_digits(
                                    str(raw_tx.get("merchant_name") or raw_tx.get("name") or "Transaction")
                                )[:120]
                                description = _mask_digits(
                                    str(raw_tx.get("name") or raw_tx.get("original_description") or merchant)
                                )[:240]
                                category = _format_plaid_category(raw_tx)
                                tx_type = "pending" if is_pending else ("income" if amt_local > 0.0 else "spend")

                                ext_tx_id = str(raw_tx.get("transaction_id") or "").strip()
                                if not ext_tx_id:
                                    digest = hashlib.sha256(
                                        f"{local_acct_id}|{booking_date}|{amt_local:.2f}|{merchant}".encode("utf-8")
                                    ).hexdigest()[:24]
                                    ext_tx_id = f"pl_{digest}"
                                if pending_tx_id and not is_pending and ext_tx_id != pending_tx_id:
                                    tx_ids_to_remove.add(pending_tx_id)
                                    superseded_pending_by_posted[(local_acct_id, ext_tx_id)] = pending_tx_id

                                amt_usd, fx_warn = repo.convert_to_usd(amt_local, tx_ccy)
                                if fx_warn and fx_warn not in warnings:
                                    warnings.append(fx_warn)
                                amt_eur = (amt_usd / fx_rate) if fx_rate > 0 else amt_usd
                                txs_to_persist.append(
                                    {
                                        "account_id": local_acct_id,
                                        "external_tx_id": ext_tx_id,
                                        "booking_date": booking_date,
                                        "amount_local": amt_local,
                                        "currency": tx_ccy,
                                        "amount_usd": round(amt_usd, 2),
                                        "amount_eur": round(amt_eur, 2),
                                        "merchant": merchant,
                                        "description": description,
                                        "category": category,
                                        "tx_type": tx_type,
                                        "source": "plaid",
                                    }
                                )
                        break

                # 3. Optional Investment Holdings (`POST /investments/holdings/get`, only when investment accounts exist)
                if investment_plaid_ids:
                    inv_resp = await _plaid_post(client, api_base, "/investments/holdings/get", dict(auth_body))
                    if inv_resp.status_code >= 300:
                        _, err_code, err_msg = _parse_plaid_error_body(inv_resp)
                        if err_code in PLAID_NONFATAL_PRODUCT_ERROR_CODES:
                            warnings.append(
                                f"Plaid investment holdings unavailable ({err_code}); preserved account-level balances."
                            )
                        else:
                            warnings.append(
                                _scrub_plaid_error(
                                    f"Plaid /investments/holdings/get skipped ({err_code or f'HTTP {inv_resp.status_code}'}: {err_msg}); preserved account-level balances.",
                                    secrets_to_scrub=scrub_list,
                                )
                            )
                        # Guard against Net Worth double-counting if this account already has stored holdings from a prior sync.
                        for plaid_acct_id in investment_plaid_ids:
                            acct_rec = accounts_by_plaid_id.get(plaid_acct_id)
                            if acct_rec is None:
                                continue
                            local_acct_id = acct_rec["id"]
                            if local_acct_id in prior_holding_account_ids and local_acct_id in existing_accounts_by_id:
                                acct_rec["balance_local"] = round(
                                    float(existing_accounts_by_id[local_acct_id]["balance_local"]), 2
                                )
                    else:
                        investments_holdings_succeeded = True
                        inv_body = _parse_plaid_json_body(
                            inv_resp, endpoint="/investments/holdings/get", secrets_to_scrub=scrub_list
                        )
                        raw_secs = inv_body.get("securities") if isinstance(inv_body, dict) else []
                        raw_holdings = inv_body.get("holdings") if isinstance(inv_body, dict) else []
                        sec_by_id: dict[str, dict[str, Any]] = {}
                        if isinstance(raw_secs, list):
                            for sec in raw_secs:
                                if isinstance(sec, dict) and sec.get("security_id"):
                                    sec_by_id[str(sec["security_id"])] = sec

                        non_cash_sum_acct_ccy: dict[str, float] = {}
                        cash_equiv_sum_acct_ccy: dict[str, float] = {}
                        seen_cash_equiv_accts: set[str] = set()
                        accts_with_any_holding: set[str] = set()
                        holdings_by_key: dict[tuple[str, str], dict[str, Any]] = {}

                        if isinstance(raw_holdings, list):
                            for raw_h in raw_holdings:
                                if not isinstance(raw_h, dict):
                                    continue
                                plaid_acct_id = str(raw_h.get("account_id") or "").strip()
                                acct_rec = accounts_by_plaid_id.get(plaid_acct_id)
                                if acct_rec is None or plaid_acct_id not in investment_plaid_ids:
                                    continue
                                local_acct_id = acct_rec["id"]
                                acct_ccy = acct_rec["currency"]
                                sec = sec_by_id.get(str(raw_h.get("security_id") or ""), {})
                                is_cash_equiv = bool(sec.get("is_cash_equivalent")) or (
                                    str(sec.get("type") or "").strip().lower() == "cash"
                                )
                                h_ccy = str(
                                    raw_h.get("iso_currency_code")
                                    or sec.get("iso_currency_code")
                                    or acct_ccy
                                    or "USD"
                                ).strip().upper()
                                mv_local = _safe_float(raw_h.get("institution_value"), 0.0)
                                mv_in_acct_ccy = _convert_amount_between_currencies(
                                    repo, mv_local, h_ccy, acct_ccy, warnings
                                )
                                accts_with_any_holding.add(local_acct_id)

                                if is_cash_equiv:
                                    cash_equiv_sum_acct_ccy[local_acct_id] = (
                                        cash_equiv_sum_acct_ccy.get(local_acct_id, 0.0) + mv_in_acct_ccy
                                    )
                                    seen_cash_equiv_accts.add(local_acct_id)
                                    continue

                                qty = _safe_float(raw_h.get("quantity"), 0.0)
                                if abs(qty) <= 1e-9:
                                    continue
                                raw_ticker = str(
                                    sec.get("ticker_symbol") or sec.get("cusip") or sec.get("isin") or ""
                                ).strip()
                                if not raw_ticker:
                                    sec_hash = hashlib.sha256(
                                        str(raw_h.get("security_id") or sec.get("name") or "UNKNOWN").encode("utf-8")
                                    ).hexdigest()[:8]
                                    raw_ticker = f"PLAID_{sec_hash}"
                                cost_local = _safe_float(raw_h.get("cost_basis"), 0.0)
                                price_local = _safe_float(raw_h.get("institution_price"), 0.0)
                                if price_local <= 0.0 and qty > 0.0:
                                    price_local = mv_local / qty
                                mv_usd, fx_warn = repo.convert_to_usd(mv_local, h_ccy)
                                if fx_warn and fx_warn not in warnings:
                                    warnings.append(fx_warn)
                                mv_eur = (mv_usd / fx_rate) if fx_rate > 0 else mv_usd
                                non_cash_sum_acct_ccy[local_acct_id] = (
                                    non_cash_sum_acct_ccy.get(local_acct_id, 0.0) + mv_in_acct_ccy
                                )
                                norm_ticker = normalize_ticker_for_yahoo(raw_ticker)
                                h_key = (local_acct_id, norm_ticker)
                                synced_tickers_by_acct.setdefault(local_acct_id, set()).add(norm_ticker)

                                if h_key in holdings_by_key:
                                    agg = holdings_by_key[h_key]
                                    agg_ccy = str(agg["currency"])
                                    add_mv = _convert_amount_between_currencies(repo, mv_local, h_ccy, agg_ccy, warnings)
                                    add_cost = _convert_amount_between_currencies(repo, cost_local, h_ccy, agg_ccy, warnings)
                                    agg["quantity"] += qty
                                    agg["cost_basis_local"] = round(agg["cost_basis_local"] + add_cost, 2)
                                    agg["market_value_local"] = round(agg["market_value_local"] + add_mv, 2)
                                    agg["market_value_usd"] = round(agg["market_value_usd"] + mv_usd, 2)
                                    agg["market_value_eur"] = round(agg["market_value_eur"] + mv_eur, 2)
                                    if agg["quantity"] > 0.0:
                                        agg["market_price_local"] = round(agg["market_value_local"] / agg["quantity"], 6)
                                else:
                                    # Stamp unified `as_of_today` so `list_latest_holdings()` (MAX(as_of_date))
                                    # never drops mutual funds/bonds with older `institution_price_as_of` dates.
                                    sec_name = str(sec.get("name") or raw_ticker).strip()[:120]
                                    plaid_sec_type = str(sec.get("type") or "").strip() or None
                                    inferred_cat = infer_asset_category(
                                        None if raw_ticker.startswith("PLAID_") else raw_ticker,
                                        raw_asset_class=plaid_sec_type,
                                        description=sec_name,
                                        currency=h_ccy,
                                    )
                                    holdings_by_key[h_key] = {
                                        "account_id": local_acct_id,
                                        "as_of_date": as_of_today,
                                        "ticker": raw_ticker,
                                        "normalized_ticker": norm_ticker,
                                        "name": sec_name,
                                        "asset_category": inferred_cat,
                                        "raw_asset_class": plaid_sec_type,
                                        "source_category": None,
                                        "currency": h_ccy,
                                        "quantity": qty,
                                        "cost_basis_local": round(cost_local, 2),
                                        "market_price_local": round(price_local, 6),
                                        "market_value_local": round(mv_local, 2),
                                        "market_value_usd": round(mv_usd, 2),
                                        "market_value_eur": round(mv_eur, 2),
                                        "source": "plaid",
                                    }
                        holdings_to_persist.extend(holdings_by_key.values())
                        # Track investment accounts with post-aggregation unpriced non-cash holdings and no
                        # cash-equivalent security so `SyncOrchestrator` can lower inferred residual cash by
                        # the exact delta priced by `market_data_global` / offline fallback (preserving real
                        # uninvested cash and unquoted `PLAID_*` balances while preventing double-counting).
                        unpriced_tickers_by_acct: dict[str, set[str]] = {}
                        for h in holdings_by_key.values():
                            if is_unpriced_holding(h):
                                unpriced_tickers_by_acct.setdefault(str(h["account_id"]), set()).add(
                                    str(h["normalized_ticker"])
                                )
                        unpriced_non_cash_accts = set(unpriced_tickers_by_acct.keys())

                        # Prevent Net Worth double-counting: for investment accounts where holdings were synced,
                        # set `balance_local` strictly to cash-equivalent holdings (or non-negative residual cash).
                        for plaid_acct_id in investment_plaid_ids:
                            acct_rec = accounts_by_plaid_id.get(plaid_acct_id)
                            if acct_rec is None:
                                continue
                            local_acct_id = acct_rec["id"]
                            if local_acct_id not in accts_with_any_holding:
                                continue
                            if local_acct_id in seen_cash_equiv_accts:
                                acct_rec["balance_local"] = round(cash_equiv_sum_acct_ccy.get(local_acct_id, 0.0), 2)
                            else:
                                raw_total = raw_balance_by_local_id.get(local_acct_id)
                                pos_sum = non_cash_sum_acct_ccy.get(local_acct_id, 0.0)
                                residual = max(0.0, (raw_total or 0.0) - pos_sum) if raw_total is not None else 0.0
                                acct_rec["balance_local"] = round(residual, 2)
                                if local_acct_id in unpriced_non_cash_accts and residual > 1e-9:
                                    residual_cash_unpriced_accts.append(local_acct_id)
                                    pending_reconcile_by_acct[local_acct_id] = {
                                        "as_of_date": as_of_today,
                                        "tickers": sorted(unpriced_tickers_by_acct[local_acct_id]),
                                    }

            if tx_ids_to_remove:
                txs_to_persist = [
                    tx for tx in txs_to_persist if str(tx.get("external_tx_id") or "") not in tx_ids_to_remove
                ]

            accounts_to_persist = list(accounts_by_plaid_id.values())
            returned_account_ids = [acc["id"] for acc in accounts_to_persist]

            with repo.immediate_transaction() as conn:
                inst_row = conn.execute(
                    "SELECT config_json FROM institutions WHERE id = ?",
                    (inst_id,),
                ).fetchone()
                if inst_row is None:
                    return SyncResult(
                        institution_id=inst_id,
                        status="error",
                        error=f"Institution '{inst_id}' was deleted while Plaid sync was running.",
                        warnings=warnings,
                    )

                latest_cfg = json.loads(inst_row["config_json"] or "{}")
                latest_env = (
                    str(latest_cfg.get("environment") or DEFAULT_PLAID_ENVIRONMENT).strip().lower()
                    or DEFAULT_PLAID_ENVIRONMENT
                )
                latest_item_id = str(latest_cfg.get("plaid_item_id") or "").strip()
                latest_cursor = str(latest_cfg.get("transactions_cursor") or "").strip()
                latest_access_token = str(self.secrets.get_secret(inst_id, "access_token") or "").strip()
                if (
                    latest_env != env
                    or latest_item_id != expected_item_id
                    or latest_cursor != initial_cursor
                    or latest_access_token != access_token
                ):
                    return SyncResult(
                        institution_id=inst_id,
                        status="error",
                        error=(
                            f"Plaid institution '{inst_id}' was re-linked, synced concurrently, or changed environment "
                            "while sync was running; discarded stale sync results. Click Sync again."
                        ),
                        warnings=warnings,
                    )

                for acc in accounts_to_persist:
                    repo.prepare_account_reactivation(conn, acc["id"])
                    repo.upsert_account(acc, conn=conn)
                if returned_account_ids:
                    repo.deactivate_missing_institution_accounts(conn, inst_id, returned_account_ids)

                for h in holdings_to_persist:
                    repo.upsert_holding(h, conn=conn)

                if investments_holdings_succeeded:
                    # Remove stale/sold holdings from same-day snapshot (including 'market_data' price refreshes)
                    for acc_id, active_tickers in synced_tickers_by_acct.items():
                        placeholders = ",".join("?" for _ in active_tickers)
                        conn.execute(
                            f"DELETE FROM holdings WHERE account_id = ? AND as_of_date = ? AND source IN ('plaid', 'market_data') "  # noqa: S608
                            f"AND normalized_ticker NOT IN ({placeholders})",
                            [acc_id, as_of_today, *sorted(active_tickers)],
                        )
                    # If an investment account with prior non-zero holdings now holds 0 non-cash positions
                    # (full liquidation to cash), write a zero-quantity marker at `as_of_today` to advance
                    # `MAX(as_of_date)` so old positions are never double-counted alongside cash `balance_local`.
                    for plaid_acct_id in investment_plaid_ids:
                        acct_rec = accounts_by_plaid_id.get(plaid_acct_id)
                        if acct_rec is None:
                            continue
                        acc_id = acct_rec["id"]
                        if acc_id in synced_tickers_by_acct:
                            continue
                        prior_row = conn.execute(
                            """
                            SELECT 1
                            FROM holdings h
                            WHERE h.account_id = ?
                              AND h.as_of_date = (SELECT MAX(as_of_date) FROM holdings WHERE account_id = ?)
                              AND ABS(h.quantity) > 1e-9
                            LIMIT 1
                            """,
                            (acc_id, acc_id),
                        ).fetchone()
                        if prior_row:
                            conn.execute(
                                "DELETE FROM holdings WHERE account_id = ? AND as_of_date = ? AND source IN ('plaid', 'market_data')",
                                (acc_id, as_of_today),
                            )
                            repo.upsert_holding(
                                {
                                    "account_id": acc_id,
                                    "as_of_date": as_of_today,
                                    "ticker": "CASH:ZERO",
                                    "normalized_ticker": "CASH:ZERO",
                                    "name": "No Open Positions",
                                    "asset_category": "Cash",
                                    "raw_asset_class": "CASH",
                                    "source_category": None,
                                    "currency": acct_rec["currency"],
                                    "quantity": 0.0,
                                    "cost_basis_local": 0.0,
                                    "market_price_local": 0.0,
                                    "market_value_local": 0.0,
                                    "market_value_usd": 0.0,
                                    "market_value_eur": 0.0,
                                    "source": "plaid",
                                },
                                conn=conn,
                            )

                if superseded_pending_by_posted and txs_to_persist:
                    pending_ids_by_acct: dict[str, set[str]] = {}
                    for tx in txs_to_persist:
                        pending_id = superseded_pending_by_posted.get(
                            (str(tx["account_id"]), str(tx["external_tx_id"]))
                        )
                        if pending_id:
                            pending_ids_by_acct.setdefault(str(tx["account_id"]), set()).add(pending_id)
                    locked_pending_by_key: dict[tuple[str, str], dict[str, Any]] = {}
                    for acct_id, pend_ids in pending_ids_by_acct.items():
                        pend_list = sorted(pend_ids)
                        for idx in range(0, len(pend_list), 200):
                            chunk = pend_list[idx : idx + 200]
                            ph = ",".join("?" for _ in chunk)
                            rows = conn.execute(
                                f"""
                                SELECT account_id, external_tx_id, category, tx_type, property_id
                                FROM transactions
                                WHERE account_id = ?
                                  AND external_tx_id IN ({ph})
                                  AND category_locked = 1
                                """,  # noqa: S608
                                [acct_id, *chunk],
                            ).fetchall()
                            for row in rows:
                                locked_pending_by_key[
                                    (str(row["account_id"]), str(row["external_tx_id"]))
                                ] = dict(row)
                    if locked_pending_by_key:
                        for tx in txs_to_persist:
                            pending_id = superseded_pending_by_posted.get(
                                (str(tx["account_id"]), str(tx["external_tx_id"]))
                            )
                            if not pending_id:
                                continue
                            prior = locked_pending_by_key.get((str(tx["account_id"]), pending_id))
                            if not prior:
                                continue
                            prior_cat = str(prior.get("category") or "").strip()
                            if prior_cat:
                                tx["category"] = prior_cat
                                tx["category_locked"] = True
                                prior_type = str(prior.get("tx_type") or "").strip().lower()
                                if (
                                    prior_type
                                    and prior_type != "pending"
                                    and str(tx.get("tx_type") or "").strip().lower()
                                    not in {"buy", "sell", "dividend", "interest"}
                                ):
                                    tx["tx_type"] = prior_type
                                if (
                                    prior.get("property_id") is not None
                                    and str(tx.get("tx_type") or "").strip().lower() in {"property_expense", "rent"}
                                ):
                                    tx["property_id"] = prior["property_id"]

                if tx_ids_to_remove:
                    rem_list = sorted(tx_ids_to_remove)
                    ids_to_delete: list[int] = []
                    for idx in range(0, len(rem_list), 200):
                        chunk = rem_list[idx : idx + 200]
                        tx_placeholders = ",".join("?" for _ in chunk)
                        matched_rows = conn.execute(
                            f"""
                            SELECT id FROM transactions
                            WHERE account_id IN (SELECT id FROM accounts WHERE institution_id = ?)
                              AND external_tx_id IN ({tx_placeholders})
                            """,  # noqa: S608
                            [inst_id, *chunk],
                        ).fetchall()
                        ids_to_delete.extend(int(r["id"]) for r in matched_rows)
                    if ids_to_delete:
                        unique_delete_ids = sorted(set(ids_to_delete))
                        for idx in range(0, len(unique_delete_ids), 200):
                            id_chunk = unique_delete_ids[idx : idx + 200]
                            id_ph = ",".join("?" for _ in id_chunk)
                            # Un-pair any surviving counterpart leg before deletion so ON DELETE SET NULL
                            # never leaves an orphaned `is_internal_transfer = 1` row excluded from spend totals.
                            conn.execute(
                                f"""
                                UPDATE transactions
                                SET is_internal_transfer = 0,
                                    transfer_pair_tx_id = NULL
                                WHERE transfer_pair_tx_id IN ({id_ph})
                                """,  # noqa: S608
                                id_chunk,
                            )
                            conn.execute(
                                f"DELETE FROM transactions WHERE id IN ({id_ph})",  # noqa: S608
                                id_chunk,
                            )

                for tx in txs_to_persist:
                    repo.upsert_transaction(tx, conn=conn)

                cfg_dirty = False
                if cursor_updated and final_cursor:
                    latest_cfg["transactions_cursor"] = final_cursor
                    cfg_dirty = True
                if investments_holdings_succeeded:
                    if pending_reconcile_by_acct:
                        latest_cfg["pending_residual_cash_reconcile"] = pending_reconcile_by_acct
                        cfg_dirty = True
                    elif "pending_residual_cash_reconcile" in latest_cfg:
                        latest_cfg.pop("pending_residual_cash_reconcile", None)
                        cfg_dirty = True
                if cfg_dirty:
                    conn.execute(
                        "UPDATE institutions SET config_json = ? WHERE id = ?",
                        (json.dumps(latest_cfg), inst_id),
                    )

            sync_res = SyncResult(
                institution_id=inst_id,
                status="ok",
                accounts_updated=len(accounts_to_persist),
                holdings_updated=len(holdings_to_persist),
                transactions_added=len(txs_to_persist),
                warnings=warnings,
                synced_at=utc_now_iso(),
            )
            if residual_cash_unpriced_accts:
                sync_res._residual_cash_unpriced_accounts = sorted(set(residual_cash_unpriced_accts))
            return sync_res
        except Exception as exc:  # noqa: BLE001
            err = _scrub_plaid_error(
                f"Plaid sync failed: {type(exc).__name__}: {exc}",
                secrets_to_scrub=scrub_list,
            )
            return SyncResult(institution_id=inst_id, status="error", error=err, warnings=warnings)
