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
import re
import secrets as py_secrets
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from ..db.repository import LedgerRepository, parse_iso_utc, utc_now_iso
from ..secrets import SecretStore
from .base import HealthStatus, SyncResult, redact_secrets, validate_secure_endpoint_url
from .statement_parsers.broker_csv_ofx import mask_account_identifier

DEFAULT_ENABLE_BANKING_API_BASE = "https://api.enablebanking.com"
MAX_PSD2_CONSENT_DAYS = 180
CONSENT_EXPIRY_WARNING_DAYS = 14
MAX_PAGINATION_PAGES = 20
DEFAULT_LOOKBACK_DAYS = 90

BALANCE_PRIORITY = ("CLBD", "ITBD", "XPCD", "PRCD", "INFO", "OPBD")
LONG_DIGIT_OR_IBAN_RE = re.compile(r"\b(?:[A-Z]{2}\d{2}[A-Z0-9]{10,30}|\d{6,})\b")


def _safe_float(raw: Any, default: float = 0.0) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        return float(str(raw).replace(",", "").strip())
    except ValueError:
        return default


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
    state: str | None = None,
    psu_type: str = "personal",
) -> dict[str, Any]:
    """Build a strictly AIS-only Enable Banking `/auth` consent request payload (capped at 180 days)."""
    name = str(aspsp_name or "").strip()
    if not name:
        raise ValueError("aspsp_name must be a non-empty bank/ASPSP name.")
    country = str(aspsp_country or "").strip().upper()
    if len(country) != 2 or not country.isalpha():
        raise ValueError("aspsp_country must be a 2-letter ISO-3166 country code (e.g. 'ES', 'DE').")
    if isinstance(valid_days, bool) or not isinstance(valid_days, int) or valid_days <= 0:
        raise ValueError("valid_days must be a positive integer.")

    validated_redirect = validate_secure_endpoint_url(redirect_url, allow_localhost=True)
    capped_days = min(valid_days, MAX_PSD2_CONSENT_DAYS)
    valid_until = (datetime.now(timezone.utc) + timedelta(days=capped_days)).strftime("%Y-%m-%dT%H:%M:%SZ")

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
        "psu_type": psu_type,
    }


def build_enable_banking_jwt(
    application_id: str,
    private_key_pem: str,
    *,
    now_ts: int | None = None,
    ttl_seconds: int = 3600,
) -> str:
    """Create a short-lived RS256 JWT for Enable Banking AIS REST API authentication."""
    app_id = str(application_id or "").strip()
    if not app_id:
        raise ValueError("Enable Banking application_id is required.")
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


def _classify_eb_account(raw_acct: dict[str, Any]) -> tuple[str, str]:
    cat = str(raw_acct.get("cash_account_type") or raw_acct.get("usage") or "").upper()
    name_u = str(raw_acct.get("name") or raw_acct.get("product") or "").upper()
    if cat in {"CARD", "CCRD"} or "CREDIT CARD" in name_u or "TARJETA" in name_u:
        return "credit_card", "debt"
    if cat in {"SVGS", "SAVINGS"} or "SAVING" in name_u or "AHORRO" in name_u:
        return "savings", "cash"
    return "checking", "cash"


def _extract_eb_balance(balances_payload: dict[str, Any], account_type: str) -> tuple[float, str, str]:
    balances = balances_payload.get("balances") if isinstance(balances_payload, dict) else None
    if not isinstance(balances, list) or not balances:
        return 0.0, "EUR", utc_now_iso()[:10]

    by_type: dict[str, dict[str, Any]] = {}
    for b in balances:
        if isinstance(b, dict):
            btype = str(b.get("balance_type") or "").upper()
            by_type.setdefault(btype, b)

    chosen = next((by_type[bt] for bt in BALANCE_PRIORITY if bt in by_type), balances[0])
    bal_amt = chosen.get("balance_amount") or {}
    raw_val = _safe_float(bal_amt.get("amount"), 0.0)
    ccy = str(bal_amt.get("currency") or "EUR").upper()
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
    return val, ccy, as_of


def _normalize_eb_transaction(
    tx: dict[str, Any],
    *,
    account_id: str,
    account_currency: str,
    fx_usd_per_eur: float,
) -> dict[str, Any]:
    tx_amt = tx.get("transaction_amount") or {}
    raw_val = _safe_float(tx_amt.get("amount"), 0.0)
    ccy = str(tx_amt.get("currency") or account_currency or "EUR").upper()
    cdi = str(tx.get("credit_debit_indicator") or "").upper()
    if cdi == "DBIT":
        amt_local = -abs(raw_val)
    elif cdi == "CRDT":
        amt_local = abs(raw_val)
    else:
        amt_local = raw_val

    booking_date = str(tx.get("booking_date") or tx.get("value_date") or utc_now_iso())[:10]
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
        ext_id = f"eb_{digest}"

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

    def _resolve_app_id(self, inst_id: str, cfg: dict[str, Any]) -> str:
        return str(
            cfg.get("application_id")
            or cfg.get("app_id")
            or self.secrets.get_secret(inst_id, "app_id")
            or ""
        ).strip()

    def _resolve_session_id(self, inst_id: str, cfg: dict[str, Any]) -> str:
        return str(
            cfg.get("session_id")
            or self.secrets.get_secret(inst_id, "session_id")
            or ""
        ).strip()

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        inst_id = str(institution["id"])
        cfg = institution.get("config") or {}
        has_key = self.secrets.has_secret(inst_id, "private_key_pem")
        app_id = self._resolve_app_id(inst_id, cfg)
        session_id = self._resolve_session_id(inst_id, cfg)
        consent_exp = institution.get("consent_expires_at")
        exp_dt = parse_iso_utc(consent_exp)
        expired = exp_dt is not None and exp_dt <= datetime.now(timezone.utc)

        if not has_key or not app_id:
            msg = "Store RSA 'private_key_pem' in OS Keyring and configure 'application_id'."
        elif not session_id:
            msg = "Complete AIS SCA authorization and store 'session_id'."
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
        private_key_pem = self.secrets.get_secret(inst_id, "private_key_pem")
        app_id = self._resolve_app_id(inst_id, cfg)
        session_id = self._resolve_session_id(inst_id, cfg)

        if not private_key_pem or not app_id:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error="Enable Banking credentials missing ('private_key_pem' in OS Keyring and 'application_id').",
            )
        if not session_id:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error="Enable Banking AIS 'session_id' missing; complete SCA bank authorization first.",
            )

        try:
            api_base = validate_secure_endpoint_url(
                str(cfg.get("api_base_url") or DEFAULT_ENABLE_BANKING_API_BASE),
                allow_localhost=True,
            ).rstrip("/")
            token = build_enable_banking_jwt(app_id, private_key_pem)
            lookback_days = max(1, min(int(cfg.get("tx_lookback_days") or DEFAULT_LOOKBACK_DAYS), 730))
        except Exception as exc:  # noqa: BLE001
            return SyncResult(
                institution_id=inst_id,
                status="error",
                error=redact_secrets(f"Enable Banking auth configuration error: {type(exc).__name__}: {exc}"),
            )

        date_from_str = (date.today() - timedelta(days=lookback_days)).isoformat()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        warnings: list[str] = []
        accounts_to_persist: list[dict[str, Any]] = []
        txs_to_persist: list[dict[str, Any]] = []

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

                valid_until = (
                    (session_data.get("access") or {}).get("valid_until")
                    if isinstance(session_data.get("access"), dict)
                    else None
                ) or session_data.get("valid_until")
                valid_dt = parse_iso_utc(valid_until)
                now_utc = datetime.now(timezone.utc)

                # Column-only update so mid-sync metadata persistence never clobbers last_sync_status/error
                if valid_until:
                    with repo.connect() as conn:
                        conn.execute(
                            "UPDATE institutions SET consent_expires_at = ? WHERE id = ?",
                            (str(valid_until), inst_id),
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

                raw_accounts = session_data.get("accounts") or []
                for raw_acct in raw_accounts:
                    if not isinstance(raw_acct, dict):
                        continue
                    uid = str(raw_acct.get("uid") or raw_acct.get("id") or "").strip()
                    if not uid:
                        continue
                    safe_uid = quote(uid, safe="")

                    acct_id_obj = raw_acct.get("account_id") if isinstance(raw_acct.get("account_id"), dict) else {}
                    other_obj = acct_id_obj.get("other") if isinstance(acct_id_obj.get("other"), dict) else {}
                    raw_ident = str(
                        acct_id_obj.get("iban")
                        or other_obj.get("identification")
                        or raw_acct.get("iban")
                        or uid
                    )
                    masked_slug = mask_account_identifier(raw_ident, prefix=inst_id) or f"{inst_id}_{uid[:8]}"
                    local_account_id = f"{inst_id}:{masked_slug}"

                    account_type, tax_bucket = _classify_eb_account(raw_acct)
                    raw_name = str(raw_acct.get("name") or raw_acct.get("product") or f"EU {account_type.title()}").strip()
                    safe_name = _mask_text_account_numbers(raw_name) or f"EU {account_type.title()}"

                    # 2. GET account balances (strictly read-only)
                    bal_resp = await client.get(f"{api_base}/accounts/{safe_uid}/balances", headers=headers)
                    if bal_resp.status_code in {401, 403}:
                        return SyncResult(
                            institution_id=inst_id,
                            status="needs_consent",
                            error=f"Enable Banking rejected balances request (HTTP {bal_resp.status_code}); re-authorize SCA.",
                        )
                    bal_resp.raise_for_status()
                    balance_local, bal_ccy, bal_as_of = _extract_eb_balance(bal_resp.json(), account_type)
                    acct_ccy = str(raw_acct.get("currency") or bal_ccy or "EUR").upper()

                    accounts_to_persist.append(
                        {
                            "id": local_account_id,
                            "institution_id": inst_id,
                            "external_id": masked_slug,
                            "name": safe_name,
                            "account_type": account_type,
                            "tax_bucket": tax_bucket,
                            "currency": acct_ccy,
                            "balance_local": round(balance_local, 2),
                            "balance_as_of": bal_as_of,
                        }
                    )

                    # 3. GET paginated account transactions (cycle-safe + max MAX_PAGINATION_PAGES guard)
                    continuation_key: str | None = None
                    seen_keys: set[str] = set()
                    pages_fetched = 0
                    cycle_detected = False
                    while pages_fetched < MAX_PAGINATION_PAGES:
                        params: dict[str, str] = {"date_from": date_from_str}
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
                        tx_resp.raise_for_status()
                        tx_body = tx_resp.json()
                        pages_fetched += 1

                        for raw_tx in tx_body.get("transactions") or []:
                            if isinstance(raw_tx, dict):
                                txs_to_persist.append(
                                    _normalize_eb_transaction(
                                        raw_tx,
                                        account_id=local_account_id,
                                        account_currency=acct_ccy,
                                        fx_usd_per_eur=fx_rate,
                                    )
                                )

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

                    if cycle_detected:
                        warnings.append(
                            f"Stopped pagination for '{safe_name}': repeated continuation_key cycle detected."
                        )
                    elif continuation_key:
                        warnings.append(
                            f"Reached max pagination limit ({MAX_PAGINATION_PAGES} pages) for account '{safe_name}'."
                        )

            # 4. Persist atomically inside a single SQLite transaction
            with repo.connect() as conn:
                for acc in accounts_to_persist:
                    repo.upsert_account(acc, conn=conn)
                for tx in txs_to_persist:
                    repo.upsert_transaction(tx, conn=conn)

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
