"""Base read-only connector protocol and VPN-safe, daily-cached SyncOrchestrator."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal, Protocol, overload
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from ..db.repository import LedgerRepository, utc_now_iso
from ..profile import UserProfile

URL_CREDS_RE = re.compile(r"(https?://)([^/\s:@]+:[^/\s@]+@)", re.IGNORECASE)
AUTH_HEADER_RE = re.compile(r"((?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
QUERY_SECRET_RE = re.compile(
    r"([?&](?:t|token|access_token|refresh_token|api_key|apikey|secret|password|key)=)[^&\s]+",
    re.IGNORECASE,
)
JSON_SECRET_RE = re.compile(
    r'("(?:access_token|refresh_token|client_secret|token|api_key|password|private_key(?:_pem)?)"\s*:\s*")[^"]+(")',
    re.IGNORECASE,
)


@overload
def redact_secrets(text: str) -> str: ...


@overload
def redact_secrets(text: None) -> None: ...


def redact_secrets(text: str | None) -> str | None:
    """Strip embedded URL credentials, Bearer/Basic tokens, JSON secrets, and secret query parameters."""
    if not text:
        return text
    out = URL_CREDS_RE.sub(r"\1[REDACTED]@", text)
    out = AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    out = QUERY_SECRET_RE.sub(r"\1[REDACTED]", out)
    out = JSON_SECRET_RE.sub(r"\1[REDACTED]\2", out)
    return out


def validate_secure_endpoint_url(
    url: str,
    *,
    allow_localhost: bool = True,
    allowed_host_suffixes: tuple[str, ...] | None = None,
) -> str:
    """Validate that an external financial API/MCP URL uses HTTPS (or localhost for local tests) with no embedded creds."""
    cleaned = str(url or "").strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Endpoint URL must include a valid hostname.")
    if parsed.username or parsed.password:
        raise ValueError("Endpoint URL must not contain embedded userinfo credentials.")

    is_local = host in {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme == "https":
        pass
    elif allow_localhost and parsed.scheme == "http" and is_local:
        pass
    else:
        raise ValueError("Endpoint URL must use HTTPS (or http://localhost / http://127.0.0.1 for local testing).")

    if allowed_host_suffixes is not None:
        matched = False
        for suffix in allowed_host_suffixes:
            sfx = suffix.lower()
            if sfx.startswith("."):
                if host == sfx.lstrip(".") or host.endswith(sfx):
                    matched = True
                    break
            elif host == sfx:
                matched = True
                break
        if not matched:
            raise ValueError(f"Endpoint host '{host}' is not permitted for this connector.")

    return cleaned


class HealthStatus(BaseModel):
    institution_id: str
    ok: bool
    has_credentials: bool
    message: str = ""
    consent_expires_at: str | None = None


class SyncResult(BaseModel):
    institution_id: str
    status: Literal["ok", "skipped_fresh", "needs_consent", "vpn_mismatch", "error"]
    accounts_updated: int = 0
    holdings_updated: int = 0
    transactions_added: int = 0
    documents_ingested: int = 0
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    synced_at: str = Field(default_factory=utc_now_iso)


class BaseConnector(Protocol):
    connector_type: str

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus: ...

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult: ...


class IpCountryChecker:
    """Opt-in outbound IP country detector for VPN pre-flight safety checks."""

    def __init__(self, endpoint: str = "https://api.country.is", timeout_s: float = 3.0) -> None:
        self.endpoint = endpoint
        self.timeout_s = timeout_s

    async def detect_country(self) -> str | None:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.get(self.endpoint)
                resp.raise_for_status()
                payload = resp.json()
                code = str(payload.get("country") or "").strip().upper()
                return code if len(code) == 2 else None
        except Exception:  # noqa: BLE001
            return None


class SyncOrchestrator:
    """Coordinates country/VPN-partitioned, 24h-cached, strictly on-demand syncs."""

    def __init__(
        self,
        repo: LedgerRepository,
        profile: UserProfile,
        connectors: dict[str, BaseConnector] | None = None,
        ip_checker: IpCountryChecker | None = None,
    ) -> None:
        self.repo = repo
        self.profile = profile
        self.connectors: dict[str, BaseConnector] = connectors or {}
        self.ip_checker = ip_checker or IpCountryChecker()

    def register(self, connector: BaseConnector) -> None:
        self.connectors[connector.connector_type] = connector

    async def run_sync(
        self,
        *,
        country: str | None = None,
        institution_ids: list[str] | None = None,
        force: bool = False,
        skip_vpn_check: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        started_at = utc_now_iso()
        ref_now = now or datetime.now(timezone.utc)

        all_enabled = self.repo.list_institutions(enabled_only=True)
        if institution_ids:
            id_set = set(institution_ids)
            targets = [i for i in all_enabled if i["id"] in id_set]
            scope_type = "institution"
            scope_value = ",".join(sorted(id_set))
        elif country:
            targets = [i for i in all_enabled if i["country_group"].upper() == country.upper()]
            scope_type = "country"
            scope_value = country.upper()
        else:
            targets = [i for i in all_enabled if i["country_group"].upper() == "GLOBAL"]
            scope_type = "country"
            scope_value = "GLOBAL"

        detected_country: str | None = None
        needs_ip_check = (
            self.profile.ip_preflight_enabled
            and not skip_vpn_check
            and any(t["require_vpn_match"] for t in targets)
        )
        if needs_ip_check:
            detected_country = await self.ip_checker.detect_country()

        results: list[SyncResult] = []
        blocked_any_vpn = False
        had_errors = False

        for inst in targets:
            inst_id = inst["id"]
            if not force and self.repo.is_institution_fresh(inst, now=ref_now):
                res = SyncResult(
                    institution_id=inst_id,
                    status="skipped_fresh",
                    warnings=[f"Synced within last {inst['sync_cadence_hours']}h; pass force=True to refresh."],
                    synced_at=inst.get("last_synced_at") or utc_now_iso(),
                )
                results.append(res)
                continue

            if self.profile.ip_preflight_enabled and not skip_vpn_check and inst["require_vpn_match"]:
                group_cfg = self.profile.country_groups.get(inst["country_group"].upper())
                expected = [c.upper() for c in (group_cfg.expected_ip_countries if group_cfg else [inst["country_group"]])]
                if expected and detected_country not in expected:
                    blocked_any_vpn = True
                    msg = (
                        f"VPN pre-flight blocked '{inst['name']}': detected IP country "
                        f"'{detected_country or 'UNKNOWN'}' does not match required {expected}. "
                        f"Connect to a {inst['country_group']} VPN first or pass skip_vpn_check=True."
                    )
                    self.repo.update_institution_sync_state(inst_id, status="vpn_mismatch", error=msg)
                    results.append(SyncResult(institution_id=inst_id, status="vpn_mismatch", error=msg))
                    continue

            connector = self.connectors.get(inst["connector_type"])
            if connector is None:
                msg = (
                    f"Connector driver '{inst['connector_type']}' is not yet active in this phase or "
                    "requires statement/browser sync."
                )
                results.append(
                    SyncResult(
                        institution_id=inst_id,
                        status="needs_consent",
                        warnings=[msg],
                    )
                )
                continue

            try:
                res = await connector.sync(inst, self.repo, force=force)
                safe_err = redact_secrets(res.error)
                if safe_err != res.error:
                    res = res.model_copy(update={"error": safe_err})
                self.repo.update_institution_sync_state(
                    inst_id,
                    status=res.status,
                    synced_at=res.synced_at if res.status == "ok" else None,
                    error=res.error,
                )
                if res.status == "error":
                    had_errors = True
                results.append(res)
            except Exception as exc:  # noqa: BLE001
                had_errors = True
                err_msg = redact_secrets(f"{type(exc).__name__}: {exc}") or "Sync error"
                self.repo.update_institution_sync_state(inst_id, status="error", error=err_msg)
                results.append(SyncResult(institution_id=inst_id, status="error", error=err_msg))

        overall = "blocked_vpn" if blocked_any_vpn and not any(r.status == "ok" for r in results) else (
            "partial" if (had_errors or blocked_any_vpn) else "ok"
        )
        finished_at = utc_now_iso()
        summary = {
            "scope_type": scope_type,
            "scope_value": scope_value,
            "detected_ip_country": detected_country,
            "overall_status": overall,
            "results": [r.model_dump() for r in results],
        }
        self.repo.record_sync_run(
            started_at=started_at,
            finished_at=finished_at,
            scope_type=scope_type,
            scope_value=scope_value,
            detected_ip_country=detected_country,
            status=overall,
            summary=summary,
        )
        return summary
