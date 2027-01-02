"""Institution and account management MCP App tools: linked Google Drive folders, add / toggle / delete
institution, per-account overrides and OS Keyring credential storage.

These `app_*` tools moved verbatim from `main.create_server` (Phase 5.9).
"""

from __future__ import annotations

import json
from typing import Any, Literal

from keyring.errors import InitError, KeyringLocked, NoKeyringError, PasswordDeleteError
from pydantic import StrictBool

from ..connector_config import (
    ALLOWED_CONFIG_KEYS_BY_CONNECTOR,
    ALLOWED_CONNECTOR_TYPES,
    CREDENTIAL_FREE_CONNECTOR_TYPES,
    RESERVED_SHARED_CREDENTIAL_SLUGS,
    SLUG_RE,
)
from ..connector_config import validate_portal_url as _validate_portal_url
from ..connectors.base import allow_local_api_base, validate_secure_endpoint_url
from ..connectors.enable_banking import (
    EB_BACKFILLED_ACCOUNTS_KEY,
    EB_MAX_SUPPORTED_LOOKBACK_KEY,
    SHARED_ENABLE_BANKING_SECRET_ID,
    validate_enable_banking_api_base,
    validate_enable_banking_app_id,
    validate_enable_banking_aspsp_name,
)
from ..connectors.ibkr import validate_ibkr_flex_base_url, validate_ibkr_mcp_url, validate_ibkr_token_url
from ..connectors.plaid import (
    DEFAULT_PLAID_ENVIRONMENT,
    SHARED_PLAID_SECRET_ID,
    is_canonical_plaid_origin,
    validate_plaid_api_base,
    validate_plaid_client_id,
    validate_plaid_country_codes,
    validate_plaid_environment,
    validate_plaid_secret,
)
from ..connectors.robinhood import (
    validate_robinhood_mcp_url,
    validate_robinhood_oauth_url,
    validate_robinhood_redirect_uri,
)
from ..connectors.schwab import (
    validate_schwab_api_base_url,
    validate_schwab_mcp_url,
    validate_schwab_token_url,
)
from ..connectors.teller import validate_teller_api_base_url
from ..constants import (
    KNOWN_INSTITUTION_SECRET_FIELDS,
)
from ..db.enums import AccountType, TaxBucket
from ..engines.accounts import _mask_external_id, compute_accounts_overview
from ..secrets import format_keyring_unavailable_message, get_secret_store_status
from ..engines.net_worth import compute_net_worth_summary
from ..engines.net_worth_history import maybe_refresh_reconstructed_history
from ..iso_countries import is_valid_iso_country_code
from ..profile import (
    GDriveFolderConfig,
    UserProfile,
    parse_gdrive_folder_id,
)
from ..tool_args import parse_int_range as _parse_int_range
from ..tool_args import parse_strict_bool as _parse_strict_bool
from ..util.currency import SUPPORTED_DISPLAY_CURRENCIES as SUPPORTED_DISPLAY_CURRENCIES
from ..util.text import CONTROL_CHAR_RE
from . import ToolContext


def register(ctx: ToolContext) -> None:
    runtime = ctx.runtime
    _app_tool = ctx.app_tool

    @_app_tool("app_add_gdrive_folder")
    def app_add_gdrive_folder(
        folder_url_or_id: str,
        label: str,
        parser_hint: Literal[
            "auto",
            "appfolio_pdf",
            "propertyware_pdf",
            "broker_csv_ofx",
            "bank_csv_ofx",
            "mortgage_pdf",
            "hoa_statement",
            "tax_doc_pdf",
        ] = "auto",
        recursive: bool = True,
    ) -> dict[str, Any]:
        """Link a private Google Drive statement folder in `${PLUGIN_DATA}/profile.yaml`."""
        folder_id = parse_gdrive_folder_id(folder_url_or_id)
        new_cfg = GDriveFolderConfig(
            folder_id=folder_id,
            label=label.strip() or f"Drive Folder {folder_id[:6]}",
            parser_hint=parser_hint,
            recursive=recursive,
        )

        def _add_folder(profile: UserProfile) -> UserProfile:
            data = profile.model_dump(mode="json")
            existing = [f for f in profile.gdrive_folders if f.folder_id != folder_id]
            data["gdrive_folders"] = [f.model_dump(mode="json") for f in existing] + [new_cfg.model_dump(mode="json")]
            return UserProfile.model_validate(data)

        runtime.mutate_active_profile(_add_folder)
        return {"status": "linked", "folder": new_cfg.model_dump()}

    @_app_tool("app_remove_gdrive_folder")
    def app_remove_gdrive_folder(folder_id: str) -> dict[str, Any]:
        """Unlink a Google Drive statement folder from `${PLUGIN_DATA}/profile.yaml`."""
        removed = False

        def _remove_folder(profile: UserProfile) -> UserProfile:
            nonlocal removed
            remaining = [f for f in profile.gdrive_folders if f.folder_id != folder_id]
            removed = len(remaining) != len(profile.gdrive_folders)
            data = profile.model_dump(mode="json")
            data["gdrive_folders"] = [f.model_dump(mode="json") for f in remaining]
            return UserProfile.model_validate(data)

        runtime.mutate_active_profile(_remove_folder)
        return {"status": "removed", "removed": removed}

    @_app_tool("app_add_institution")
    def app_add_institution(payload: dict[str, Any]) -> dict[str, Any]:
        """Register or update a validated broker, bank, or portal institution in SQLite."""
        raw_id = str(payload.get("id") or "").strip().lower().replace(" ", "_")
        if not SLUG_RE.match(raw_id):
            raise ValueError("Institution id must be a 2-49 char lowercase slug (a-z, 0-9, _, -).")
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("Institution name cannot be empty.")
        connector_type = str(payload.get("connector_type") or "").strip()
        if connector_type not in ALLOWED_CONNECTOR_TYPES:
            raise ValueError(f"Unsupported connector_type '{connector_type}'.")

        mode = payload.get("mode")
        if mode is not None and mode not in {"create", "update"}:
            raise ValueError("mode must be 'create' or 'update'.")

        portal_url = _validate_portal_url(payload.get("portal_url"))
        raw_cfg = payload.get("config")
        if raw_cfg is None:
            raw_cfg = {}
        if not isinstance(raw_cfg, dict):
            raise ValueError("Institution config must be a JSON object.")

        allowed_keys = ALLOWED_CONFIG_KEYS_BY_CONNECTOR.get(connector_type, frozenset())
        allowed_input_keys = allowed_keys | ({"session_id"} if connector_type == "enable_banking" else set())
        unknown_keys = sorted(str(k) for k in raw_cfg if k not in allowed_input_keys)
        if unknown_keys:
            raise ValueError(
                f"Unsupported config key(s) for connector '{connector_type}': {', '.join(unknown_keys)}."
            )
        from ..connectors.statement_parsers.troweprice_csv import sanitize_account_type_filter_list

        for filter_key in ("include_account_types", "exclude_account_types"):
            if filter_key in raw_cfg and raw_cfg[filter_key] is not None:
                raw_cfg[filter_key] = sanitize_account_type_filter_list(raw_cfg[filter_key], field=filter_key)

        country_group = str(payload.get("country_group") or "GLOBAL").strip().upper()
        if "sync_cadence_hours" in payload:
            raw_cadence = payload["sync_cadence_hours"]
            if isinstance(raw_cadence, str):
                raise ValueError("sync_cadence_hours must be an integer between 1 and 8760.")
            explicit_cadence: int | None = _parse_int_range(
                raw_cadence, field="sync_cadence_hours", default=24, min_val=1, max_val=8760
            )
        else:
            explicit_cadence = None

        explicit_vpn = (
            False
            if country_group == "GLOBAL"
            else (_parse_strict_bool(payload["require_vpn_match"], field="require_vpn_match") if "require_vpn_match" in payload else None)
        )
        explicit_enabled = (
            _parse_strict_bool(payload["enabled"], field="enabled") if "enabled" in payload else None
        )

        # Atomic read-merge-validate-write inside BEGIN IMMEDIATE (prevents concurrent clobber with start_auth/edits)
        with (
            runtime._lifecycle_lock,
            runtime.shared_ledger("app_add_institution"),
            runtime.repo.immediate_transaction() as conn,
        ):
            mode_demo = runtime.demo
            existing = runtime.repo.get_institution(raw_id, conn=conn)
            if mode == "create" and existing is not None:
                raise ValueError(f"Institution '{raw_id}' already exists. Use Edit to update it or pick a different slug.")
            if mode == "update" and existing is None:
                raise ValueError(f"Institution '{raw_id}' not found.")
            if existing is None and raw_id in RESERVED_SHARED_CREDENTIAL_SLUGS:
                raise ValueError(
                    f"Slug '{raw_id}' is reserved for shared OS Keyring credentials. "
                    "Use a per-bank slug (e.g. 'chase_us', 'amex_us', 'openbank_es')."
                )
            if existing is not None and connector_type != existing["connector_type"]:
                raise ValueError(
                    f"Cannot change connector_type of existing institution '{raw_id}' "
                    f"from '{existing['connector_type']}' to '{connector_type}'."
                )
            existing_country = str(existing.get("country_group") or "").strip().upper() if existing is not None else ""
            if (
                country_group != "GLOBAL"
                and not is_valid_iso_country_code(country_group)
                and not (existing is not None and country_group == existing_country)
            ):
                raise ValueError(
                    f"Invalid country_group '{country_group}'. "
                    "Expected 'GLOBAL' or a valid 2-letter ISO 3166-1 country code (e.g. 'US', 'ES', 'DE', 'GB')."
                )

            eb_session_to_store: str | None = None
            if existing is not None:
                cleaned_cfg: dict[str, Any] = dict(existing.get("config") or {})
                if existing["connector_type"] == "enable_banking":
                    legacy_sess = str(cleaned_cfg.pop("session_id", "") or "").strip()
                    if legacy_sess and not runtime.secrets.has_secret(raw_id, "session_id"):
                        eb_session_to_store = legacy_sess
                for k, v in raw_cfg.items():
                    if connector_type == "enable_banking" and k == "session_id":
                        sess_val = str(v or "").strip()
                        if sess_val:
                            eb_session_to_store = sess_val
                        continue
                    if v is None or (isinstance(v, str) and not v.strip()):
                        cleaned_cfg.pop(k, None)
                    else:
                        cleaned_cfg[k] = v
            else:
                cleaned_cfg = {}
                for k, v in raw_cfg.items():
                    if connector_type == "enable_banking" and k == "session_id":
                        sess_val = str(v or "").strip()
                        if sess_val:
                            eb_session_to_store = sess_val
                        continue
                    if v is not None and not (isinstance(v, str) and not v.strip()):
                        cleaned_cfg[k] = v

            # Validate per-key types, URLs, and host constraints eagerly at save time
            plaid_env_changed = False
            plaid_env_for_url = DEFAULT_PLAID_ENVIRONMENT
            if connector_type == "plaid":
                plaid_env_for_url = validate_plaid_environment(cleaned_cfg.get("environment"))
                if existing is not None:
                    prev_raw_env = (
                        str((existing.get("config") or {}).get("environment") or DEFAULT_PLAID_ENVIRONMENT)
                        .strip()
                        .lower()
                        or DEFAULT_PLAID_ENVIRONMENT
                    )
                    plaid_env_changed = prev_raw_env != plaid_env_for_url
                    if plaid_env_changed:
                        if "api_base_url" not in raw_cfg and is_canonical_plaid_origin(cleaned_cfg.get("api_base_url")):
                            cleaned_cfg.pop("api_base_url", None)
                        cleaned_cfg.pop("transactions_cursor", None)
                        cleaned_cfg.pop("plaid_item_id", None)
                        cleaned_cfg.pop("plaid_institution_name", None)
                        cleaned_cfg.pop("pending_residual_cash_reconcile", None)
            for url_key in ("mcp_url", "base_url", "api_base_url", "oauth_token_url", "redirect_url"):
                if cleaned_cfg.get(url_key):
                    raw_url = str(cleaned_cfg[url_key])
                    if connector_type == "enable_banking" and url_key == "api_base_url":
                        cleaned_cfg[url_key] = validate_enable_banking_api_base(raw_url)
                    elif connector_type == "plaid" and url_key == "api_base_url":
                        cleaned_cfg[url_key] = validate_plaid_api_base(
                            raw_url, environment=plaid_env_for_url
                        )
                    elif connector_type == "robinhood_mcp" and url_key == "mcp_url":
                        cleaned_cfg[url_key] = validate_robinhood_mcp_url(raw_url)
                    elif connector_type == "robinhood_mcp" and url_key == "oauth_token_url":
                        cleaned_cfg[url_key] = validate_robinhood_oauth_url(raw_url)
                    elif connector_type == "robinhood_mcp" and url_key == "redirect_url":
                        cleaned_cfg[url_key] = validate_robinhood_redirect_uri(raw_url)
                    elif connector_type == "ibkr_flex" and url_key in {"base_url", "api_base_url"}:
                        cleaned_cfg[url_key] = validate_ibkr_flex_base_url(raw_url)
                    elif connector_type == "ibkr_mcp" and url_key == "mcp_url":
                        cleaned_cfg[url_key] = validate_ibkr_mcp_url(raw_url)
                    elif connector_type == "ibkr_mcp" and url_key == "oauth_token_url":
                        cleaned_cfg[url_key] = validate_ibkr_token_url(raw_url)
                    elif connector_type == "schwab_api" and url_key in {"api_base_url", "base_url"}:
                        cleaned_cfg[url_key] = validate_schwab_api_base_url(raw_url)
                    elif connector_type in {"schwab_api", "schwab_mcp"} and url_key == "oauth_token_url":
                        cleaned_cfg[url_key] = validate_schwab_token_url(raw_url)
                    elif connector_type == "schwab_mcp" and url_key == "mcp_url":
                        cleaned_cfg[url_key] = validate_schwab_mcp_url(raw_url)
                    elif connector_type == "teller" and url_key == "api_base_url":
                        cleaned_cfg[url_key] = validate_teller_api_base_url(raw_url)
                    elif url_key == "redirect_url":
                        cleaned_cfg[url_key] = validate_secure_endpoint_url(raw_url, allow_localhost=True)
                    else:
                        cleaned_cfg[url_key] = validate_secure_endpoint_url(
                            raw_url, allow_localhost=allow_local_api_base()
                        )
                elif url_key in cleaned_cfg:
                    cleaned_cfg.pop(url_key, None)

            for days_key in ("tx_lookback_days", "lookback_days"):
                if days_key in cleaned_cfg:
                    raw_days = cleaned_cfg[days_key]
                    if isinstance(raw_days, str) and not raw_days.strip():
                        cleaned_cfg.pop(days_key, None)
                    else:
                        cleaned_cfg[days_key] = _parse_int_range(
                            raw_days, field=days_key, default=90, min_val=1, max_val=730
                        )

            if "tx_count" in cleaned_cfg:
                raw_count = cleaned_cfg["tx_count"]
                if isinstance(raw_count, str) and not raw_count.strip():
                    cleaned_cfg.pop("tx_count", None)
                else:
                    cleaned_cfg["tx_count"] = _parse_int_range(
                        raw_count, field="tx_count", default=100, min_val=1, max_val=1000
                    )

            if "query_id" in cleaned_cfg:
                qid = str(cleaned_cfg["query_id"]).strip()
                if not qid or len(qid) > 64 or CONTROL_CHAR_RE.search(qid):
                    raise ValueError("query_id must be a non-empty string (<= 64 chars, no control characters).")
                cleaned_cfg["query_id"] = qid

            if connector_type == "enable_banking":
                for app_key in ("application_id", "app_id"):
                    if cleaned_cfg.get(app_key):
                        cleaned_cfg[app_key] = validate_enable_banking_app_id(str(cleaned_cfg[app_key]))
                    elif app_key in cleaned_cfg:
                        cleaned_cfg.pop(app_key, None)
                if cleaned_cfg.get("aspsp_country"):
                    cc = str(cleaned_cfg["aspsp_country"]).strip().upper()
                    if len(cc) != 2 or not cc.isascii() or not cc.isalpha():
                        raise ValueError("aspsp_country must be a 2-letter ISO-3166 country code (e.g. 'ES').")
                    cleaned_cfg["aspsp_country"] = cc
                elif "aspsp_country" in cleaned_cfg:
                    cleaned_cfg.pop("aspsp_country", None)
                if cleaned_cfg.get("aspsp_name"):
                    cleaned_cfg["aspsp_name"] = validate_enable_banking_aspsp_name(str(cleaned_cfg["aspsp_name"]))
                elif "aspsp_name" in cleaned_cfg:
                    cleaned_cfg.pop("aspsp_name", None)
                cleaned_cfg.pop("session_id", None)
                if eb_session_to_store:
                    cleaned_cfg.pop(EB_BACKFILLED_ACCOUNTS_KEY, None)
                    cleaned_cfg.pop(EB_MAX_SUPPORTED_LOOKBACK_KEY, None)
                elif existing is not None and "tx_lookback_days" in raw_cfg:
                    prev_lb = (existing.get("config") or {}).get("tx_lookback_days")
                    if cleaned_cfg.get("tx_lookback_days") != prev_lb:
                        cleaned_cfg.pop(EB_MAX_SUPPORTED_LOOKBACK_KEY, None)

            if connector_type == "plaid":
                cleaned_cfg["environment"] = plaid_env_for_url
                if "country_codes" in cleaned_cfg:
                    raw_cc = cleaned_cfg["country_codes"]
                    if isinstance(raw_cc, str):
                        parsed_cc = [c.strip() for c in raw_cc.split(",") if c.strip()]
                        cleaned_cfg["country_codes"] = validate_plaid_country_codes(parsed_cc)
                    else:
                        cleaned_cfg["country_codes"] = validate_plaid_country_codes(raw_cc)

            require_vpn = (
                explicit_vpn
                if explicit_vpn is not None
                else (bool(existing["require_vpn_match"]) if existing is not None else False)
            )
            enabled_val = (
                explicit_enabled
                if explicit_enabled is not None
                else (bool(existing["enabled"]) if existing is not None else True)
            )
            cadence_val = (
                explicit_cadence
                if explicit_cadence is not None
                else (
                    int(existing["sync_cadence_hours"])
                    if existing is not None
                    else int(runtime.profile.default_sync_cadence_hours)
                )
            )

            # Persist keyring session before stripping/overwriting config_json so legacy sessions are never lost.
            if eb_session_to_store:
                runtime.secrets.set_secret(raw_id, "session_id", eb_session_to_store)

            runtime.repo.upsert_institution(
                {
                    "id": raw_id,
                    "name": name,
                    "connector_type": connector_type,
                    "country_group": country_group,
                    "require_vpn_match": require_vpn,
                    "enabled": enabled_val,
                    "sync_cadence_hours": cadence_val,
                    "portal_url": portal_url,
                    "config_json": json.dumps(cleaned_cfg),
                },
                conn=conn,
                preserve_null_portal_url=("portal_url" not in payload),
            )
            if plaid_env_changed:
                conn.execute(
                    """
                    UPDATE institutions
                    SET last_synced_at = NULL,
                        last_sync_status = NULL,
                        last_sync_error = NULL
                    WHERE id = ?
                    """,
                    (raw_id,),
                )
        if plaid_env_changed:
            runtime.clear_pending_plaid_auth(raw_id, demo=mode_demo)
        return {"status": "saved", "institution_id": raw_id}

    @_app_tool("app_toggle_institution")
    def app_toggle_institution(institution_id: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable a configured institution."""
        with runtime._lifecycle_lock, runtime.shared_ledger("app_toggle_institution"):
            updated = runtime.repo.set_institution_enabled(institution_id, enabled)
        return {"status": "updated" if updated else "not_found", "institution_id": institution_id, "enabled": enabled}

    @_app_tool("app_delete_institution")
    def app_delete_institution(
        institution_id: str,
        delete_credentials: bool = False,
    ) -> dict[str, Any]:
        """Delete a configured institution (and its cascaded accounts) from the local SQLite ledger."""
        clean_id = str(institution_id or "").strip()
        if not clean_id:
            raise ValueError("institution_id is required.")
        if clean_id == "market_data_global":
            raise ValueError("Built-in 'market_data_global' cannot be deleted; disable it instead.")

        with runtime._lifecycle_lock, runtime.shared_ledger("app_delete_institution"):
            existing = runtime.repo.get_institution(clean_id)
            if existing is None:
                return {
                    "status": "not_found",
                    "institution_id": clean_id,
                    "deleted_accounts": 0,
                    "session_cleared": False,
                    "credentials_deleted": False,
                    "custom_fields_not_enumerated": False,
                    "warnings": [],
                }

            # H6: Refuse deleting shared OS Keyring credentials for reserved slugs while dependent rows exist.
            if delete_credentials and clean_id == SHARED_ENABLE_BANKING_SECRET_ID:
                other_eb = [
                    i["id"]
                    for i in runtime.repo.list_institutions(enabled_only=False)
                    if i["connector_type"] == "enable_banking" and i["id"] != clean_id
                ]
                if other_eb:
                    raise ValueError(
                        "Cannot delete shared 'enable_banking' OS Keyring credentials while other Enable Banking "
                        f"institutions still exist ({', '.join(other_eb[:5])}). Uncheck 'Also delete credentials' "
                        "or remove those institutions first."
                    )
            if delete_credentials and clean_id == SHARED_PLAID_SECRET_ID:
                other_plaid = [
                    i["id"]
                    for i in runtime.repo.list_institutions(enabled_only=False)
                    if i["connector_type"] == "plaid" and i["id"] != clean_id
                ]
                if other_plaid:
                    raise ValueError(
                        "Cannot delete shared 'plaid' OS Keyring credentials while other Plaid "
                        f"institutions still exist ({', '.join(other_plaid[:5])}). Uncheck 'Also delete credentials' "
                        "or remove those institutions first."
                    )
            if delete_credentials and clean_id == "gdrive_oauth":
                runtime.reload_live_profile_if_changed()
                if runtime.profile.gdrive_folders:
                    raise ValueError(
                        "Cannot delete shared 'gdrive_oauth' OS Keyring credentials while Google Drive folders are linked."
                    )

            # M7: Clear per-institution session_id (and requested credentials) BEFORE committing DB
            # deletion so re-creating the slug never silently inherits an old session or token.
            # Refuse deletion when the OS Keyring is locked/unavailable or cleanup fails for any
            # institution that may hold keyring secrets (or when delete_credentials=True).
            connector_type = str(existing.get("connector_type") or "")
            may_have_keyring_secrets = (
                delete_credentials
                or connector_type not in CREDENTIAL_FREE_CONNECTOR_TYPES
                or clean_id in RESERVED_SHARED_CREDENTIAL_SLUGS
            )
            warnings: list[str] = []
            session_cleared = False
            credentials_deleted = False
            if may_have_keyring_secrets:
                kr_status = get_secret_store_status(runtime.secrets)
                if not kr_status["available"]:
                    raise ValueError(
                        format_keyring_unavailable_message(
                            kr_status,
                            action=f"delete institution '{clean_id}' without orphaning stored credentials",
                        )
                    )
                try:
                    runtime.secrets.delete_secret(clean_id, "session_id")
                except PasswordDeleteError:
                    pass
                except (KeyringLocked, InitError, NoKeyringError) as exc:
                    raise ValueError(
                        f"Cannot delete institution '{clean_id}' because keyring cleanup failed for "
                        f"'{clean_id}:session_id': {exc}"
                    ) from exc
                except Exception as exc:  # noqa: BLE001
                    raise ValueError(
                        f"Cannot delete institution '{clean_id}' because keyring cleanup failed for "
                        f"'{clean_id}:session_id' ({type(exc).__name__})."
                    ) from exc
                session_cleared = True

                if delete_credentials:
                    for field_name in KNOWN_INSTITUTION_SECRET_FIELDS:
                        if field_name == "session_id":
                            continue
                        try:
                            runtime.secrets.delete_secret(clean_id, field_name)
                        except PasswordDeleteError:
                            pass
                        except (KeyringLocked, InitError, NoKeyringError) as exc:
                            raise ValueError(
                                f"Cannot delete institution '{clean_id}' because keyring cleanup failed for "
                                f"'{clean_id}:{field_name}': {exc}"
                            ) from exc
                        except Exception as exc:  # noqa: BLE001
                            raise ValueError(
                                f"Cannot delete institution '{clean_id}' because keyring cleanup failed for "
                                f"'{clean_id}:{field_name}' ({type(exc).__name__})."
                            ) from exc
                    credentials_deleted = True

            deleted, deleted_accounts = runtime.repo.delete_institution(clean_id)
            runtime.clear_pending_eb_auth(clean_id)
            runtime.clear_pending_rh_auth(clean_id)
            runtime.clear_pending_plaid_auth(clean_id)

            if deleted and deleted_accounts > 0:
                compute_net_worth_summary(runtime.repo, persist_snapshot=True)
                maybe_refresh_reconstructed_history(runtime.repo)
            return {
                "status": "deleted" if deleted else "not_found",
                "institution_id": clean_id,
                "deleted_accounts": deleted_accounts,
                "session_cleared": bool(deleted and session_cleared),
                "credentials_deleted": bool(deleted and credentials_deleted),
                "custom_fields_not_enumerated": bool(deleted and delete_credentials),
                "warnings": warnings,
            }

    @_app_tool("app_update_account")
    def app_update_account(
        account_id: str,
        display_name: str | None = None,
        account_type: AccountType | None = None,
        tax_bucket: TaxBucket | None = None,
        institution_id: str | None = None,
        include_in_net_worth: StrictBool | None = None,
        reset_overrides: StrictBool = False,
        currency: str | None = None,
    ) -> dict[str, Any]:
        """Update sync-safe account nickname, classification, institution, or net-worth inclusion from the UI."""
        with runtime._lifecycle_lock, runtime.shared_ledger("app_update_account"):
            runtime.reload_live_profile_if_changed()
            if include_in_net_worth is not None and not isinstance(include_in_net_worth, bool):
                raise ValueError("include_in_net_worth must be a boolean.")
            if not isinstance(reset_overrides, bool):
                raise ValueError("reset_overrides must be a boolean.")
            req_ccy = runtime.resolve_display_currency(currency, strict=True)

            updated_account = runtime.repo.update_account_metadata(
                account_id,
                display_name=display_name,
                account_type=account_type,
                tax_bucket=tax_bucket,
                institution_id=institution_id,
                include_in_net_worth=include_in_net_worth,
                reset_overrides=reset_overrides,
            )
            updated_account["external_id"] = _mask_external_id(updated_account.get("external_id"))
            maybe_refresh_reconstructed_history(runtime.repo)
            nw = compute_net_worth_summary(runtime.repo, currency=req_ccy, persist_snapshot=True)
            overview = compute_accounts_overview(
                runtime.repo,
                currency=req_ccy,
                include_holdings=True,
                include_zero_balance=True,
                holdings_limit_per_account=None,
            )
            return {
                "status": "ok",
                "account": updated_account,
                "accounts_overview": overview,
                "net_worth": nw,
            }

    @_app_tool("app_store_credential")
    def app_store_credential(connector_id: str, field: str, value: str) -> dict[str, Any]:
        """Store an API key or OAuth token directly into OS Keyring (never exposed to the LLM)."""
        clean_conn = connector_id.strip()
        clean_field = field.strip()
        clean_val = value.strip()
        if not clean_conn or not clean_field or not clean_val:
            raise ValueError("connector_id, field, and value are all required.")
        field_l = clean_field.lower()
        if field_l == "app_id":
            clean_val = validate_enable_banking_app_id(clean_val)
        elif field_l == "redirect_url":
            clean_val = validate_secure_endpoint_url(clean_val, allow_localhost=True)
        else:
            existing_inst = runtime.repo.get_institution(clean_conn) if clean_conn != SHARED_PLAID_SECRET_ID else None
            is_plaid_target = clean_conn == SHARED_PLAID_SECRET_ID or (
                existing_inst is not None and existing_inst["connector_type"] == "plaid"
            )
            if is_plaid_target and field_l == "client_id":
                clean_val = validate_plaid_client_id(clean_val)
            elif is_plaid_target and field_l in {"secret", "sandbox_secret"}:
                clean_val = validate_plaid_secret(clean_val)
        runtime.secrets.set_secret(clean_conn, clean_field, clean_val)
        return {"status": "stored", "connector_id": clean_conn, "field": clean_field, "has_credentials": True}
