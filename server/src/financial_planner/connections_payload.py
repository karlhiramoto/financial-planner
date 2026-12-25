"""Connections status payload shared by the dashboard, sync and backup tool groups.

`_credentials_present` and the `_build_connections_payload` closure moved verbatim from `main`
(Phase 5.12). `main.create_server` builds the closure with `make_connections_payload_builder(runtime)`
and hands it to every tool group as `ToolContext.build_connections_payload`.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

from .backup import (
    build_credential_setup_checklist,
    list_available_backups,
    summarize_credential_checklist,
)
from .connectors.enable_banking import (
    SHARED_ENABLE_BANKING_SECRET_ID,
    validate_enable_banking_app_id,
)
from .connectors.oauth import parse_oauth_token_json
from .connectors.plaid import (
    SHARED_PLAID_SECRET_ID,
    get_shared_plaid_status,
    plaid_access_token_matches_environment,
    resolve_plaid_credentials,
    validate_plaid_client_id,
    validate_plaid_environment,
    validate_plaid_secret,
)
from .constants import MODEL_PUBLIC_CONFIG_KEYS, UI_EDITABLE_CONFIG_KEYS
from .db.migrations import CURRENT_SCHEMA_VERSION
from .runtime import AppRuntime
from .secrets import SecretStore, get_secret_store_status, non_blocking_read_view
from .updater import get_cached_update_status


def read_local_plugin_update(runtime: AppRuntime) -> dict[str, Any] | None:
    """Read strictly local, zero-network plugin version & cached update status."""
    try:
        plugin_update: dict[str, Any] | None = get_cached_update_status(
            runtime.data_dir,
            auto_check_updates=runtime.live_profile.auto_check_updates,
        )
        if plugin_update is not None:
            if not runtime.host.allow_self_update:
                plugin_update["install_mode"] = "marketplace_readonly"
                plugin_update["can_self_update"] = False
            if runtime.demo:
                plugin_update["should_auto_check"] = False
        return plugin_update
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning("Could not read cached plugin update status: %s", exc)
        return None


class ConnectionsPayloadBuilder(Protocol):
    def __call__(
        self,
        country: str | None = None,
        *,
        include_ui_config: bool = False,
    ) -> dict[str, Any]: ...


def _credentials_present(
    inst: dict[str, Any],
    secrets: SecretStore,
    *,
    shared_eb_has_key: bool | None = None,
    shared_eb_app_id: str | None = None,
    has_eb_session: bool | None = None,
    shared_plaid_client_id: str | None = None,
    shared_plaid_secret: str | None = None,
    shared_plaid_sandbox_secret: str | None = None,
) -> bool:
    connector_type = str(inst["connector_type"])
    inst_id = str(inst["id"])
    cfg = inst.get("config") or {}
    if connector_type in {"market_data", "sheets_bootstrap", "manual", "browser_fallback"}:
        return True
    if connector_type == "simplefin":
        return secrets.has_secret(inst_id, "access_url") or secrets.has_secret(inst_id, "setup_token")
    if connector_type == "plaid":
        try:
            env = validate_plaid_environment(cfg.get("environment"))
            cid, sec, access_tok = resolve_plaid_credentials(
                secrets,
                inst_id,
                cfg,
                environment=env,
                shared_client_id=shared_plaid_client_id,
                shared_secret=shared_plaid_secret,
                shared_sandbox_secret=shared_plaid_sandbox_secret,
            )
            if not plaid_access_token_matches_environment(access_tok, env):
                return False
            validate_plaid_client_id(cid)
            validate_plaid_secret(sec)
        except ValueError:
            return False
        return True
    if connector_type == "enable_banking":
        is_shared = inst_id == SHARED_ENABLE_BANKING_SECRET_ID
        sess_ok = (
            has_eb_session
            if has_eb_session is not None
            else bool(secrets.has_secret(inst_id, "session_id") or str(cfg.get("session_id") or "").strip())
        )
        if not sess_ok:
            return False
        shared_key_ok = (
            shared_eb_has_key
            if shared_eb_has_key is not None
            else secrets.has_secret(SHARED_ENABLE_BANKING_SECRET_ID, "private_key_pem")
        )
        key_ok = shared_key_ok if is_shared else (secrets.has_secret(inst_id, "private_key_pem") or shared_key_ok)
        if not key_ok:
            return False
        cfg_app_id = str(cfg.get("application_id") or cfg.get("app_id") or "").strip()
        if cfg_app_id:
            app_id = cfg_app_id
        elif is_shared:
            app_id = (
                shared_eb_app_id
                if shared_eb_app_id is not None
                else str(secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "app_id") or "").strip()
            )
        else:
            per_inst_app = str(secrets.get_secret(inst_id, "app_id") or "").strip()
            if per_inst_app:
                app_id = per_inst_app
            else:
                app_id = (
                    shared_eb_app_id
                    if shared_eb_app_id is not None
                    else str(secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "app_id") or "").strip()
                )
        try:
            validate_enable_banking_app_id(app_id)
        except ValueError:
            return False
        return True
    key_map: dict[str, tuple[str, str]] = {
        "ibkr_flex": (inst_id, "token"),
        "ibkr_mcp": (inst_id, "oauth_token_json"),
        "robinhood_mcp": (inst_id, "oauth_token_json"),
        "schwab_api": (inst_id, "oauth_token_json"),
        "schwab_mcp": (inst_id, "oauth_token_json"),
        "teller": (inst_id, "access_token"),
        "gdrive_folder": ("gdrive_oauth", "token_json"),
    }
    pair = key_map.get(connector_type)
    if not pair or not secrets.has_secret(pair[0], pair[1]):
        return False
    if connector_type == "robinhood_mcp":
        tok = parse_oauth_token_json(secrets.get_secret(inst_id, "oauth_token_json"))
        return bool(tok and (str(tok.get("access_token") or "").strip() or str(tok.get("refresh_token") or "").strip()))
    if connector_type == "ibkr_flex":
        return bool(str(cfg.get("query_id") or "").strip())
    if connector_type == "schwab_mcp":
        return bool(str(cfg.get("mcp_url") or "").strip())
    if connector_type == "teller":
        return secrets.has_secret(inst_id, "cert_pem") and secrets.has_secret(inst_id, "key_pem")
    return True


def make_connections_payload_builder(runtime: AppRuntime) -> ConnectionsPayloadBuilder:
    """Return the `create_server` connections payload closure bound to `runtime`."""

    def _build_connections_payload(
        country: str | None = None,
        *,
        include_ui_config: bool = False,
    ) -> dict[str, Any]:
        # Snapshot mode-scoped handles atomically under _lifecycle_lock so Demo <-> Live switches never mix repo/secrets.
        with runtime._lifecycle_lock:
            mode_demo = runtime.demo
            target_repo = runtime.repo
            target_secrets = runtime.secrets
        institutions = target_repo.list_institutions(country_group=country)
        account_counts = target_repo.count_accounts_by_institution()
        # Probe OS Keyring status ONCE per payload so locked/unavailable keyrings fail fast without
        # triggering interactive GUI prompts or N redundant D-Bus/Keychain probes.
        read_secrets, keyring_status = non_blocking_read_view(target_secrets)
        if not mode_demo and target_secrets is runtime.live_secrets and keyring_status["available"]:
            if runtime.retry_pending_live_session_migration(keyring_available=True):
                institutions = target_repo.list_institutions(country_group=country)
        # Resolve shared Enable Banking credentials ONCE per payload to avoid O(N) chunked keyring reads.
        shared_eb_has_key = read_secrets.has_secret(SHARED_ENABLE_BANKING_SECRET_ID, "private_key_pem")
        shared_eb_app_id = str(read_secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "app_id") or "").strip()
        shared_eb_app_valid = False
        if shared_eb_app_id:
            try:
                validate_enable_banking_app_id(shared_eb_app_id)
                shared_eb_app_valid = True
            except ValueError:
                shared_eb_app_valid = False
        shared_eb_status = {
            "has_private_key": shared_eb_has_key,
            "has_app_id": bool(shared_eb_app_id),
            "ready": shared_eb_has_key and shared_eb_app_valid,
        }
        # Resolve shared Plaid app credentials ONCE per payload (no duplicate OS Keyring reads).
        shared_plaid_client_id = str(read_secrets.get_secret(SHARED_PLAID_SECRET_ID, "client_id") or "").strip()
        shared_plaid_secret = str(read_secrets.get_secret(SHARED_PLAID_SECRET_ID, "secret") or "").strip()
        shared_plaid_sandbox_secret = str(
            read_secrets.get_secret(SHARED_PLAID_SECRET_ID, "sandbox_secret") or ""
        ).strip()
        shared_plaid_status = get_shared_plaid_status(
            read_secrets,
            raw_client_id=shared_plaid_client_id,
            raw_secret=shared_plaid_secret,
            raw_sandbox_secret=shared_plaid_sandbox_secret,
        )

        allowed_cfg_keys = UI_EDITABLE_CONFIG_KEYS if include_ui_config else MODEL_PUBLIC_CONFIG_KEYS
        enriched = []
        for inst in institutions:
            raw_cfg = dict(inst.get("config") or {})
            inst_id = str(inst["id"])
            is_eb = inst.get("connector_type") == "enable_banking"
            has_session = (
                bool(str(raw_cfg.get("session_id") or "").strip() or read_secrets.has_secret(inst_id, "session_id"))
                if is_eb
                else False
            )
            # Allowlist non-secret config keys; model-facing tools never see redirect_url/application_id/unknown keys.
            safe_cfg = {k: v for k, v in raw_cfg.items() if k in allowed_cfg_keys}
            enriched.append(
                {
                    **inst,
                    "config": safe_cfg,
                    "config_json": json.dumps(safe_cfg),
                    "accounts_count": account_counts.get(inst_id, 0),
                    "has_session_id": has_session,
                    "is_fresh_24h": target_repo.is_institution_fresh(inst),
                    "has_credentials": _credentials_present(
                        inst,
                        read_secrets,
                        shared_eb_has_key=shared_eb_has_key,
                        shared_eb_app_id=shared_eb_app_id,
                        has_eb_session=has_session if is_eb else None,
                        shared_plaid_client_id=shared_plaid_client_id,
                        shared_plaid_secret=shared_plaid_secret,
                        shared_plaid_sandbox_secret=shared_plaid_sandbox_secret,
                    ),
                }
            )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for inst in enriched:
            grouped.setdefault(inst["country_group"], []).append(inst)

        payload: dict[str, Any] = {
            "data_mode": "demo" if mode_demo else "live",
            "imports_dir": str(runtime.imports_dir),
            "backups_dir": str(runtime.backups_dir),
            "current_schema_version": CURRENT_SCHEMA_VERSION,
            "ip_preflight_enabled": runtime.profile.ip_preflight_enabled,
            "keyring_status": keyring_status,
            "country_groups": {k: v.model_dump() for k, v in runtime.profile.country_groups.items()},
            "institutions": enriched,
            "institutions_by_country": grouped,
            "shared_enable_banking": shared_eb_status,
            "shared_plaid": shared_plaid_status,
            "gdrive_folders": [f.model_dump() for f in runtime.profile.gdrive_folders],
            "gdrive_standalone_oauth_configured": read_secrets.has_secret("gdrive_oauth", "token_json"),
            "recent_documents": target_repo.list_ingested_documents(limit=25, include_preview=False),
            "document_status_counts": target_repo.count_ingested_documents_by_status(),
            "recent_sync_runs": target_repo.list_recent_sync_runs(limit=10),
        }
        payload["plugin_update"] = read_local_plugin_update(runtime)
        if keyring_status["available"] and (
            bool(getattr(target_secrets, "is_locked", False))
            or bool(getattr(target_secrets, "has_corrupt_vault", False))
            or bool(getattr(target_secrets, "is_legacy_paused", False))
        ):
            refreshed_secrets, refreshed_status = non_blocking_read_view(target_secrets)
            if not refreshed_status["available"]:
                read_secrets, keyring_status = refreshed_secrets, refreshed_status
                payload["keyring_status"] = keyring_status
        if include_ui_config:
            gdrive_dump = [f.model_dump(mode="json") for f in runtime.profile.gdrive_folders]
            checklist = build_credential_setup_checklist(
                institutions,
                gdrive_dump,
                read_secrets,
                prechecked_status=keyring_status,
            )
            payload["credential_setup_checklist"] = checklist
            payload["credential_setup_summary"] = summarize_credential_checklist(checklist)
            payload["backups"] = list_available_backups(runtime.backups_dir, runtime.imports_dir)
        if keyring_status["available"] and (
            bool(getattr(target_secrets, "is_locked", False))
            or bool(getattr(target_secrets, "has_corrupt_vault", False))
            or bool(getattr(target_secrets, "is_legacy_paused", False))
        ):
            refreshed_status = get_secret_store_status(target_secrets)
            if not refreshed_status["available"]:
                payload["keyring_status"] = refreshed_status
        return payload

    return _build_connections_payload
