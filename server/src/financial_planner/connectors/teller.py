"""DEPRECATED — Strictly Read-Only Teller.io US Bank & Credit Card mTLS Connector (`teller`).

.. deprecated::
   Teller.io abruptly withdrew and shut down its developer API product in July 2026.
   This connector is retained strictly for backward compatibility with existing local ledgers;
   new US/CA bank & credit card connections should use Plaid (`plaid`) or SimpleFIN Bridge (`simplefin`).

- Authentication: Mutual-TLS client certificate (`<inst_id>:cert_pem` + `<inst_id>:key_pem`)
  plus HTTP Basic auth (`<inst_id>:access_token` as username, empty password) stored strictly in OS Keyring.
- Temp PEM files used to load `ssl.SSLContext` are written exclusively to an ephemeral OS temp
  directory with restrictive permissions and removed immediately inside `finally:` before requests run
  (never written into the repository).
- Scope: Strictly HTTP `GET` on `/accounts`, `/accounts/{id}/balances`, and `/accounts/{id}/transactions`.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import ssl
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from ..db.repository import LedgerRepository, utc_now_iso
from ..secrets import SecretStore
from .base import HealthStatus, SyncResult, redact_secrets, validate_secure_endpoint_url
from .statement_parsers.broker_csv_ofx import mask_account_identifier

DEFAULT_TELLER_API_BASE = "https://api.teller.io"
DEFAULT_TX_COUNT = 250
LONG_DIGITS_RE = re.compile(r"\b\d{6,}\b")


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


def _mask_digits(text: str) -> str:
    return LONG_DIGITS_RE.sub(lambda m: f"****{m.group(0)[-4:]}", text).strip()


def _create_mtls_context(cert_pem: str, key_pem: str) -> ssl.SSLContext:
    """Load an mTLS `ssl.SSLContext` from PEM strings using an ephemeral temp dir deleted in `finally:`."""
    ctx = ssl.create_default_context()
    tmp_dir = tempfile.mkdtemp(prefix="fp_teller_mtls_")
    cert_path = Path(tmp_dir) / "client.crt"
    key_path = Path(tmp_dir) / "client.key"
    try:
        if sys.platform != "win32":
            try:
                os.chmod(tmp_dir, 0o700)
            except OSError:
                pass
        cert_path.write_text(cert_pem, encoding="utf-8")
        key_path.write_text(key_pem, encoding="utf-8")
        if sys.platform != "win32":
            for p in (cert_path, key_path):
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        return ctx
    finally:
        for p in (key_path, cert_path):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        try:
            Path(tmp_dir).rmdir()
        except OSError:
            pass


def _classify_teller_account(raw_acct: dict[str, Any]) -> tuple[str, str]:
    acct_type = str(raw_acct.get("type") or "").strip().lower()
    subtype = str(raw_acct.get("subtype") or "").strip().lower()
    if acct_type == "credit" or "credit" in subtype:
        return "credit_card", "debt"
    if "saving" in subtype or "money_market" in subtype:
        return "savings", "cash"
    return "checking", "cash"


def _format_teller_category(raw_cat: Any) -> str:
    if not raw_cat:
        return "Uncategorized"
    cleaned = str(raw_cat).strip().replace("_", " ")
    return cleaned.title() if cleaned else "Uncategorized"


class TellerConnector:
    """Strictly read-only (GET-only) Teller.io US open-banking mTLS connector."""

    connector_type = "teller"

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
        has_token = self.secrets.has_secret(inst_id, "access_token")
        has_cert = self.secrets.has_secret(inst_id, "cert_pem")
        has_key = self.secrets.has_secret(inst_id, "key_pem")
        ok = has_token and has_cert and has_key
        return HealthStatus(
            institution_id=inst_id,
            ok=ok,
            has_credentials=ok,
            message=(
                "Deprecated: Teller.io shut down its API in July 2026; migrate to Plaid or SimpleFIN Bridge "
                "(stored mTLS credentials present)."
                if ok
                else "Deprecated: Teller.io shut down its API in July 2026; migrate to Plaid ('plaid') or SimpleFIN Bridge ('simplefin')."
            ),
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
        access_token = self.secrets.get_secret(inst_id, "access_token")
        cert_pem = self.secrets.get_secret(inst_id, "cert_pem")
        key_pem = self.secrets.get_secret(inst_id, "key_pem")

        if not access_token or not cert_pem or not key_pem:
            return SyncResult(
                institution_id=inst_id,
                status="needs_consent",
                error="Teller credentials missing ('access_token', 'cert_pem', and 'key_pem' required in OS Keyring).",
            )

        try:
            api_base = validate_secure_endpoint_url(
                str(cfg.get("api_base_url") or DEFAULT_TELLER_API_BASE),
                allow_localhost=True,
            ).rstrip("/")
            tx_count = max(1, min(int(cfg.get("tx_count") or DEFAULT_TX_COUNT), 1000))
            verify_opt: ssl.SSLContext | bool = (
                True if self._transport is not None else _create_mtls_context(cert_pem, key_pem)
            )
        except Exception as exc:  # noqa: BLE001
            err = redact_secrets(f"Teller mTLS configuration error: {type(exc).__name__}: {exc}")
            return SyncResult(institution_id=inst_id, status="error", error=err)

        auth = httpx.BasicAuth(access_token, "")
        fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
        as_of_today = utc_now_iso()[:10]
        warnings: list[str] = []
        accounts_to_persist: list[dict[str, Any]] = []
        txs_to_persist: list[dict[str, Any]] = []

        try:
            async with httpx.AsyncClient(
                timeout=20.0,
                verify=verify_opt,
                transport=self._transport,
            ) as client:
                acct_resp = await client.get(f"{api_base}/accounts", auth=auth, headers={"Accept": "application/json"})
                if acct_resp.status_code in {401, 403}:
                    return SyncResult(
                        institution_id=inst_id,
                        status="needs_consent",
                        error=f"Teller rejected access token (HTTP {acct_resp.status_code}); reconnect enrollment.",
                    )
                acct_resp.raise_for_status()
                raw_accounts = acct_resp.json()
                if not isinstance(raw_accounts, list):
                    raw_accounts = []

                for raw_acct in raw_accounts:
                    if not isinstance(raw_acct, dict):
                        continue
                    ext_acct_id = str(raw_acct.get("id") or "").strip()
                    if not ext_acct_id:
                        continue
                    safe_acct_seg = quote(ext_acct_id, safe="")

                    account_type, tax_bucket = _classify_teller_account(raw_acct)
                    last_four = str(raw_acct.get("last_four") or "").strip()
                    masked_slug = (
                        f"{inst_id}_teller_{last_four[-4:]}"
                        if last_four
                        else (mask_account_identifier(ext_acct_id, prefix=f"{inst_id}_teller") or f"{inst_id}_acct")
                    )
                    local_account_id = f"{inst_id}:{masked_slug}"
                    safe_name = _mask_digits(str(raw_acct.get("name") or f"Teller {account_type.title()}"))
                    ccy = str(raw_acct.get("currency") or "USD").upper()

                    # GET account balance
                    bal_resp = await client.get(
                        f"{api_base}/accounts/{safe_acct_seg}/balances",
                        auth=auth,
                        headers={"Accept": "application/json"},
                    )
                    if bal_resp.status_code in {401, 403}:
                        return SyncResult(
                            institution_id=inst_id,
                            status="needs_consent",
                            error=f"Teller rejected balances request (HTTP {bal_resp.status_code}); reconnect enrollment.",
                        )
                    bal_resp.raise_for_status()
                    bal_parsed = bal_resp.json()
                    bal_body = bal_parsed if isinstance(bal_parsed, dict) else {}

                    if account_type == "credit_card":
                        # For credit cards, ONLY use `ledger` (owed amount); NEVER negate `available` credit limit!
                        if bal_body.get("ledger") is None:
                            balance_local = 0.0
                            warnings.append(
                                f"Teller omitted 'ledger' balance for credit card '{safe_name}'; defaulted to 0.00 "
                                "(skipped 'available' credit limit)."
                            )
                        else:
                            balance_local = -_safe_float(bal_body.get("ledger"), 0.0)
                    else:
                        raw_dep_bal = (
                            bal_body.get("ledger")
                            if bal_body.get("ledger") is not None
                            else bal_body.get("available")
                        )
                        balance_local = _safe_float(raw_dep_bal, 0.0)

                    accounts_to_persist.append(
                        {
                            "id": local_account_id,
                            "institution_id": inst_id,
                            "external_id": masked_slug,
                            "name": safe_name,
                            "account_type": account_type,
                            "tax_bucket": tax_bucket,
                            "currency": ccy,
                            "balance_local": round(balance_local, 2),
                            "balance_as_of": as_of_today,
                        }
                    )

                    # GET account transactions
                    tx_resp = await client.get(
                        f"{api_base}/accounts/{safe_acct_seg}/transactions",
                        params={"count": str(tx_count)},
                        auth=auth,
                        headers={"Accept": "application/json"},
                    )
                    if tx_resp.status_code in {401, 403}:
                        return SyncResult(
                            institution_id=inst_id,
                            status="needs_consent",
                            error=f"Teller rejected transactions request (HTTP {tx_resp.status_code}); reconnect enrollment.",
                        )
                    tx_resp.raise_for_status()
                    raw_txs = tx_resp.json()
                    if not isinstance(raw_txs, list):
                        raw_txs = []

                    for raw_tx in raw_txs:
                        if not isinstance(raw_tx, dict):
                            continue
                        booking_date = str(raw_tx.get("date") or as_of_today)[:10]
                        amt_local = _safe_float(raw_tx.get("amount"), 0.0)
                        status_l = str(raw_tx.get("status") or "").lower()
                        is_pending = status_l == "pending"

                        raw_details = raw_tx.get("details")
                        details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
                        raw_counterparty = details.get("counterparty")
                        counterparty: dict[str, Any] = raw_counterparty if isinstance(raw_counterparty, dict) else {}
                        merchant = _mask_digits(
                            str(counterparty.get("name") or raw_tx.get("description") or "Transaction")
                        )[:120]
                        description = _mask_digits(str(raw_tx.get("description") or merchant))[:240]
                        category = _format_teller_category(details.get("category"))
                        tx_type = "pending" if is_pending else ("income" if amt_local > 0.0 else "spend")

                        ext_tx_id = str(raw_tx.get("id") or "").strip()
                        if not ext_tx_id:
                            digest = hashlib.sha256(
                                f"{local_account_id}|{booking_date}|{amt_local:.2f}|{merchant}".encode("utf-8")
                            ).hexdigest()[:24]
                            ext_tx_id = f"tl_{digest}"

                        amt_usd, _ = repo.convert_to_usd(amt_local, ccy)
                        amt_eur = (amt_usd / fx_rate) if fx_rate > 0 else amt_usd
                        txs_to_persist.append(
                            {
                                "account_id": local_account_id,
                                "external_tx_id": ext_tx_id,
                                "booking_date": booking_date,
                                "amount_local": round(amt_local, 2),
                                "currency": ccy,
                                "amount_usd": round(amt_usd, 2),
                                "amount_eur": round(amt_eur, 2),
                                "merchant": merchant,
                                "description": description,
                                "category": category,
                                "tx_type": tx_type,
                                "source": "teller",
                            }
                        )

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
            err = redact_secrets(f"Teller sync failed: {type(exc).__name__}: {exc}") or "Teller sync error"
            if access_token and len(access_token) >= 3:
                err = err.replace(access_token, "[REDACTED]")
            return SyncResult(institution_id=inst_id, status="error", error=err, warnings=warnings)
