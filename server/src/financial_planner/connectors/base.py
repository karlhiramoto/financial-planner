"""Base read-only connector protocol and VPN-safe, daily-cached SyncOrchestrator."""

from __future__ import annotations

import os
import re
from datetime import datetime, UTC
from typing import Any, Literal, Protocol, overload
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field, PrivateAttr

from ..db.repository import LedgerRepository, utc_now_iso
from ..profile import UserProfile, resolve_expected_ip_countries
from ..secrets import KeyringStatus, format_keyring_unavailable_message, get_secret_store_status
from .residual_cash import ResidualCashWatch

URL_CREDS_RE = re.compile(r"(https?://)([^/\s:@]+:[^/\s@]+@)", re.IGNORECASE)
AUTH_HEADER_RE = re.compile(r"((?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
QUERY_SECRET_RE = re.compile(
    r"([?&](?:t|token|access_token|refresh_token|id_token|public_token|link_token|api_key|apikey|secret|client_secret|sandbox_secret|password|key|code|session_id)=)[^&\s]+",
    re.IGNORECASE,
)
JSON_SECRET_RE = re.compile(
    r"""(["'](?:access_token|refresh_token|id_token|public_token|link_token|client_secret|sandbox_secret|secret|session_id|token|api_key|password|private_key(?:_pem)?)["']\s*:\s*)(?:"(?:[^"\\]|\\.)+"|'(?:[^'\\]|\\.)+')""",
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
    out = JSON_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(0)[-1]}[REDACTED]{m.group(0)[-1]}", out)
    return out


def allow_local_api_base() -> bool:
    """Return True only when local API/MCP base URLs are explicitly enabled for dev/testing."""
    return os.environ.get("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", "").strip() == "1"


def validate_pinned_endpoint_url(
    url: str,
    *,
    allowed_host_suffixes: tuple[str, ...],
    allow_query_fragment: bool = False,
) -> str:
    """Validate an external financial API/MCP URL against an explicit host allowlist.

    Localhost HTTP/HTTPS endpoints are permitted ONLY when
    ``FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE=1`` is explicitly set.
    """
    allow_local = allow_local_api_base()
    allowed = allowed_host_suffixes + ("127.0.0.1", "localhost", "::1") if allow_local else allowed_host_suffixes
    return validate_secure_endpoint_url(
        url,
        allow_localhost=allow_local,
        allowed_host_suffixes=allowed,
        allow_query_fragment=allow_query_fragment,
    )


def validate_secure_endpoint_url(
    url: str,
    *,
    allow_localhost: bool = True,
    allowed_host_suffixes: tuple[str, ...] | None = None,
    allow_query_fragment: bool = True,
) -> str:
    """Validate that an external financial API/MCP URL uses HTTPS (or localhost for local tests) with no embedded creds."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Endpoint URL must include a valid hostname.")
    if re.search(r"[\x00-\x1f\x7f\s\\]", cleaned):
        raise ValueError("Endpoint URL must not contain control characters, whitespace, or backslashes.")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Endpoint URL must include a valid hostname.")
    if "@" in (parsed.netloc or "") or parsed.username is not None or parsed.password is not None:
        raise ValueError("Endpoint URL must not contain embedded userinfo credentials.")

    is_local = host in {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme == "https":
        pass
    elif allow_localhost and parsed.scheme == "http" and is_local:
        pass
    else:
        raise ValueError("Endpoint URL must use HTTPS (or http://localhost / http://127.0.0.1 for local testing).")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Endpoint URL has an invalid port number.") from exc
    if not is_local and allowed_host_suffixes is not None and port is not None and port != 443:
        raise ValueError(f"Non-default port '{port}' is not permitted for remote endpoint URLs.")

    if not allow_query_fragment and (
        parsed.params or parsed.query or parsed.fragment or any(ch in cleaned for ch in ("?", "#", ";"))
    ):
        raise ValueError("Endpoint URL must not contain query parameters, path params, or fragments.")

    if allowed_host_suffixes is not None:
        matched = False
        for suffix in allowed_host_suffixes:
            sfx = suffix.lower()
            if sfx.startswith("."):
                # Leading-dot suffixes match subdomains only (never bare marketing apexes like ibkr.com).
                if host.endswith(sfx) and len(host) > len(sfx):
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
    # Internal per-sync metadata (never serialized in model_dump): accounts whose residual cash
    # `balance_local` was inferred while non-cash holdings were unpriced (e.g. Plaid without cash-equiv).
    _residual_cash_unpriced_accounts: list[str] = PrivateAttr(default_factory=list)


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
        *,
        is_demo: bool = False,
    ) -> None:
        self.repo = repo
        self.profile = profile
        self.connectors: dict[str, BaseConnector] = connectors or {}
        self.ip_checker = ip_checker or IpCountryChecker()
        self.is_demo = bool(is_demo)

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
        ref_now = now or datetime.now(UTC)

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

        # Run non-market_data institutions first so `market_data_global` prices any freshly synced
        # holdings when both are requested together (e.g., institution_ids=["robinhood", "market_data_global"]).
        targets = [t for t in targets if t["connector_type"] != "market_data"] + [
            t for t in targets if t["connector_type"] == "market_data"
        ]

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
        market_data_synced_ok = False
        market_data_attempted_ids: set[str] = set()
        market_data_result_idx: dict[str, int] = {}
        checked_secret_stores: dict[int, KeyringStatus] = {}
        residual_cash = ResidualCashWatch(self.repo)
        pre_sync_prices = self.repo.snapshot_known_holding_prices()

        residual_cash.seed_persisted()

        for inst in targets:
            inst_id = inst["id"]
            if not force and self.repo.is_institution_fresh(inst, now=ref_now):
                res = SyncResult(
                    institution_id=inst_id,
                    status="skipped_fresh",
                    warnings=[f"Synced within last {inst['sync_cadence_hours']}h; pass force=True to refresh."],
                    synced_at=inst.get("last_synced_at") or utc_now_iso(),
                )
                if inst["connector_type"] == "market_data":
                    market_data_result_idx[inst_id] = len(results)
                results.append(res)
                continue

            if self.profile.ip_preflight_enabled and not skip_vpn_check and inst["require_vpn_match"]:
                expected = resolve_expected_ip_countries(self.profile.country_groups, inst["country_group"])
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

            conn_secrets = getattr(connector, "secrets", None)
            if conn_secrets is not None:
                store_key = id(conn_secrets)
                kr_status = checked_secret_stores.get(store_key)
                if kr_status is None:
                    kr_status = get_secret_store_status(conn_secrets)
                    checked_secret_stores[store_key] = kr_status
                if not kr_status["available"]:
                    had_errors = True
                    msg = format_keyring_unavailable_message(kr_status, action=f"sync '{inst['name']}'")
                    self.repo.update_institution_sync_state(inst_id, status="error", error=msg)
                    results.append(SyncResult(institution_id=inst_id, status="error", error=msg))
                    continue

            try:
                if inst["connector_type"] == "market_data":
                    market_data_attempted_ids.add(inst_id)
                if inst["connector_type"] == "market_data" and hasattr(connector, "resolve_unpriced_holdings"):
                    res = await connector.sync(inst, self.repo, force=force, fallback_prices=pre_sync_prices)  # type: ignore[call-arg]
                else:
                    res = await connector.sync(inst, self.repo, force=force)
                residual_accts = list(getattr(res, "_residual_cash_unpriced_accounts", []) or [])
                safe_err = redact_secrets(res.error)
                safe_warns = [redact_secrets(w) or w for w in res.warnings]
                if safe_err != res.error or safe_warns != res.warnings:
                    res = res.model_copy(update={"error": safe_err, "warnings": safe_warns})
                if res.status == "ok" and inst["connector_type"] != "market_data":
                    residual_cash.record_ok_sync(inst_id, residual_accts)
                self.repo.update_institution_sync_state(
                    inst_id,
                    status=res.status,
                    synced_at=res.synced_at if res.status == "ok" else None,
                    error=res.error,
                )
                if res.status == "error":
                    had_errors = True
                elif res.status == "ok" and inst["connector_type"] == "market_data":
                    market_data_synced_ok = True
                if inst["connector_type"] == "market_data":
                    market_data_result_idx[inst_id] = len(results)
                results.append(res)
            except Exception as exc:  # noqa: BLE001
                had_errors = True
                err_msg = redact_secrets(f"{type(exc).__name__}: {exc}") or "Sync error"
                self.repo.update_institution_sync_state(inst_id, status="error", error=err_msg)
                if inst["connector_type"] == "market_data":
                    market_data_result_idx[inst_id] = len(results)
                results.append(SyncResult(institution_id=inst_id, status="error", error=err_msg))

        # Auto-unblock unpriced holdings in institutions that actually synced `ok` via
        # `market_data_global` (GLOBAL, no VPN) or offline last-known-price fallback.
        synced_inst_ids = {r.institution_id for r in results if r.status == "ok"}
        if synced_inst_ids and not market_data_synced_ok:
            from .market_data import (  # noqa: PLC0415
                apply_last_known_price_fallback,
                is_market_quoteable_holding,
                is_unpriced_holding,
            )

            def _belongs_to_synced_inst(holding: dict[str, Any]) -> bool:
                return (
                    str(holding.get("institution_id") or "") in synced_inst_ids
                    or str(holding.get("origin_institution_id") or "") in synced_inst_ids
                )

            unpriced = [
                h
                for h in self.repo.list_latest_holdings(primary_only=False)
                if _belongs_to_synced_inst(h) and is_unpriced_holding(h)
            ]
            if unpriced:
                has_quoteable = any(is_market_quoteable_holding(h) for h in unpriced)
                all_insts = self.repo.list_institutions(enabled_only=False)
                md_inst = next(
                    (i for i in all_insts if i["id"] == "market_data_global"),
                    next((i for i in all_insts if i["connector_type"] == "market_data"), None),
                )
                md_connector = self.connectors.get("market_data")
                md_id_opt = str(md_inst["id"]) if md_inst else None
                md_already_attempted = bool(md_id_opt and md_id_opt in market_data_attempted_ids)

                def _store_md_result(mid: str, res_obj: SyncResult) -> None:
                    if mid in market_data_result_idx:
                        results[market_data_result_idx[mid]] = res_obj
                    else:
                        market_data_result_idx[mid] = len(results)
                        results.append(res_obj)

                demo_blocks_live_network = bool(
                    self.is_demo and getattr(md_connector, "uses_live_network", False)
                )

                if (
                    has_quoteable
                    and md_inst
                    and md_id_opt
                    and not md_already_attempted
                    and bool(md_inst.get("enabled", True))
                    and md_connector is not None
                    and not demo_blocks_live_network
                ):
                    md_id = md_id_opt
                    try:
                        md_is_fresh = self.repo.is_institution_fresh(md_inst, now=ref_now)
                        if not md_is_fresh:
                            if hasattr(md_connector, "resolve_unpriced_holdings"):
                                md_res = await md_connector.sync(
                                    md_inst, self.repo, force=True, fallback_prices=pre_sync_prices  # type: ignore[call-arg]
                                )
                            else:
                                md_res = await md_connector.sync(md_inst, self.repo, force=True)
                            safe_err = redact_secrets(md_res.error)
                            safe_warns = [redact_secrets(w) or w for w in md_res.warnings]
                            md_res = md_res.model_copy(update={"error": safe_err, "warnings": safe_warns})
                            self.repo.update_institution_sync_state(
                                md_id,
                                status=md_res.status,
                                synced_at=md_res.synced_at if md_res.status == "ok" else None,
                                error=md_res.error,
                            )
                        elif hasattr(md_connector, "resolve_unpriced_holdings"):
                            md_res = await md_connector.resolve_unpriced_holdings(
                                md_inst,
                                self.repo,
                                unpriced_holdings=unpriced,
                                fallback_prices=pre_sync_prices,
                            )
                            md_res = md_res.model_copy(
                                update={
                                    "error": redact_secrets(md_res.error),
                                    "warnings": [redact_secrets(w) or w for w in md_res.warnings],
                                }
                            )
                        else:
                            md_res = await md_connector.sync(md_inst, self.repo, force=True)
                            md_res = md_res.model_copy(
                                update={
                                    "error": redact_secrets(md_res.error),
                                    "warnings": [redact_secrets(w) or w for w in md_res.warnings],
                                }
                            )

                        # Catch any holdings still unpriced after a generic/stub market_data connector
                        still_unpriced = [
                            h
                            for h in self.repo.list_latest_holdings(primary_only=False)
                            if _belongs_to_synced_inst(h) and is_unpriced_holding(h)
                        ]
                        if still_unpriced and not hasattr(md_connector, "resolve_unpriced_holdings"):
                            fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                                self.repo,
                                still_unpriced,
                                pre_snapshot=pre_sync_prices,
                                reason="market_data_global returned no quote",
                            )
                            merged_warnings = list(md_res.warnings)
                            for w in fb_warnings:
                                if w not in merged_warnings:
                                    merged_warnings.append(w)
                            md_res = md_res.model_copy(
                                update={
                                    "holdings_updated": md_res.holdings_updated + fb_updated,
                                    "warnings": merged_warnings,
                                }
                            )

                        if md_res.status == "error":
                            had_errors = True
                        _store_md_result(md_id, md_res)
                    except Exception as exc:  # noqa: BLE001
                        err_msg = redact_secrets(f"{type(exc).__name__}: {exc}") or "Market data price unblock failed"
                        # Re-query SQLite so holdings already priced before the crash are never overwritten
                        # by stale fallback prices from the pre-call `unpriced` snapshot.
                        target_keys = {
                            (str(h["account_id"]), str(h["normalized_ticker"]))
                            for h in unpriced
                        }
                        still_unpriced_after_crash = [
                            h
                            for h in self.repo.list_latest_holdings(primary_only=False)
                            if (str(h["account_id"]), str(h["normalized_ticker"])) in target_keys
                            and is_unpriced_holding(h)
                        ]
                        fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                            self.repo,
                            still_unpriced_after_crash,
                            pre_snapshot=pre_sync_prices,
                            reason=f"market_data_global error: {err_msg}",
                        )
                        if still_unpriced_after_crash and fb_updated >= len(still_unpriced_after_crash):
                            _store_md_result(
                                md_id,
                                SyncResult(
                                    institution_id=md_id,
                                    status="ok",
                                    holdings_updated=fb_updated,
                                    warnings=[f"market_data_global failed ({err_msg}); applied last known prices.", *fb_warnings],
                                ),
                            )
                        else:
                            had_errors = True
                            self.repo.update_institution_sync_state(md_id, status="error", error=err_msg)
                            _store_md_result(
                                md_id,
                                SyncResult(
                                    institution_id=md_id,
                                    status="error",
                                    holdings_updated=fb_updated,
                                    warnings=(
                                        [f"market_data_global failed ({err_msg}); partial last-known-price fallback applied.", *fb_warnings]
                                        if fb_updated > 0
                                        else fb_warnings
                                    ),
                                    error=err_msg,
                                ),
                            )
                else:
                    reason = (
                        "non-market holding"
                        if not has_quoteable
                        else (
                            "demo mode offline fallback"
                            if demo_blocks_live_network
                            else (
                                "market_data_global failed earlier in sync"
                                if md_already_attempted
                                else (
                                    "market_data_global disabled"
                                    if md_inst and not bool(md_inst.get("enabled", True))
                                    else "market_data_global unavailable"
                                )
                            )
                        )
                    )
                    fb_updated, fb_warnings, fb_by_inst = apply_last_known_price_fallback(
                        self.repo,
                        unpriced,
                        pre_snapshot=pre_sync_prices,
                        reason=reason,
                    )
                    if md_already_attempted and md_id_opt and md_id_opt in market_data_result_idx:
                        existing_md = results[market_data_result_idx[md_id_opt]]
                        merged_md_warns = list(existing_md.warnings)
                        for w in fb_warnings:
                            if w not in merged_md_warns:
                                merged_md_warns.append(w)
                        results[market_data_result_idx[md_id_opt]] = existing_md.model_copy(
                            update={
                                "holdings_updated": existing_md.holdings_updated + fb_updated,
                                "warnings": merged_md_warns,
                            }
                        )
                    elif fb_warnings or fb_updated > 0:
                        attached: set[str] = set()
                        attached_warnings: set[str] = set()
                        for idx, r in enumerate(results):
                            inst_warns = fb_by_inst.get(r.institution_id)
                            if inst_warns:
                                merged = list(r.warnings)
                                for w in inst_warns:
                                    if w not in merged:
                                        merged.append(w)
                                    attached_warnings.add(w)
                                results[idx] = r.model_copy(update={"warnings": merged})
                                attached.add(r.institution_id)
                        unattached = [
                            w
                            for iid, ws in fb_by_inst.items()
                            if iid not in attached
                            for w in ws
                            if w not in attached_warnings
                        ]
                        if unattached and results:
                            merged = list(results[-1].warnings)
                            for w in unattached:
                                if w not in merged:
                                    merged.append(w)
                            results[-1] = results[-1].model_copy(update={"warnings": merged})

        # Reconcile inferred residual cash on Plaid investment accounts whose unpriced holdings were
        # just priced by `market_data_global` or offline fallback (this sync or a carried-over one).
        if residual_cash:
            reconcile_warns_by_inst = residual_cash.reconcile()
            for inst_owner, r_warns in reconcile_warns_by_inst.items():
                if not r_warns or not results:
                    continue
                target_idx = next(
                    (i for i, r in enumerate(results) if r.institution_id == inst_owner),
                    len(results) - 1,
                )
                merged_w = list(results[target_idx].warnings)
                for w in r_warns:
                    if w not in merged_w:
                        merged_w.append(w)
                results[target_idx] = results[target_idx].model_copy(update={"warnings": merged_w})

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
