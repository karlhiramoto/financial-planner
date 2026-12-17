"""Strictly Read-Only European PSD2 / XS2A Connector via Enable Banking (AIS-only).

- Authentication: RS256 JWT (`kid`, `iss="enablebanking.com"`, `aud="api.enablebanking.com"`)
  signed with the user's RSA private key stored in OS Keyring (`<inst_id>:private_key_pem`).
- Scope: Strictly Account Information Services (AIS) via HTTP `GET` on `/sessions/{session_id}`,
  `/accounts/{uid}/balances`, and `/accounts/{uid}/transactions`. ZERO Payment Initiation (PIS)
  or `/payments` code exists anywhere in this module.
- Consent Lifecycle: Tracks PSD2 180-day `valid_until` -> `consent_expires_at`, warns when
  < 14 days remain, and returns `status="needs_consent"` when expired or rejected (HTTP 401/403).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets as py_secrets
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import parse_qs, quote, urlparse

import httpx
import jwt

from ..db.repository import LedgerRepository, normalize_iso_utc, parse_iso_utc, utc_now_iso
from ..secrets import SecretStore
from ..util.numbers import safe_float as _safe_float
from ..util.text import CONTROL_CHAR_RE
from .base import HealthStatus, SyncResult, redact_secrets, validate_secure_endpoint_url
from .statement_parsers.broker_csv_ofx import mask_account_identifier

DEFAULT_ENABLE_BANKING_API_BASE = "https://api.enablebanking.com"
ENABLE_BANKING_ALLOWED_HOSTS: tuple[str, ...] = ("api.enablebanking.com",)
SHARED_ENABLE_BANKING_SECRET_ID = "enable_banking"  # noqa: S105
MAX_PSD2_CONSENT_DAYS = 180
CONSENT_EXPIRY_WARNING_DAYS = 14
MAX_PAGINATION_PAGES = 20
MAX_EXTENDED_PAGINATION_PAGES = 100
DEFAULT_LOOKBACK_DAYS = 90
MAX_LOOKBACK_DAYS = 730
INCREMENTAL_OVERLAP_DAYS = 14
EB_BACKFILLED_ACCOUNTS_KEY = "eb_backfilled_accounts"
EB_MAX_SUPPORTED_LOOKBACK_KEY = "eb_max_supported_lookback_days"
_EB_EXPLICIT_PERIOD_CODES = (
    "wrong_transactions_period",
    "transactions_period",
)
_EB_BROAD_PERIOD_TOKENS = (
    "invalid_date",
    "date_from",
    "date_range",
    "date_to",
    "90 days",
    "90-day",
    "period",
    "history",
)

BALANCE_PRIORITY_STANDARD = ("CLBD", "ITBD", "XPCD", "CLAV", "ITAV", "PRCD", "INFO", "OPBD")
BALANCE_PRIORITY_CREDIT_CARD = ("CLBD", "ITBD", "XPCD", "PRCD", "INFO", "OPBD")
AVAILABLE_BALANCE_TYPES = frozenset({"ITAV", "CLAV", "FWAV"})
LONG_DIGIT_OR_IBAN_RE = re.compile(
    r"\b(?:[A-Za-z]{2}\d{2}[A-Za-z0-9]{10,30}|(?!(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\b)\d{6,})\b"
)
APP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{3,128}\Z")
EBIH_PREFIX = "ebih:"


class EnableBankingAuthError(ValueError):
    """Raised when Enable Banking rejects JWT/application credentials (HTTP 401/403)."""

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class EnableBankingSessionExchangeError(ValueError):
    """Raised when POST /sessions fails, carrying whether the failure is transient/retryable."""

    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


def validate_enable_banking_api_base(url: str | None) -> str:
    """Validate Enable Banking API base URL, pinning host to api.enablebanking.com.

    Localhost is allowed ONLY when `FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE=1` is explicitly set
    for local development or integration testing.
    """
    raw = str(url or DEFAULT_ENABLE_BANKING_API_BASE).strip() or DEFAULT_ENABLE_BANKING_API_BASE
    allow_local = os.environ.get("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", "").strip() == "1"
    allowed_hosts = (
        ENABLE_BANKING_ALLOWED_HOSTS + ("127.0.0.1", "localhost", "::1")
        if allow_local
        else ENABLE_BANKING_ALLOWED_HOSTS
    )
    return validate_secure_endpoint_url(
        raw,
        allow_localhost=allow_local,
        allowed_host_suffixes=allowed_hosts,
    ).rstrip("/")


def validate_enable_banking_app_id(raw: str) -> str:
    """Validate Enable Banking application_id (catches accidental parentheses/whitespace)."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise ValueError("Enable Banking application_id is required.")
    if APP_ID_RE.fullmatch(cleaned) is None:
        raise ValueError(
            "Invalid Enable Banking application_id: contains unexpected characters "
            "(check for stray parentheses or whitespace)."
        )
    return cleaned


def validate_enable_banking_aspsp_name(raw: str) -> str:
    """Validate an Enable Banking ASPSP/bank name (non-empty, <= 120 chars, no control characters)."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise ValueError("aspsp_name must be a non-empty bank/ASPSP name.")
    if len(cleaned) > 120:
        raise ValueError("aspsp_name must be <= 120 characters.")
    if CONTROL_CHAR_RE.search(cleaned):
        raise ValueError("aspsp_name cannot contain control characters.")
    return cleaned


def resolve_enable_banking_credentials(
    secrets: SecretStore,
    inst_id: str,
    cfg: dict[str, Any],
) -> tuple[str, str | None, str]:
    """Resolve (app_id, private_key_pem, session_id) with shared `enable_banking` app fallback.

    - `private_key_pem`: per-institution `<inst_id>:private_key_pem` first, else shared `enable_banking:private_key_pem`.
    - `app_id`: `config.application_id` / `config.app_id`, else `<inst_id>:app_id`, else shared `enable_banking:app_id`.
    - `session_id`: per-institution `<inst_id>:session_id` (keyring preferred) first, else legacy `config.session_id`.
    """
    is_shared = inst_id == SHARED_ENABLE_BANKING_SECRET_ID
    private_key_pem = secrets.get_secret(inst_id, "private_key_pem")
    if not private_key_pem and not is_shared:
        private_key_pem = secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "private_key_pem")

    raw_app_id = (
        cfg.get("application_id")
        or cfg.get("app_id")
        or secrets.get_secret(inst_id, "app_id")
        or ("" if is_shared else (secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "app_id") or ""))
    )
    app_id = str(raw_app_id or "").strip()

    raw_session_id = secrets.get_secret(inst_id, "session_id") or cfg.get("session_id") or ""
    session_id = str(raw_session_id).strip()
    return app_id, private_key_pem, session_id


def has_shared_enable_banking_credentials(secrets: SecretStore) -> dict[str, bool]:
    """Report boolean presence of shared `enable_banking` app credentials (never returns secrets)."""
    has_key = secrets.has_secret(SHARED_ENABLE_BANKING_SECRET_ID, "private_key_pem")
    has_app = secrets.has_secret(SHARED_ENABLE_BANKING_SECRET_ID, "app_id")
    return {
        "has_private_key": has_key,
        "has_app_id": has_app,
        "ready": has_key and has_app,
    }


def _mask_text_account_numbers(text: str) -> str:
    """Replace embedded IBANs or 6+ digit account/card numbers with masked last-4 tails."""
    def _repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        return f"****{tok[-4:]}"

    return LONG_DIGIT_OR_IBAN_RE.sub(_repl, text).strip()


def build_ais_authorization_payload(
    aspsp_name: str,
    aspsp_country: str,
    redirect_url: str,
    *,
    valid_days: int = MAX_PSD2_CONSENT_DAYS,
    max_validity_seconds: int | None = None,
    state: str | None = None,
    psu_type: str = "personal",
) -> dict[str, Any]:
    """Build a strictly AIS-only Enable Banking `/auth` consent request payload (capped at 180 days)."""
    name = validate_enable_banking_aspsp_name(aspsp_name)
    country = str(aspsp_country or "").strip().upper()
    if len(country) != 2 or not country.isalpha():
        raise ValueError("aspsp_country must be a 2-letter ISO-3166 country code (e.g. 'ES', 'DE').")
    if isinstance(valid_days, bool) or not isinstance(valid_days, int) or valid_days <= 0:
        raise ValueError("valid_days must be a positive integer.")
    clean_psu_type = str(psu_type or "personal").strip().lower()
    if clean_psu_type not in {"personal", "business"}:
        raise ValueError("psu_type must be 'personal' or 'business'.")

    validated_redirect = validate_secure_endpoint_url(redirect_url, allow_localhost=True)
    capped_days = min(valid_days, MAX_PSD2_CONSENT_DAYS)
    requested_seconds = capped_days * 86400
    if max_validity_seconds is not None and max_validity_seconds > 0:
        # Leave a 5-minute clock-skew margin below bank-declared maximum_consent_validity
        # without ever exceeding max_validity_seconds even for short-lived caps (< 1h).
        cap_sec = int(max_validity_seconds)
        safe_max = max(60, cap_sec - 300) if cap_sec > 300 else cap_sec
        effective_seconds = min(requested_seconds, safe_max)
    else:
        effective_seconds = requested_seconds
    valid_until = (datetime.now(timezone.utc) + timedelta(seconds=effective_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "access": {
            "balances": True,
            "transactions": True,
            "valid_until": valid_until,
        },
        "aspsp": {
            "name": name,
            "country": country,
        },
        "state": state or py_secrets.token_urlsafe(16),
        "redirect_url": validated_redirect,
        "psu_type": clean_psu_type,
    }


def build_enable_banking_jwt(
    application_id: str,
    private_key_pem: str,
    *,
    now_ts: int | None = None,
    ttl_seconds: int = 3600,
) -> str:
    """Create a short-lived RS256 JWT for Enable Banking AIS REST API authentication."""
    app_id = validate_enable_banking_app_id(application_id)
    if not private_key_pem or not private_key_pem.strip():
        raise ValueError("Enable Banking RSA private_key_pem is required.")

    iat = int(now_ts if now_ts is not None else time.time())
    bounded_ttl = min(max(60, int(ttl_seconds)), 3600)
    payload = {
        "iss": "enablebanking.com",
        "aud": "api.enablebanking.com",
        "iat": iat,
        "exp": iat + bounded_ttl,
    }
    token = jwt.encode(
        payload,
        private_key_pem,
        algorithm="RS256",
        headers={"kid": app_id},
    )
    return token.decode("utf-8") if isinstance(token, bytes) else str(token)


def parse_enable_banking_callback(callback_url_or_query: str) -> tuple[str, str]:
    """Extract required (code, state) from a pasted redirect callback URL or query string.

    Always requires `state` alongside `code` so server-side CSRF verification can never be bypassed
    by pasting a bare authorization code.
    """
    cleaned = str(callback_url_or_query or "").strip()
    if not cleaned:
        raise ValueError("Paste the full redirect callback URL (including ?code=...&state=...) from your browser.")

    is_url_like = ("://" in cleaned) or ("?" in cleaned) or ("code=" in cleaned) or ("error=" in cleaned)
    if not is_url_like:
        raise ValueError(
            "Paste the full redirect callback URL (with both 'code' and 'state' parameters) "
            "rather than a bare code so CSRF state can be verified."
        )

    query = urlparse(cleaned).query if "://" in cleaned else cleaned.lstrip("?")
    params = parse_qs(query, keep_blank_values=False)
    err_vals = params.get("error")
    if err_vals:
        err_code = str(err_vals[0]).strip()[:64]
        err_desc = str((params.get("error_description") or [""])[0]).strip()[:200]
        detail = f"{err_code}: {err_desc}" if err_desc else err_code
        raise ValueError(redact_secrets(f"Bank authorization failed ({detail})."))

    code_vals = params.get("code")
    code = str(code_vals[0]).strip() if code_vals else ""
    if not code:
        raise ValueError("Callback URL is missing the 'code' query parameter.")
    state_vals = params.get("state")
    state = str(state_vals[0]).strip() if state_vals else ""
    if not state:
        raise ValueError(
            "Callback URL is missing the 'state' parameter. Paste the complete redirect URL from your browser."
        )
    if len(code) > 2048 or any(ch.isspace() for ch in code):
        raise ValueError("Invalid authorization code format in callback URL.")
    if len(state) > 512 or any(ch.isspace() for ch in state):
        raise ValueError("Invalid 'state' parameter format in callback URL.")
    return code, state


async def list_enable_banking_aspsps(
    application_id: str,
    private_key_pem: str,
    country: str = "ES",
    *,
    api_base_url: str = DEFAULT_ENABLE_BANKING_API_BASE,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Fetch available AIS banks (ASPSPs) for an ISO-2 country via strictly read-only GET /aspsps."""
    cc = str(country or "").strip().upper()
    if len(cc) != 2 or not cc.isalpha():
        raise ValueError("country must be a 2-letter ISO-3166 country code (e.g. 'ES', 'DE').")
    api_base = validate_enable_banking_api_base(api_base_url)
    token = build_enable_banking_jwt(application_id, private_key_pem)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    try:
        async with httpx.AsyncClient(timeout=20.0, transport=http_transport) as client:
            resp = await client.get(f"{api_base}/aspsps", headers=headers, params={"country": cc})
            resp.raise_for_status()
            body = resp.json()
    except httpx.HTTPStatusError as exc:
        msg = redact_secrets(
            f"Enable Banking /aspsps returned HTTP {exc.response.status_code}: {exc.response.text[:200]}"
        )
        if exc.response.status_code in {401, 403}:
            raise EnableBankingAuthError(msg, status_code=exc.response.status_code) from exc
        raise ValueError(msg) from exc
    except Exception as exc:  # noqa: BLE001
        raise ValueError(redact_secrets(f"Could not fetch Enable Banking ASPSPs: {type(exc).__name__}: {exc}")) from exc

    raw_items = body.get("aspsps") if isinstance(body, dict) else (body if isinstance(body, list) else [])
    normalized: list[dict[str, Any]] = []
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        raw_max = item.get("maximum_consent_validity")
        max_sec = (
            int(raw_max)
            if isinstance(raw_max, (int, float))
            and not isinstance(raw_max, bool)
            and math.isfinite(raw_max)
            and raw_max > 0
            else None
        )
        max_days = (min(MAX_PSD2_CONSENT_DAYS, max_sec // 86400) if max_sec >= 86400 else 0) if max_sec is not None else None
        raw_psu = item.get("psu_types")
        psu_types = [str(p).strip().lower() for p in raw_psu if str(p).strip()] if isinstance(raw_psu, list) else ["personal"]
        normalized.append(
            {
                "name": name,
                "country": str(item.get("country") or cc).upper(),
                "maximum_consent_validity_seconds": max_sec,
                "maximum_consent_validity_days": max_days,
                "psu_types": psu_types or ["personal"],
                "beta": bool(item.get("beta", False)),
            }
        )
    normalized.sort(key=lambda x: x["name"].lower())
    return normalized


async def start_enable_banking_ais_auth(
    application_id: str,
    private_key_pem: str,
    aspsp_name: str,
    aspsp_country: str,
    redirect_url: str,
    *,
    valid_days: int = MAX_PSD2_CONSENT_DAYS,
    psu_type: str = "personal",
    state: str | None = None,
    api_base_url: str = DEFAULT_ENABLE_BANKING_API_BASE,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Initiate a strictly read-only AIS bank authorization via Enable Banking POST /auth."""
    api_base = validate_enable_banking_api_base(api_base_url)
    token = build_enable_banking_jwt(application_id, private_key_pem)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    canonical_name = validate_enable_banking_aspsp_name(aspsp_name)
    country = str(aspsp_country or "").strip().upper()
    clean_psu_type = str(psu_type or "personal").strip().lower()
    max_validity_seconds: int | None = None
    max_consent_days: int | None = None

    # Best-effort catalog lookup to normalize bank name casing, validate psu_type, and honor max consent cap.
    if len(country) == 2 and country.isalpha():
        try:
            aspsps = await list_enable_banking_aspsps(
                application_id,
                private_key_pem,
                country=country,
                api_base_url=api_base,
                http_transport=http_transport,
            )
            match = next((a for a in aspsps if a["name"].lower() == canonical_name.lower()), None)
            if match:
                canonical_name = match["name"]
                max_validity_seconds = match["maximum_consent_validity_seconds"]
                max_consent_days = match["maximum_consent_validity_days"]
                supported_psu = match.get("psu_types") or []
                if supported_psu and clean_psu_type not in supported_psu:
                    raise ValueError(
                        f"Bank '{canonical_name}' ({country}) supports psu_type {supported_psu}, not '{clean_psu_type}'."
                    )
        except EnableBankingAuthError:
            raise
        except ValueError as exc:
            if "supports psu_type" in str(exc):
                raise

    payload = build_ais_authorization_payload(
        canonical_name,
        country,
        redirect_url,
        valid_days=valid_days,
        max_validity_seconds=max_validity_seconds,
        state=state,
        psu_type=psu_type,
    )

    try:
        async with httpx.AsyncClient(timeout=20.0, transport=http_transport) as client:
            resp = await client.post(f"{api_base}/auth", headers=headers, json=payload)
            resp.raise_for_status()
            body = resp.json()
    except httpx.HTTPStatusError as exc:
        raise ValueError(
            redact_secrets(f"Enable Banking /auth returned HTTP {exc.response.status_code}: {exc.response.text[:250]}")
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise ValueError(redact_secrets(f"Enable Banking /auth failed: {type(exc).__name__}: {exc}")) from exc

    raw_url = str((body.get("url") or body.get("redirect_url") or "") if isinstance(body, dict) else "").strip()
    if not raw_url:
        raise ValueError("Enable Banking /auth response did not include an authorization URL.")
    auth_url = validate_secure_endpoint_url(raw_url, allow_localhost=False)

    valid_until = payload["access"]["valid_until"]
    eff_dt = parse_iso_utc(valid_until)
    eff_days = max(1, (eff_dt - datetime.now(timezone.utc)).days + 1) if eff_dt else min(valid_days, MAX_PSD2_CONSENT_DAYS)
    return {
        "auth_url": auth_url,
        "state": payload["state"],
        "aspsp_name": payload["aspsp"]["name"],
        "aspsp_country": payload["aspsp"]["country"],
        "valid_until": valid_until,
        "effective_valid_days": min(eff_days, MAX_PSD2_CONSENT_DAYS),
        "max_consent_days": max_consent_days,
    }


async def exchange_enable_banking_session(
    application_id: str,
    private_key_pem: str,
    code: str,
    *,
    api_base_url: str = DEFAULT_ENABLE_BANKING_API_BASE,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Exchange an AIS callback authorization code for a read-only Enable Banking session_id."""
    clean_code = str(code or "").strip()
    if not clean_code:
        raise ValueError("Authorization code is required.")
    api_base = validate_enable_banking_api_base(api_base_url)
    token = build_enable_banking_jwt(application_id, private_key_pem)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=20.0, transport=http_transport) as client:
            resp = await client.post(f"{api_base}/sessions", headers=headers, json={"code": clean_code})
            resp.raise_for_status()
            body = resp.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        retryable = status == 429 or status >= 500
        raise EnableBankingSessionExchangeError(
            redact_secrets(
                f"Enable Banking /sessions returned HTTP {status}: {exc.response.text[:250]}"
            ) or f"Enable Banking /sessions returned HTTP {status}",
            retryable=retryable,
            status_code=status,
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise EnableBankingSessionExchangeError(
            redact_secrets(f"Enable Banking /sessions failed: {type(exc).__name__}: {exc}")
            or "Enable Banking /sessions failed",
            retryable=True,
        ) from exc

    if not isinstance(body, dict):
        raise ValueError("Enable Banking /sessions returned an unexpected response payload.")
    session_id = str(body.get("session_id") or "").strip()
    if not session_id:
        raise ValueError("Enable Banking /sessions response did not contain a session_id.")

    raw_valid_until = (
        (body.get("access") or {}).get("valid_until")
        if isinstance(body.get("access"), dict)
        else None
    ) or body.get("valid_until")
    valid_until = normalize_iso_utc(str(raw_valid_until)) if raw_valid_until else None

    accounts_summary: list[dict[str, str]] = []
    for raw_acct in body.get("accounts") or []:
        if isinstance(raw_acct, str):
            uid_s = raw_acct.strip()
            if uid_s:
                accounts_summary.append({"masked_id": mask_account_identifier(uid_s, prefix="acct") or "acct_****", "currency": "EUR", "account_type": "checking"})
            continue
        if not isinstance(raw_acct, dict):
            continue
        uid = str(raw_acct.get("uid") or raw_acct.get("id") or "").strip()
        raw_acct_id_obj = raw_acct.get("account_id")
        acct_id_obj: dict[str, Any] = raw_acct_id_obj if isinstance(raw_acct_id_obj, dict) else {}
        raw_other_obj = acct_id_obj.get("other")
        other_obj: dict[str, Any] = raw_other_obj if isinstance(raw_other_obj, dict) else {}
        raw_ident = str(
            acct_id_obj.get("iban")
            or other_obj.get("identification")
            or raw_acct.get("iban")
            or uid
        )
        masked_id = mask_account_identifier(raw_ident, prefix="acct") or "acct_****"
        acct_type, _ = _classify_eb_account(raw_acct)
        ccy = str(raw_acct.get("currency") or "EUR").upper()
        accounts_summary.append({"masked_id": masked_id, "currency": ccy, "account_type": acct_type})

    return {
        "session_id": session_id,
        "valid_until": str(valid_until) if valid_until else None,
        "accounts_count": len(accounts_summary),
        "accounts_summary": accounts_summary,
    }


def _classify_eb_account(raw_acct: dict[str, Any]) -> tuple[str, str]:
    cat = str(raw_acct.get("cash_account_type") or raw_acct.get("usage") or "").upper()
    name_u = str(raw_acct.get("name") or raw_acct.get("product") or "").upper()
    if cat in {"CARD", "CCRD"} or "CREDIT CARD" in name_u or "TARJETA" in name_u:
        return "credit_card", "debt"
    if cat in {"SVGS", "SAVINGS"} or "SAVING" in name_u or "AHORRO" in name_u:
        return "savings", "cash"
    return "checking", "cash"


def _extract_eb_balance(
    balances_payload: dict[str, Any],
    account_type: str,
) -> tuple[float | None, str | None, str | None, str | None, str | None]:
    """Select the safest balance for an account, returning (value, currency, as_of, balance_type, warning).

    - Never uses available-limit balance types (`ITAV`/`CLAV`/`FWAV`) for `credit_card` accounts,
      which represent remaining credit limit rather than debt owed.
    - Returns `value=None` (preserving the prior stored balance) when the bank returns no usable balance.
    """
    balances = balances_payload.get("balances") if isinstance(balances_payload, dict) else None
    if not isinstance(balances, list) or not balances:
        return None, None, None, None, "Bank returned no balances; preserved previous stored balance."

    by_type: dict[str, dict[str, Any]] = {}
    first_non_av: dict[str, Any] | None = None
    first_any: dict[str, Any] | None = None
    for b in balances:
        if isinstance(b, dict):
            if first_any is None:
                first_any = b
            btype = str(b.get("balance_type") or "").upper()
            by_type.setdefault(btype, b)
            if first_non_av is None and btype not in AVAILABLE_BALANCE_TYPES:
                first_non_av = b

    if account_type == "credit_card":
        chosen = next((by_type[bt] for bt in BALANCE_PRIORITY_CREDIT_CARD if bt in by_type), first_non_av)
        if chosen is None:
            fallback_ccy = str(((first_any or {}).get("balance_amount") or {}).get("currency") or "").upper() or None
            return (
                None,
                fallback_ccy,
                None,
                None,
                "Credit card returned only available-limit balances (ITAV/CLAV/FWAV); preserved previous stored balance.",
            )
    else:
        chosen = next((by_type[bt] for bt in BALANCE_PRIORITY_STANDARD if bt in by_type), first_any)
        if chosen is None:
            return None, None, None, None, "Bank returned no valid balance entries; preserved previous stored balance."

    chosen_type = str(chosen.get("balance_type") or "").upper() or None
    bal_amt = chosen.get("balance_amount") or {}
    raw_val_str = bal_amt.get("amount")
    raw_val = _safe_float(raw_val_str, float("nan"))
    if not math.isfinite(raw_val):
        return None, None, None, chosen_type, "Bank returned non-finite balance amount; preserved previous stored balance."
    ccy = str(bal_amt.get("currency") or "").upper() or None
    cdi = str(chosen.get("credit_debit_indicator") or "").upper()
    as_of = str(chosen.get("reference_date") or chosen.get("last_change_date_time") or utc_now_iso())[:10]

    if cdi == "DBIT":
        val = -abs(raw_val)
    elif cdi == "CRDT":
        val = abs(raw_val)
    elif account_type == "credit_card" and raw_val > 0.0:
        val = -abs(raw_val)
    else:
        val = raw_val
    return val, ccy, as_of, chosen_type, None


def _normalize_eb_transaction(
    tx: dict[str, Any],
    *,
    account_id: str,
    account_currency: str,
    fx_usd_per_eur: float,
    fallback_counts: Counter[str] | None = None,
) -> dict[str, Any] | None:
    tx_amt = tx.get("transaction_amount") or {}
    raw_val = _safe_float(tx_amt.get("amount"), float("nan"))
    if not math.isfinite(raw_val):
        return None
    ccy = str(tx_amt.get("currency") or account_currency or "EUR").upper()
    cdi = str(tx.get("credit_debit_indicator") or "").upper()
    if cdi == "DBIT":
        amt_local = -abs(raw_val)
    elif cdi == "CRDT":
        amt_local = abs(raw_val)
    else:
        amt_local = raw_val

    raw_date = str(tx.get("booking_date") or tx.get("value_date") or "").strip()[:10]
    if not raw_date:
        return None
    try:
        date.fromisoformat(raw_date)
    except ValueError:
        return None
    booking_date = raw_date

    status_u = str(tx.get("status") or "").upper()
    is_pending = status_u in {"PDNG", "PENDING"}

    creditor = (tx.get("creditor") or {}).get("name") if isinstance(tx.get("creditor"), dict) else None
    debtor = (tx.get("debtor") or {}).get("name") if isinstance(tx.get("debtor"), dict) else None
    remit_raw = tx.get("remittance_information")
    if isinstance(remit_raw, list):
        description = " ".join(str(x).strip() for x in remit_raw if str(x).strip())
    else:
        description = str(remit_raw or "").strip()

    if amt_local < 0.0:
        merchant = str(creditor or debtor or description or "Card/Bank Outflow").strip()
    else:
        merchant = str(debtor or creditor or description or "Bank Inflow").strip()

    merchant = _mask_text_account_numbers(merchant)[:120]
    description = _mask_text_account_numbers(description or merchant)[:240]

    tx_type = "pending" if is_pending else ("income" if amt_local > 0.0 else "spend")

    ext_id = str(tx.get("entry_reference") or tx.get("transaction_id") or "").strip()
    if not ext_id:
        digest = hashlib.sha256(
            f"{account_id}|{booking_date}|{amt_local:.2f}|{ccy}|{merchant}|{description}".encode("utf-8")
        ).hexdigest()[:24]
        base_ext_id = f"eb_{digest}"
        if fallback_counts is not None:
            fallback_counts[base_ext_id] += 1
            occ = fallback_counts[base_ext_id]
            ext_id = base_ext_id if occ == 1 else f"{base_ext_id}_{occ}"
        else:
            ext_id = base_ext_id

    amt_usd = amt_local if ccy == "USD" else (amt_local * fx_usd_per_eur if ccy == "EUR" else None)
    amt_eur = amt_local if ccy == "EUR" else ((amt_usd / fx_usd_per_eur) if (amt_usd is not None and fx_usd_per_eur > 0) else None)

    return {
        "account_id": account_id,
        "external_tx_id": ext_id,
        "booking_date": booking_date,
        "amount_local": round(amt_local, 2),
        "currency": ccy,
        "amount_usd": round(amt_usd, 2) if amt_usd is not None else None,
        "amount_eur": round(amt_eur, 2) if amt_eur is not None else None,
        "merchant": merchant,
        "description": description,
        "category": "Uncategorized",
        "tx_type": tx_type,
        "source": "enable_banking",
    }


def _strip_ccy_suffix_from_name(name: str, ccy: str) -> str:
    return re.sub(rf"\s*\({re.escape(ccy)}(?:\s*·\s*[0-9a-f]+|\s*#\d+)?\)\s*$", "", name, flags=re.IGNORECASE).strip()


def _format_eb_account_name(
    item: dict[str, Any],
    *,
    include_ccy: bool,
    hash_tag: str | None = None,
    dup_idx: int | None = None,
) -> str:
    ccy = str(item["acct_ccy"])
    safe_name = str(item["safe_name"])
    if dup_idx is not None:
        return f"{safe_name} ({ccy} #{dup_idx})"
    if hash_tag is not None:
        return f"{safe_name} ({ccy} · {hash_tag})"
    if include_ccy:
        has_ccy_word = bool(re.search(rf"\b{re.escape(ccy)}\b", safe_name, re.IGNORECASE))
        return safe_name if has_ccy_word else f"{safe_name} ({ccy})"
    return safe_name


def _extract_eb_persistent_tag(external_id: str | None) -> str | None:
    raw = str(external_id or "").strip()
    if not raw.startswith(EBIH_PREFIX):
        return None
    parts = raw.split(":", 2)
    if len(parts) >= 2 and parts[1]:
        return f"{EBIH_PREFIX}{parts[1]}"
    return None


def _extract_slug_from_external_id(external_id: str | None) -> str:
    raw = str(external_id or "").strip()
    if raw.startswith(EBIH_PREFIX):
        parts = raw.split(":", 2)
        return parts[2] if len(parts) == 3 else ""
    return raw


def _assign_stable_eb_slugs(
    inst_id: str,
    prepared_accounts: list[dict[str, Any]],
    existing_accts_by_id: dict[str, dict[str, Any]],
    warnings: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Assign stable local slugs per account independently of which sibling accounts appear in this sync.

    Priority per `masked_slug` group:
    0. Exact persistent `identification_hash` tag stored in `accounts.external_id` (`ebih:<hash24>:<slug>`)
       with matching currency — survives bank renames, identical pocket names, and 180-day UID rotation.
    1. Existing hashed ID `{slug}_{ccy}_{stable_hash8}` (or `_k` duplicate) in DB with matching currency.
    2. Existing bare ID `{slug}` in DB ONLY when its stored currency matches (prevents a remaining USD
       pocket from overwriting an existing bare EUR account when EUR disappears).
    3. Existing currency-suffixed ID `{slug}_{ccy}` in DB with matching currency (prevents renaming an
       existing `_usd` account when a second USD pocket opens).
    4. Brand-new accounts: claim bare `{slug}` only if never used in DB; else `{slug}_{ccy}` if unused
       and unique in this currency; else `{slug}_{ccy}_{stable_hash8}` (never colliding with reserved slugs).
    """
    grouped_by_slug: dict[str, list[dict[str, Any]]] = {}
    for item in prepared_accounts:
        grouped_by_slug.setdefault(item["masked_slug"], []).append(item)

    prefix = f"{inst_id}:"
    reserved_slugs: set[str] = set()
    existing_by_ih: dict[str, tuple[str, dict[str, Any]]] = {}
    for acct_id, acct_row in existing_accts_by_id.items():
        row_slug = acct_id[len(prefix):] if acct_id.startswith(prefix) else _extract_slug_from_external_id(acct_row.get("external_id"))
        if row_slug:
            reserved_slugs.add(row_slug)
        ext_slug = _extract_slug_from_external_id(acct_row.get("external_id"))
        if ext_slug:
            reserved_slugs.add(ext_slug)
        ih_tag = _extract_eb_persistent_tag(acct_row.get("external_id"))
        if ih_tag and row_slug and ih_tag not in existing_by_ih:
            existing_by_ih[ih_tag] = (row_slug, acct_row)

    resolved_accounts: list[dict[str, Any]] = []
    for masked_slug, group in grouped_by_slug.items():
        ordered = sorted(
            group,
            key=lambda g: (0 if g["acct_ccy"] == "EUR" else 1, g["acct_ccy"], g["stable_hash8"]),
        )
        assigned: dict[int, tuple[str, str]] = {}
        used_slugs: set[str] = set()

        # Pass 0: Reclaim exact stored persistent `ebih:<hash24>` match (immune to renames & identical names!)
        for idx, item in enumerate(ordered):
            ih_tag = item.get("ih_tag")
            if not ih_tag or ih_tag not in existing_by_ih:
                continue
            matched_slug, matched_row = existing_by_ih[ih_tag]
            ccy = str(item["acct_ccy"])
            if matched_slug in used_slugs or str(matched_row.get("currency") or "").upper() != ccy:
                continue
            if matched_slug == masked_slug:
                cand_name = item["safe_name"]
            elif matched_slug == f"{masked_slug}_{ccy.lower()}":
                cand_name = _format_eb_account_name(item, include_ccy=True)
            else:
                cand_name = _format_eb_account_name(item, include_ccy=True, hash_tag=item["stable_hash8"][:4])
            assigned[idx] = (matched_slug, cand_name)
            used_slugs.add(matched_slug)
            reserved_slugs.add(matched_slug)

        # Pass 1: Reclaim exact existing hashed IDs (ONLY for legacy rows without a stored `ebih:` tag —
        # rows with a stored `ebih:` tag are owned exclusively by their Pass 0 persistent identity!)
        for idx, item in enumerate(ordered):
            if idx in assigned:
                continue
            ccy = str(item["acct_ccy"])
            base_hashed = f"{masked_slug}_{ccy.lower()}_{item['stable_hash8']}"
            candidates = [base_hashed] + [f"{base_hashed}_{k}" for k in range(2, len(ordered) + 2)]
            for cand_idx, cand_slug in enumerate(candidates):
                if cand_slug in used_slugs:
                    continue
                existing_row = existing_accts_by_id.get(f"{inst_id}:{cand_slug}")
                if (
                    existing_row is not None
                    and _extract_eb_persistent_tag(existing_row.get("external_id")) is None
                    and str(existing_row.get("currency") or "").upper() == ccy
                ):
                    cand_name = (
                        _format_eb_account_name(item, include_ccy=True, hash_tag=item["stable_hash8"][:4])
                        if cand_idx == 0
                        else _format_eb_account_name(item, include_ccy=True, dup_idx=cand_idx + 1)
                    )
                    assigned[idx] = (cand_slug, cand_name)
                    used_slugs.add(cand_slug)
                    reserved_slugs.add(cand_slug)
                    break

        # Pass 2: Reclaim existing bare `{masked_slug}` ONLY for legacy untagged rows whose currency matches
        existing_bare = existing_accts_by_id.get(f"{inst_id}:{masked_slug}")
        if (
            existing_bare is not None
            and masked_slug not in used_slugs
            and _extract_eb_persistent_tag(existing_bare.get("external_id")) is None
        ):
            bare_ccy = str(existing_bare.get("currency") or "").upper()
            bare_name_base = _strip_ccy_suffix_from_name(str(existing_bare.get("name") or ""), bare_ccy).lower()
            matching = [i for i, it in enumerate(ordered) if i not in assigned and it["acct_ccy"] == bare_ccy]
            if matching:
                name_matches = [i for i in matching if ordered[i]["safe_name"].lower() == bare_name_base]
                best_idx = name_matches[0] if name_matches else matching[0]
                if len(matching) > 1 and len(name_matches) != 1 and warnings is not None:
                    warnings.append(
                        f"Matched legacy {bare_ccy} account '{masked_slug}' heuristically across multiple same-currency pockets."
                    )
                assigned[best_idx] = (masked_slug, ordered[best_idx]["safe_name"])
                used_slugs.add(masked_slug)
                reserved_slugs.add(masked_slug)

        # Pass 3: Reclaim existing `{masked_slug}_{ccy}` ONLY for legacy untagged rows whose currency matches
        unassigned_by_ccy: dict[str, list[int]] = {}
        for idx, item in enumerate(ordered):
            if idx not in assigned:
                unassigned_by_ccy.setdefault(str(item["acct_ccy"]), []).append(idx)
        for ccy, idxs in unassigned_by_ccy.items():
            ccy_slug = f"{masked_slug}_{ccy.lower()}"
            if ccy_slug in used_slugs:
                continue
            existing_ccy = existing_accts_by_id.get(f"{inst_id}:{ccy_slug}")
            if (
                existing_ccy is not None
                and _extract_eb_persistent_tag(existing_ccy.get("external_id")) is None
                and str(existing_ccy.get("currency") or "").upper() == ccy
            ):
                ccy_name_base = _strip_ccy_suffix_from_name(str(existing_ccy.get("name") or ""), ccy).lower()
                name_matches = [i for i in idxs if ordered[i]["safe_name"].lower() == ccy_name_base]
                best_idx = name_matches[0] if name_matches else idxs[0]
                if len(idxs) > 1 and len(name_matches) != 1 and warnings is not None:
                    warnings.append(
                        f"Matched legacy {ccy} account '{ccy_slug}' heuristically across multiple same-currency pockets."
                    )
                assigned[best_idx] = (ccy_slug, _format_eb_account_name(ordered[best_idx], include_ccy=True))
                used_slugs.add(ccy_slug)
                reserved_slugs.add(ccy_slug)

        # Pass 4: Assign deterministic IDs for brand-new accounts without touching any existing slug
        remaining = [(idx, ordered[idx]) for idx in range(len(ordered)) if idx not in assigned]
        if remaining and masked_slug not in reserved_slugs:
            first_idx, first_item = remaining.pop(0)
            assigned[first_idx] = (masked_slug, first_item["safe_name"])
            used_slugs.add(masked_slug)
            reserved_slugs.add(masked_slug)

        rem_ccy_counts = Counter(str(item["acct_ccy"]) for _, item in remaining)
        assigned_ccys = {str(ordered[i]["acct_ccy"]) for i in assigned}
        for idx, item in remaining:
            ccy = str(item["acct_ccy"])
            ccy_slug = f"{masked_slug}_{ccy.lower()}"
            if ccy_slug not in reserved_slugs and rem_ccy_counts[ccy] == 1 and ccy not in assigned_ccys:
                candidate_slug = ccy_slug
                candidate_name = _format_eb_account_name(item, include_ccy=True)
            else:
                candidate_slug = f"{masked_slug}_{ccy.lower()}_{item['stable_hash8']}"
                candidate_name = _format_eb_account_name(item, include_ccy=True, hash_tag=item["stable_hash8"][:4])

            if candidate_slug in reserved_slugs:
                dup_idx = 2
                while f"{candidate_slug}_{dup_idx}" in reserved_slugs:
                    dup_idx += 1
                candidate_slug = f"{candidate_slug}_{dup_idx}"
                candidate_name = _format_eb_account_name(item, include_ccy=True, dup_idx=dup_idx)

            assigned[idx] = (candidate_slug, candidate_name)
            used_slugs.add(candidate_slug)
            reserved_slugs.add(candidate_slug)
            assigned_ccys.add(ccy)

        for idx, item in enumerate(ordered):
            final_slug, final_name = assigned[idx]
            resolved_accounts.append({**item, "final_slug": final_slug, "final_name": final_name})

    return resolved_accounts


def _effective_pagination_limit(lookback_days: int) -> int:
    """Scale pagination page cap for extended lookbacks (>90d), bounded by MAX_EXTENDED_PAGINATION_PAGES."""
    if lookback_days <= DEFAULT_LOOKBACK_DAYS:
        return MAX_PAGINATION_PAGES
    scaled = math.ceil(MAX_PAGINATION_PAGES * (lookback_days / DEFAULT_LOOKBACK_DAYS))
    return min(MAX_EXTENDED_PAGINATION_PAGES, max(MAX_PAGINATION_PAGES, scaled))


def _build_lookback_attempts(lookback_days: int) -> list[int]:
    """Return ordered lookback windows to attempt: requested window first, then shorter fallbacks on 400/422."""
    attempts = [lookback_days]
    if lookback_days > 365:
        attempts.append(365)
    if lookback_days > DEFAULT_LOOKBACK_DAYS:
        attempts.append(DEFAULT_LOOKBACK_DAYS)
    return attempts


def _classify_eb_tx_4xx_error(resp: httpx.Response) -> Literal["period", "strategy", "other"]:
    """Classify an HTTP 400/422 transactions response as a period/range error, strategy error, or other error."""
    body_l = (resp.text or "")[:1000].strip().lower()
    if any(tok in body_l for tok in _EB_EXPLICIT_PERIOD_CODES):
        return "period"
    if "strategy" in body_l:
        return "strategy"
    if any(tok in body_l for tok in _EB_BROAD_PERIOD_TOKENS):
        return "period"
    if resp.status_code == 422 and body_l in {"", "{}", "unprocessable entity"}:
        return "period"
    return "other"


def _parse_eb_account_days_map(raw: Any) -> dict[str, int]:
    """Parse a per-account `{account_id: days}` map safely (clamped to `1..MAX_LOOKBACK_DAYS`)."""
    parsed: dict[str, int] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            key_s = str(k or "").strip()
            if key_s and isinstance(v, int) and not isinstance(v, bool) and v >= 1:
                parsed[key_s] = min(v, MAX_LOOKBACK_DAYS)
    return parsed


def _parse_eb_backfill_state(cfg: dict[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
    """Extract persisted per-account backfilled lookback days and per-account remembered bank lookback caps."""
    backfilled = _parse_eb_account_days_map(cfg.get(EB_BACKFILLED_ACCOUNTS_KEY))
    max_caps = _parse_eb_account_days_map(cfg.get(EB_MAX_SUPPORTED_LOOKBACK_KEY))
    return backfilled, max_caps


def _compute_incremental_lookback_days(latest_booked_date: str | None, sync_today: date) -> int:
    """Compute a bounded incremental lookback window from the latest booked transaction date plus overlap."""
    if latest_booked_date:
        try:
            parsed = date.fromisoformat(str(latest_booked_date)[:10])
            gap_days = max(0, (sync_today - parsed).days)
            return min(DEFAULT_LOOKBACK_DAYS, max(INCREMENTAL_OVERLAP_DAYS, gap_days + INCREMENTAL_OVERLAP_DAYS))
        except ValueError:
            pass
    return DEFAULT_LOOKBACK_DAYS


class EnableBankingConnector:
    """Strictly read-only (AIS-only) Enable Banking PSD2 / XS2A Open Banking connector."""

    connector_type = "enable_banking"

    def __init__(
        self,
        secrets: SecretStore,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.secrets = secrets
        self._transport = http_transport

    @property
    def http_transport(self) -> httpx.AsyncBaseTransport | None:
        return self._transport

    def _resolve_credentials(self, inst_id: str, cfg: dict[str, Any]) -> tuple[str, str | None, str]:
        return resolve_enable_banking_credentials(self.secrets, inst_id, cfg)

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        inst_id = str(institution["id"])
        cfg = institution.get("config") or {}
        app_id, private_key_pem, session_id = self._resolve_credentials(inst_id, cfg)
        has_key = bool(private_key_pem)
        consent_exp = institution.get("consent_expires_at")
        exp_dt = parse_iso_utc(consent_exp)
        expired = exp_dt is not None and exp_dt <= datetime.now(timezone.utc)

        if not has_key or not app_id:
            msg = (
                "Store RSA 'private_key_pem' and 'app_id' in OS Keyring (under this slug or shared 'enable_banking')."
            )
        elif not session_id:
            msg = "Complete AIS SCA authorization to store 'session_id'."
        elif expired:
            msg = f"PSD2 AIS consent expired at {consent_exp}; re-authorize SCA consent."
        else:
            msg = "Enable Banking AIS connector ready (strictly read-only)."

        return HealthStatus(
            institution_id=inst_id,
            ok=bool(has_key and app_id and session_id and not expired),
            has_credentials=bool(has_key and app_id),
            message=msg,
            consent_expires_at=consent_exp,
        )

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        _ = force
        inst_id = str(institution["id"])
        cfg = institution.get("config") or {}
        app_id, private_key_pem, session_id = self._resolve_credentials(inst_id, cfg)

        if not private_key_pem or not app_id:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error=(
                    "Enable Banking credentials missing ('private_key_pem' and 'app_id' in OS Keyring "
                    "under this slug or shared 'enable_banking')."
                ),
            )
        if not session_id:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error="Enable Banking AIS 'session_id' missing; complete SCA bank authorization first.",
            )

        try:
            api_base = validate_enable_banking_api_base(cfg.get("api_base_url"))
            token = build_enable_banking_jwt(app_id, private_key_pem)
            raw_lb = cfg.get("tx_lookback_days")
            if isinstance(raw_lb, bool):
                raise ValueError(f"tx_lookback_days must be an integer between 1 and {MAX_LOOKBACK_DAYS}.")
            lookback_days = max(1, min(int(raw_lb if raw_lb is not None else DEFAULT_LOOKBACK_DAYS), MAX_LOOKBACK_DAYS))
        except Exception as exc:  # noqa: BLE001
            return SyncResult(
                institution_id=inst_id,
                status="error",
                error=redact_secrets(f"Enable Banking auth configuration error: {type(exc).__name__}: {exc}"),
            )

        sync_today = date.today()
        backfilled_accounts, remembered_max_by_acct = _parse_eb_backfill_state(cfg)
        newly_backfilled_accounts: dict[str, int] = {}
        discovered_max_by_acct: dict[str, int] = {}
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        warnings: list[str] = []
        accounts_to_persist: list[dict[str, Any]] = []
        txs_to_persist: list[dict[str, Any]] = []
        tx_fetch_ok_ids: list[str] = []

        fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
        safe_session = quote(session_id, safe="")

        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self._transport) as client:
                # 1. GET AIS session metadata & consent valid_until
                sess_resp = await client.get(f"{api_base}/sessions/{safe_session}", headers=headers)
                if sess_resp.status_code in {401, 403}:
                    return SyncResult(
                        institution_id=inst_id,
                        status="needs_consent",
                        error=f"Enable Banking rejected AIS session (HTTP {sess_resp.status_code}); re-authorize SCA consent.",
                    )
                sess_resp.raise_for_status()
                session_data = sess_resp.json()

                raw_valid_until = (
                    (session_data.get("access") or {}).get("valid_until")
                    if isinstance(session_data.get("access"), dict)
                    else None
                ) or session_data.get("valid_until")
                valid_until = normalize_iso_utc(str(raw_valid_until)) if raw_valid_until else None
                valid_dt = parse_iso_utc(valid_until)
                now_utc = datetime.now(timezone.utc)

                # Column-only update so mid-sync metadata persistence never clobbers last_sync_status/error
                if valid_until:
                    with repo.connect() as conn:
                        conn.execute(
                            "UPDATE institutions SET consent_expires_at = ? WHERE id = ?",
                            (valid_until, inst_id),
                        )

                if valid_dt is not None:
                    remaining = valid_dt - now_utc
                    if remaining <= timedelta(0):
                        return SyncResult(
                            institution_id=inst_id,
                            status="needs_consent",
                            error=f"Enable Banking PSD2 consent expired at {valid_until}; re-authorize SCA consent.",
                            warnings=[f"Consent expired at {valid_until}."],
                        )
                    if remaining < timedelta(days=CONSENT_EXPIRY_WARNING_DAYS):
                        days_left = max(0, remaining.days)
                        warnings.append(
                            f"PSD2 AIS consent expires in {days_left} day(s) ({valid_until}); renew SCA authorization soon."
                        )

                # 2. Pass 1: Normalize account list from BOTH real Enable Banking `GET /sessions/{id}` shape
                #    (`accounts`: list[str] of UIDs + `accounts_data`: list[{uid, identification_hash}] ->
                #    `GET /accounts/{uid}/details`) AND inline account dicts, fetching balances per account
                #    with per-account error isolation so a single HTTP 429/5xx does not abort other accounts.
                existing_accts_by_id = {
                    str(a["id"]): a
                    for a in repo.list_accounts(active_only=False)
                    if str(a.get("institution_id") or "") == inst_id
                }

                accounts_data_by_uid: dict[str, dict[str, Any]] = {}
                raw_accounts_data = session_data.get("accounts_data")
                if isinstance(raw_accounts_data, list):
                    for ad in raw_accounts_data:
                        if isinstance(ad, dict):
                            ad_uid = str(ad.get("uid") or ad.get("id") or "").strip()
                            if ad_uid:
                                accounts_data_by_uid[ad_uid] = ad

                account_entries: list[tuple[str, dict[str, Any] | None]] = []
                seen_uids: set[str] = set()
                for entry in session_data.get("accounts") or []:
                    if isinstance(entry, str):
                        u = entry.strip()
                        if u and u not in seen_uids:
                            seen_uids.add(u)
                            account_entries.append((u, None))
                    elif isinstance(entry, dict):
                        u = str(entry.get("uid") or entry.get("id") or "").strip()
                        if u and u not in seen_uids:
                            seen_uids.add(u)
                            account_entries.append((u, entry))
                for ad_uid in accounts_data_by_uid:
                    if ad_uid not in seen_uids:
                        seen_uids.add(ad_uid)
                        account_entries.append((ad_uid, None))

                if not account_entries:
                    warnings.append(
                        "Enable Banking session returned 0 accessible accounts; verify bank consent or re-authorize SCA."
                    )

                prepared_accounts: list[dict[str, Any]] = []
                had_account_failures = False
                failed_accounts_count = 0

                for uid, inline_acct in account_entries:
                    safe_uid = quote(uid, safe="")
                    ad_meta = accounts_data_by_uid.get(uid, {})
                    has_inline_metadata = isinstance(inline_acct, dict) and any(
                        inline_acct.get(k) for k in ("account_id", "iban", "currency", "name", "product", "cash_account_type")
                    )

                    try:
                        if has_inline_metadata and inline_acct is not None:
                            raw_acct: dict[str, Any] = {**ad_meta, **inline_acct}
                        else:
                            det_resp = await client.get(f"{api_base}/accounts/{safe_uid}/details", headers=headers)
                            if det_resp.status_code in {401, 403}:
                                return SyncResult(
                                    institution_id=inst_id,
                                    status="needs_consent",
                                    error=f"Enable Banking rejected account details request (HTTP {det_resp.status_code}); re-authorize SCA.",
                                )
                            det_resp.raise_for_status()
                            det_body = det_resp.json()
                            if not isinstance(det_body, dict):
                                det_body = {}
                            raw_acct = {**ad_meta, **(inline_acct or {}), **det_body}
                        # Always preserve persistent identification_hash from accounts_data if inline/details is null/empty
                        if not raw_acct.get("identification_hash") and ad_meta.get("identification_hash"):
                            raw_acct["identification_hash"] = ad_meta["identification_hash"]
                        if not raw_acct.get("identification_hashes") and ad_meta.get("identification_hashes"):
                            raw_acct["identification_hashes"] = ad_meta["identification_hashes"]

                        bal_resp = await client.get(f"{api_base}/accounts/{safe_uid}/balances", headers=headers)
                        if bal_resp.status_code in {401, 403}:
                            return SyncResult(
                                institution_id=inst_id,
                                status="needs_consent",
                                error=f"Enable Banking rejected balances request (HTTP {bal_resp.status_code}); re-authorize SCA.",
                            )
                        bal_resp.raise_for_status()
                        bal_body = bal_resp.json()
                    except httpx.HTTPStatusError as exc:
                        status_code = exc.response.status_code
                        failed_accounts_count += 1
                        if status_code == 404:
                            # Account gone/closed at bank: do not block deactivation of stale accounts.
                            warnings.append(
                                redact_secrets(f"Account uid={uid[:8]}... returned HTTP 404 (gone/closed at bank).")
                                or "Account returned HTTP 404 (gone/closed at bank)."
                            )
                        else:
                            had_account_failures = True
                            retry_after = exc.response.headers.get("Retry-After")
                            retry_note = f" (Retry-After: {retry_after})" if retry_after else ""
                            warnings.append(
                                redact_secrets(
                                    f"Skipped account uid={uid[:8]}... due to HTTP {status_code}{retry_note}."
                                )
                                or f"Skipped account due to HTTP {status_code}."
                            )
                        continue
                    except Exception as exc:  # noqa: BLE001
                        had_account_failures = True
                        failed_accounts_count += 1
                        warnings.append(
                            redact_secrets(f"Skipped account uid={uid[:8]}... due to {type(exc).__name__}: {exc}")
                            or f"Skipped account due to {type(exc).__name__}."
                        )
                        continue

                    # Persistent session-independent identifier (extracted BEFORE slug base so UID-only
                    # accounts such as Revolut vaults/cards stay stable across 180-day session renewals).
                    raw_id_hashes = raw_acct.get("identification_hashes")
                    first_id_hash = (
                        next((str(h).strip() for h in raw_id_hashes if str(h).strip()), "")
                        if isinstance(raw_id_hashes, list)
                        else ""
                    )
                    resource_id = str(raw_acct.get("resource_id") or "").strip()
                    persistent_key = str(
                        raw_acct.get("identification_hash")
                        or first_id_hash
                        or (resource_id if resource_id and resource_id != uid else "")
                    ).strip()
                    ih_hash24 = hashlib.sha256(persistent_key.encode("utf-8")).hexdigest()[:24] if persistent_key else ""
                    ih_tag = f"{EBIH_PREFIX}{ih_hash24}" if ih_hash24 else None

                    account_type, tax_bucket = _classify_eb_account(raw_acct)
                    raw_name = str(
                        raw_acct.get("name")
                        or raw_acct.get("product")
                        or raw_acct.get("details")
                        or f"EU {account_type.title()}"
                    ).strip()
                    safe_name = _mask_text_account_numbers(raw_name) or f"EU {account_type.title()}"

                    balance_local, bal_ccy, bal_as_of, _bal_type, bal_warning = _extract_eb_balance(bal_body, account_type)
                    if bal_warning:
                        warnings.append(f"{safe_name}: {bal_warning}")
                    acct_ccy = str(raw_acct.get("currency") or bal_ccy or "EUR").upper()

                    raw_acct_id_obj = raw_acct.get("account_id")
                    acct_id_obj: dict[str, Any] = raw_acct_id_obj if isinstance(raw_acct_id_obj, dict) else {}
                    raw_other_obj = acct_id_obj.get("other")
                    other_obj: dict[str, Any] = raw_other_obj if isinstance(raw_other_obj, dict) else {}
                    raw_ident = str(
                        acct_id_obj.get("iban")
                        or other_obj.get("identification")
                        or raw_acct.get("iban")
                        or ""
                    ).strip()

                    stable_disambiguator = persistent_key or f"{raw_ident or 'no_ident'}|{acct_ccy}|{account_type}|{safe_name}"
                    stable_hash8 = hashlib.sha256(stable_disambiguator.encode("utf-8")).hexdigest()[:8]

                    if raw_ident:
                        masked_slug = mask_account_identifier(raw_ident, prefix=inst_id) or f"{inst_id}_{stable_hash8}"
                    elif ih_hash24:
                        # UID-only account (no IBAN/BBAN): derive slug from persistent identification_hash, NEVER uid!
                        masked_slug = f"{inst_id}_ih_{ih_hash24[:8]}"
                    else:
                        masked_slug = f"{inst_id}_acct_{stable_hash8}"

                    prepared_accounts.append(
                        {
                            "uid": uid,
                            "safe_uid": safe_uid,
                            "masked_slug": masked_slug,
                            "ih_tag": ih_tag,
                            "account_type": account_type,
                            "tax_bucket": tax_bucket,
                            "safe_name": safe_name,
                            "balance_local": balance_local,
                            "acct_ccy": acct_ccy,
                            "bal_as_of": bal_as_of or utc_now_iso()[:10],
                            "stable_hash8": stable_hash8,
                        }
                    )

                if account_entries and not prepared_accounts and failed_accounts_count > 0:
                    return SyncResult(
                        institution_id=inst_id,
                        status="error",
                        error=warnings[0] if warnings else "All accounts failed to sync.",
                        warnings=warnings,
                    )

                # Assign stable IDs per account using stored persistent identification_hash + DB history
                resolved_accounts = _assign_stable_eb_slugs(
                    inst_id, prepared_accounts, existing_accts_by_id, warnings=warnings
                )

                # Load latest booked enable_banking tx date per account for incremental syncs after backfill
                latest_booked_by_acct: dict[str, str] = {}
                if lookback_days > DEFAULT_LOOKBACK_DAYS and resolved_accounts:
                    with repo.connect() as conn:
                        rows = conn.execute(
                            """
                            SELECT t.account_id, MAX(t.booking_date) AS max_date
                            FROM transactions t
                            JOIN accounts a ON a.id = t.account_id
                            WHERE a.institution_id = ?
                              AND t.source = 'enable_banking'
                              AND t.tx_type != 'pending'
                            GROUP BY t.account_id
                            """,
                            (inst_id,),
                        ).fetchall()
                    for row in rows:
                        if row["max_date"]:
                            latest_booked_by_acct[str(row["account_id"])] = str(row["max_date"])

                # 3. Pass 2: Fetch paginated transactions for each resolved unique account (isolated per account)
                for item in resolved_accounts:
                    safe_uid = item["safe_uid"]
                    acct_ccy = item["acct_ccy"]
                    final_slug = item["final_slug"]
                    final_name = item["final_name"]
                    ih_tag = item.get("ih_tag")

                    local_account_id = f"{inst_id}:{final_slug}"
                    existing_acct = existing_accts_by_id.get(local_account_id)
                    if item["balance_local"] is not None:
                        effective_balance = round(float(item["balance_local"]), 2)
                        effective_as_of = item["bal_as_of"]
                    elif existing_acct is not None:
                        effective_balance = round(float(existing_acct.get("balance_local") or 0.0), 2)
                        effective_as_of = existing_acct.get("balance_as_of") or item["bal_as_of"]
                    else:
                        effective_balance = 0.0
                        effective_as_of = item["bal_as_of"]

                    stored_external_id = f"{ih_tag}:{final_slug}" if ih_tag else final_slug
                    accounts_to_persist.append(
                        {
                            "id": local_account_id,
                            "institution_id": inst_id,
                            "external_id": stored_external_id,
                            "name": final_name,
                            "account_type": item["account_type"],
                            "tax_bucket": item["tax_bucket"],
                            "currency": acct_ccy,
                            "balance_local": effective_balance,
                            "balance_as_of": effective_as_of,
                            "active": True,
                        }
                    )

                    # Determine per-account lookback schedule:
                    # - Default (<=90d): single window as configured.
                    # - Extended (>90d): run full backfill once per consent/target (capped by any remembered
                    #   bank-supported ceiling), then switch to bounded incremental syncs to protect PSD2 quotas.
                    if lookback_days <= DEFAULT_LOOKBACK_DAYS:
                        effective_target_days = lookback_days
                        account_attempts = [lookback_days]
                        is_incremental = False
                    else:
                        acct_remembered_max = remembered_max_by_acct.get(local_account_id)
                        capped_target_days = (
                            min(lookback_days, acct_remembered_max)
                            if acct_remembered_max is not None
                            else lookback_days
                        )
                        if backfilled_accounts.get(local_account_id, 0) >= capped_target_days:
                            inc_days = _compute_incremental_lookback_days(
                                latest_booked_by_acct.get(local_account_id), sync_today
                            )
                            effective_target_days = inc_days
                            account_attempts = [inc_days]
                            is_incremental = True
                        else:
                            effective_target_days = capped_target_days
                            account_attempts = _build_lookback_attempts(capped_target_days)
                            is_incremental = False

                    # GET paginated account transactions (cycle-safe + scaled pagination guard +
                    # strategy=longest for extended >90d lookbacks with strategy retry & period step-down fallback)
                    continuation_key: str | None = None
                    cycle_detected = False
                    account_txs: list[dict[str, Any]] = []
                    skipped_undated = 0
                    tx_failed = False
                    tx_error_detail: str | None = None
                    pages_fetched = 0
                    attempt_max_pages = _effective_pagination_limit(effective_target_days)
                    final_attempt_days = effective_target_days
                    first_rejected_status: int | None = None
                    strategy_unsupported = False

                    for attempt_idx, attempt_days in enumerate(account_attempts):
                        final_attempt_days = attempt_days
                        attempt_date_from = (sync_today - timedelta(days=attempt_days)).isoformat()
                        use_longest_strategy = (
                            (not is_incremental)
                            and (not strategy_unsupported)
                            and (attempt_days > DEFAULT_LOOKBACK_DAYS)
                        )
                        attempt_max_pages = _effective_pagination_limit(attempt_days)

                        retry_shorter_window = False
                        while True:
                            continuation_key = None
                            seen_keys: set[str] = set()
                            pages_fetched = 0
                            cycle_detected = False
                            account_txs = []
                            fallback_counts: Counter[str] = Counter()
                            skipped_undated = 0
                            tx_failed = False
                            tx_error_detail = None
                            retry_without_strategy = False

                            try:
                                while pages_fetched < attempt_max_pages:
                                    params: dict[str, str] = {"date_from": attempt_date_from}
                                    if use_longest_strategy:
                                        params["strategy"] = "longest"
                                    if continuation_key:
                                        params["continuation_key"] = continuation_key
                                    tx_resp = await client.get(
                                        f"{api_base}/accounts/{safe_uid}/transactions",
                                        headers=headers,
                                        params=params,
                                    )
                                    if tx_resp.status_code in {401, 403}:
                                        return SyncResult(
                                            institution_id=inst_id,
                                            status="needs_consent",
                                            error=f"Enable Banking rejected transactions request (HTTP {tx_resp.status_code}); re-authorize SCA.",
                                        )
                                    if tx_resp.status_code in {400, 422} and pages_fetched == 0:
                                        err_kind = _classify_eb_tx_4xx_error(tx_resp)
                                        if err_kind == "strategy" and use_longest_strategy:
                                            strategy_unsupported = True
                                            use_longest_strategy = False
                                            retry_without_strategy = True
                                            break
                                        if err_kind == "period" and attempt_idx + 1 < len(account_attempts):
                                            if first_rejected_status is None:
                                                first_rejected_status = tx_resp.status_code
                                            retry_shorter_window = True
                                            break
                                    tx_resp.raise_for_status()
                                    tx_body = tx_resp.json()
                                    pages_fetched += 1

                                    for raw_tx in tx_body.get("transactions") or []:
                                        if not isinstance(raw_tx, dict):
                                            continue
                                        norm_tx = _normalize_eb_transaction(
                                            raw_tx,
                                            account_id=local_account_id,
                                            account_currency=acct_ccy,
                                            fx_usd_per_eur=fx_rate,
                                            fallback_counts=fallback_counts,
                                        )
                                        if norm_tx is None:
                                            skipped_undated += 1
                                        else:
                                            account_txs.append(norm_tx)

                                    next_key = str(tx_body.get("continuation_key") or "").strip()
                                    if not next_key:
                                        continuation_key = None
                                        break
                                    if next_key in seen_keys:
                                        cycle_detected = True
                                        continuation_key = None
                                        break
                                    seen_keys.add(next_key)
                                    continuation_key = next_key
                            except httpx.HTTPStatusError as exc:
                                tx_failed = True
                                retry_after = exc.response.headers.get("Retry-After")
                                retry_note = f" (Retry-After: {retry_after})" if retry_after else ""
                                tx_error_detail = f"HTTP {exc.response.status_code}{retry_note}"
                            except Exception as exc:  # noqa: BLE001
                                tx_failed = True
                                tx_error_detail = f"{type(exc).__name__}: {exc}"

                            if retry_without_strategy:
                                continue
                            break

                        if retry_shorter_window:
                            continue
                        break

                    if first_rejected_status is not None:
                        if not tx_failed:
                            if final_attempt_days == DEFAULT_LOOKBACK_DAYS:
                                warnings.append(
                                    f"Account '{final_name}' rejected {effective_target_days}-day lookback (HTTP {first_rejected_status}); "
                                    f"fell back to {final_attempt_days}-day lookback (re-authorize SCA or import bank statements for older history)."
                                )
                            else:
                                warnings.append(
                                    f"Account '{final_name}' rejected {effective_target_days}-day lookback (HTTP {first_rejected_status}); "
                                    f"fell back to {final_attempt_days}-day lookback."
                                )
                        else:
                            warnings.append(
                                f"Account '{final_name}' rejected {effective_target_days}-day lookback (HTTP {first_rejected_status}); "
                                "shorter fallback window also failed."
                            )

                    if not tx_failed:
                        txs_to_persist.extend(account_txs)
                        if not cycle_detected and not continuation_key:
                            tx_fetch_ok_ids.append(local_account_id)
                            if lookback_days > DEFAULT_LOOKBACK_DAYS and not is_incremental:
                                newly_backfilled_accounts[local_account_id] = final_attempt_days
                                if first_rejected_status is not None and final_attempt_days < effective_target_days:
                                    prev_cap = discovered_max_by_acct.get(local_account_id)
                                    discovered_max_by_acct[local_account_id] = (
                                        final_attempt_days
                                        if prev_cap is None
                                        else min(prev_cap, final_attempt_days)
                                    )
                    else:
                        partial_booked = [tx for tx in account_txs if tx.get("tx_type") != "pending"]
                        if partial_booked:
                            txs_to_persist.extend(partial_booked)
                            warnings.append(
                                redact_secrets(
                                    f"Transactions sync interrupted for '{final_name}' ({tx_error_detail or 'error'}); "
                                    f"saved {len(partial_booked)} booked transaction(s) from {pages_fetched} completed page(s) and updated balance."
                                )
                                or f"Transactions sync interrupted for '{final_name}'; saved partial booked transactions."
                            )
                        else:
                            warnings.append(
                                redact_secrets(
                                    f"Transactions sync failed for '{final_name}' ({tx_error_detail or 'error'}); balance updated."
                                )
                                or f"Transactions sync failed for '{final_name}'."
                            )

                    if skipped_undated > 0:
                        warnings.append(
                            f"Skipped {skipped_undated} transaction(s) with missing/invalid date or amount for '{final_name}'."
                        )
                    if cycle_detected:
                        warnings.append(
                            f"Stopped pagination for '{final_name}': repeated continuation_key cycle detected."
                        )
                    elif continuation_key and not tx_failed:
                        warnings.append(
                            f"Reached max pagination limit ({attempt_max_pages} pages) for account '{final_name}'."
                        )

            # 4. Persist atomically inside a single SQLite write transaction:
            #    - Maintain dedup-group primary invariants on reactivation and deactivation
            #    - Skip deactivating unreturned accounts when any account failed transiently (M2)
            #    - Clear stale `pending` rows inside the lookback window before upserting fresh txs (H4)
            with repo.immediate_transaction() as conn:
                returned_ids: list[str] = []
                for acc in accounts_to_persist:
                    repo.prepare_account_reactivation(conn, acc["id"])
                    repo.upsert_account(acc, conn=conn)
                    returned_ids.append(acc["id"])
                if not had_account_failures:
                    repo.deactivate_missing_institution_accounts(conn, inst_id, returned_ids)
                incoming_ext_ids_by_acct: dict[str, set[str]] = {}
                for tx in txs_to_persist:
                    ext_id = tx.get("external_tx_id")
                    if ext_id:
                        incoming_ext_ids_by_acct.setdefault(str(tx["account_id"]), set()).add(str(ext_id))

                for ok_acct_id in tx_fetch_ok_ids:
                    incoming_id_set = incoming_ext_ids_by_acct.get(ok_acct_id, set())
                    stale_pending_ids = [
                        int(row["id"])
                        for row in conn.execute(
                            """
                            SELECT id, external_tx_id
                            FROM transactions
                            WHERE account_id = ?
                              AND source = 'enable_banking'
                              AND tx_type = 'pending'
                            """,
                            (ok_acct_id,),
                        ).fetchall()
                        if not row["external_tx_id"] or str(row["external_tx_id"]) not in incoming_id_set
                    ]
                    if stale_pending_ids:
                        conn.executemany(
                            "DELETE FROM transactions WHERE id = ?",
                            [(tx_id,) for tx_id in stale_pending_ids],
                        )
                for tx in txs_to_persist:
                    repo.upsert_transaction(tx, conn=conn)
                if newly_backfilled_accounts or discovered_max_by_acct:
                    inst_row = conn.execute(
                        "SELECT config_json FROM institutions WHERE id = ?",
                        (inst_id,),
                    ).fetchone()
                    if inst_row is not None:
                        try:
                            latest_cfg = json.loads(inst_row["config_json"] or "{}")
                            if not isinstance(latest_cfg, dict):
                                latest_cfg = {}
                        except json.JSONDecodeError:
                            latest_cfg = {}
                        latest_backfilled, latest_max_by_acct = _parse_eb_backfill_state(latest_cfg)
                        for acct_key, completed_days in newly_backfilled_accounts.items():
                            latest_backfilled[acct_key] = max(latest_backfilled.get(acct_key, 0), completed_days)
                        if latest_backfilled:
                            latest_cfg[EB_BACKFILLED_ACCOUNTS_KEY] = latest_backfilled
                        for acct_key, cap_days in discovered_max_by_acct.items():
                            existing_cap = latest_max_by_acct.get(acct_key)
                            latest_max_by_acct[acct_key] = (
                                cap_days if existing_cap is None else min(existing_cap, cap_days)
                            )
                        if latest_max_by_acct:
                            latest_cfg[EB_MAX_SUPPORTED_LOOKBACK_KEY] = latest_max_by_acct
                        conn.execute(
                            "UPDATE institutions SET config_json = ? WHERE id = ?",
                            (json.dumps(latest_cfg), inst_id),
                        )

            return SyncResult(
                institution_id=inst_id,
                status="ok",
                accounts_updated=len(accounts_to_persist),
                transactions_added=len(txs_to_persist),
                warnings=warnings,
                synced_at=utc_now_iso(),
            )
        except Exception as exc:  # noqa: BLE001
            err = redact_secrets(f"Enable Banking sync failed: {type(exc).__name__}: {exc}") or "Enable Banking sync error"
            return SyncResult(institution_id=inst_id, status="error", error=err, warnings=warnings)
