"""Interactive read-only authorization flows exposed as MCP App tools: Enable Banking PSD2 (ASPSP list,
SCA start / complete), Robinhood OAuth 2.1 PKCE + DCR (start / complete) and Plaid Hosted Link
(start / complete).

These `app_*` tools moved verbatim from `main.create_server` (Phase 5.10).
"""

from __future__ import annotations

import json
from typing import Any, Literal

from ..connectors.base import validate_secure_endpoint_url
from ..connectors.enable_banking import (
    EB_BACKFILLED_ACCOUNTS_KEY,
    EB_MAX_SUPPORTED_LOOKBACK_KEY,
    MAX_PSD2_CONSENT_DAYS,
    SHARED_ENABLE_BANKING_SECRET_ID,
    EnableBankingSessionExchangeError,
    exchange_enable_banking_session,
    list_enable_banking_aspsps,
    parse_enable_banking_callback,
    resolve_enable_banking_credentials,
    start_enable_banking_ais_auth,
    validate_enable_banking_api_base,
)
from ..connectors.mcp_readonly_client import load_oauth_token_json
from ..connectors.oauth import expires_at_to_iso
from ..connectors.plaid import (
    DEFAULT_PLAID_ENVIRONMENT,
    PlaidLinkCompletionError,
    exchange_plaid_public_token,
    is_canonical_plaid_origin,
    plaid_access_token_matches_environment,
    poll_plaid_hosted_link,
    resolve_plaid_credentials,
    start_plaid_hosted_link,
    validate_plaid_api_base,
    validate_plaid_country_codes,
    validate_plaid_environment,
    validate_plaid_public_token,
)
from ..connectors.robinhood import (
    ROBINHOOD_DEFAULT_REDIRECT_URI,
    RobinhoodTokenExchangeError,
    exchange_robinhood_oauth_code,
    parse_robinhood_callback,
    start_robinhood_oauth_auth,
    validate_robinhood_mcp_url,
    validate_robinhood_oauth_url,
    validate_robinhood_redirect_uri,
)
from ..constants import (
    NON_ASPSP_COUNTRY_GROUPS,
)
from ..db.repository import (
    LedgerRepository,
    normalize_iso_utc,
)
from ..secrets import SecretStore, format_keyring_unavailable_message, get_secret_store_status
from ..tool_args import parse_int_range as _parse_int_range
from . import ToolContext


def _raise_if_keyring_unavailable(secrets: SecretStore, *, action: str) -> None:
    status = get_secret_store_status(secrets)
    if not status["available"]:
        raise ValueError(format_keyring_unavailable_message(status, action=action))


def _require_institution(repo: LedgerRepository, clean_id: str, connector_type: str) -> dict[str, Any]:
    """Return institution `clean_id`, or raise if it is missing or uses a different connector."""
    inst = repo.get_institution(clean_id)
    if not inst:
        raise ValueError(f"Institution '{clean_id}' not found.")
    if inst["connector_type"] != connector_type:
        raise ValueError(f"Institution '{clean_id}' uses connector '{inst['connector_type']}', not '{connector_type}'.")
    return inst


# One UPDATE for both Plaid link completions (manual `public_token` and Hosted Link). A changed item
# also clears `last_synced_at` and any sync error; otherwise only a stale `needs_consent` is cleared.
_PLAID_LINK_UPDATE_SQL = """
    UPDATE institutions
    SET config_json = ?,
        last_synced_at = CASE WHEN ? = 1 THEN NULL ELSE last_synced_at END,
        last_sync_error = CASE WHEN ? = 1 OR last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_error END,
        last_sync_status = CASE WHEN ? = 1 OR last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_status END
    WHERE id = ?
    """


def _apply_plaid_link_to_config(
    cfg: dict[str, Any],
    *,
    exchanged_item_id: Any,
    environment: str,
    country_codes: list[str] | None = None,
    linked_bank_name: str | None = None,
) -> bool:
    """Apply a completed Plaid link to `cfg` in place and return whether the linked item changed.

    The item counts as changed when Plaid returned no `item_id`, a different one, or the environment
    changed. A changed item drops item-scoped state (`transactions_cursor`, the residual-cash reconcile
    marker, and the bank name unless Plaid just reported one); an environment change also drops a
    canonical Plaid `api_base_url` so the new environment's default host applies.
    """
    prev_item_id = str(cfg.get("plaid_item_id") or "").strip()
    prev_env = (
        str(cfg.get("environment") or DEFAULT_PLAID_ENVIRONMENT).strip().lower()
        or DEFAULT_PLAID_ENVIRONMENT
    )
    new_item_id = str(exchanged_item_id or "").strip()
    item_changed = (not new_item_id) or (new_item_id != prev_item_id) or (environment != prev_env)
    cfg["environment"] = environment
    if country_codes:
        cfg["country_codes"] = list(country_codes)
    if new_item_id:
        cfg["plaid_item_id"] = new_item_id
    elif item_changed:
        cfg.pop("plaid_item_id", None)
    if linked_bank_name:
        cfg["plaid_institution_name"] = linked_bank_name
    elif item_changed:
        cfg.pop("plaid_institution_name", None)
    if item_changed:
        cfg.pop("transactions_cursor", None)
        cfg.pop("pending_residual_cash_reconcile", None)
    if environment != prev_env and is_canonical_plaid_origin(cfg.get("api_base_url")):
        cfg.pop("api_base_url", None)
    return item_changed


def register(ctx: ToolContext) -> None:
    runtime = ctx.runtime
    _app_tool = ctx.app_tool

    @_app_tool("app_enable_banking_list_aspsps")
    async def app_enable_banking_list_aspsps(
        country: str = "ES",
        institution_id: str | None = None,
    ) -> dict[str, Any]:
        """List available Enable Banking AIS banks (ASPSPs) for a 2-letter EU country code."""
        inst_slug = str(institution_id or SHARED_ENABLE_BANKING_SECRET_ID).strip()
        inst = runtime.repo.get_institution(inst_slug) if institution_id else None
        if inst is not None and inst["connector_type"] != "enable_banking":
            raise ValueError(f"Institution '{inst_slug}' uses connector '{inst['connector_type']}', not 'enable_banking'.")
        _raise_if_keyring_unavailable(runtime.secrets, action="list Enable Banking banks")
        cfg = (inst.get("config") or {}) if inst else {}
        app_id, private_key_pem, _ = resolve_enable_banking_credentials(runtime.secrets, inst_slug, cfg)
        if not private_key_pem or not app_id:
            _raise_if_keyring_unavailable(runtime.secrets, action="list Enable Banking banks")
            raise ValueError(
                "Enable Banking 'private_key_pem' and 'app_id' are required in OS Keyring "
                "(store once under slug 'enable_banking' to share across all EU banks)."
            )
        api_base = validate_enable_banking_api_base(cfg.get("api_base_url"))
        aspsps = await list_enable_banking_aspsps(
            app_id,
            private_key_pem,
            country=country,
            api_base_url=api_base,
            http_transport=runtime.get_enable_banking_transport(),
        )
        return {"country": str(country or "ES").strip().upper(), "aspsps": aspsps}

    @_app_tool("app_enable_banking_start_auth")
    async def app_enable_banking_start_auth(
        institution_id: str,
        aspsp_name: str | None = None,
        aspsp_country: str | None = None,
        redirect_url: str | None = None,
        valid_days: int = MAX_PSD2_CONSENT_DAYS,
        psu_type: Literal["personal", "business"] = "personal",
    ) -> dict[str, Any]:
        """Start a strictly read-only Enable Banking AIS bank authorization (POST /auth)."""
        clean_id = str(institution_id or "").strip()
        with runtime.auth_ledger_lease("app_enable_banking_start_auth") as auth_lease:
            mode_demo = auth_lease.demo
            start_epoch = auth_lease.start_epoch
            target_repo = auth_lease.repo
            target_secrets = auth_lease.secrets
            inst = _require_institution(target_repo, clean_id, "enable_banking")
            _raise_if_keyring_unavailable(target_secrets, action="start Enable Banking authorization")

            cfg = dict(inst.get("config") or {})
            app_id, private_key_pem, _ = resolve_enable_banking_credentials(target_secrets, clean_id, cfg)
            if not private_key_pem or not app_id:
                _raise_if_keyring_unavailable(target_secrets, action="start Enable Banking authorization")
                raise ValueError(
                    "Enable Banking 'private_key_pem' and 'app_id' are missing. "
                    "Store them once under slug 'enable_banking' (or this institution's slug) in OS Keyring."
                )

            resolved_aspsp = str(aspsp_name or cfg.get("aspsp_name") or "").strip()
            if not resolved_aspsp:
                raise ValueError("Bank / ASPSP name is required (e.g. 'Openbank', 'Kutxabank', 'Revolut', 'N26', 'ING').")
            cg = str(inst["country_group"] or "").strip().upper()
            default_cc = cg if (len(cg) == 2 and cg.isalpha() and cg not in NON_ASPSP_COUNTRY_GROUPS) else "ES"
            resolved_country = str(aspsp_country or cfg.get("aspsp_country") or default_cc).strip().upper()

            explicit_redirect = str(redirect_url or "").strip()
            cfg_redirect = str(cfg.get("redirect_url") or "").strip()
            resolved_redirect = (
                explicit_redirect
                or cfg_redirect
                or str(target_secrets.get_secret(clean_id, "redirect_url") or "").strip()
                or str(target_secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "redirect_url") or "").strip()
            )
            if not resolved_redirect:
                raise ValueError(
                    "Enable Banking Allowed Redirect URL (https://...) is required "
                    "(must match the Redirect URL registered in Enable Banking Control Panel)."
                )

            bounded_days = _parse_int_range(valid_days, field="valid_days", default=MAX_PSD2_CONSENT_DAYS, min_val=1, max_val=MAX_PSD2_CONSENT_DAYS)
            api_base = validate_enable_banking_api_base(cfg.get("api_base_url"))
            auth_res = await start_enable_banking_ais_auth(
                app_id,
                private_key_pem,
                resolved_aspsp,
                resolved_country,
                resolved_redirect,
                valid_days=bounded_days,
                psu_type=psu_type,
                api_base_url=api_base,
                http_transport=runtime.get_enable_banking_transport(),
            )

            # Re-read latest config_json inside an immediate write transaction so concurrent institution
            # edits, mode switches, or deletions made during the network request are respected.
            validated_explicit_redirect = (
                validate_secure_endpoint_url(explicit_redirect, allow_localhost=True) if explicit_redirect else None
            )
            with runtime._lifecycle_lock:
                if runtime._restore_epoch[mode_demo] != start_epoch:
                    raise RuntimeError(
                        "Active database or data mode changed while starting Enable Banking authorization; "
                        "aborted saving stale auth session. Please start authorization again."
                    )
                with target_repo.immediate_transaction() as conn:
                    row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                    if row is None:
                        raise ValueError(f"Institution '{clean_id}' was deleted while starting authorization.")
                    latest_cfg = json.loads(row["config_json"] or "{}")
                    latest_cfg["aspsp_name"] = auth_res["aspsp_name"]
                    latest_cfg["aspsp_country"] = auth_res["aspsp_country"]
                    if validated_explicit_redirect is not None:
                        latest_cfg["redirect_url"] = validated_explicit_redirect
                    latest_cfg.pop("session_id", None)
                    conn.execute(
                        "UPDATE institutions SET config_json = ? WHERE id = ?",
                        (json.dumps(latest_cfg), clean_id),
                    )
                    runtime.store_pending_eb_auth(
                        clean_id,
                        auth_res["state"],
                        normalize_iso_utc(auth_res["valid_until"]),
                        demo=mode_demo,
                    )

        return {
            "institution_id": clean_id,
            "auth_url": auth_res["auth_url"],
            "aspsp_name": auth_res["aspsp_name"],
            "aspsp_country": auth_res["aspsp_country"],
            "valid_until": normalize_iso_utc(auth_res["valid_until"]) or auth_res["valid_until"],
            "effective_valid_days": auth_res["effective_valid_days"],
            "max_consent_days": auth_res["max_consent_days"],
        }

    @_app_tool("app_enable_banking_complete_auth")
    async def app_enable_banking_complete_auth(
        institution_id: str,
        callback_url_or_code: str,
    ) -> dict[str, Any]:
        """Complete an Enable Banking AIS consent handshake (POST /sessions) and store session_id in OS Keyring."""
        clean_id = str(institution_id or "").strip()
        with runtime.auth_ledger_lease("app_enable_banking_complete_auth") as auth_lease:
            mode_demo = auth_lease.demo
            start_epoch = auth_lease.start_epoch
            target_repo = auth_lease.repo
            target_secrets = auth_lease.secrets
            inst = _require_institution(target_repo, clean_id, "enable_banking")
            _raise_if_keyring_unavailable(target_secrets, action="complete Enable Banking authorization")

            cfg = dict(inst.get("config") or {})
            app_id, private_key_pem, _ = resolve_enable_banking_credentials(target_secrets, clean_id, cfg)
            if not private_key_pem or not app_id:
                _raise_if_keyring_unavailable(target_secrets, action="complete Enable Banking authorization")
                raise ValueError("Enable Banking 'private_key_pem' and 'app_id' are missing.")

            code, received_state = parse_enable_banking_callback(callback_url_or_code)
            fallback_valid_until, lease_token = runtime.acquire_pending_eb_auth(
                clean_id, received_state, demo=mode_demo
            )

            api_base = validate_enable_banking_api_base(cfg.get("api_base_url"))
            try:
                session_res = await exchange_enable_banking_session(
                    app_id,
                    private_key_pem,
                    code,
                    api_base_url=api_base,
                    http_transport=runtime.get_enable_banking_transport(),
                )
            except EnableBankingSessionExchangeError as exc:
                if exc.retryable:
                    runtime.release_pending_eb_auth(clean_id, lease_token, demo=mode_demo)
                else:
                    runtime.commit_pending_eb_auth(clean_id, lease_token, demo=mode_demo)
                raise ValueError(str(exc)) from exc
            except Exception:
                runtime.release_pending_eb_auth(clean_id, lease_token, demo=mode_demo)
                raise

            runtime.commit_pending_eb_auth(clean_id, lease_token, demo=mode_demo)

            effective_valid_until = normalize_iso_utc(session_res["valid_until"]) or normalize_iso_utc(
                fallback_valid_until
            )
            with runtime._lifecycle_lock:
                if runtime._restore_epoch[mode_demo] != start_epoch:
                    raise RuntimeError(
                        "Active database or data mode changed while completing Enable Banking authorization; "
                        "aborted saving stale session. Please re-authorize."
                    )
                with target_repo.immediate_transaction() as conn:
                    # Verify institution still exists before writing session_id to keyring (prevents orphan secrets)
                    row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                    if row is None:
                        raise ValueError(f"Institution '{clean_id}' was deleted while completing authorization.")
                    target_secrets.set_secret(clean_id, "session_id", session_res["session_id"])
                    latest_cfg = json.loads(row["config_json"] or "{}")
                    cfg_changed = False
                    for stale_key in ("session_id", EB_BACKFILLED_ACCOUNTS_KEY, EB_MAX_SUPPORTED_LOOKBACK_KEY):
                        if stale_key in latest_cfg:
                            latest_cfg.pop(stale_key, None)
                            cfg_changed = True
                    if cfg_changed:
                        conn.execute(
                            "UPDATE institutions SET config_json = ? WHERE id = ?",
                            (json.dumps(latest_cfg), clean_id),
                        )
                    conn.execute(
                        """
                        UPDATE institutions
                        SET consent_expires_at = COALESCE(?, consent_expires_at),
                            last_sync_error = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_error END,
                            last_sync_status = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_status END
                        WHERE id = ?
                        """,
                        (effective_valid_until, clean_id),
                    )

        return {
            "status": "authorized",
            "institution_id": clean_id,
            "accounts_authorized": session_res["accounts_count"],
            "accounts_summary": session_res["accounts_summary"],
            "consent_expires_at": effective_valid_until,
            "has_credentials": True,
        }

    @_app_tool("app_robinhood_start_auth")
    async def app_robinhood_start_auth(
        institution_id: str,
        redirect_url: str | None = None,
    ) -> dict[str, Any]:
        """Start a strictly read-only Robinhood Official MCP OAuth 2.1 PKCE + DCR handshake."""
        clean_id = str(institution_id or "").strip()
        # Snapshot mode-scoped handles and shared ledger lock atomically before any await.
        with runtime.auth_ledger_lease("app_robinhood_start_auth") as auth_lease:
            mode_demo = auth_lease.demo
            start_epoch = auth_lease.start_epoch
            target_repo = auth_lease.repo
            target_secrets = auth_lease.secrets
            inst = _require_institution(target_repo, clean_id, "robinhood_mcp")
            _raise_if_keyring_unavailable(target_secrets, action="start Robinhood OAuth authorization")

            cfg = dict(inst.get("config") or {})
            mcp_url = validate_robinhood_mcp_url(cfg.get("mcp_url"))
            token_url_override = (
                validate_robinhood_oauth_url(str(cfg["oauth_token_url"])) if cfg.get("oauth_token_url") else None
            )
            explicit_redirect = str(redirect_url or "").strip()
            raw_redirect = explicit_redirect or str(cfg.get("redirect_url") or "").strip() or ROBINHOOD_DEFAULT_REDIRECT_URI
            validated_redirect = validate_robinhood_redirect_uri(raw_redirect)

            # Reuse a dynamically registered client_id ONLY when the bundle explicitly proves which redirect_uri it was bound to.
            existing_bundle = load_oauth_token_json(target_secrets, clean_id) or {}
            existing_client_id = str(existing_bundle.get("client_id") or "").strip()
            existing_redirect = str(existing_bundle.get("redirect_uri") or "").strip()

            auth_res = await start_robinhood_oauth_auth(
                mcp_url=mcp_url,
                redirect_uri=validated_redirect,
                existing_client_id=existing_client_id or None,
                existing_redirect_uri=existing_redirect or None,
                token_endpoint_override=token_url_override,
                http_transport=runtime.get_robinhood_http_transport(),
            )

            # Verify restore epoch & institution still exist in the originating mode and atomically persist optional redirect_url + PKCE state
            with runtime._lifecycle_lock:
                if runtime._restore_epoch[mode_demo] != start_epoch:
                    raise RuntimeError(
                        "Active database or data mode changed while starting Robinhood authorization; "
                        "aborted saving stale auth session. Please start authorization again."
                    )
                with target_repo.immediate_transaction() as conn:
                    row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                    if row is None:
                        raise ValueError(f"Institution '{clean_id}' was deleted while starting Robinhood authorization.")
                    if explicit_redirect:
                        latest_cfg = json.loads(row["config_json"] or "{}")
                        latest_cfg["redirect_url"] = validated_redirect
                        conn.execute(
                            "UPDATE institutions SET config_json = ? WHERE id = ?",
                            (json.dumps(latest_cfg), clean_id),
                        )
                    runtime.store_pending_rh_auth(
                        clean_id,
                        state=auth_res["state"],
                        code_verifier=auth_res["code_verifier"],
                        client_id=auth_res["client_id"],
                        redirect_uri=auth_res["redirect_uri"],
                        token_endpoint=auth_res["token_endpoint"],
                        issuer=auth_res["issuer"],
                        resource=auth_res["resource"],
                        iss_supported=bool(auth_res.get("iss_supported", False)),
                        demo=mode_demo,
                    )

        return {
            "institution_id": clean_id,
            "auth_url": auth_res["auth_url"],
            "redirect_uri": auth_res["redirect_uri"],
            "mcp_url": auth_res["resource"],
            "registered_new_client": bool(auth_res["registered_new_client"]),
            "safety_reminder": (
                "During Robinhood onboarding, leave any Robinhood MCP / Agentic account unfunded ($0) "
                "and turn Trade Approvals ON in the Robinhood app under MCP account -> Agent Settings -> Safety Controls."
            ),
        }

    @_app_tool("app_robinhood_complete_auth")
    async def app_robinhood_complete_auth(
        institution_id: str,
        callback_url: str,
    ) -> dict[str, Any]:
        """Complete a Robinhood Official MCP OAuth 2.1 PKCE exchange and store tokens in OS Keyring."""
        clean_id = str(institution_id or "").strip()
        # Snapshot mode-scoped handles and shared ledger lock atomically before any await.
        with runtime.auth_ledger_lease("app_robinhood_complete_auth") as auth_lease:
            mode_demo = auth_lease.demo
            target_repo = auth_lease.repo
            target_secrets = auth_lease.secrets
            start_epoch = auth_lease.start_epoch
            _require_institution(target_repo, clean_id, "robinhood_mcp")
            _raise_if_keyring_unavailable(target_secrets, action="complete Robinhood OAuth authorization")

            code, received_state, received_iss = parse_robinhood_callback(callback_url)
            pending, lease_token = runtime.acquire_pending_rh_auth(
                clean_id, received_state, received_iss, demo=mode_demo
            )

            try:
                token_bundle = await exchange_robinhood_oauth_code(
                    token_endpoint=str(pending["token_endpoint"]),
                    code=code,
                    code_verifier=str(pending["code_verifier"]),
                    client_id=str(pending["client_id"]),
                    redirect_uri=str(pending["redirect_uri"]),
                    resource=str(pending["resource"]),
                    issuer=str(pending["issuer"]),
                    http_transport=runtime.get_robinhood_http_transport(),
                )
            except RobinhoodTokenExchangeError as exc:
                if exc.retryable:
                    runtime.release_pending_rh_auth(clean_id, lease_token, demo=mode_demo)
                else:
                    runtime.commit_pending_rh_auth(clean_id, lease_token, demo=mode_demo)
                raise ValueError(str(exc)) from exc
            except Exception:
                runtime.release_pending_rh_auth(clean_id, lease_token, demo=mode_demo)
                raise

            runtime.commit_pending_rh_auth(clean_id, lease_token, demo=mode_demo)

            has_refresh = bool(str(token_bundle.get("refresh_token") or "").strip())
            exp_iso = expires_at_to_iso(token_bundle.get("expires_at"))
            # Only track consent_expires_at in DB when no refresh_token is available
            consent_exp_for_db = None if has_refresh else exp_iso

            with runtime._lifecycle_lock:
                if runtime._restore_epoch[mode_demo] != start_epoch:
                    raise RuntimeError(
                        "Active database or data mode changed while completing Robinhood authorization; "
                        "aborted saving stale OAuth tokens. Please re-authorize."
                    )
                with target_repo.immediate_transaction() as conn:
                    row = conn.execute("SELECT id FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                    if row is None:
                        raise ValueError(
                            f"Institution '{clean_id}' was deleted while completing Robinhood authorization."
                        )
                    target_secrets.set_secret(clean_id, "oauth_token_json", json.dumps(token_bundle))
                    target_secrets.set_secret(clean_id, "client_id", str(pending["client_id"]))
                    conn.execute(
                        """
                        UPDATE institutions
                        SET consent_expires_at = ?,
                            last_sync_error = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_error END,
                            last_sync_status = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_status END
                        WHERE id = ?
                        """,
                        (consent_exp_for_db, clean_id),
                    )

        return {
            "status": "authorized",
            "institution_id": clean_id,
            "has_credentials": True,
            "has_refresh_token": has_refresh,
            "expires_at": exp_iso,
        }

    @_app_tool("app_plaid_start_link")
    async def app_plaid_start_link(
        institution_id: str,
        environment: str | None = None,
        update_mode: bool = False,
        country_codes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Start a strictly read-only Plaid Hosted Link session (new bank link or Update Mode repair)."""
        clean_id = str(institution_id or "").strip()
        with runtime.auth_ledger_lease("app_plaid_start_link") as auth_lease:
            mode_demo = auth_lease.demo
            start_epoch = auth_lease.start_epoch
            target_repo = auth_lease.repo
            target_secrets = auth_lease.secrets
            inst = _require_institution(target_repo, clean_id, "plaid")
            _raise_if_keyring_unavailable(target_secrets, action="start Plaid Link")

            cfg = dict(inst.get("config") or {})
            env = validate_plaid_environment(environment or cfg.get("environment"))
            raw_api_base = cfg.get("api_base_url")
            if is_canonical_plaid_origin(raw_api_base):
                raw_api_base = None
            api_base = validate_plaid_api_base(raw_api_base, environment=env)
            cg = str(inst.get("country_group") or "US").strip().upper()
            default_codes = ["CA"] if cg == "CA" else ["US"]
            resolved_codes = validate_plaid_country_codes(
                country_codes if country_codes is not None else (cfg.get("country_codes") or default_codes)
            )

            client_id, secret, existing_access_token = resolve_plaid_credentials(
                target_secrets, clean_id, cfg, environment=env
            )
            if not client_id or not secret:
                _raise_if_keyring_unavailable(target_secrets, action="start Plaid Link")
                raise ValueError(
                    "Plaid 'client_id' and 'secret' are missing. Store them once under shared slug 'plaid' "
                    "(or this institution's slug) in OS Keyring."
                )
            if update_mode:
                if not existing_access_token:
                    raise ValueError(
                        f"Cannot run Plaid Update Mode for '{clean_id}': no linked access_token exists yet. "
                        "Start a standard new bank link instead."
                    )
                existing_env = validate_plaid_environment(cfg.get("environment"))
                if env != existing_env:
                    raise ValueError(
                        f"Cannot run Plaid Update Mode in '{env}': '{clean_id}' is currently linked in '{existing_env}'. "
                        "Switch back to the linked environment or uncheck Update Mode to link a new Item."
                    )
                if not plaid_access_token_matches_environment(existing_access_token, env):
                    raise ValueError(
                        f"Stored access_token for '{clean_id}' does not match Plaid environment '{env}' "
                        "(or uses Plaid's retired 'development' environment). "
                        "Switch to the matching environment or uncheck Update Mode to link a new Item."
                    )

            link_res = await start_plaid_hosted_link(
                client_id,
                secret,
                institution_id=clean_id,
                environment=env,
                api_base_url=api_base,
                access_token=existing_access_token if update_mode else None,
                country_codes=resolved_codes,
                http_transport=runtime.get_plaid_http_transport(),
            )

            # Do NOT mutate `institutions.config_json` before Hosted Link completes so an abandoned
            # link attempt (e.g. toggling environment and closing) never corrupts an active connection.
            with runtime._lifecycle_lock:
                if runtime._restore_epoch[mode_demo] != start_epoch:
                    raise RuntimeError(
                        "Active database or data mode changed while starting Plaid Link; "
                        "aborted saving stale auth session. Please start Plaid Link again."
                    )
                with target_repo.immediate_transaction() as conn:
                    row = conn.execute("SELECT id FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                    if row is None:
                        raise ValueError(f"Institution '{clean_id}' was deleted while starting Plaid Link.")
                    runtime.store_pending_plaid_auth(
                        clean_id,
                        link_token=link_res["link_token"],
                        environment=link_res["environment"],
                        api_base=link_res["api_base"],
                        country_codes=resolved_codes,
                        update_mode=bool(link_res["update_mode"]),
                        demo=mode_demo,
                    )

        return {
            "institution_id": clean_id,
            "hosted_link_url": link_res["hosted_link_url"],
            "environment": link_res["environment"],
            "update_mode": bool(link_res["update_mode"]),
            "expiration": link_res["expiration"],
            "optional_products_skipped": bool(link_res["optional_products_skipped"]),
        }

    @_app_tool("app_plaid_complete_link")
    async def app_plaid_complete_link(
        institution_id: str,
        public_token: str | None = None,
    ) -> dict[str, Any]:
        """Complete a Plaid Hosted Link session (via /link/token/get) or exchange a manual public_token into OS Keyring."""
        clean_id = str(institution_id or "").strip()
        with runtime.auth_ledger_lease("app_plaid_complete_link") as auth_lease:
            mode_demo = auth_lease.demo
            target_repo = auth_lease.repo
            target_secrets = auth_lease.secrets
            start_epoch = auth_lease.start_epoch
            inst = _require_institution(target_repo, clean_id, "plaid")
            _raise_if_keyring_unavailable(target_secrets, action="complete Plaid Link")

            cfg = dict(inst.get("config") or {})
            manual_pub = str(public_token or "").strip()

            if manual_pub:
                validated_pub = validate_plaid_public_token(manual_pub)
                if validated_pub.startswith("public-sandbox-"):
                    inferred_env = "sandbox"
                elif validated_pub.startswith("public-production-"):
                    inferred_env = "production"
                else:
                    inferred_env = validate_plaid_environment(cfg.get("environment"))
                raw_api_base = cfg.get("api_base_url")
                if is_canonical_plaid_origin(raw_api_base):
                    raw_api_base = None
                api_base = validate_plaid_api_base(raw_api_base, environment=inferred_env)
                client_id, secret, _ = resolve_plaid_credentials(
                    target_secrets, clean_id, cfg, environment=inferred_env
                )
                if not client_id or not secret:
                    _raise_if_keyring_unavailable(target_secrets, action="complete Plaid Link")
                    raise ValueError("Plaid 'client_id' and 'secret' are missing in OS Keyring.")
                try:
                    exchanged = await exchange_plaid_public_token(
                        client_id,
                        secret,
                        validated_pub,
                        environment=inferred_env,
                        api_base_url=api_base,
                        http_transport=runtime.get_plaid_http_transport(),
                    )
                except PlaidLinkCompletionError as exc:
                    raise ValueError(str(exc)) from exc

                runtime.clear_pending_plaid_auth(clean_id, demo=mode_demo)
                with runtime._lifecycle_lock:
                    if runtime._restore_epoch[mode_demo] != start_epoch:
                        raise RuntimeError(
                            "Active database or data mode changed while completing Plaid Link; "
                            "aborted saving stale access_token. Please re-link."
                        )
                    with target_repo.immediate_transaction() as conn:
                        row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                        if row is None:
                            raise ValueError(f"Institution '{clean_id}' was deleted while completing Plaid Link.")
                        target_secrets.set_secret(clean_id, "access_token", exchanged["access_token"])
                        latest_cfg = json.loads(row["config_json"] or "{}")
                        item_changed = _apply_plaid_link_to_config(
                            latest_cfg,
                            exchanged_item_id=exchanged.get("item_id"),
                            environment=inferred_env,
                        )
                        conn.execute(
                            _PLAID_LINK_UPDATE_SQL,
                            (json.dumps(latest_cfg), int(item_changed), int(item_changed), int(item_changed), clean_id),
                        )
                return {
                    "status": "linked",
                    "institution_id": clean_id,
                    "update_mode": False,
                    "plaid_institution_name": None,
                    "accounts_linked": 0,
                    "has_credentials": True,
                }

            pending, lease_token = runtime.acquire_pending_plaid_auth(clean_id, demo=mode_demo)
            try:
                pending_env = str(pending["environment"])
                pending_api_base = str(pending["api_base"])
                pending_update_mode = bool(pending["update_mode"])
                client_id, secret, _ = resolve_plaid_credentials(
                    target_secrets, clean_id, cfg, environment=pending_env
                )
                if not client_id or not secret:
                    _raise_if_keyring_unavailable(target_secrets, action="complete Plaid Link")
                    raise ValueError("Plaid 'client_id' and 'secret' are missing in OS Keyring.")

                poll_res = await poll_plaid_hosted_link(
                    client_id,
                    secret,
                    str(pending["link_token"]),
                    update_mode=pending_update_mode,
                    environment=pending_env,
                    api_base_url=pending_api_base,
                    http_transport=runtime.get_plaid_http_transport(),
                )
                if pending_update_mode:
                    runtime.commit_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
                    with runtime._lifecycle_lock:
                        if runtime._restore_epoch[mode_demo] != start_epoch:
                            raise RuntimeError(
                                "Active database or data mode changed while completing Plaid repair; please retry."
                            )
                        with target_repo.immediate_transaction() as conn:
                            row = conn.execute("SELECT id FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                            if row is None:
                                raise ValueError(f"Institution '{clean_id}' was deleted while completing Plaid repair.")
                            conn.execute(
                                """
                                UPDATE institutions
                                SET last_sync_error = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_error END,
                                    last_sync_status = CASE WHEN last_sync_status = 'needs_consent' THEN NULL ELSE last_sync_status END
                                WHERE id = ?
                                """,
                                (clean_id,),
                            )
                    return {
                        "status": "updated",
                        "institution_id": clean_id,
                        "update_mode": True,
                        "plaid_institution_name": cfg.get("plaid_institution_name"),
                        "accounts_linked": 0,
                        "has_credentials": True,
                    }

                exchanged = await exchange_plaid_public_token(
                    client_id,
                    secret,
                    str(poll_res["public_token"]),
                    environment=pending_env,
                    api_base_url=pending_api_base,
                    http_transport=runtime.get_plaid_http_transport(),
                )
            except PlaidLinkCompletionError as exc:
                if exc.retryable:
                    runtime.release_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
                else:
                    runtime.commit_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
                raise ValueError(str(exc)) from exc
            except Exception:
                runtime.release_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
                raise

            runtime.commit_pending_plaid_auth(clean_id, lease_token, demo=mode_demo)
            linked_bank_name = poll_res.get("plaid_institution_name")

            with runtime._lifecycle_lock:
                if runtime._restore_epoch[mode_demo] != start_epoch:
                    raise RuntimeError(
                        "Active database or data mode changed while completing Plaid Link; "
                        "aborted saving stale access_token. Please re-link."
                    )
                with target_repo.immediate_transaction() as conn:
                    row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (clean_id,)).fetchone()
                    if row is None:
                        raise ValueError(f"Institution '{clean_id}' was deleted while completing Plaid Link.")
                    target_secrets.set_secret(clean_id, "access_token", exchanged["access_token"])
                    latest_cfg = json.loads(row["config_json"] or "{}")
                    item_changed = _apply_plaid_link_to_config(
                        latest_cfg,
                        exchanged_item_id=exchanged.get("item_id"),
                        environment=pending_env,
                        country_codes=pending.get("country_codes"),
                        linked_bank_name=linked_bank_name,
                    )
                    conn.execute(
                        _PLAID_LINK_UPDATE_SQL,
                        (json.dumps(latest_cfg), int(item_changed), int(item_changed), int(item_changed), clean_id),
                    )

        return {
            "status": "linked",
            "institution_id": clean_id,
            "update_mode": False,
            "plaid_institution_name": linked_bank_name,
            "accounts_linked": int(poll_res.get("accounts_count") or 0),
            "has_credentials": True,
        }
