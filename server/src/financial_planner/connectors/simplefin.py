"""Strictly Read-Only SimpleFIN Bridge Connector (`simplefin`).

- Protocol is structurally read-only: claiming a one-time Setup Token exchanges it once for a
  read-only Access URL stored in OS Keyring (`<inst_id>:access_url`).
- If only `setup_token` is present at sync time, `SimpleFinConnector.sync()` automatically claims
  it once, stores `access_url`, deletes the consumed `setup_token`, and proceeds with `GET /accounts`.
- Sync parses embedded Basic credentials from `access_url`, validates the clean HTTPS base URL,
  passes credentials exclusively via `httpx.BasicAuth` (never in request URLs or logs), and runs
  strictly HTTP `GET <clean_base>/accounts?start-date=<epoch>`.
- All error strings strictly scrub the claim URL, raw `access_url`, username, and password.
"""

from __future__ import annotations

import base64
import hashlib
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from ..db.repository import LedgerRepository, utc_now_iso
from ..secrets import SecretStore
from .asset_classification import infer_asset_category
from .base import HealthStatus, SyncResult, redact_secrets, validate_secure_endpoint_url
from .market_data import normalize_ticker_for_yahoo
from .statement_parsers.broker_csv_ofx import mask_account_identifier

DEFAULT_LOOKBACK_DAYS = 90
LONG_DIGITS_RE = re.compile(r"\b\d{6,}\b")

EXPLICIT_CREDIT_CARD_TERMS = (
    "credit card",
    "visa",
    "mastercard",
    "amex",
    "american express",
    "discover",
    "sapphire",
    "credit line",
    "revolving",
)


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


def _epoch_to_iso_date(raw: Any) -> str:
    if raw is None or isinstance(raw, bool):
        return utc_now_iso()[:10]
    try:
        ts = int(float(raw))
        if ts <= 0:
            return utc_now_iso()[:10]
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, OSError, OverflowError):
        return utc_now_iso()[:10]


def _mask_digits(text: str) -> str:
    return LONG_DIGITS_RE.sub(lambda m: f"****{m.group(0)[-4:]}", text).strip()


def _scrub_simplefin_error(
    message: str,
    *,
    access_url: str | None = None,
    claim_url: str | None = None,
    username: str | None = None,
    password: str | None = None,
) -> str:
    cleaned = redact_secrets(message) or "SimpleFIN error"
    for secret in (access_url, claim_url, password, username):
        if secret and len(secret) >= 3:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _split_simplefin_access_url(
    access_url: str,
    *,
    allow_localhost: bool = True,
) -> tuple[str, httpx.BasicAuth | None, str, str]:
    """Validate a SimpleFIN access URL and separate clean HTTPS base URL from BasicAuth credentials."""
    raw = str(access_url or "").strip()
    parsed = urlparse(raw)
    host = parsed.hostname
    if not host:
        raise ValueError("SimpleFIN access_url is missing a valid hostname.")

    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")

    netloc = f"[{host}]" if ":" in host else host
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    clean_base = f"{parsed.scheme}://{netloc}{parsed.path}".rstrip("/")
    validated_base = validate_secure_endpoint_url(clean_base, allow_localhost=allow_localhost)
    auth = httpx.BasicAuth(username, password) if (username or password) else None
    return validated_base, auth, username, password


async def claim_simplefin_setup_token(
    setup_token: str,
    secret_store: SecretStore,
    inst_id: str,
    *,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Exchange a one-time Base64 SimpleFIN Setup Token for a read-only Access URL stored in OS Keyring."""
    cleaned_tok = str(setup_token or "").strip()
    if not cleaned_tok:
        raise ValueError("SimpleFIN setup_token cannot be empty.")

    padded = cleaned_tok + ("=" * ((4 - len(cleaned_tok) % 4) % 4))
    try:
        claim_url = base64.b64decode(padded, validate=True).decode("utf-8").strip()
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Invalid SimpleFIN setup_token: expected Base64-encoded HTTPS claim URL.") from exc

    allow_local = http_transport is not None
    validated_claim_url = validate_secure_endpoint_url(claim_url, allow_localhost=allow_local)
    claim_host = (urlparse(validated_claim_url).hostname or "").lower()

    returned_access_url = ""
    try:
        async with httpx.AsyncClient(timeout=20.0, transport=http_transport) as client:
            resp = await client.post(validated_claim_url)
            resp.raise_for_status()
            returned_access_url = resp.text.strip()

        clean_base, _, _, _ = _split_simplefin_access_url(returned_access_url, allow_localhost=allow_local)
        ret_host = (urlparse(clean_base).hostname or "").lower()
        host_allowed = (
            ret_host == claim_host
            or ret_host == "simplefin.org"
            or ret_host.endswith(".simplefin.org")
        )
        if not host_allowed:
            raise ValueError(
                f"SimpleFIN claim returned access URL on unexpected host '{ret_host}' (expected '{claim_host}' or '*.simplefin.org')."
            )
    except ValueError as exc:
        raise ValueError(
            _scrub_simplefin_error(str(exc), access_url=returned_access_url, claim_url=validated_claim_url)
        ) from None
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            _scrub_simplefin_error(
                f"SimpleFIN setup token claim failed: {type(exc).__name__}: {exc}",
                access_url=returned_access_url,
                claim_url=validated_claim_url,
            )
        ) from None

    secret_store.set_secret(inst_id, "access_url", returned_access_url)
    return {
        "institution_id": inst_id,
        "has_credentials": True,
        "endpoint_host": ret_host,
    }


def _classify_simplefin_account(raw_acct: dict[str, Any]) -> tuple[str, str]:
    name_l = str(raw_acct.get("name") or "").lower()
    org_name_l = str((raw_acct.get("org") or {}).get("name") or "").lower() if isinstance(raw_acct.get("org"), dict) else ""
    combined = f"{name_l} {org_name_l}"

    # 1. Explicit debit accounts are depository cash, NEVER credit card debt
    if "debit" in name_l:
        if "saving" in name_l:
            return "savings", "cash"
        return "checking", "cash"

    # 2. Explicit credit card indicators (distinct from "Credit Union ...")
    if any(term in name_l for term in EXPLICIT_CREDIT_CARD_TERMS):
        return "credit_card", "debt"

    # 3. Explicit depository terms (covers "Credit Union Checking", "Credit Union Savings", etc.)
    if "checking" in name_l or "credit union" in name_l:
        if "saving" in name_l or "money market" in name_l or "hysa" in name_l:
            return "savings", "cash"
        return "checking", "cash"

    if "roth" in name_l:
        return "roth_ira", "tax_free"
    if re.search(r"(?<!\d)401(?:[\s_-]*k|\s*\(\s*k\s*\))(?![a-z0-9])", name_l):
        return "401k", "tax_deferred"
    if "ira" in name_l:
        return "traditional_ira", "tax_deferred"
    if raw_acct.get("holdings") or any(k in combined for k in ("brokerage", "investment")):
        return "taxable", "taxable"
    if "saving" in name_l or "money market" in name_l or "hysa" in name_l:
        return "savings", "cash"
    return "checking", "cash"


class SimpleFinConnector:
    """Strictly read-only SimpleFIN Bridge connector for US banks, credit cards, and accounts."""

    connector_type = "simplefin"

    def __init__(
        self,
        secrets: SecretStore,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.secrets = secrets
        self._transport = http_transport

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        inst_id = str(institution["id"])
        has_url = self.secrets.has_secret(inst_id, "access_url")
        has_setup_token = self.secrets.has_secret(inst_id, "setup_token")
        ok = has_url or has_setup_token
        if has_url:
            msg = "SimpleFIN Bridge access URL stored in OS Keyring (read-only)."
        elif has_setup_token:
            msg = "SimpleFIN Setup Token ready; will claim read-only access URL on first sync."
        else:
            msg = "Store a SimpleFIN 'setup_token' or 'access_url' in OS Keyring."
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
        cfg = institution.get("config") or {}
        access_url = self.secrets.get_secret(inst_id, "access_url")

        # Automatically claim a stored one-time setup_token on first sync
        if not access_url:
            setup_token = self.secrets.get_secret(inst_id, "setup_token")
            if not setup_token:
                return SyncResult(
                    institution_id=inst_id,
                    status="needs_consent",
                    error="SimpleFIN 'access_url' (or 'setup_token') not found in OS Keyring.",
                )
            try:
                await claim_simplefin_setup_token(
                    setup_token,
                    self.secrets,
                    inst_id,
                    http_transport=self._transport,
                )
                self.secrets.delete_secret(inst_id, "setup_token")
                access_url = self.secrets.get_secret(inst_id, "access_url")
            except Exception as exc:  # noqa: BLE001
                return SyncResult(
                    institution_id=inst_id,
                    status="error",
                    error=_scrub_simplefin_error(str(exc)),
                )

        if not access_url:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error="SimpleFIN 'access_url' unavailable after claiming setup_token.",
            )

        username = ""
        password = ""
        try:
            clean_base, auth, username, password = _split_simplefin_access_url(
                access_url,
                allow_localhost=(self._transport is not None),
            )
            lookback_days = max(1, min(int(cfg.get("tx_lookback_days") or DEFAULT_LOOKBACK_DAYS), 730))
        except Exception as exc:  # noqa: BLE001
            return SyncResult(
                institution_id=inst_id,
                status="error",
                error=_scrub_simplefin_error(
                    f"Invalid SimpleFIN configuration: {exc}",
                    access_url=access_url,
                    username=username,
                    password=password,
                ),
            )

        start_epoch = int((datetime.now(timezone.utc) - timedelta(days=lookback_days)).timestamp())
        fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
        warnings: list[str] = []
        accounts_to_persist: list[dict[str, Any]] = []
        holdings_to_persist: list[dict[str, Any]] = []
        txs_to_persist: list[dict[str, Any]] = []

        try:
            async with httpx.AsyncClient(timeout=25.0, transport=self._transport) as client:
                resp = await client.get(
                    f"{clean_base}/accounts",
                    params={"start-date": str(start_epoch)},
                    auth=auth,
                    headers={"Accept": "application/json"},
                )
                if resp.status_code in {401, 403}:
                    return SyncResult(
                        institution_id=inst_id,
                        status="needs_consent",
                        error=f"SimpleFIN Bridge rejected credentials (HTTP {resp.status_code}); reconnect SimpleFIN access.",
                    )
                resp.raise_for_status()
                body = resp.json()

            if not isinstance(body, dict):
                raise ValueError("SimpleFIN response payload must be a JSON object.")

            raw_errors = body.get("errors")
            if raw_errors is None:
                upstream_errors: list[Any] = []
            elif isinstance(raw_errors, list):
                upstream_errors = list(raw_errors)
            elif raw_errors:
                upstream_errors = [raw_errors]
            else:
                upstream_errors = []

            emitted_unspecified_error = False
            for raw_err in upstream_errors:
                raw_text = "" if raw_err is None else str(raw_err).strip()
                if not raw_text:
                    if not emitted_unspecified_error:
                        warnings.append(
                            "SimpleFIN reported an unspecified upstream error; skipped deactivating missing accounts."
                        )
                        emitted_unspecified_error = True
                    continue
                cleaned_err = _scrub_simplefin_error(
                    raw_text,
                    access_url=access_url,
                    username=username,
                    password=password,
                ).strip()
                if cleaned_err:
                    warnings.append(cleaned_err)

            had_malformed_accounts = False
            malformed_account_entries = 0
            raw_accounts = body.get("accounts")
            if raw_accounts is None:
                raw_accounts_list: list[Any] = []
            elif isinstance(raw_accounts, list):
                raw_accounts_list = raw_accounts
            else:
                had_malformed_accounts = True
                raw_accounts_list = []
                warnings.append(
                    "SimpleFIN response 'accounts' field was not a list; skipped deactivating missing accounts."
                )

            for raw_acct in raw_accounts_list:
                if not isinstance(raw_acct, dict):
                    had_malformed_accounts = True
                    malformed_account_entries += 1
                    continue
                raw_id_val = raw_acct.get("id")
                if isinstance(raw_id_val, str):
                    raw_id = raw_id_val.strip()
                elif isinstance(raw_id_val, int) and not isinstance(raw_id_val, bool):
                    raw_id = str(raw_id_val)
                else:
                    raw_id = ""
                if not raw_id:
                    had_malformed_accounts = True
                    malformed_account_entries += 1
                    continue
                masked_slug = mask_account_identifier(raw_id, prefix=f"{inst_id}_sf") or f"{inst_id}_acct"
                local_account_id = f"{inst_id}:{masked_slug}"

                account_type, tax_bucket = _classify_simplefin_account(raw_acct)
                safe_name = _mask_digits(str(raw_acct.get("name") or f"SimpleFIN {account_type.title()}"))
                ccy = str(raw_acct.get("currency") or "USD").upper()
                bal_local = _safe_float(raw_acct.get("balance"), 0.0)
                bal_as_of = _epoch_to_iso_date(raw_acct.get("balance-date"))

                accounts_to_persist.append(
                    {
                        "id": local_account_id,
                        "institution_id": inst_id,
                        "external_id": masked_slug,
                        "name": safe_name,
                        "account_type": account_type,
                        "tax_bucket": tax_bucket,
                        "currency": ccy,
                        "balance_local": round(bal_local, 2),
                        "balance_as_of": bal_as_of,
                    }
                )

                # Optional holdings if SimpleFIN returns investment positions
                for raw_h in raw_acct.get("holdings") or []:
                    if not isinstance(raw_h, dict):
                        continue
                    ticker = str(raw_h.get("symbol") or "").strip()
                    shares = _safe_float(raw_h.get("shares"), 0.0)
                    if not ticker or abs(shares) <= 1e-9:
                        continue
                    h_ccy = str(raw_h.get("currency") or ccy or "USD").upper()
                    mv_local = _safe_float(raw_h.get("market_value"), 0.0)
                    cost_local = _safe_float(raw_h.get("cost_basis"), 0.0)
                    price_local = (mv_local / shares) if shares > 0 else 0.0
                    mv_usd, _ = repo.convert_to_usd(mv_local, h_ccy)
                    mv_eur = (mv_usd / fx_rate) if fx_rate > 0 else mv_usd
                    h_name = str(raw_h.get("description") or ticker).strip()[:120]
                    raw_cls = str(raw_h.get("asset_class") or raw_h.get("type") or "").strip() or None
                    inferred_cat = infer_asset_category(
                        ticker,
                        raw_asset_class=raw_cls,
                        description=h_name,
                        currency=h_ccy,
                    )
                    holdings_to_persist.append(
                        {
                            "account_id": local_account_id,
                            "as_of_date": bal_as_of,
                            "ticker": ticker,
                            "normalized_ticker": normalize_ticker_for_yahoo(ticker),
                            "name": h_name,
                            "asset_category": inferred_cat,
                            "raw_asset_class": raw_cls,
                            "source_category": None,
                            "currency": h_ccy,
                            "quantity": shares,
                            "cost_basis_local": round(cost_local, 2),
                            "market_price_local": round(price_local, 6),
                            "market_value_local": round(mv_local, 2),
                            "market_value_usd": round(mv_usd, 2),
                            "market_value_eur": round(mv_eur, 2),
                            "source": "simplefin",
                        }
                    )

                # Transactions (guard non-numeric `posted` safely via `_safe_float`)
                for raw_tx in raw_acct.get("transactions") or []:
                    if not isinstance(raw_tx, dict):
                        continue
                    posted_ts = int(_safe_float(raw_tx.get("posted"), 0.0))
                    transacted_raw = raw_tx.get("transacted_at")
                    is_pending = bool(raw_tx.get("pending")) or (posted_ts <= 0)
                    tx_date = _epoch_to_iso_date(posted_ts if posted_ts > 0 else transacted_raw)

                    amt_local = _safe_float(raw_tx.get("amount"), 0.0)
                    merchant = _mask_digits(str(raw_tx.get("payee") or raw_tx.get("description") or "Transaction"))[:120]
                    description = _mask_digits(str(raw_tx.get("description") or raw_tx.get("memo") or merchant))[:240]
                    tx_type = "pending" if is_pending else ("income" if amt_local > 0.0 else "spend")

                    ext_id = str(raw_tx.get("id") or "").strip()
                    if not ext_id:
                        digest = hashlib.sha256(
                            f"{local_account_id}|{tx_date}|{amt_local:.2f}|{merchant}|{description}".encode("utf-8")
                        ).hexdigest()[:24]
                        ext_id = f"sf_{digest}"

                    amt_usd, _ = repo.convert_to_usd(amt_local, ccy)
                    amt_eur = (amt_usd / fx_rate) if fx_rate > 0 else amt_usd
                    txs_to_persist.append(
                        {
                            "account_id": local_account_id,
                            "external_tx_id": ext_id,
                            "booking_date": tx_date,
                            "amount_local": round(amt_local, 2),
                            "currency": ccy,
                            "amount_usd": round(amt_usd, 2),
                            "amount_eur": round(amt_eur, 2),
                            "merchant": merchant,
                            "description": description,
                            "category": "Uncategorized",
                            "tx_type": tx_type,
                            "source": "simplefin",
                        }
                    )

            if malformed_account_entries:
                warnings.append(
                    f"Skipped {malformed_account_entries} malformed SimpleFIN account "
                    f"{'entry' if malformed_account_entries == 1 else 'entries'}; "
                    "skipped deactivating missing accounts."
                )

            with repo.immediate_transaction() as conn:
                for acc in accounts_to_persist:
                    repo.prepare_account_reactivation(conn, acc["id"])
                    repo.upsert_account(acc, conn=conn)
                # Only a clean, non-empty response is authoritative: SimpleFIN reports per-bank
                # connection failures in `errors` while omitting those banks' accounts, and any
                # malformed `accounts` field/entry indicates an incomplete or corrupted payload.
                if accounts_to_persist and not upstream_errors and not had_malformed_accounts:
                    repo.deactivate_missing_institution_accounts(
                        conn, inst_id, [str(acc["id"]) for acc in accounts_to_persist]
                    )
                for h in holdings_to_persist:
                    repo.upsert_holding(h, conn=conn)
                for tx in txs_to_persist:
                    repo.upsert_transaction(tx, conn=conn)

            return SyncResult(
                institution_id=inst_id,
                status="ok",
                accounts_updated=len(accounts_to_persist),
                holdings_updated=len(holdings_to_persist),
                transactions_added=len(txs_to_persist),
                warnings=warnings,
                synced_at=utc_now_iso(),
            )
        except Exception as exc:  # noqa: BLE001
            err = _scrub_simplefin_error(
                f"SimpleFIN sync failed: {type(exc).__name__}: {exc}",
                access_url=access_url,
                username=username,
                password=password,
            )
            return SyncResult(institution_id=inst_id, status="error", error=err, warnings=warnings)
