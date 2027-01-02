"""Portable Database & Connection Configuration Export, Backup, Inspection, and Import.

Supports:
1. Full Backup & Restore (`scope="full"`): WAL-consistent SQLite `ledger.db` snapshot +
   validated `profile.yaml` + checksummed `manifest.json` inside a `.zip` bundle.
2. Connections & Config Only (`scope="connections_config"` / `import_mode="connections_only"`):
   Saves and merges institution configurations, country/VPN groups, linked Google Drive folders,
   and profile preferences without overwriting existing local accounts/holdings/transactions.
3. Legacy Raw SQLite `.db` / `.sqlite` / `.sqlite3` Import: Safely inspects, rejects hostile
   triggers/views/unknown tables, validates SSRF/portal URLs, and auto-upgrades schemas
   (`v0`..`v7` -> `v8`).
4. Live Required Keys Setup Checklist: Evaluates every configured/imported connection against
   the target machine's OS Keyring with exact `secret_id:field`, portability notes, and UI
   action hints (`Pre-fill Keyring`, `Authorize SCA`, `Authorize OAuth`, `Connect Plaid`).
5. Optional Passphrase-Encrypted Keyring Bundle (`credentials.enc`): `Scrypt + AES-256-GCM`
   authenticated encryption with canonical header AAD, strictly invoked via UI app-only tools
   (`visibility: ["app"]`) so passphrases and secrets never pass through chat or LLM context.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import posixpath
import re
import shutil
import sqlite3
import tempfile
import threading
import zipfile
import zlib
from collections.abc import Callable
from datetime import date, datetime, UTC
from importlib.metadata import PackageNotFoundError, version as pkg_version
from pathlib import Path
from typing import Any, Literal

import yaml
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from keyring.errors import InitError, KeyringLocked, NoKeyringError

from .connector_config import (
    ALLOWED_CONFIG_KEYS_BY_CONNECTOR,
    ALLOWED_CONNECTOR_TYPES,
    ALLOWED_PORTAL_PARSER_HINTS,
    PORTAL_COUNTRY_GROUP_RE,
    RESERVED_SHARED_CREDENTIAL_SLUGS,
    SHARED_GDRIVE_OAUTH_SLUG,
    SLUG_RE,
)
from .connector_config import validate_portal_url as _validate_portal_url
from .connectors.base import allow_local_api_base, redact_secrets, validate_secure_endpoint_url
from .connectors.enable_banking import (
    EB_BACKFILLED_ACCOUNTS_KEY,
    EB_MAX_SUPPORTED_LOOKBACK_KEY,
    SHARED_ENABLE_BANKING_SECRET_ID,
    resolve_enable_banking_credentials,
    validate_enable_banking_api_base,
    validate_enable_banking_app_id,
    validate_enable_banking_aspsp_name,
)
from .connectors.gdrive_statements import resolve_confined_path
from .connectors.ibkr import validate_ibkr_flex_base_url, validate_ibkr_mcp_url, validate_ibkr_token_url
from .connectors.plaid import (
    DEFAULT_PLAID_ENVIRONMENT,
    SHARED_PLAID_SECRET_ID,
    get_shared_plaid_status,
    is_canonical_plaid_origin,
    plaid_access_token_matches_environment,
    resolve_plaid_credentials,
    validate_plaid_api_base,
    validate_plaid_client_id,
    validate_plaid_country_codes,
    validate_plaid_environment,
    validate_plaid_secret,
)
from .connectors.robinhood import (
    validate_robinhood_mcp_url,
    validate_robinhood_oauth_url,
    validate_robinhood_redirect_uri,
)
from .connectors.schwab import (
    validate_schwab_api_base_url,
    validate_schwab_mcp_url,
    validate_schwab_token_url,
)
from .connectors.teller import validate_teller_api_base_url
from .constants import MAX_UPLOAD_ARCHIVE_BYTES as MAX_UPLOAD_ARCHIVE_BYTES
from .db.migrations import (
    CANONICAL_COLUMNS_BY_TABLE,
    CANONICAL_TABLES,
    CURRENT_SCHEMA_VERSION,
    SQLITE_MAGIC_HEADER,
    UnsupportedSchemaVersionError,
    inspect_sqlite_database,
    run_schema_migrations,
)
from .db.repository import ALLOWED_PORTAL_KINDS, LedgerRepository, utc_now_iso
from .profile import (
    AllocationTargetConfig,
    CountryGroupConfig,
    GDriveFolderConfig,
    UserProfile,
    ensure_private_dir,
    parse_profile_bytes,
)
from .secrets import (
    MAX_SECRET_UTF8_BYTES,
    KeyringStatus,
    SecretStore,
    _secret_key,
    _UnavailableSecretReadView,
    format_keyring_unavailable_message,
    get_secret_store_status,
    get_secret_strict,
    non_blocking_read_view,
)
from .util.atomic import set_private_file_mode as _set_private_file_mode
from .util.text import CONTROL_CHAR_RE as BACKUP_CONTROL_CHAR_RE
from .util.text import sha256_file as _sha256_file

BACKUP_FORMAT = "financial-planner-backup"
BACKUP_FORMAT_VERSION = 1
ENCRYPTED_CREDS_FORMAT = "financial-planner-credentials"
ENCRYPTED_CREDS_VERSION = 1

MAX_DISK_ARCHIVE_BYTES = 100 * 1024 * 1024  # 100 MiB on-disk cap
MAX_ZIP_ENTRIES = 16
MAX_TOTAL_UNCOMPRESSED_BYTES = 260 * 1024 * 1024  # 260 MiB cap
MAX_LISTED_BACKUPS = 50
MAX_PRE_IMPORT_BACKUPS = 5
MAX_ZIP_DECOMPRESSION_RATIO = 256
ZIP_RATIO_CHECK_THRESHOLD_BYTES = 20 * 1024 * 1024
MAX_TRANSACTIONS_CURSOR_LEN = 4096

ALLOWED_ARCHIVE_FILES = frozenset({"manifest.json", "ledger.db", "profile.yaml", "credentials.enc"})
ENTRY_MAX_BYTES: dict[str, int] = {
    "manifest.json": 2 * 1024 * 1024,
    "profile.yaml": 512 * 1024,
    "credentials.enc": 5 * 1024 * 1024,
    "ledger.db": 250 * 1024 * 1024,
}
RAW_DB_EXTENSIONS = frozenset({".db", ".sqlite", ".sqlite3"})
BACKUP_LIST_EXTENSIONS = frozenset({".zip", ".db", ".sqlite", ".sqlite3"})

SCRYPT_N = 2**16  # 65536 (~64 MiB RAM, ~150 ms)
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_KEY_LEN = 32
ALLOWED_SCRYPT_N = frozenset({2**14, 2**15, 2**16, 2**17, 2**18})
MIN_PASSPHRASE_LEN = 12
MAX_PASSPHRASE_LEN = 256
MAX_ENCRYPTED_CREDENTIAL_ENTRIES = 500

BACKUP_LABEL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$")
CREDENTIAL_FIELD_RE = re.compile(r"^[a-z0-9_]{1,64}\Z")
ENVELOPE_ALLOWED_TOP_KEYS = frozenset(
    {
        "format",
        "version",
        "kdf",
        "kdf_params",
        "cipher",
        "salt_b64",
        "nonce_b64",
        "exported_at",
        "entry_count",
        "ciphertext_b64",
    }
)

# System-managed non-secret config keys persisted by connectors in `institutions.config_json`
# during normal operation (allowed in full database backups, never secrets).
EXPORTABLE_SYSTEM_CONFIG_KEYS_BY_CONNECTOR: dict[str, frozenset[str]] = {
    "enable_banking": frozenset({EB_BACKFILLED_ACCOUNTS_KEY, EB_MAX_SUPPORTED_LOOKBACK_KEY}),
    "plaid": frozenset(
        {"plaid_item_id", "plaid_institution_name", "transactions_cursor", "pending_residual_cash_reconcile"}
    ),
    "schwab_api": frozenset({"tx_lookback_days"}),
    "teller": frozenset({"tx_count"}),
}

# Ledger-coupled incremental sync keys stripped on `connections_config` export and
# `connections_only` import so a fresh computer starts a clean initial sync.
LEDGER_COUPLED_CONFIG_KEYS_BY_CONNECTOR: dict[str, frozenset[str]] = {
    "enable_banking": frozenset({EB_BACKFILLED_ACCOUNTS_KEY, EB_MAX_SUPPORTED_LOOKBACK_KEY}),
    "plaid": frozenset({"transactions_cursor", "plaid_item_id", "pending_residual_cash_reconcile"}),
}

BUILT_IN_INSTITUTION_IDS = frozenset({"market_data_global"})
ANTIGRAVITY_GDRIVE_PLUGIN_ID = "antigravity_gdrive_plugin"


def _is_under_staging(path: Path, backups_root: Path) -> bool:
    staging_root = (backups_root / ".staging").resolve()
    resolved = path.resolve()
    return resolved == staging_root or staging_root in resolved.parents


def _has_symlink_inside_root(candidate: Path, raw_root: Path, root_resolved: Path) -> bool:
    """Return True if `candidate` or any parent component strictly inside `root_resolved` is a symlink.

    Allows legitimate symlinked ancestors *above* `${PLUGIN_DATA}` (e.g., macOS `/var -> /private/var`,
    `/tmp -> /private/tmp`, or symlinked home/data volumes) while rejecting any symlink file or
    directory inside `backups/` or `imports/`.
    """
    cur = candidate
    while True:
        if cur == raw_root:
            return False
        try:
            is_sym = cur.is_symlink()
            cur_resolved = cur.resolve()
        except OSError:
            return True
        if cur_resolved == root_resolved and not is_sym:
            return False
        if is_sym:
            return True
        if cur.parent == cur:
            return False
        cur = cur.parent


def _app_version() -> str:
    try:
        return pkg_version("financial-planner-mcp")
    except PackageNotFoundError:
        return "0.1.0"


def _validate_property_portal_rows(portals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate and normalize `property_portals` rows before inspecting or restoring a backup."""
    validated: list[dict[str, Any]] = []
    for row in portals:
        raw_id = row.get("id")
        if not isinstance(raw_id, str) or raw_id != raw_id.strip().lower() or not SLUG_RE.match(raw_id):
            raise ValueError(f"Invalid property_portals id '{raw_id}' in backup.")
        portal_id = raw_id

        raw_name = row.get("name")
        if not isinstance(raw_name, str):
            raise ValueError(f"Invalid property_portals name for '{portal_id}' in backup.")
        name = raw_name.strip()
        if not name or len(name) > 120 or BACKUP_CONTROL_CHAR_RE.search(name):
            raise ValueError(f"Invalid property_portals name for '{portal_id}' in backup.")

        portal_kind = str(row.get("portal_kind") or "").strip().lower()
        if portal_kind not in ALLOWED_PORTAL_KINDS:
            raise ValueError(
                f"Unsupported portal_kind '{portal_kind}' for property portal '{portal_id}' in backup."
            )

        raw_url = row.get("portal_url")
        cleaned_url = _validate_portal_url(raw_url if isinstance(raw_url, str) else None)
        if not cleaned_url:
            raise ValueError(
                f"Invalid property_portals row '{portal_id}': portal_url must be a non-empty http:// or https:// URL."
            )

        raw_platform = row.get("platform")
        platform: str | None = None
        if raw_platform is not None:
            if not isinstance(raw_platform, str):
                raise ValueError(f"Invalid platform for property portal '{portal_id}' in backup.")
            plat_clean = raw_platform.strip()
            if plat_clean:
                if len(plat_clean) > 40 or BACKUP_CONTROL_CHAR_RE.search(plat_clean):
                    raise ValueError(f"Invalid platform for property portal '{portal_id}' in backup.")
                platform = plat_clean.lower()

        country_group = str(row.get("country_group") or "US").strip().upper()
        if not PORTAL_COUNTRY_GROUP_RE.match(country_group):
            raise ValueError(
                f"Invalid country_group '{country_group}' for property portal '{portal_id}' in backup."
            )
        require_vpn_match = False if country_group == "GLOBAL" else bool(row.get("require_vpn_match", 1))

        parser_hint = str(row.get("parser_hint") or "auto").strip().lower()
        if parser_hint not in ALLOWED_PORTAL_PARSER_HINTS:
            raise ValueError(
                f"Unsupported parser_hint '{parser_hint}' for property portal '{portal_id}' in backup."
            )

        raw_notes = row.get("notes")
        notes: str | None = None
        if raw_notes is not None:
            if not isinstance(raw_notes, str):
                raise ValueError(f"Invalid notes for property portal '{portal_id}' in backup.")
            notes_clean = raw_notes.strip()
            if notes_clean:
                if len(notes_clean) > 300 or BACKUP_CONTROL_CHAR_RE.search(notes_clean):
                    raise ValueError(f"Invalid notes for property portal '{portal_id}' in backup.")
                notes = notes_clean

        validated.append(
            {
                "id": portal_id,
                "name": name,
                "portal_kind": portal_kind,
                "platform": platform,
                "portal_url": cleaned_url,
                "country_group": country_group,
                "require_vpn_match": require_vpn_match,
                "parser_hint": parser_hint,
                "notes": notes,
            }
        )
    return validated


def sanitize_backup_label(label: str | None) -> str | None:
    """Validate an optional human label suffix for backup filenames."""
    if label is None:
        return None
    if not isinstance(label, str):
        raise ValueError("label must be a string.")
    cleaned = label.strip()
    if not cleaned:
        return None
    if not BACKUP_LABEL_RE.match(cleaned):
        raise ValueError(
            "Backup label must be 1-40 ASCII characters (letters, digits, '_' or '-') starting with a letter or digit."
        )
    return cleaned


def _validate_passphrase(passphrase: str) -> bytes:
    if not isinstance(passphrase, str):
        raise ValueError("Passphrase must be a string.")
    if len(passphrase) < MIN_PASSPHRASE_LEN:
        raise ValueError(f"Passphrase must be at least {MIN_PASSPHRASE_LEN} characters long.")
    if len(passphrase) > MAX_PASSPHRASE_LEN:
        raise ValueError(f"Passphrase cannot exceed {MAX_PASSPHRASE_LEN} characters.")
    if not passphrase.strip():
        raise ValueError("Passphrase cannot be blank or whitespace-only.")
    if BACKUP_CONTROL_CHAR_RE.search(passphrase):
        raise ValueError("Passphrase cannot contain control characters.")
    return passphrase.encode("utf-8")


def resolve_backup_path(raw_path: str, backups_dir: Path, imports_dir: Path) -> Path:
    """Resolve a backup filename or path strictly confined to `${PLUGIN_DATA}/backups` or `imports`."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("backup_path is required.")
    cleaned = raw_path.strip()
    if "\x00" in cleaned:
        raise ValueError("Invalid backup_path.")

    backups_root = backups_dir.resolve()
    imports_root = imports_dir.resolve()

    # Bare filename -> resolve inside backups_dir first, then imports_dir if not in backups_dir.
    if "/" not in cleaned and "\\" not in cleaned and ":" not in cleaned:
        if cleaned == ".staging":
            raise ValueError("Access denied: cannot access internal .staging directory.")
        raw_backup = backups_root / cleaned
        if raw_backup.is_symlink():
            raise ValueError(f"Access denied: refusing symlink backup file '{cleaned}'.")
        cand_backup = resolve_confined_path(raw_backup, backups_root)
        if cand_backup.is_file() and not _is_under_staging(cand_backup, backups_root):
            return cand_backup
        raw_import = imports_root / cleaned
        if raw_import.is_symlink():
            raise ValueError(f"Access denied: refusing symlink backup file '{cleaned}'.")
        cand_import = resolve_confined_path(raw_import, imports_root)
        if cand_import.is_file():
            return cand_import
        raise ValueError(f"Backup file '{cleaned}' was not found in backups/ or imports/.")

    # Explicit path -> must reside inside backups_dir OR imports_dir (never symlinks inside root or .staging).
    raw_explicit = Path(cleaned)
    for raw_root, root in ((backups_dir, backups_root), (imports_dir, imports_root)):
        try:
            resolved = resolve_confined_path(cleaned, root)
        except ValueError as exc:
            if "Access denied:" in str(exc):
                continue
            raise
        if raw_explicit.is_symlink() or _has_symlink_inside_root(raw_explicit, raw_root, root):
            raise ValueError("Access denied: refusing symlink path for backup file.")
        if root == backups_root and _is_under_staging(resolved, backups_root):
            raise ValueError("Access denied: cannot access internal .staging directory.")
        if not resolved.exists() or not resolved.is_file():
            raise ValueError(f"Backup file not found: {resolved.name}")
        return resolved

    raise ValueError(
        f"Access denied: backup path must reside inside '{backups_root}' or '{imports_root}'."
    )


def _unique_backup_path(backups_dir: Path, stem: str) -> Path:
    ensure_private_dir(backups_dir)
    candidate = backups_dir / f"{stem}.zip"
    if not candidate.exists():
        return candidate
    for idx in range(1, 1000):
        alt = backups_dir / f"{stem}-{idx}.zip"
        if not alt.exists():
            return alt
    raise RuntimeError("Could not allocate a unique backup filename in backups directory.")


def validate_and_sanitize_institution(
    raw: dict[str, Any],
    *,
    strip_ledger_coupled: bool = False,
    drop_unpinned_legacy_urls: bool = False,
    warnings_out: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Validate an institution record (SSRF/portal URLs & allowlisted config) and strip legacy session_id.

    When ``drop_unpinned_legacy_urls=True`` (used by backup export/inspect/import so one legacy
    saved URL cannot brick all backups or restores), newly pinned/tightened URL checks
    (`ibkr_flex`, `ibkr_mcp`, `schwab_api`, `schwab_mcp`, `teller`, and generic non-`redirect_url`
    endpoints) drop the offending key and append a warning to ``warnings_out`` instead of aborting.
    Core connectors (`plaid`, `enable_banking`, `robinhood_mcp`) and `redirect_url` stay strict.

    Returns `(sanitized_institution_dict, had_legacy_session_id)`.
    """
    raw_id = raw.get("id")
    if not isinstance(raw_id, str) or raw_id != raw_id.strip().lower():
        raise ValueError(f"Invalid non-canonical institution id '{raw_id}' in backup.")
    inst_id = raw_id
    if inst_id in RESERVED_SHARED_CREDENTIAL_SLUGS:
        raise ValueError(
            f"Institution id '{inst_id}' is reserved for shared provider credentials and cannot be imported."
        )
    if inst_id not in BUILT_IN_INSTITUTION_IDS and not SLUG_RE.match(inst_id):
        raise ValueError(f"Invalid institution id '{raw.get('id')}' in backup.")

    name = str(raw.get("name") or "").strip()
    if not name or BACKUP_CONTROL_CHAR_RE.search(name):
        raise ValueError(f"Invalid institution name for '{inst_id}' in backup.")

    connector_type = str(raw.get("connector_type") or "").strip()
    if connector_type not in ALLOWED_CONNECTOR_TYPES:
        raise ValueError(f"Unsupported connector_type '{connector_type}' for institution '{inst_id}'.")

    country_group = str(raw.get("country_group") or "GLOBAL").strip().upper() or "GLOBAL"
    if len(country_group) > 24 or BACKUP_CONTROL_CHAR_RE.search(country_group):
        raise ValueError(f"Invalid country_group '{country_group}' for institution '{inst_id}'.")

    raw_cadence = raw.get("sync_cadence_hours", 24)
    if isinstance(raw_cadence, bool) or not isinstance(raw_cadence, int) or not (1 <= raw_cadence <= 8760):
        raise ValueError(f"Invalid sync_cadence_hours for institution '{inst_id}'.")

    portal_url = _validate_portal_url(raw.get("portal_url"))

    raw_cfg = raw.get("config")
    if raw_cfg is None and "config_json" in raw:
        try:
            raw_cfg = json.loads(raw.get("config_json") or "{}")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Malformed config_json for institution '{inst_id}'.") from exc
    if raw_cfg is None:
        raw_cfg = {}
    if not isinstance(raw_cfg, dict):
        raise ValueError(f"Institution config for '{inst_id}' must be a JSON object.")

    had_legacy_session = bool(str(raw_cfg.get("session_id") or "").strip())
    cfg_without_session = {k: v for k, v in raw_cfg.items() if k != "session_id"}

    allowed_keys = ALLOWED_CONFIG_KEYS_BY_CONNECTOR.get(
        connector_type, frozenset()
    ) | EXPORTABLE_SYSTEM_CONFIG_KEYS_BY_CONNECTOR.get(connector_type, frozenset())
    unknown = sorted(str(k) for k in cfg_without_session if k not in allowed_keys)
    if unknown:
        raise ValueError(
            f"Unsupported config key(s) for institution '{inst_id}' ({connector_type}): {', '.join(unknown)}."
        )

    cleaned_cfg: dict[str, Any] = {}
    strip_keys = (
        LEDGER_COUPLED_CONFIG_KEYS_BY_CONNECTOR.get(connector_type, frozenset())
        if strip_ledger_coupled
        else frozenset()
    )
    for k, v in cfg_without_session.items():
        if k in strip_keys:
            continue
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        if k in {"include_account_types", "exclude_account_types"}:
            from .connectors.statement_parsers.troweprice_csv import sanitize_account_type_filter_list

            cleaned_cfg[k] = sanitize_account_type_filter_list(v, field=k)
            continue
        cleaned_cfg[k] = v

    plaid_env = DEFAULT_PLAID_ENVIRONMENT
    if connector_type == "plaid":
        plaid_env = validate_plaid_environment(cleaned_cfg.get("environment"))
        cleaned_cfg["environment"] = plaid_env
        if "country_codes" in cleaned_cfg:
            raw_cc = cleaned_cfg["country_codes"]
            if isinstance(raw_cc, str):
                cleaned_cfg["country_codes"] = validate_plaid_country_codes(
                    [c.strip() for c in raw_cc.split(",") if c.strip()]
                )
            else:
                cleaned_cfg["country_codes"] = validate_plaid_country_codes(raw_cc)

    for url_key in ("mcp_url", "base_url", "api_base_url", "oauth_token_url", "redirect_url"):
        if url_key in cleaned_cfg:
            raw_url = str(cleaned_cfg[url_key])
            if connector_type == "enable_banking" and url_key == "api_base_url":
                cleaned_cfg[url_key] = validate_enable_banking_api_base(raw_url)
            elif connector_type == "plaid" and url_key == "api_base_url":
                cleaned_cfg[url_key] = validate_plaid_api_base(raw_url, environment=plaid_env)
            elif connector_type == "robinhood_mcp" and url_key == "mcp_url":
                cleaned_cfg[url_key] = validate_robinhood_mcp_url(raw_url)
            elif connector_type == "robinhood_mcp" and url_key == "oauth_token_url":
                cleaned_cfg[url_key] = validate_robinhood_oauth_url(raw_url)
            elif connector_type == "robinhood_mcp" and url_key == "redirect_url":
                cleaned_cfg[url_key] = validate_robinhood_redirect_uri(raw_url)
            elif url_key == "redirect_url":
                cleaned_cfg[url_key] = validate_secure_endpoint_url(raw_url, allow_localhost=True)
            else:
                try:
                    if connector_type == "ibkr_flex" and url_key in {"base_url", "api_base_url"}:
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
                    else:
                        cleaned_cfg[url_key] = validate_secure_endpoint_url(
                            raw_url, allow_localhost=allow_local_api_base()
                        )
                except ValueError as exc:
                    if not drop_unpinned_legacy_urls:
                        raise
                    cleaned_cfg.pop(url_key, None)
                    if warnings_out is not None:
                        warn_msg = (
                            f"Dropped legacy or non-canonical '{url_key}' from institution "
                            f"'{inst_id}' ({connector_type}): {redact_secrets(str(exc))}"
                        )
                        if warn_msg not in warnings_out:
                            warnings_out.append(warn_msg)

    for days_key in ("tx_lookback_days", "lookback_days"):
        if days_key in cleaned_cfg:
            val = cleaned_cfg[days_key]
            if isinstance(val, bool) or not isinstance(val, int) or not (1 <= val <= 730):
                raise ValueError(f"Invalid {days_key} for institution '{inst_id}'.")

    if "tx_count" in cleaned_cfg:
        val = cleaned_cfg["tx_count"]
        if isinstance(val, bool) or not isinstance(val, int) or not (1 <= val <= 1000):
            raise ValueError(f"Invalid tx_count for institution '{inst_id}'.")

    if "query_id" in cleaned_cfg:
        qid = str(cleaned_cfg["query_id"]).strip()
        if not qid or len(qid) > 64 or BACKUP_CONTROL_CHAR_RE.search(qid):
            raise ValueError(f"Invalid query_id for institution '{inst_id}'.")
        cleaned_cfg["query_id"] = qid

    if connector_type == "enable_banking":
        for app_key in ("application_id", "app_id"):
            if app_key in cleaned_cfg:
                cleaned_cfg[app_key] = validate_enable_banking_app_id(str(cleaned_cfg[app_key]))
        if "aspsp_country" in cleaned_cfg:
            cc = str(cleaned_cfg["aspsp_country"]).strip().upper()
            if len(cc) != 2 or not cc.isalpha():
                raise ValueError(f"Invalid aspsp_country for institution '{inst_id}'.")
            cleaned_cfg["aspsp_country"] = cc
        if "aspsp_name" in cleaned_cfg:
            cleaned_cfg["aspsp_name"] = validate_enable_banking_aspsp_name(str(cleaned_cfg["aspsp_name"]))
        for eb_map_key in (EB_BACKFILLED_ACCOUNTS_KEY, EB_MAX_SUPPORTED_LOOKBACK_KEY):
            if eb_map_key in cleaned_cfg:
                raw_map = cleaned_cfg[eb_map_key]
                if not isinstance(raw_map, dict) or len(raw_map) > 100:
                    raise ValueError(f"Invalid {eb_map_key} for institution '{inst_id}'.")
                clean_map: dict[str, int] = {}
                for k_acct, v_days in raw_map.items():
                    if (
                        not isinstance(k_acct, str)
                        or not k_acct.strip()
                        or len(k_acct.strip()) > 128
                        or BACKUP_CONTROL_CHAR_RE.search(k_acct)
                    ):
                        raise ValueError(f"Invalid {eb_map_key} key for institution '{inst_id}'.")
                    if isinstance(v_days, bool) or not isinstance(v_days, int) or not (1 <= v_days <= 730):
                        raise ValueError(f"Invalid {eb_map_key} value for institution '{inst_id}'.")
                    clean_map[k_acct.strip()] = v_days
                cleaned_cfg[eb_map_key] = clean_map

    for str_meta_key in ("plaid_item_id", "plaid_institution_name", "folder_id", "parser_hint", "spreadsheet_label"):
        if str_meta_key in cleaned_cfg:
            sv = str(cleaned_cfg[str_meta_key]).strip()
            if len(sv) > 512 or BACKUP_CONTROL_CHAR_RE.search(sv):
                raise ValueError(f"Invalid {str_meta_key} for institution '{inst_id}'.")
            cleaned_cfg[str_meta_key] = sv
    if "transactions_cursor" in cleaned_cfg:
        sv = str(cleaned_cfg["transactions_cursor"]).strip()
        if len(sv) > MAX_TRANSACTIONS_CURSOR_LEN or BACKUP_CONTROL_CHAR_RE.search(sv):
            raise ValueError(f"Invalid transactions_cursor for institution '{inst_id}'.")
        cleaned_cfg["transactions_cursor"] = sv
    if "pending_residual_cash_reconcile" in cleaned_cfg:
        raw_pr = cleaned_cfg["pending_residual_cash_reconcile"]
        if not isinstance(raw_pr, dict) or len(raw_pr) > 100:
            raise ValueError(f"Invalid pending_residual_cash_reconcile for institution '{inst_id}'.")
        clean_pr: dict[str, dict[str, Any]] = {}
        for k_acct, v_entry in raw_pr.items():
            if not isinstance(k_acct, str) or not isinstance(v_entry, dict):
                raise ValueError(f"Invalid pending_residual_cash_reconcile entry for institution '{inst_id}'.")
            acct_k = k_acct.strip()
            if (
                not acct_k
                or len(acct_k) > 128
                or BACKUP_CONTROL_CHAR_RE.search(acct_k)
                or not (set(v_entry.keys()) <= {"as_of_date", "tickers"})
            ):
                raise ValueError(f"Invalid pending_residual_cash_reconcile entry for institution '{inst_id}'.")
            raw_as_of = v_entry.get("as_of_date")
            raw_tickers = v_entry.get("tickers")
            if (
                not isinstance(raw_as_of, str)
                or len(raw_as_of.strip()) != 10
                or BACKUP_CONTROL_CHAR_RE.search(raw_as_of)
                or not isinstance(raw_tickers, list)
                or not (1 <= len(raw_tickers) <= 200)
            ):
                raise ValueError(f"Invalid pending_residual_cash_reconcile payload for institution '{inst_id}'.")
            as_of = raw_as_of.strip()
            try:
                date.fromisoformat(as_of)
            except ValueError as exc:
                raise ValueError(f"Invalid pending_residual_cash_reconcile date for institution '{inst_id}'.") from exc
            clean_tickers: list[str] = []
            for tk in raw_tickers:
                if not isinstance(tk, str):
                    raise ValueError(f"Invalid pending_residual_cash_reconcile ticker for institution '{inst_id}'.")
                tks = tk.strip()
                if not tks or len(tks) > 64 or BACKUP_CONTROL_CHAR_RE.search(tks):
                    raise ValueError(f"Invalid pending_residual_cash_reconcile ticker for institution '{inst_id}'.")
                clean_tickers.append(tks)
            clean_pr[acct_k] = {"as_of_date": as_of, "tickers": clean_tickers}
        cleaned_cfg["pending_residual_cash_reconcile"] = clean_pr

    sanitized = {
        "id": inst_id,
        "name": name,
        "connector_type": connector_type,
        "country_group": country_group,
        "require_vpn_match": False if country_group == "GLOBAL" else bool(raw.get("require_vpn_match", False)),
        "enabled": bool(raw.get("enabled", True)),
        "sync_cadence_hours": raw_cadence,
        "portal_url": portal_url,
        "config": cleaned_cfg,
    }
    return sanitized, had_legacy_session


# ── Required Keys Setup Checklist & Credential Collection ───────────────────────


def _make_checklist_item(
    *,
    scope: Literal["shared", "institution"],
    connector_type: str,
    secret_id: str,
    field: str,
    required: bool,
    status: Literal["ready", "missing", "invalid", "config_missing", "info", "optional", "deprecated"],
    kind: Literal["keyring_key", "oauth_or_sca_flow", "institution_config", "antigravity_plugin"],
    action_type: Literal["prefill_keyring", "enable_banking_sca", "robinhood_oauth", "plaid_link", "edit_institution", "none"],
    portability: Literal["reusable", "session_or_rotating", "plugin_signin", "deprecated"],
    used_by_institutions: list[str],
    institution_enabled: bool,
    hint: str,
    source_configured_map: dict[str, bool] | None = None,
    encrypted_keys_set: set[str] | None = None,
) -> dict[str, Any]:
    key_id = f"{secret_id}:{field}"
    was_on_source = source_configured_map.get(key_id) if source_configured_map is not None else None
    in_enc = (key_id in encrypted_keys_set) if encrypted_keys_set is not None else False
    return {
        "key_id": key_id,
        "scope": scope,
        "connector_type": connector_type,
        "secret_id": secret_id,
        "field": field,
        "required": required,
        "status": status,
        "kind": kind,
        "action_type": action_type,
        "portability": portability,
        "used_by_institutions": sorted(set(used_by_institutions)),
        "institution_enabled": institution_enabled,
        "was_configured_on_source": was_on_source,
        "included_in_encrypted_bundle": in_enc,
        "hint": hint,
    }


def summarize_credential_checklist(items: list[dict[str, Any]]) -> dict[str, int]:
    """Compute concise summary counts over a Required Keys Setup Checklist."""
    counts = {
        "total": len(items),
        "ready": 0,
        "missing": 0,
        "invalid": 0,
        "config_missing": 0,
        "info": 0,
        "optional": 0,
        "deprecated": 0,
        "action_required": 0,
    }
    for item in items:
        st = str(item.get("status") or "")
        if st in counts:
            counts[st] += 1
        if item.get("required") and item.get("institution_enabled", True) and st in {"missing", "invalid", "config_missing"}:
            counts["action_required"] += 1
    return counts


def build_credential_setup_checklist(
    institutions: list[dict[str, Any]],
    gdrive_folders: list[dict[str, Any]],
    target_secrets: SecretStore,
    *,
    source_required_credentials: list[dict[str, Any]] | None = None,
    encrypted_credential_keys: list[str] | None = None,
    prechecked_status: KeyringStatus | None = None,
) -> list[dict[str, Any]]:
    """Evaluate every configured/imported connection against `target_secrets` (zero secret values returned).

    Reuses connector validation helpers directly so status matches `_credentials_present()` and `check_health()`.
    """
    if prechecked_status is not None:
        if not prechecked_status["available"]:
            target_secrets = _UnavailableSecretReadView(prechecked_status)
    else:
        target_secrets, _ = non_blocking_read_view(target_secrets)
    source_map: dict[str, bool] | None = None
    if source_required_credentials is not None:
        source_map = {}
        for entry in source_required_credentials:
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("secret_id") or "")
            fld = str(entry.get("field") or "")
            if sid and fld and isinstance(entry.get("was_configured_on_source"), bool):
                source_map[f"{sid}:{fld}"] = bool(entry["was_configured_on_source"])
    enc_set = (
        {str(k) for k in encrypted_credential_keys if isinstance(k, str)}
        if encrypted_credential_keys is not None
        else None
    )

    items: list[dict[str, Any]] = []

    # 1. Shared Enable Banking provider keys (if any EB institution relies on shared keys).
    eb_insts = [i for i in institutions if i.get("connector_type") == "enable_banking"]
    if eb_insts:
        eb_needing_shared_app: list[str] = []
        eb_needing_shared_key: list[str] = []
        eb_needing_redirect: list[str] = []
        for inst in eb_insts:
            iid = str(inst["id"])
            cfg = inst.get("config") or {}
            inst_enabled = bool(inst.get("enabled", True))
            has_cfg_app = bool(str(cfg.get("application_id") or cfg.get("app_id") or "").strip())
            raw_own_app = (
                str(target_secrets.get_secret(iid, "app_id") or "").strip()
                if iid != SHARED_ENABLE_BANKING_SECRET_ID
                else ""
            )
            has_own_secret_app = bool(raw_own_app)
            if has_own_secret_app and not has_cfg_app:
                try:
                    validate_enable_banking_app_id(raw_own_app)
                except ValueError:
                    items.append(
                        _make_checklist_item(
                            scope="institution",
                            connector_type="enable_banking",
                            secret_id=iid,
                            field="app_id",
                            required=True,
                            status="invalid",
                            kind="keyring_key",
                            action_type="prefill_keyring",
                            portability="reusable",
                            used_by_institutions=[iid],
                            institution_enabled=inst_enabled,
                            hint=f"Per-bank Enable Banking app_id for '{iid}' is not a valid UUID; replace or delete it to use shared 'enable_banking:app_id'.",
                            source_configured_map=source_map,
                            encrypted_keys_set=enc_set,
                        )
                    )
            has_own_app = has_cfg_app or has_own_secret_app
            if not has_own_app:
                eb_needing_shared_app.append(iid)
            has_own_key = iid != SHARED_ENABLE_BANKING_SECRET_ID and target_secrets.has_secret(iid, "private_key_pem")
            if not has_own_key:
                eb_needing_shared_key.append(iid)
            has_own_redir = bool(str(cfg.get("redirect_url") or "").strip()) or (
                iid != SHARED_ENABLE_BANKING_SECRET_ID and target_secrets.has_secret(iid, "redirect_url")
            )
            if not has_own_redir:
                eb_needing_redirect.append(iid)

        if eb_needing_shared_app:
            raw_app_id = str(target_secrets.get_secret(SHARED_ENABLE_BANKING_SECRET_ID, "app_id") or "").strip()
            if not raw_app_id:
                app_status: Literal["ready", "missing", "invalid"] = "missing"
            else:
                try:
                    validate_enable_banking_app_id(raw_app_id)
                    app_status = "ready"
                except ValueError:
                    app_status = "invalid"
            items.append(
                _make_checklist_item(
                    scope="shared",
                    connector_type="enable_banking",
                    secret_id=SHARED_ENABLE_BANKING_SECRET_ID,
                    field="app_id",
                    required=True,
                    status=app_status,
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="reusable",
                    used_by_institutions=eb_needing_shared_app,
                    institution_enabled=any(
                        bool(i.get("enabled", True)) for i in eb_insts if str(i["id"]) in eb_needing_shared_app
                    ),
                    hint="Enable Banking Control Panel Application UUID (shared across EU PSD2 banks).",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )

        if eb_needing_shared_key:
            has_key = target_secrets.has_secret(SHARED_ENABLE_BANKING_SECRET_ID, "private_key_pem")
            items.append(
                _make_checklist_item(
                    scope="shared",
                    connector_type="enable_banking",
                    secret_id=SHARED_ENABLE_BANKING_SECRET_ID,
                    field="private_key_pem",
                    required=True,
                    status="ready" if has_key else "missing",
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="reusable",
                    used_by_institutions=eb_needing_shared_key,
                    institution_enabled=any(
                        bool(i.get("enabled", True)) for i in eb_insts if str(i["id"]) in eb_needing_shared_key
                    ),
                    hint="Enable Banking RSA private key PEM file (upload via Select PEM File under slug 'enable_banking').",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )

        if eb_needing_redirect:
            has_shared_redir = target_secrets.has_secret(SHARED_ENABLE_BANKING_SECRET_ID, "redirect_url")
            items.append(
                _make_checklist_item(
                    scope="shared",
                    connector_type="enable_banking",
                    secret_id=SHARED_ENABLE_BANKING_SECRET_ID,
                    field="redirect_url",
                    required=False,
                    status="ready" if has_shared_redir else "optional",
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="reusable",
                    used_by_institutions=eb_needing_redirect,
                    institution_enabled=any(
                        bool(i.get("enabled", True)) for i in eb_insts if str(i["id"]) in eb_needing_redirect
                    ),
                    hint="Optional default HTTPS Redirect URL registered in Enable Banking Control Panel (used during Authorize SCA).",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )

    # 2. Shared Plaid provider keys (if any Plaid institution relies on shared keys).
    plaid_insts = [i for i in institutions if i.get("connector_type") == "plaid"]
    if plaid_insts:
        plaid_shared_status = get_shared_plaid_status(target_secrets)
        plaid_needing_cid: list[str] = []
        plaid_needing_prod_sec: list[str] = []
        plaid_needing_sbox_sec: list[str] = []
        for inst in plaid_insts:
            iid = str(inst["id"])
            cfg = inst.get("config") or {}
            inst_enabled = bool(inst.get("enabled", True))
            env = DEFAULT_PLAID_ENVIRONMENT
            try:
                env = validate_plaid_environment(cfg.get("environment"))
            except ValueError:
                env = DEFAULT_PLAID_ENVIRONMENT
            raw_own_cid = (
                str(target_secrets.get_secret(iid, "client_id") or "").strip()
                if iid != SHARED_PLAID_SECRET_ID
                else ""
            )
            if not raw_own_cid:
                plaid_needing_cid.append(iid)
            else:
                try:
                    validate_plaid_client_id(raw_own_cid)
                except ValueError:
                    items.append(
                        _make_checklist_item(
                            scope="institution",
                            connector_type="plaid",
                            secret_id=iid,
                            field="client_id",
                            required=True,
                            status="invalid",
                            kind="keyring_key",
                            action_type="prefill_keyring",
                            portability="reusable",
                            used_by_institutions=[iid],
                            institution_enabled=inst_enabled,
                            hint=f"Per-bank Plaid client_id for '{iid}' is invalid; replace or remove it to use shared 'plaid:client_id'.",
                            source_configured_map=source_map,
                            encrypted_keys_set=enc_set,
                        )
                    )
            if env == "sandbox":
                raw_own_sbox = (
                    str(target_secrets.get_secret(iid, "sandbox_secret") or "").strip()
                    if iid != SHARED_PLAID_SECRET_ID
                    else ""
                )
                raw_own_sec = (
                    str(target_secrets.get_secret(iid, "secret") or "").strip()
                    if (iid != SHARED_PLAID_SECRET_ID and not raw_own_sbox)
                    else ""
                )
                if not (raw_own_sbox or raw_own_sec):
                    plaid_needing_sbox_sec.append(iid)
                else:
                    own_fld = "sandbox_secret" if raw_own_sbox else "secret"
                    own_val = raw_own_sbox if raw_own_sbox else raw_own_sec
                    try:
                        validate_plaid_secret(own_val)
                    except ValueError:
                        items.append(
                            _make_checklist_item(
                                scope="institution",
                                connector_type="plaid",
                                secret_id=iid,
                                field=own_fld,
                                required=True,
                                status="invalid",
                                kind="keyring_key",
                                action_type="prefill_keyring",
                                portability="reusable",
                                used_by_institutions=[iid],
                                institution_enabled=inst_enabled,
                                hint=f"Per-bank Plaid {own_fld} for '{iid}' is invalid; replace or remove it to use shared Plaid keys.",
                                source_configured_map=source_map,
                                encrypted_keys_set=enc_set,
                            )
                        )
            else:
                raw_own_prod_sec = (
                    str(target_secrets.get_secret(iid, "secret") or "").strip()
                    if iid != SHARED_PLAID_SECRET_ID
                    else ""
                )
                if not raw_own_prod_sec:
                    plaid_needing_prod_sec.append(iid)
                else:
                    try:
                        validate_plaid_secret(raw_own_prod_sec)
                    except ValueError:
                        items.append(
                            _make_checklist_item(
                                scope="institution",
                                connector_type="plaid",
                                secret_id=iid,
                                field="secret",
                                required=True,
                                status="invalid",
                                kind="keyring_key",
                                action_type="prefill_keyring",
                                portability="reusable",
                                used_by_institutions=[iid],
                                institution_enabled=inst_enabled,
                                hint=f"Per-bank Plaid secret for '{iid}' is invalid; replace or remove it to use shared 'plaid:secret'.",
                                source_configured_map=source_map,
                                encrypted_keys_set=enc_set,
                            )
                        )

        if plaid_needing_cid:
            cid_status: Literal["ready", "missing", "invalid"] = (
                "ready"
                if plaid_shared_status["client_id_valid"]
                else ("invalid" if plaid_shared_status["has_client_id"] else "missing")
            )
            items.append(
                _make_checklist_item(
                    scope="shared",
                    connector_type="plaid",
                    secret_id=SHARED_PLAID_SECRET_ID,
                    field="client_id",
                    required=True,
                    status=cid_status,
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="reusable",
                    used_by_institutions=plaid_needing_cid,
                    institution_enabled=any(
                        bool(i.get("enabled", True)) for i in plaid_insts if str(i["id"]) in plaid_needing_cid
                    ),
                    hint="Plaid Dashboard -> Developers -> Keys -> client_id (shared across all Plaid banks).",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )

        if plaid_needing_prod_sec:
            sec_status: Literal["ready", "missing", "invalid"] = (
                "ready"
                if plaid_shared_status["secret_valid"]
                else ("invalid" if plaid_shared_status["has_secret"] else "missing")
            )
            items.append(
                _make_checklist_item(
                    scope="shared",
                    connector_type="plaid",
                    secret_id=SHARED_PLAID_SECRET_ID,
                    field="secret",
                    required=True,
                    status=sec_status,
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="reusable",
                    used_by_institutions=plaid_needing_prod_sec,
                    institution_enabled=any(
                        bool(i.get("enabled", True)) for i in plaid_insts if str(i["id"]) in plaid_needing_prod_sec
                    ),
                    hint="Plaid Production / Free Trial API secret (shared across live US/CA Plaid banks).",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )

        if plaid_needing_sbox_sec:
            # Match resolve_plaid_credentials(): explicit sandbox_secret takes precedence over secret.
            if plaid_shared_status["has_sandbox_secret"]:
                sbox_status: Literal["ready", "missing", "invalid"] = (
                    "ready" if plaid_shared_status["sandbox_secret_valid"] else "invalid"
                )
            else:
                sbox_status = (
                    "ready"
                    if plaid_shared_status["secret_valid"]
                    else ("invalid" if plaid_shared_status["has_secret"] else "missing")
                )
            items.append(
                _make_checklist_item(
                    scope="shared",
                    connector_type="plaid",
                    secret_id=SHARED_PLAID_SECRET_ID,
                    field="sandbox_secret",
                    required=True,
                    status=sbox_status,
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="reusable",
                    used_by_institutions=plaid_needing_sbox_sec,
                    institution_enabled=any(
                        bool(i.get("enabled", True)) for i in plaid_insts if str(i["id"]) in plaid_needing_sbox_sec
                    ),
                    hint="Plaid Sandbox secret (used by sandbox-mode Plaid institutions).",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )

    # 3. Per-institution keys & config prerequisites.
    for inst in institutions:
        iid = str(inst["id"])
        ct = str(inst.get("connector_type") or "")
        cfg = inst.get("config") or {}
        enabled = bool(inst.get("enabled", True))

        if ct in {"market_data", "browser_fallback", "sheets_bootstrap", "manual"}:
            continue

        if ct == "enable_banking":
            _, _, sess = resolve_enable_banking_credentials(target_secrets, iid, cfg)
            # Only trust keyring session (legacy config session is scrubbed on export/import)
            has_sess = bool(target_secrets.has_secret(iid, "session_id") or sess)
            items.append(
                _make_checklist_item(
                    scope="institution",
                    connector_type=ct,
                    secret_id=iid,
                    field="session_id",
                    required=True,
                    status="ready" if has_sess else "missing",
                    kind="oauth_or_sca_flow",
                    action_type="enable_banking_sca",
                    portability="session_or_rotating",
                    used_by_institutions=[iid],
                    institution_enabled=enabled,
                    hint=f"Click 'Authorize SCA' on '{iid}' in Connections to establish a 180-day AIS bank consent (or unlock from encrypted backup).",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )
        elif ct == "plaid":
            env = DEFAULT_PLAID_ENVIRONMENT
            try:
                env = validate_plaid_environment(cfg.get("environment"))
            except ValueError:
                env = DEFAULT_PLAID_ENVIRONMENT
            _, _, access_tok = resolve_plaid_credentials(target_secrets, iid, cfg, environment=env)
            if not access_tok:
                tok_status: Literal["ready", "missing", "invalid"] = "missing"
            elif plaid_access_token_matches_environment(access_tok, env):
                tok_status = "ready"
            else:
                tok_status = "invalid"
            items.append(
                _make_checklist_item(
                    scope="institution",
                    connector_type=ct,
                    secret_id=iid,
                    field="access_token",
                    required=True,
                    status=tok_status,
                    kind="oauth_or_sca_flow",
                    action_type="plaid_link",
                    portability="reusable",
                    used_by_institutions=[iid],
                    institution_enabled=enabled,
                    hint=(
                        f"Click 'Connect Plaid' on '{iid}' to link via Hosted Link (reusable token — transferring via "
                        "encrypted backup preserves your Plaid 10-Item Trial quota)."
                    ),
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )
        elif ct == "ibkr_flex":
            has_tok = target_secrets.has_secret(iid, "token")
            items.append(
                _make_checklist_item(
                    scope="institution",
                    connector_type=ct,
                    secret_id=iid,
                    field="token",
                    required=True,
                    status="ready" if has_tok else "missing",
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="reusable",
                    used_by_institutions=[iid],
                    institution_enabled=enabled,
                    hint="Read-only IBKR Flex Web Service Token (from IBKR Client Portal -> Flex Web Service Configuration).",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )
            if not str(cfg.get("query_id") or "").strip():
                items.append(
                    _make_checklist_item(
                        scope="institution",
                        connector_type=ct,
                        secret_id=iid,
                        field="query_id",
                        required=True,
                        status="config_missing",
                        kind="institution_config",
                        action_type="edit_institution",
                        portability="reusable",
                        used_by_institutions=[iid],
                        institution_enabled=enabled,
                        hint=f"Edit '{iid}' and set your IBKR Activity Flex Query ID.",
                        source_configured_map=source_map,
                        encrypted_keys_set=enc_set,
                    )
                )
        elif ct == "ibkr_mcp":
            has_tok = target_secrets.has_secret(iid, "oauth_token_json")
            items.append(
                _make_checklist_item(
                    scope="institution",
                    connector_type=ct,
                    secret_id=iid,
                    field="oauth_token_json",
                    required=True,
                    status="ready" if has_tok else "missing",
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="session_or_rotating",
                    used_by_institutions=[iid],
                    institution_enabled=enabled,
                    hint="IBKR Official MCP OAuth token JSON. Re-authorize on the new computer if syncing from multiple machines.",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )
        elif ct == "robinhood_mcp":
            has_tok = target_secrets.has_secret(iid, "oauth_token_json")
            items.append(
                _make_checklist_item(
                    scope="institution",
                    connector_type=ct,
                    secret_id=iid,
                    field="oauth_token_json",
                    required=True,
                    status="ready" if has_tok else "missing",
                    kind="oauth_or_sca_flow",
                    action_type="robinhood_oauth",
                    portability="session_or_rotating",
                    used_by_institutions=[iid],
                    institution_enabled=enabled,
                    hint=(
                        f"Click 'Authorize OAuth' on '{iid}' in Connections to run Robinhood OAuth 2.1 PKCE "
                        "(stores both oauth_token_json and client_id; re-authorize if syncing on multiple machines)."
                    ),
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )
        elif ct == "schwab_api":
            has_tok = target_secrets.has_secret(iid, "oauth_token_json")
            items.append(
                _make_checklist_item(
                    scope="institution",
                    connector_type=ct,
                    secret_id=iid,
                    field="oauth_token_json",
                    required=True,
                    status="ready" if has_tok else "missing",
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="session_or_rotating",
                    used_by_institutions=[iid],
                    institution_enabled=enabled,
                    hint="Schwab Developer API OAuth 2.0 token JSON (re-authorize if syncing from multiple machines).",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )
            for opt_field, opt_hint in (
                ("client_id", "Recommended Schwab App Key (client_id) for automatic OAuth token refresh."),
                ("client_secret", "Recommended Schwab App Secret (client_secret) for automatic OAuth token refresh."),
            ):
                has_opt = target_secrets.has_secret(iid, opt_field)
                items.append(
                    _make_checklist_item(
                        scope="institution",
                        connector_type=ct,
                        secret_id=iid,
                        field=opt_field,
                        required=False,
                        status="ready" if has_opt else "optional",
                        kind="keyring_key",
                        action_type="prefill_keyring",
                        portability="reusable",
                        used_by_institutions=[iid],
                        institution_enabled=enabled,
                        hint=opt_hint,
                        source_configured_map=source_map,
                        encrypted_keys_set=enc_set,
                    )
                )
        elif ct == "schwab_mcp":
            has_tok = target_secrets.has_secret(iid, "oauth_token_json")
            items.append(
                _make_checklist_item(
                    scope="institution",
                    connector_type=ct,
                    secret_id=iid,
                    field="oauth_token_json",
                    required=True,
                    status="ready" if has_tok else "missing",
                    kind="keyring_key",
                    action_type="prefill_keyring",
                    portability="session_or_rotating",
                    used_by_institutions=[iid],
                    institution_enabled=enabled,
                    hint="Schwab Official MCP pilot OAuth token JSON.",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )
            if not str(cfg.get("mcp_url") or "").strip():
                items.append(
                    _make_checklist_item(
                        scope="institution",
                        connector_type=ct,
                        secret_id=iid,
                        field="mcp_url",
                        required=True,
                        status="config_missing",
                        kind="institution_config",
                        action_type="edit_institution",
                        portability="reusable",
                        used_by_institutions=[iid],
                        institution_enabled=enabled,
                        hint=f"Edit '{iid}' and configure your Schwab MCP pilot HTTPS URL.",
                        source_configured_map=source_map,
                        encrypted_keys_set=enc_set,
                    )
                )
        elif ct == "simplefin":
            has_url = target_secrets.has_secret(iid, "access_url")
            has_setup = target_secrets.has_secret(iid, "setup_token")
            src_has_url = bool(source_map and source_map.get(f"{iid}:access_url"))
            src_has_setup = bool(source_map and source_map.get(f"{iid}:setup_token"))
            enc_has_url = bool(enc_set and f"{iid}:access_url" in enc_set)
            enc_has_setup = bool(enc_set and f"{iid}:setup_token" in enc_set)
            if has_url:
                sf_field = "access_url"
            elif has_setup:
                sf_field = "setup_token"
            elif (src_has_setup or enc_has_setup) and not (src_has_url or enc_has_url):
                sf_field = "setup_token"
            else:
                sf_field = "access_url"
            sf_item = _make_checklist_item(
                scope="institution",
                connector_type=ct,
                secret_id=iid,
                field=sf_field,
                required=True,
                status="ready" if (has_url or has_setup) else "missing",
                kind="keyring_key",
                action_type="prefill_keyring",
                portability="reusable",
                used_by_institutions=[iid],
                institution_enabled=enabled,
                hint="SimpleFIN Bridge claimed 'access_url' (reusable) or a fresh one-time 'setup_token'.",
                source_configured_map=source_map,
                encrypted_keys_set=enc_set,
            )
            if source_map is not None:
                sf_item["was_configured_on_source"] = src_has_url or src_has_setup
            if enc_set is not None:
                sf_item["included_in_encrypted_bundle"] = enc_has_url or enc_has_setup
            items.append(sf_item)
        elif ct == "teller":
            items.append(
                _make_checklist_item(
                    scope="institution",
                    connector_type=ct,
                    secret_id=iid,
                    field="access_token",
                    required=False,
                    status="deprecated",
                    kind="keyring_key",
                    action_type="none",
                    portability="deprecated",
                    used_by_institutions=[iid],
                    institution_enabled=enabled,
                    hint="Teller.io shut down its API in July 2026. Migrate this bank to Plaid or SimpleFIN.",
                    source_configured_map=source_map,
                    encrypted_keys_set=enc_set,
                )
            )

    # 4. Linked Google Drive folders / standalone OAuth note (avoid false-positive missing error).
    gdrive_insts = [i for i in institutions if i.get("connector_type") == "gdrive_folder"]
    if gdrive_folders or gdrive_insts:
        gdrive_any_enabled = bool(gdrive_folders) or any(bool(i.get("enabled", True)) for i in gdrive_insts)
        gdrive_refs = [f"folder:{f.get('label') or f.get('folder_id')}" for f in gdrive_folders] + [
            str(i["id"]) for i in gdrive_insts
        ]
        items.append(
            _make_checklist_item(
                scope="shared",
                connector_type="gdrive_folder",
                secret_id=ANTIGRAVITY_GDRIVE_PLUGIN_ID,
                field="signin",
                required=True,
                status="info",
                kind="antigravity_plugin",
                action_type="none",
                portability="plugin_signin",
                used_by_institutions=gdrive_refs,
                institution_enabled=gdrive_any_enabled,
                hint="Primary mode: connect Google Drive in your agent app (e.g., Antigravity Plugins Manager `gdrive readonly`).",
                source_configured_map=source_map,
                encrypted_keys_set=enc_set,
            )
        )
        has_standalone_gd = target_secrets.has_secret(SHARED_GDRIVE_OAUTH_SLUG, "token_json")
        gd_was_on_source = (source_map or {}).get(f"{SHARED_GDRIVE_OAUTH_SLUG}:token_json") is True
        items.append(
            _make_checklist_item(
                scope="shared",
                connector_type="gdrive_folder",
                secret_id=SHARED_GDRIVE_OAUTH_SLUG,
                field="token_json",
                required=False,
                status="ready" if has_standalone_gd else ("missing" if gd_was_on_source else "optional"),
                kind="keyring_key",
                action_type="prefill_keyring",
                portability="session_or_rotating",
                used_by_institutions=gdrive_refs,
                institution_enabled=gdrive_any_enabled,
                hint="Optional standalone Google Drive API OAuth token JSON (only needed if not using your agent app's Google Drive access).",
                source_configured_map=source_map,
                encrypted_keys_set=enc_set,
            )
        )

    return items


def collect_exportable_credentials(
    institutions: list[dict[str, Any]],
    gdrive_folders: list[dict[str, Any]],
    source_secrets: SecretStore,
) -> list[dict[str, str]]:
    """Collect all referenced OS Keyring secret entries present in `source_secrets` for encrypted export."""
    candidates: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(secret_id: str, field: str) -> None:
        pair = (secret_id, field)
        if pair not in seen:
            seen.add(pair)
            candidates.append(pair)

    has_eb = any(i.get("connector_type") == "enable_banking" for i in institutions)
    has_plaid = any(i.get("connector_type") == "plaid" for i in institutions)
    has_gdrive = bool(gdrive_folders) or any(i.get("connector_type") == "gdrive_folder" for i in institutions)

    if has_eb:
        for f in ("app_id", "private_key_pem", "redirect_url"):
            _add(SHARED_ENABLE_BANKING_SECRET_ID, f)
    if has_plaid:
        for f in ("client_id", "secret", "sandbox_secret"):
            _add(SHARED_PLAID_SECRET_ID, f)
    if has_gdrive:
        _add(SHARED_GDRIVE_OAUTH_SLUG, "token_json")

    for inst in institutions:
        iid = str(inst["id"])
        ct = str(inst.get("connector_type") or "")
        if ct == "enable_banking":
            for f in ("session_id", "app_id", "private_key_pem", "redirect_url"):
                _add(iid, f)
        elif ct == "plaid":
            for f in ("access_token", "client_id", "secret", "sandbox_secret"):
                _add(iid, f)
        elif ct == "ibkr_flex":
            _add(iid, "token")
        elif ct in {"ibkr_mcp", "schwab_mcp"}:
            _add(iid, "oauth_token_json")
        elif ct == "robinhood_mcp":
            _add(iid, "oauth_token_json")
            _add(iid, "client_id")
        elif ct == "schwab_api":
            _add(iid, "oauth_token_json")
            _add(iid, "client_id")
            _add(iid, "client_secret")
        elif ct == "simplefin":
            _add(iid, "access_url")
            _add(iid, "setup_token")
        elif ct == "teller":
            for f in ("access_token", "cert_pem", "key_pem"):
                _add(iid, f)

    collected: list[dict[str, str]] = []
    for sid, fld in candidates:
        val = get_secret_strict(source_secrets, sid, fld)
        if val:
            collected.append({"secret_id": sid, "field": fld, "value": val})
    return collected


# ── Authenticated Keyring Encryption (Scrypt + AES-256-GCM) ───────────────────


def encrypt_credentials_envelope(
    entries: list[dict[str, str]],
    passphrase: str,
    *,
    exported_at: str,
) -> bytes:
    """Encrypt keyring entries into an authenticated `Scrypt + AES-256-GCM` JSON envelope."""
    pass_bytes = _validate_passphrase(passphrase)
    if not entries:
        raise ValueError("Cannot encrypt an empty credentials list.")
    if len(entries) > MAX_ENCRYPTED_CREDENTIAL_ENTRIES:
        raise ValueError(f"Too many credential entries (max {MAX_ENCRYPTED_CREDENTIAL_ENTRIES}).")

    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = Scrypt(salt=salt, length=SCRYPT_KEY_LEN, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P).derive(pass_bytes)

    header = {
        "format": ENCRYPTED_CREDS_FORMAT,
        "version": ENCRYPTED_CREDS_VERSION,
        "kdf": "scrypt",
        "kdf_params": {"n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "dklen": SCRYPT_KEY_LEN},
        "cipher": "aes-256-gcm",
        "salt_b64": base64.b64encode(salt).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "entry_count": len(entries),
    }
    aad = json.dumps(header, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    plaintext = json.dumps(
        {"version": ENCRYPTED_CREDS_VERSION, "exported_at": exported_at, "entries": entries},
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    envelope = {**header, "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii")}
    return json.dumps(envelope, indent=2, sort_keys=True, allow_nan=False).encode("utf-8")


def _inspect_encrypted_envelope_header(raw_bytes: bytes) -> dict[str, Any]:
    """Parse and validate `credentials.enc` header metadata without decrypting."""
    try:
        envelope = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Encrypted credentials file is not valid UTF-8 JSON.") from exc
    if not isinstance(envelope, dict):
        raise ValueError("Encrypted credentials envelope must be a JSON object.")
    unexpected_keys = sorted(set(envelope.keys()) - ENVELOPE_ALLOWED_TOP_KEYS)
    if unexpected_keys:
        raise ValueError(
            "Encrypted credentials envelope contains unexpected key(s): " + ", ".join(unexpected_keys[:8])
        )
    if envelope.get("format") != ENCRYPTED_CREDS_FORMAT:
        raise ValueError("Unsupported encrypted credentials format.")
    if type(envelope.get("version")) is not int or envelope.get("version") != ENCRYPTED_CREDS_VERSION:
        raise ValueError(f"Unsupported encrypted credentials version: {envelope.get('version')}.")
    if envelope.get("kdf") != "scrypt" or envelope.get("cipher") != "aes-256-gcm":
        raise ValueError("Unsupported KDF or cipher in encrypted credentials envelope.")

    params = envelope.get("kdf_params")
    if not isinstance(params, dict):
        raise ValueError("Missing kdf_params in encrypted credentials envelope.")
    n = params.get("n")
    r = params.get("r")
    p = params.get("p")
    dklen = params.get("dklen")
    if (
        isinstance(n, bool)
        or n not in ALLOWED_SCRYPT_N
        or isinstance(r, bool)
        or r != 8
        or isinstance(p, bool)
        or not isinstance(p, int)
        or not (1 <= p <= 4)
        or isinstance(dklen, bool)
        or dklen != 32
    ):
        raise ValueError("Unsupported or unsafe Scrypt KDF parameters in encrypted credentials envelope.")

    entry_count = envelope.get("entry_count")
    if isinstance(entry_count, bool) or not isinstance(entry_count, int) or not (0 <= entry_count <= MAX_ENCRYPTED_CREDENTIAL_ENTRIES):
        raise ValueError("Invalid entry_count in encrypted credentials envelope.")

    for b64_key, expected_len in (("salt_b64", 16), ("nonce_b64", 12)):
        raw_b64 = envelope.get(b64_key)
        if not isinstance(raw_b64, str):
            raise ValueError(f"Missing {b64_key} in encrypted credentials envelope.")
        try:
            decoded = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Invalid base64 for {b64_key}.") from exc
        if len(decoded) != expected_len:
            raise ValueError(f"Invalid decoded length for {b64_key}.")

    ct_b64 = envelope.get("ciphertext_b64")
    if not isinstance(ct_b64, str) or not ct_b64:
        raise ValueError("Missing ciphertext_b64 in encrypted credentials envelope.")
    try:
        ct_bytes = base64.b64decode(ct_b64.encode("ascii"), validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Invalid base64 ciphertext in encrypted credentials envelope.") from exc
    if len(ct_bytes) < 16:
        raise ValueError("Truncated ciphertext in encrypted credentials envelope.")

    return envelope


def decrypt_credentials_envelope(
    raw_bytes: bytes,
    passphrase: str,
    *,
    institution_connector_types: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Decrypt and strictly validate `credentials.enc` entries using passphrase (never leaks secrets in errors)."""
    pass_bytes = _validate_passphrase(passphrase)
    envelope = _inspect_encrypted_envelope_header(raw_bytes)
    params = envelope["kdf_params"]
    salt = base64.b64decode(envelope["salt_b64"].encode("ascii"), validate=True)
    nonce = base64.b64decode(envelope["nonce_b64"].encode("ascii"), validate=True)
    ciphertext = base64.b64decode(envelope["ciphertext_b64"].encode("ascii"), validate=True)

    header = {k: v for k, v in envelope.items() if k != "ciphertext_b64"}
    aad = json.dumps(header, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")

    key = Scrypt(
        salt=salt,
        length=int(params["dklen"]),
        n=int(params["n"]),
        r=int(params["r"]),
        p=int(params["p"]),
    ).derive(pass_bytes)

    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise ValueError("Incorrect passphrase or corrupted encrypted credentials bundle.") from exc

    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Decrypted credentials payload is malformed.") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
        raise ValueError("Decrypted credentials payload is missing 'entries'.")
    raw_entries = payload["entries"]
    if len(raw_entries) != int(envelope["entry_count"]):
        raise ValueError("Decrypted credentials count does not match envelope header.")

    conn_map = institution_connector_types or {}
    validated: list[dict[str, str]] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            raise ValueError("Each decrypted credential entry must be an object.")
        sid = str(item.get("secret_id") or "").strip()
        fld = str(item.get("field") or "").strip()
        val = item.get("value")
        if not sid or not fld or not isinstance(val, str) or not val.strip():
            raise ValueError("Decrypted credential entry has empty secret_id, field, or value.")
        if (
            sid not in RESERVED_SHARED_CREDENTIAL_SLUGS
            and sid not in BUILT_IN_INSTITUTION_IDS
            and not SLUG_RE.match(sid)
        ):
            raise ValueError("Decrypted credential entry has an invalid secret_id format.")
        if not CREDENTIAL_FIELD_RE.match(fld):
            raise ValueError("Decrypted credential entry has an invalid field name format.")
        _secret_key(sid, fld)  # Enforce valid keyring key naming & no reserved chunk markers
        if len(val.encode("utf-8")) > MAX_SECRET_UTF8_BYTES:
            raise ValueError(f"Decrypted secret '{sid}:{fld}' exceeds maximum supported size.")

        fld_l = fld.lower()
        clean_val = val.strip()
        try:
            if fld_l == "app_id":
                clean_val = validate_enable_banking_app_id(clean_val)
            elif fld_l == "redirect_url":
                clean_val = validate_secure_endpoint_url(clean_val, allow_localhost=True)
            elif sid == SHARED_PLAID_SECRET_ID or conn_map.get(sid) == "plaid":
                if fld_l == "client_id":
                    clean_val = validate_plaid_client_id(clean_val)
                elif fld_l in {"secret", "sandbox_secret"}:
                    clean_val = validate_plaid_secret(clean_val)
        except ValueError:
            # Redact secret value: surface only key identifier & validation failure (never chain inner exc).
            raise ValueError(f"Decrypted credential '{sid}:{fld}' failed format validation.") from None

        validated.append({"secret_id": sid, "field": fld, "value": clean_val})

    return validated


# ── Safe ZIP Archive Extraction & Checksum Verification ───────────────────────


def _is_zip_file(path: Path) -> bool:
    with path.open("rb") as fh:
        sig = fh.read(4)
    return sig in {b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"}


def _is_sqlite_file(path: Path) -> bool:
    with path.open("rb") as fh:
        sig = fh.read(len(SQLITE_MAGIC_HEADER))
    return sig == SQLITE_MAGIC_HEADER


def _safe_extract_zip(zip_path: Path, staging_dir: Path) -> tuple[dict[str, Any], dict[str, Path]]:
    """Validate and safely extract a Financial Planner backup `.zip` into `staging_dir`."""
    extracted: dict[str, Path] = {}
    digests: dict[str, tuple[str, int]] = {}
    total_uncompressed = 0

    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("File is not a valid ZIP archive.") from exc

    try:
        with zf:
            infos = zf.infolist()
            if not infos:
                raise ValueError("Backup ZIP archive is empty.")
            if len(infos) > MAX_ZIP_ENTRIES:
                raise ValueError(f"Backup ZIP archive has too many entries (max {MAX_ZIP_ENTRIES}).")

            info_by_name: dict[str, zipfile.ZipInfo] = {}
            for info in infos:
                raw_name = info.filename
                if info.is_dir():
                    raise ValueError(f"Unexpected directory entry '{raw_name}' inside backup archive.")
                if (
                    "\\" in raw_name
                    or "/" in raw_name
                    or raw_name.startswith("/")
                    or ".." in raw_name.split("/")
                    or posixpath.normpath(raw_name) != raw_name
                ):
                    raise ValueError(f"Refusing unsafe archive entry path '{raw_name}'.")
                mode_bits = (info.external_attr >> 16) & 0o170000
                if mode_bits == 0o120000:
                    raise ValueError(f"Refusing symlink entry '{raw_name}' inside backup archive.")
                if mode_bits not in {0, 0o100000}:
                    raise ValueError(f"Refusing non-regular file entry '{raw_name}' inside backup archive.")
                if info.flag_bits & 0x1:
                    raise ValueError(
                        "Refusing ZIP-level encrypted entry; Financial Planner uses authenticated credentials.enc instead."
                    )
                if raw_name in info_by_name:
                    raise ValueError(f"Refusing duplicate archive entry '{raw_name}'.")
                if raw_name not in ALLOWED_ARCHIVE_FILES:
                    raise ValueError(f"Unexpected file '{raw_name}' inside backup archive.")
                info_by_name[raw_name] = info

            if "manifest.json" not in info_by_name:
                raise ValueError("Backup archive is missing required 'manifest.json'.")

            def _extract_entry(
                entry_name: str,
                entry_info: zipfile.ZipInfo,
                *,
                max_bytes: int,
                expected_magic: bytes | None = None,
            ) -> tuple[Path, str, int]:
                nonlocal total_uncompressed
                out_path = staging_dir / entry_name
                hasher = hashlib.sha256()
                written = 0
                magic_checked = expected_magic is None
                magic_buf = bytearray()
                with zf.open(entry_info, "r") as src, out_path.open("wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        if not magic_checked and expected_magic is not None:
                            magic_buf.extend(chunk[: len(expected_magic) - len(magic_buf)])
                            if len(magic_buf) >= len(expected_magic):
                                if bytes(magic_buf) != expected_magic:
                                    raise ValueError(
                                        f"Archive entry '{entry_name}' does not have a valid file header."
                                    )
                                magic_checked = True
                        written += len(chunk)
                        total_uncompressed += len(chunk)
                        if written > max_bytes:
                            raise ValueError(
                                f"Archive entry '{entry_name}' exceeds maximum uncompressed size ({max_bytes} bytes)."
                            )
                        if total_uncompressed > MAX_TOTAL_UNCOMPRESSED_BYTES:
                            raise ValueError("Archive exceeds total uncompressed size safety limit.")
                        if written > ZIP_RATIO_CHECK_THRESHOLD_BYTES and (
                            entry_info.compress_size <= 0
                            or written > entry_info.compress_size * MAX_ZIP_DECOMPRESSION_RATIO
                        ):
                            raise ValueError(
                                f"Archive entry '{entry_name}' exceeds compression-ratio safety limit."
                            )
                        hasher.update(chunk)
                        dst.write(chunk)
                if not magic_checked:
                    raise ValueError(f"Archive entry '{entry_name}' is truncated or has an invalid file header.")
                return out_path, hasher.hexdigest(), written

            # 1. Extract & validate manifest.json FIRST before streaming potentially large entries (e.g., ledger.db).
            manifest_path, manifest_sha, manifest_bytes = _extract_entry(
                "manifest.json",
                info_by_name["manifest.json"],
                max_bytes=ENTRY_MAX_BYTES["manifest.json"],
            )
            extracted["manifest.json"] = manifest_path
            digests["manifest.json"] = (manifest_sha, manifest_bytes)

            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError("Backup 'manifest.json' is not valid UTF-8 JSON.") from exc

            if not isinstance(manifest, dict):
                raise ValueError("Backup 'manifest.json' root must be a JSON object.")
            if manifest.get("format") != BACKUP_FORMAT:
                raise ValueError(f"Unsupported backup format '{manifest.get('format')}'.")
            if (
                type(manifest.get("format_version")) is not int
                or manifest.get("format_version") != BACKUP_FORMAT_VERSION
            ):
                raise ValueError(
                    f"Unsupported backup format_version '{manifest.get('format_version')}' "
                    f"(supported: {BACKUP_FORMAT_VERSION})."
                )
            export_scope = manifest.get("export_scope")
            if export_scope not in {"full", "connections_config"}:
                raise ValueError(f"Unsupported export_scope '{export_scope}' in manifest.json.")

            manifest_files = manifest.get("files")
            if not isinstance(manifest_files, dict):
                raise ValueError("Backup 'manifest.json' is missing 'files' checksum table.")

            non_manifest_entries = set(info_by_name.keys()) - {"manifest.json"}
            declared_files = set(manifest_files.keys())
            if non_manifest_entries != declared_files:
                raise ValueError(
                    "Backup archive contents do not match manifest.json file list "
                    f"(archive={sorted(non_manifest_entries)}, manifest={sorted(declared_files)})."
                )

            if export_scope == "full" and "ledger.db" not in info_by_name:
                raise ValueError("Full backup archive is missing required 'ledger.db'.")
            if "profile.yaml" not in info_by_name:
                raise ValueError("Backup archive is missing required 'profile.yaml'.")

            # 2. Extract remaining entries bounded tightly by min(ENTRY_MAX_BYTES, manifest declared bytes)
            #    and verify SHA-256 + exact byte length immediately.
            for fname in sorted(non_manifest_entries):
                meta = manifest_files.get(fname)
                if not isinstance(meta, dict):
                    raise ValueError(f"Invalid checksum metadata for '{fname}' in manifest.json.")
                expected_sha = meta.get("sha256")
                expected_bytes = meta.get("bytes")
                if not isinstance(expected_sha, str) or len(expected_sha) != 64:
                    raise ValueError(f"Invalid sha256 checksum metadata for '{fname}' in manifest.json.")
                if type(expected_bytes) is not int or expected_bytes < 0:
                    raise ValueError(f"Invalid byte length metadata for '{fname}' in manifest.json.")
                entry_cap = ENTRY_MAX_BYTES[fname]
                if expected_bytes > entry_cap:
                    raise ValueError(
                        f"Archive entry '{fname}' declared size exceeds safety limit ({entry_cap // (1024 * 1024)} MiB)."
                    )
                out_path, actual_sha, actual_bytes = _extract_entry(
                    fname,
                    info_by_name[fname],
                    max_bytes=min(entry_cap, expected_bytes),
                    expected_magic=SQLITE_MAGIC_HEADER if fname == "ledger.db" else None,
                )
                if not hmac.compare_digest(actual_sha, expected_sha.lower()) or actual_bytes != expected_bytes:
                    raise ValueError(f"Checksum or size mismatch for '{fname}' inside backup archive.")
                extracted[fname] = out_path
                digests[fname] = (actual_sha, actual_bytes)
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, EOFError, RuntimeError) as exc:
        raise ValueError(f"Corrupted or unsupported ZIP backup archive: {exc}") from exc

    return manifest, extracted


# ── High-Level Export, List, Inspect, and Import Operations ───────────────────


def _prune_pre_import_backups(
    backups_dir: Path,
    *,
    keep: int = MAX_PRE_IMPORT_BACKUPS,
    protected_path: Path | None = None,
) -> int:
    """Keep at most `keep` newest `pre-import-*.zip` safety snapshots in `backups_dir`."""
    if not backups_dir.is_dir() or keep < 1:
        return 0
    protected_resolved = protected_path.resolve() if protected_path is not None else None
    candidates: list[tuple[int, str, Path]] = []
    for child in backups_dir.iterdir():
        if not child.is_file() or child.is_symlink():
            continue
        if not (child.name.startswith("pre-import-") and child.suffix.lower() == ".zip"):
            continue
        try:
            st = child.stat()
        except OSError:
            continue
        candidates.append((int(st.st_mtime_ns), child.name, child))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    has_protected = protected_resolved is not None and any(
        cand.resolve() == protected_resolved for _, _, cand in candidates
    )
    other_budget = max(0, keep - 1) if has_protected else keep
    kept_others = 0
    deleted = 0
    for _, _, candidate in candidates:
        cand_resolved = candidate.resolve()
        if protected_resolved is not None and cand_resolved == protected_resolved:
            continue
        if kept_others < other_budget:
            kept_others += 1
            continue
        try:
            candidate.unlink()
            deleted += 1
        except OSError:
            pass
    return deleted


def _reset_plaid_item_sync_state(repo: LedgerRepository, institution_id: str) -> bool:
    """Clear item-coupled Plaid metadata & sync timestamps when a Plaid access_token changes."""
    with repo.immediate_transaction() as conn:
        inst = repo.get_institution(institution_id, conn=conn)
        if inst is None or inst.get("connector_type") != "plaid":
            return False
        cfg = dict(inst.get("config") or {})
        cfg.pop("transactions_cursor", None)
        cfg.pop("plaid_item_id", None)
        cfg.pop("plaid_institution_name", None)
        cfg.pop("pending_residual_cash_reconcile", None)
        conn.execute(
            """
            UPDATE institutions
            SET config_json = ?,
                last_synced_at = NULL,
                last_sync_status = NULL,
                last_sync_error = NULL
            WHERE id = ?
            """,
            (json.dumps(cfg), institution_id),
        )
        return True


def list_available_backups(backups_dir: Path, imports_dir: Path) -> list[dict[str, Any]]:
    """List `.zip` and raw SQLite backup files in `${PLUGIN_DATA}/backups/` and top-level `imports/`."""
    items: list[dict[str, Any]] = []
    scan_roots: list[tuple[str, Path]] = [("backups", backups_dir), ("imports", imports_dir)]

    for loc, root in scan_roots:
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if not child.is_file() or child.is_symlink():
                continue
            if child.suffix.lower() not in BACKUP_LIST_EXTENSIONS:
                continue
            try:
                st = child.stat()
            except OSError:
                continue
            mod_iso = datetime.fromtimestamp(st.st_mtime, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            entry: dict[str, Any] = {
                "filename": child.name,
                "location": loc,
                "path": str(child.resolve()),
                "size_bytes": int(st.st_size),
                "modified_at": mod_iso,
                "kind": "zip_backup" if child.suffix.lower() == ".zip" else "raw_sqlite",
                "export_scope": None,
                "schema_version": None,
                "source_data_mode": None,
                "has_encrypted_credentials": False,
                "is_pre_import_backup": child.name.startswith("pre-import-"),
            }
            if child.suffix.lower() == ".zip" and st.st_size <= MAX_DISK_ARCHIVE_BYTES:
                try:
                    with zipfile.ZipFile(child, "r") as zf:
                        infos = zf.infolist()
                        if len(infos) <= MAX_ZIP_ENTRIES:
                            manifest_infos = [i for i in infos if i.filename == "manifest.json"]
                            if len(manifest_infos) == 1:
                                info = manifest_infos[0]
                                mode_bits = (info.external_attr >> 16) & 0o170000
                                if (
                                    not info.is_dir()
                                    and not (info.flag_bits & 0x1)
                                    and mode_bits in {0, 0o100000}
                                ):
                                    cap = ENTRY_MAX_BYTES["manifest.json"]
                                    with zf.open(info, "r") as src:
                                        raw_m = src.read(cap + 1)
                                    if len(raw_m) <= cap:
                                        parsed_m = json.loads(raw_m.decode("utf-8"))
                                        if isinstance(parsed_m, dict) and parsed_m.get("format") == BACKUP_FORMAT:
                                            entry["export_scope"] = parsed_m.get("export_scope")
                                            entry["schema_version"] = parsed_m.get("schema_version")
                                            entry["source_data_mode"] = parsed_m.get("source_data_mode")
                                            entry["has_encrypted_credentials"] = bool(
                                                parsed_m.get("has_encrypted_credentials")
                                            )
                except Exception:  # noqa: BLE001, S110
                    pass
            items.append(entry)

    # Keep user backups and pre-import safety snapshots budgeted separately so safety
    # snapshots can never crowd user-created backups out of the UI list.
    user_items = [item for item in items if not item["is_pre_import_backup"]]
    safety_items = [item for item in items if item["is_pre_import_backup"]]
    user_items.sort(key=lambda x: (x["modified_at"], x["filename"]), reverse=True)
    safety_items.sort(key=lambda x: (x["modified_at"], x["filename"]), reverse=True)
    combined = user_items[:MAX_LISTED_BACKUPS] + safety_items[:MAX_PRE_IMPORT_BACKUPS]
    combined.sort(key=lambda x: (x["modified_at"], x["filename"]), reverse=True)
    return combined


def create_backup_archive(
    *,
    repo: LedgerRepository,
    profile: UserProfile,
    source_secrets: SecretStore,
    backups_dir: Path,
    data_mode: Literal["live", "demo"],
    scope: Literal["full", "connections_config"] = "full",
    label: str | None = None,
    include_encrypted_credentials: bool = False,
    passphrase: str | None = None,
    filename_prefix: str | None = None,
) -> dict[str, Any]:
    """Export database + profile (or connections config only) into a checksummed `.zip` inside `backups_dir`."""
    if scope not in {"full", "connections_config"}:
        raise ValueError("scope must be 'full' or 'connections_config'.")
    clean_label = sanitize_backup_label(label)
    if include_encrypted_credentials:
        if not passphrase:
            raise ValueError("A passphrase (min 12 characters) is required when include_encrypted_credentials=True.")
        _validate_passphrase(passphrase)

    exported_at = utc_now_iso()
    ts_slug = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    prefix = filename_prefix or (
        "financial-planner-backup" if scope == "full" else "financial-planner-connections"
    )
    stem = f"{prefix}-{ts_slug}" + (f"-{clean_label}" if clean_label else "")
    dest_path = _unique_backup_path(backups_dir, stem)

    raw_institutions = repo.list_institutions(enabled_only=False)
    strip_cursors = scope == "connections_config"
    sanitized_institutions: list[dict[str, Any]] = []
    export_warnings: list[str] = []
    dropped_url_keys_by_inst: dict[str, set[str]] = {}
    url_keys_checked = ("mcp_url", "base_url", "api_base_url", "oauth_token_url", "redirect_url")
    for inst in raw_institutions:
        sanitized, _ = validate_and_sanitize_institution(
            inst,
            strip_ledger_coupled=strip_cursors,
            drop_unpinned_legacy_urls=True,
            warnings_out=export_warnings,
        )
        raw_cfg_obj = inst.get("config")
        raw_cfg: dict[str, Any] = raw_cfg_obj if isinstance(raw_cfg_obj, dict) else {}
        dropped_keys = {k for k in url_keys_checked if k in raw_cfg and k not in sanitized["config"]}
        if dropped_keys:
            dropped_url_keys_by_inst[sanitized["id"]] = dropped_keys
        sanitized_institutions.append(sanitized)

    gdrive_folders_dump = []
    for f in profile.gdrive_folders:
        fd = f.model_dump(mode="json")
        if strip_cursors:
            # Strip machine-local incremental sync cursor & ledger-coupled property_id on connections_config exports
            # so a fresh computer performs a clean initial Drive scan without skipping older statements.
            fd["last_synced_at"] = None
            fd["property_id"] = None
        gdrive_folders_dump.append(fd)

    kr_status = get_secret_store_status(source_secrets)
    if include_encrypted_credentials and not kr_status["available"]:
        raise ValueError(format_keyring_unavailable_message(kr_status, action="export encrypted credentials"))

    # Build source required-credentials inventory (record `was_configured_on_source`, never values!).
    source_checklist = build_credential_setup_checklist(
        sanitized_institutions,
        gdrive_folders_dump,
        source_secrets,
        prechecked_status=kr_status,
    )
    required_creds_manifest = [
        {
            "key_id": item["key_id"],
            "scope": item["scope"],
            "connector_type": item["connector_type"],
            "secret_id": item["secret_id"],
            "field": item["field"],
            "required": item["required"],
            "kind": item["kind"],
            "action_type": item["action_type"],
            "portability": item["portability"],
            "used_by_institutions": item["used_by_institutions"],
            "institution_enabled": item["institution_enabled"],
            "was_configured_on_source": item["status"] == "ready",
            "hint": item["hint"],
        }
        for item in source_checklist
    ]

    encrypted_bytes: bytes | None = None
    encrypted_keys: list[str] = []
    if include_encrypted_credentials:
        if passphrase is None:
            raise ValueError("Passphrase is required when include_encrypted_credentials=True.")
        try:
            cred_entries = collect_exportable_credentials(sanitized_institutions, gdrive_folders_dump, source_secrets)
        except (KeyringLocked, InitError, NoKeyringError) as exc:
            raise ValueError(f"Cannot export encrypted credentials: OS Keyring access blocked ({exc})") from exc
        # Re-verify keyring availability unconditionally after collecting secrets so a mid-export lock
        # never silently produces a partial credentials.enc missing later keys.
        kr_status_after = get_secret_store_status(source_secrets)
        if not kr_status_after["available"]:
            raise ValueError(
                format_keyring_unavailable_message(kr_status_after, action="export encrypted credentials")
            )
        if not cred_entries:
            raise ValueError(
                "No stored credentials were found in OS Keyring for the configured institutions. "
                "Uncheck 'Include encrypted credentials' to create a secret-free backup."
            )
        encrypted_bytes = encrypt_credentials_envelope(cred_entries, passphrase, exported_at=exported_at)
        encrypted_keys = [f"{e['secret_id']}:{e['field']}" for e in cred_entries]

    staging_root = ensure_private_dir(backups_dir / ".staging")
    staging_dir = Path(tempfile.mkdtemp(prefix="export-", dir=str(staging_root)))
    tmp_zip = backups_dir / f".{dest_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        files_meta: dict[str, dict[str, Any]] = {}
        summary: dict[str, int] = {}

        if scope == "full":
            staged_db = staging_dir / "ledger.db"
            repo.snapshot_to_file(staged_db)
            # Scrub any legacy config_json.session_id from the snapshot so zero secrets enter the backup.
            snap_conn = sqlite3.connect(str(staged_db), timeout=15.0)
            try:
                rows = snap_conn.execute("SELECT id, config_json FROM institutions").fetchall()
                scrubbed_any = False
                for row_id, raw_cfg_json in rows:
                    try:
                        parsed = json.loads(raw_cfg_json or "{}")
                    except (TypeError, ValueError):
                        continue
                    if isinstance(parsed, dict):
                        row_changed = False
                        if "session_id" in parsed:
                            parsed.pop("session_id", None)
                            row_changed = True
                        for dropped_key in dropped_url_keys_by_inst.get(str(row_id), ()):
                            if dropped_key in parsed:
                                parsed.pop(dropped_key, None)
                                row_changed = True
                        if row_changed:
                            snap_conn.execute(
                                "UPDATE institutions SET config_json = ? WHERE id = ?",
                                (json.dumps(parsed), row_id),
                            )
                            scrubbed_any = True
                if scrubbed_any:
                    snap_conn.commit()
                    snap_conn.execute("VACUUM;")
            finally:
                snap_conn.close()

            db_info = inspect_sqlite_database(staged_db)
            summary = dict(db_info["summary"])
            summary["gdrive_folders"] = len(gdrive_folders_dump)
            db_bytes_len = staged_db.stat().st_size
            db_hash = _sha256_file(staged_db)
            files_meta["ledger.db"] = {"sha256": db_hash, "bytes": db_bytes_len}
            schema_version = int(db_info["detected_schema_version"] or CURRENT_SCHEMA_VERSION)
        else:
            summary = {
                "institutions": len(sanitized_institutions),
                "gdrive_folders": len(gdrive_folders_dump),
                "country_groups": len(profile.country_groups),
                "allocation_targets": len(profile.allocation_targets),
            }
            schema_version = CURRENT_SCHEMA_VERSION

        exported_profile_dump = profile.model_dump(mode="json")
        if strip_cursors:
            exported_profile_dump["gdrive_folders"] = gdrive_folders_dump
        profile_bytes = yaml.safe_dump(exported_profile_dump, sort_keys=False).encode("utf-8")
        staged_profile = staging_dir / "profile.yaml"
        staged_profile.write_bytes(profile_bytes)
        files_meta["profile.yaml"] = {
            "sha256": hashlib.sha256(profile_bytes).hexdigest(),
            "bytes": len(profile_bytes),
        }

        if encrypted_bytes is not None:
            staged_enc = staging_dir / "credentials.enc"
            staged_enc.write_bytes(encrypted_bytes)
            files_meta["credentials.enc"] = {
                "sha256": hashlib.sha256(encrypted_bytes).hexdigest(),
                "bytes": len(encrypted_bytes),
            }

        manifest = {
            "format": BACKUP_FORMAT,
            "format_version": BACKUP_FORMAT_VERSION,
            "export_scope": scope,
            "exported_at": exported_at,
            "app_version": _app_version(),
            "schema_version": schema_version,
            "source_data_mode": data_mode,
            "contains_secrets": False,
            "has_encrypted_credentials": encrypted_bytes is not None,
            "encrypted_credentials_count": len(encrypted_keys),
            "encrypted_credential_keys": encrypted_keys,
            "files": files_meta,
            "summary": summary,
            "connections_config": {
                "institutions": sanitized_institutions,
                "gdrive_folders": gdrive_folders_dump,
            },
            "required_credentials": required_creds_manifest,
        }
        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=False, allow_nan=False).encode("utf-8")

        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("manifest.json", manifest_bytes)
            if scope == "full":
                zf.write(staging_dir / "ledger.db", arcname="ledger.db")
            zf.write(staged_profile, arcname="profile.yaml")
            if encrypted_bytes is not None:
                zf.write(staging_dir / "credentials.enc", arcname="credentials.enc")

        _set_private_file_mode(tmp_zip)
        tmp_zip.replace(dest_path)
        _set_private_file_mode(dest_path)

        return {
            "status": "exported",
            "backup_path": str(dest_path.resolve()),
            "filename": dest_path.name,
            "size_bytes": int(dest_path.stat().st_size),
            "scope": scope,
            "data_mode": data_mode,
            "schema_version": schema_version,
            "exported_at": exported_at,
            "contains_secrets": False,
            "has_encrypted_credentials": encrypted_bytes is not None,
            "encrypted_credentials_count": len(encrypted_keys),
            "encrypted_credential_keys": encrypted_keys,
            "summary": summary,
            "required_credentials": required_creds_manifest,
            "required_credentials_summary": summarize_credential_checklist(source_checklist),
            "warnings": export_warnings,
        }
    finally:
        if tmp_zip.exists():
            try:
                tmp_zip.unlink()
            except OSError:
                pass
        shutil.rmtree(staging_dir, ignore_errors=True)


def _stage_source_file(
    *,
    backup_path: str | None,
    archive_bytes: bytes | None,
    filename: str | None,
    backups_dir: Path,
    imports_dir: Path,
    staging_dir: Path,
) -> tuple[Path, str]:
    if archive_bytes is not None and backup_path is not None:
        raise ValueError("Provide either backup_path or uploaded archive bytes, not both.")
    if archive_bytes is not None:
        if len(archive_bytes) == 0:
            raise ValueError("Uploaded backup file is empty.")
        if len(archive_bytes) > MAX_UPLOAD_ARCHIVE_BYTES:
            raise ValueError(
                f"Uploaded file exceeds direct upload limit ({MAX_UPLOAD_ARCHIVE_BYTES // (1024 * 1024)} MiB). "
                f"Copy it into '{backups_dir.resolve()}' and open it in Saved Local Backups instead."
            )
        safe_name = Path(filename or "uploaded-backup.zip").name
        staged_input = staging_dir / "input.bin"
        staged_input.write_bytes(archive_bytes)
        return staged_input, safe_name

    if not backup_path:
        raise ValueError("Either backup_path or uploaded archive bytes is required.")
    resolved = resolve_backup_path(backup_path, backups_dir, imports_dir)
    size = resolved.stat().st_size
    if size == 0:
        raise ValueError(f"Backup file '{resolved.name}' is empty.")
    if size > MAX_DISK_ARCHIVE_BYTES:
        raise ValueError(
            f"Backup file '{resolved.name}' exceeds maximum supported size ({MAX_DISK_ARCHIVE_BYTES // (1024 * 1024)} MiB)."
        )
    return resolved, resolved.name


def inspect_backup_source(
    *,
    target_secrets: SecretStore,
    backups_dir: Path,
    imports_dir: Path,
    active_data_mode: Literal["live", "demo"],
    backup_path: str | None = None,
    archive_bytes: bytes | None = None,
    filename: str | None = None,
) -> dict[str, Any]:
    """Read-only inspection of a `.zip` backup or raw legacy `.db` file with live Required Keys Checklist."""
    staging_root = ensure_private_dir(backups_dir / ".staging")
    staging_dir = Path(tempfile.mkdtemp(prefix="inspect-", dir=str(staging_root)))
    try:
        source_file, display_name = _stage_source_file(
            backup_path=backup_path,
            archive_bytes=archive_bytes,
            filename=filename,
            backups_dir=backups_dir,
            imports_dir=imports_dir,
            staging_dir=staging_dir,
        )

        warnings: list[str] = []
        if _is_zip_file(source_file):
            manifest, extracted = _safe_extract_zip(source_file, staging_dir)
            export_scope = str(manifest["export_scope"])
            source_data_mode = str(manifest.get("source_data_mode") or "live")
            profile = parse_profile_bytes(extracted["profile.yaml"].read_bytes(), allow_empty=False)
            gdrive_folders_dump = [f.model_dump(mode="json") for f in profile.gdrive_folders]

            has_enc = "credentials.enc" in extracted
            raw_enc_keys = manifest.get("encrypted_credential_keys")
            if raw_enc_keys is None:
                enc_keys: list[str] = []
            elif isinstance(raw_enc_keys, list) and all(isinstance(k, str) for k in raw_enc_keys):
                enc_keys = list(raw_enc_keys)
            else:
                raise ValueError("Invalid 'encrypted_credential_keys' field in manifest.json.")

            raw_req_creds = manifest.get("required_credentials")
            if raw_req_creds is None:
                req_creds_list: list[dict[str, Any]] = []
            elif isinstance(raw_req_creds, list) and all(isinstance(item, dict) for item in raw_req_creds):
                req_creds_list = list(raw_req_creds)
            else:
                raise ValueError("Invalid 'required_credentials' field in manifest.json.")

            enc_count = 0
            if has_enc:
                env_header = _inspect_encrypted_envelope_header(extracted["credentials.enc"].read_bytes())
                enc_count = int(env_header["entry_count"])
                if enc_keys and len(enc_keys) != enc_count:
                    warnings.append("Encrypted credential key list length differs from credentials.enc header.")

            if export_scope == "full":
                db_info = inspect_sqlite_database(extracted["ledger.db"])
                _validate_property_portal_rows(db_info.get("property_portals") or [])
                institutions_raw = db_info["institutions"]
                detected_schema = int(db_info["detected_schema_version"])
                needs_app_upgrade = bool(db_info["needs_app_upgrade"])
                migration_required = bool(db_info["migration_required"])
                pending_migrations = list(db_info["pending_migrations"])
                compatible = bool(db_info["compatible"])
                summary = dict(db_info["summary"])
                summary["gdrive_folders"] = len(gdrive_folders_dump)
                if db_info["foreign_key_violations_count"] > 0:
                    warnings.append(
                        f"Database contains {db_info['foreign_key_violations_count']} foreign-key violation(s) "
                        f"in table(s): {', '.join(db_info['foreign_key_violation_tables'])}."
                    )
                if db_info["legacy_session_ids_found"] > 0:
                    warnings.append(
                        f"Found {db_info['legacy_session_ids_found']} legacy Enable Banking session_id value(s) in "
                        "config_json; they will be stripped on import (re-authorize SCA into OS Keyring)."
                    )
            else:
                raw_conn_cfg = manifest.get("connections_config")
                if raw_conn_cfg is None:
                    conn_cfg: dict[str, Any] = {}
                elif isinstance(raw_conn_cfg, dict):
                    conn_cfg = raw_conn_cfg
                else:
                    raise ValueError("Invalid 'connections_config' field in manifest.json.")
                raw_inst_list = conn_cfg.get("institutions")
                if raw_inst_list is None:
                    institutions_raw = []
                elif isinstance(raw_inst_list, list) and all(isinstance(i, dict) for i in raw_inst_list):
                    institutions_raw = list(raw_inst_list)
                else:
                    raise ValueError("Invalid 'connections_config.institutions' field in manifest.json.")
                raw_sv = manifest.get("schema_version", CURRENT_SCHEMA_VERSION)
                if isinstance(raw_sv, bool) or not isinstance(raw_sv, int) or raw_sv < 0:
                    raise ValueError("Invalid 'schema_version' field in manifest.json.")
                detected_schema = raw_sv
                needs_app_upgrade = detected_schema > CURRENT_SCHEMA_VERSION
                migration_required = False
                pending_migrations = []
                compatible = not needs_app_upgrade
                summary = {
                    "institutions": len(institutions_raw),
                    "gdrive_folders": len(gdrive_folders_dump),
                    "country_groups": len(profile.country_groups),
                    "allocation_targets": len(profile.allocation_targets),
                }

            # Validate all institution rows eagerly so inspect surfaces invalid/hostile configs too.
            validated_institutions: list[dict[str, Any]] = []
            for raw_inst in institutions_raw:
                sanitized, _ = validate_and_sanitize_institution(
                    raw_inst,
                    strip_ledger_coupled=(export_scope == "connections_config"),
                    drop_unpinned_legacy_urls=True,
                    warnings_out=warnings,
                )
                validated_institutions.append(sanitized)

            live_into_demo_blocked = active_data_mode == "demo" and source_data_mode != "demo"
            if source_data_mode == "demo" and active_data_mode == "live":
                warnings.append(
                    "This backup was exported from Demo Mode. Importing it into Live Mode requires explicit opt-in."
                )
            elif live_into_demo_blocked:
                warnings.append(
                    "Demo Mode only accepts Demo Mode backups to keep demo_ledger.db strictly synthetic. "
                    "Switch to Live Ledger before importing this backup."
                )

            inspect_kr_status = get_secret_store_status(target_secrets)
            checklist = build_credential_setup_checklist(
                validated_institutions,
                gdrive_folders_dump,
                target_secrets,
                source_required_credentials=req_creds_list,
                encrypted_credential_keys=enc_keys if has_enc else None,
                prechecked_status=inspect_kr_status,
            )

            return {
                "status": "ok",
                "source_kind": "zip_backup",
                "filename": display_name,
                "size_bytes": int(source_file.stat().st_size),
                "export_scope": export_scope,
                "exported_at": manifest.get("exported_at"),
                "app_version": manifest.get("app_version"),
                "source_data_mode": source_data_mode,
                "active_data_mode": active_data_mode,
                "compatible": compatible,
                "needs_app_upgrade": needs_app_upgrade,
                "detected_schema_version": detected_schema,
                "current_schema_version": CURRENT_SCHEMA_VERSION,
                "migration_required": migration_required,
                "pending_migrations": pending_migrations,
                "can_full_restore": compatible and export_scope == "full" and not live_into_demo_blocked,
                "can_connections_only": compatible and not live_into_demo_blocked,
                "has_encrypted_credentials": has_enc,
                "encrypted_credentials_count": enc_count,
                "encrypted_credential_keys": enc_keys,
                "keyring_status": inspect_kr_status,
                "summary": summary,
                "connections_preview": {
                    "institutions": [
                        {
                            "id": i["id"],
                            "name": i["name"],
                            "connector_type": i["connector_type"],
                            "country_group": i["country_group"],
                            "enabled": i["enabled"],
                            "require_vpn_match": i["require_vpn_match"],
                        }
                        for i in validated_institutions
                    ],
                    "gdrive_folders": [
                        {"folder_id": f["folder_id"], "label": f["label"], "parser_hint": f["parser_hint"]}
                        for f in gdrive_folders_dump
                    ],
                    "country_groups": sorted(profile.country_groups.keys()),
                },
                "credential_setup_checklist": checklist,
                "credential_setup_summary": summarize_credential_checklist(checklist),
                "warnings": warnings,
            }

        if _is_sqlite_file(source_file):
            # Copy raw SQLite file to staging so inspection never touches user's source file.
            staged_db = staging_dir / "raw_input.db"
            if source_file != staged_db:
                shutil.copy2(source_file, staged_db)
            db_info = inspect_sqlite_database(staged_db)
            _validate_property_portal_rows(db_info.get("property_portals") or [])
            validated_institutions = []
            for raw_inst in db_info["institutions"]:
                sanitized, _ = validate_and_sanitize_institution(
                    raw_inst,
                    strip_ledger_coupled=False,
                    drop_unpinned_legacy_urls=True,
                    warnings_out=warnings,
                )
                validated_institutions.append(sanitized)

            if db_info["foreign_key_violations_count"] > 0:
                warnings.append(
                    f"Database contains {db_info['foreign_key_violations_count']} foreign-key violation(s) "
                    f"in table(s): {', '.join(db_info['foreign_key_violation_tables'])}."
                )
            if db_info["legacy_session_ids_found"] > 0:
                warnings.append(
                    f"Found {db_info['legacy_session_ids_found']} legacy Enable Banking session_id value(s) in "
                    "config_json; they will be stripped on import (re-authorize SCA into OS Keyring)."
                )
            warnings.append(
                "Raw SQLite .db import does not include profile.yaml — existing country groups, Google Drive folders, "
                "and planning assumptions on this computer will be preserved."
            )

            live_into_demo_blocked = active_data_mode == "demo"
            if live_into_demo_blocked:
                warnings.append(
                    "Demo Mode only accepts Demo Mode backups to keep demo_ledger.db strictly synthetic. "
                    "Switch to Live Ledger before importing a raw SQLite .db file."
                )

            inspect_kr_status = get_secret_store_status(target_secrets)
            checklist = build_credential_setup_checklist(
                validated_institutions,
                [],
                target_secrets,
                prechecked_status=inspect_kr_status,
            )
            return {
                "status": "ok",
                "source_kind": "raw_sqlite",
                "filename": display_name,
                "size_bytes": int(source_file.stat().st_size),
                "export_scope": "full",
                "exported_at": None,
                "app_version": None,
                "source_data_mode": "unknown",
                "active_data_mode": active_data_mode,
                "compatible": bool(db_info["compatible"]),
                "needs_app_upgrade": bool(db_info["needs_app_upgrade"]),
                "detected_schema_version": int(db_info["detected_schema_version"]),
                "current_schema_version": CURRENT_SCHEMA_VERSION,
                "migration_required": bool(db_info["migration_required"]),
                "pending_migrations": list(db_info["pending_migrations"]),
                "can_full_restore": bool(db_info["compatible"]) and not live_into_demo_blocked,
                "can_connections_only": bool(db_info["compatible"]) and not live_into_demo_blocked,
                "has_encrypted_credentials": False,
                "encrypted_credentials_count": 0,
                "encrypted_credential_keys": [],
                "keyring_status": inspect_kr_status,
                "summary": dict(db_info["summary"]),
                "connections_preview": {
                    "institutions": [
                        {
                            "id": i["id"],
                            "name": i["name"],
                            "connector_type": i["connector_type"],
                            "country_group": i["country_group"],
                            "enabled": i["enabled"],
                            "require_vpn_match": i["require_vpn_match"],
                        }
                        for i in validated_institutions
                    ],
                    "gdrive_folders": [],
                    "country_groups": [],
                },
                "credential_setup_checklist": checklist,
                "credential_setup_summary": summarize_credential_checklist(checklist),
                "warnings": warnings,
            }

        raise ValueError(
            f"Unsupported file format for '{display_name}'. Expected a Financial Planner backup .zip or SQLite 3 .db file."
        )
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _merge_profiles_for_connections_only(
    current: UserProfile,
    imported: UserProfile,
    *,
    apply_preferences: bool,
) -> UserProfile:
    """Non-destructively merge country_groups, gdrive_folders, and connection settings into current profile."""
    data = current.model_dump(mode="json")

    merged_groups: dict[str, Any] = dict(data.get("country_groups") or {})
    for code, grp in imported.country_groups.items():
        merged_groups[code.strip().upper()] = CountryGroupConfig.model_validate(grp.model_dump()).model_dump(mode="json")
    data["country_groups"] = merged_groups

    existing_folders_by_id = {f.folder_id: f.model_dump(mode="json") for f in current.gdrive_folders}
    for folder in imported.gdrive_folders:
        incoming = GDriveFolderConfig.model_validate(folder.model_dump()).model_dump(mode="json")
        existing_local = existing_folders_by_id.get(folder.folder_id)
        if existing_local is not None:
            # Preserve local incremental sync cursor and local property link on existing computers.
            incoming["last_synced_at"] = existing_local.get("last_synced_at")
            if existing_local.get("property_id") is not None:
                incoming["property_id"] = existing_local.get("property_id")
        else:
            # Newly added folder on this computer must start with a clean initial sync (no stale source cursor).
            incoming["last_synced_at"] = None
            incoming["property_id"] = None
        existing_folders_by_id[folder.folder_id] = incoming
    data["gdrive_folders"] = list(existing_folders_by_id.values())
    data["ip_preflight_enabled"] = imported.ip_preflight_enabled
    data["auto_check_updates"] = imported.auto_check_updates
    data["default_sync_cadence_hours"] = imported.default_sync_cadence_hours

    if apply_preferences:
        data["base_currency"] = imported.base_currency
        data["secondary_currency"] = imported.secondary_currency
        data["tax_residency_pack"] = imported.tax_residency_pack
        data["allocation_targets"] = [t.model_dump(mode="json") for t in imported.allocation_targets]
        data["swap_pairs"] = dict(imported.swap_pairs)
        data["planning_assumptions"] = imported.planning_assumptions.model_dump(mode="json")

    return UserProfile.model_validate(data)


def _sync_raw_db_allocation_targets_to_profile(
    current_profile: UserProfile,
    imported_repo: LedgerRepository,
) -> UserProfile:
    """On raw `.db` full restore, sync DB `allocation_targets` into profile so external reload never clobbers them."""
    db_targets = imported_repo.list_allocation_targets()
    if not db_targets:
        return current_profile
    data = current_profile.model_dump(mode="json")
    validated_targets = [
        AllocationTargetConfig(
            category=str(t["category"]),
            target_pct=float(t["target_pct"]),
            drift_band_abs_pct=float(t.get("drift_band_abs_pct", 2.0)),
            drift_band_rel_pct=float(t.get("drift_band_rel_pct", 20.0)),
            preferred_ticker=t.get("preferred_ticker"),
        ).model_dump(mode="json")
        for t in db_targets
    ]
    data["allocation_targets"] = validated_targets
    return UserProfile.model_validate(data)


def _stage_and_migrate_db(
    staged_db_path: Path,
    *,
    warnings_out: list[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Validate, migrate (`v0`..`v7`->`v8`), scrub legacy `session_id`, and verify integrity on a staged DB."""
    pre_info = inspect_sqlite_database(staged_db_path)
    if pre_info["needs_app_upgrade"]:
        raise UnsupportedSchemaVersionError(int(pre_info["detected_schema_version"]), CURRENT_SCHEMA_VERSION)
    if pre_info["foreign_key_violations_count"] > 0:
        raise ValueError(
            f"Cannot import database with {pre_info['foreign_key_violations_count']} foreign-key violation(s) "
            f"in table(s): {', '.join(pre_info['foreign_key_violation_tables'])}."
        )

    # Validate all institution & property_portal rows (SSRF/portal URLs & config keys) BEFORE mutating staged DB.
    sanitized_institutions: list[dict[str, Any]] = []
    legacy_sessions_scrubbed = 0
    for raw_inst in pre_info["institutions"]:
        sanitized, _ = validate_and_sanitize_institution(
            raw_inst,
            strip_ledger_coupled=False,
            drop_unpinned_legacy_urls=True,
            warnings_out=warnings_out,
        )
        sanitized_institutions.append(sanitized)
    sanitized_portals = _validate_property_portal_rows(pre_info.get("property_portals") or [])

    conn = sqlite3.connect(str(staged_db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA trusted_schema = OFF;")
        conn.execute("PRAGMA journal_mode = DELETE;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("BEGIN IMMEDIATE;")
        try:
            migration_res = run_schema_migrations(conn, now_iso=utc_now_iso())

            # Persist sanitized config_json (scrubbing legacy session_id and normalized URLs).
            for inst in sanitized_institutions:
                row = conn.execute("SELECT config_json FROM institutions WHERE id = ?", (inst["id"],)).fetchone()
                if row is None:
                    raise ValueError(
                        f"Expected institution '{inst['id']}' not found during staged sanitization."
                    )
                try:
                    orig = json.loads(row["config_json"] or "{}")
                except (TypeError, ValueError):
                    orig = {}
                if isinstance(orig, dict) and "session_id" in orig:
                    legacy_sessions_scrubbed += 1
                cur = conn.execute(
                    """
                    UPDATE institutions
                    SET name = ?, country_group = ?, require_vpn_match = ?, config_json = ?, portal_url = ?
                    WHERE id = ?
                    """,
                    (
                        inst["name"],
                        inst["country_group"],
                        int(inst["require_vpn_match"]),
                        json.dumps(inst["config"]),
                        inst["portal_url"],
                        inst["id"],
                    ),
                )
                if cur.rowcount != 1:
                    raise ValueError(f"Failed to sanitize institution '{inst['id']}' during staged import.")

            for portal in sanitized_portals:
                cur_p = conn.execute(
                    """
                    UPDATE property_portals
                    SET name = ?, portal_kind = ?, platform = ?, portal_url = ?,
                        country_group = ?, require_vpn_match = ?, parser_hint = ?, notes = ?
                    WHERE id = ?
                    """,
                    (
                        portal["name"],
                        portal["portal_kind"],
                        portal["platform"],
                        portal["portal_url"],
                        portal["country_group"],
                        int(portal["require_vpn_match"]),
                        portal["parser_hint"],
                        portal["notes"],
                        portal["id"],
                    ),
                )
                if cur_p.rowcount != 1:
                    raise ValueError(f"Failed to sanitize property portal '{portal['id']}' during staged import.")

            # Verify every canonical table now contains all required canonical columns before committing.
            for tbl in sorted(CANONICAL_TABLES):
                actual_cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}  # noqa: S608
                missing_post = sorted(CANONICAL_COLUMNS_BY_TABLE.get(tbl, frozenset()) - actual_cols)
                if missing_post:
                    raise ValueError(
                        f"Post-migration table '{tbl}' is missing required canonical column(s): "
                        + ", ".join(missing_post[:8])
                    )

            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

        if legacy_sessions_scrubbed > 0:
            # Reclaim freelist pages so scrubbed legacy session_id bytes cannot survive into live ledger.db.
            conn.execute("VACUUM;")

        chk = conn.execute("PRAGMA integrity_check(1);").fetchone()
        if not chk or str(chk[0]).lower() != "ok":
            raise ValueError(f"Post-migration SQLite integrity check failed: {chk[0] if chk else 'unknown'}")
        fk_after = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_after:
            raise ValueError(f"Post-migration foreign-key check failed ({len(fk_after)} violation(s)).")
    finally:
        conn.close()

    return migration_res, sanitized_institutions, legacy_sessions_scrubbed


def import_backup_source(
    *,
    target_repo: LedgerRepository,
    current_profile: UserProfile,
    replace_profile_fn: Callable[[UserProfile], UserProfile],
    target_secrets: SecretStore,
    backups_dir: Path,
    imports_dir: Path,
    active_data_mode: Literal["live", "demo"],
    ensure_default_global_fn: Callable[[LedgerRepository], None],
    backup_path: str | None = None,
    archive_bytes: bytes | None = None,
    filename: str | None = None,
    import_mode: Literal["full", "connections_only"] = "full",
    passphrase: str | None = None,
    overwrite_existing_credentials: bool = False,
    allow_demo_into_live: bool = False,
    credentials_only: bool = False,
    demo_seed_version: int | None = None,
) -> dict[str, Any]:
    """Safely validate, auto-upgrade, safety-backup, and import a `.zip` backup or raw legacy `.db`."""
    if import_mode not in {"full", "connections_only"}:
        raise ValueError("import_mode must be 'full' or 'connections_only'.")

    staging_root = ensure_private_dir(backups_dir / ".staging")
    staging_dir = Path(tempfile.mkdtemp(prefix="import-", dir=str(staging_root)))
    try:
        source_file, display_name = _stage_source_file(
            backup_path=backup_path,
            archive_bytes=archive_bytes,
            filename=filename,
            backups_dir=backups_dir,
            imports_dir=imports_dir,
            staging_dir=staging_dir,
        )

        is_zip = _is_zip_file(source_file)
        is_raw_db = (not is_zip) and _is_sqlite_file(source_file)
        if not is_zip and not is_raw_db:
            raise ValueError(
                f"Unsupported file format for '{display_name}'. Expected a Financial Planner backup .zip or SQLite 3 .db file."
            )

        manifest: dict[str, Any] | None = None
        extracted: dict[str, Path] = {}
        imported_profile: UserProfile | None = None
        source_required_creds: list[dict[str, Any]] | None = None
        enc_keys: list[str] | None = None
        has_enc = False
        export_scope = "full"
        source_data_mode = "unknown"

        if is_zip:
            manifest, extracted = _safe_extract_zip(source_file, staging_dir)
            export_scope = str(manifest["export_scope"])
            source_data_mode = str(manifest.get("source_data_mode") or "live")
            live_fx_rates, _ = target_repo.get_display_fx_rates()
            imported_profile = parse_profile_bytes(
                extracted["profile.yaml"].read_bytes(),
                allow_empty=False,
                fx_rates_usd=live_fx_rates,
            )
            raw_req_creds = manifest.get("required_credentials")
            if raw_req_creds is None:
                source_required_creds = []
            elif isinstance(raw_req_creds, list) and all(isinstance(item, dict) for item in raw_req_creds):
                source_required_creds = list(raw_req_creds)
            else:
                raise ValueError("Invalid 'required_credentials' field in manifest.json.")
            has_enc = "credentials.enc" in extracted
            raw_enc_keys = manifest.get("encrypted_credential_keys")
            if raw_enc_keys is None:
                enc_keys = [] if has_enc else None
            elif isinstance(raw_enc_keys, list) and all(isinstance(k, str) for k in raw_enc_keys):
                enc_keys = list(raw_enc_keys) if has_enc else None
            else:
                raise ValueError("Invalid 'encrypted_credential_keys' field in manifest.json.")

            if source_data_mode == "demo" and active_data_mode == "live" and not allow_demo_into_live:
                raise ValueError(
                    "Refusing to import a Demo Mode export into your Live ledger without explicit confirmation "
                    "(pass allow_demo_into_live=True if you intentionally want to do this)."
                )
            if active_data_mode == "demo" and source_data_mode != "demo":
                raise ValueError(
                    "Refusing to import a Live backup into Demo Mode. Demo Mode uses strictly synthetic data; "
                    "switch to Live Ledger first before importing this backup."
                )
            if credentials_only and not has_enc:
                raise ValueError("This backup archive does not contain an encrypted credentials.enc bundle.")
            if (not credentials_only) and import_mode == "full" and export_scope != "full":
                raise ValueError(
                    "This archive is a 'connections_config' backup (contains no ledger.db). "
                    "Use import_mode='connections_only' instead."
                )
        else:
            if active_data_mode == "demo":
                raise ValueError(
                    "Refusing to import a raw SQLite .db file into Demo Mode. Demo Mode uses strictly synthetic "
                    "data; switch to Live Ledger first before importing this database."
                )
            if credentials_only:
                raise ValueError("Raw SQLite .db files do not contain encrypted credentials.")

        # Stage & migrate DB in isolated staging_dir BEFORE decrypting or mutating any live state,
        # so institution connector types are known for credential validation and zero live writes happen on errors.
        staged_db_path: Path | None = None
        migration_res: dict[str, Any] = {
            "from_version": CURRENT_SCHEMA_VERSION,
            "to_version": CURRENT_SCHEMA_VERSION,
            "applied_steps": [],
        }
        staged_institutions: list[dict[str, Any]] = []
        legacy_sessions_scrubbed = 0
        staged_url_warnings: list[str] = []

        if not credentials_only:
            if is_raw_db:
                staged_db_path = staging_dir / "staged_ledger.db"
                shutil.copy2(source_file, staged_db_path)
                migration_res, staged_institutions, legacy_sessions_scrubbed = _stage_and_migrate_db(
                    staged_db_path, warnings_out=staged_url_warnings
                )
            elif export_scope == "full":
                staged_db_path = extracted["ledger.db"]
                migration_res, staged_institutions, legacy_sessions_scrubbed = _stage_and_migrate_db(
                    staged_db_path, warnings_out=staged_url_warnings
                )
                if is_zip and "profile.yaml" in extracted:
                    staged_fx_rates, _ = LedgerRepository(staged_db_path).get_display_fx_rates()
                    imported_profile = parse_profile_bytes(
                        extracted["profile.yaml"].read_bytes(),
                        allow_empty=False,
                        fx_rates_usd=staged_fx_rates,
                    )
            else:
                # connections_config archive: validate schema_version & institutions from manifest.json
                if manifest is None:
                    raise ValueError("Missing manifest.json for connections_config archive.")
                raw_sv = manifest.get("schema_version", CURRENT_SCHEMA_VERSION)
                if type(raw_sv) is not int or raw_sv < 0:
                    raise ValueError("Invalid 'schema_version' field in manifest.json.")
                if raw_sv > CURRENT_SCHEMA_VERSION:
                    raise UnsupportedSchemaVersionError(raw_sv, CURRENT_SCHEMA_VERSION)
                raw_conn_cfg = manifest.get("connections_config")
                if raw_conn_cfg is None:
                    conn_cfg_dict: dict[str, Any] = {}
                elif isinstance(raw_conn_cfg, dict):
                    conn_cfg_dict = raw_conn_cfg
                else:
                    raise ValueError("Invalid 'connections_config' field in manifest.json.")
                raw_insts = conn_cfg_dict.get("institutions")
                if raw_insts is None:
                    insts_iter: list[dict[str, Any]] = []
                elif isinstance(raw_insts, list) and all(isinstance(i, dict) for i in raw_insts):
                    insts_iter = raw_insts
                else:
                    raise ValueError("Invalid 'connections_config.institutions' field in manifest.json.")
                for raw_inst in insts_iter:
                    sanitized, had_sess = validate_and_sanitize_institution(
                        raw_inst,
                        strip_ledger_coupled=True,
                        drop_unpinned_legacy_urls=True,
                        warnings_out=staged_url_warnings,
                    )
                    if had_sess:
                        legacy_sessions_scrubbed += 1
                    staged_institutions.append(sanitized)

        # Validate & decrypt `credentials.enc` BEFORE making any live DB, profile, or keyring mutations!
        decrypted_entries: list[dict[str, str]] = []
        encrypted_credentials_skipped = False
        if has_enc:
            if passphrase:
                # Merge connector types from target_repo, manifest, and staged DB so per-bank Plaid
                # credentials are strictly validated even if manifest.connections_config is omitted.
                inst_conn_map: dict[str, str] = {}
                for live_item in target_repo.list_institutions(enabled_only=False):
                    if live_item.get("id") and live_item.get("connector_type"):
                        inst_conn_map[str(live_item["id"])] = str(live_item["connector_type"])
                if manifest is not None and isinstance(manifest.get("connections_config"), dict):
                    raw_m_insts = manifest["connections_config"].get("institutions")
                    if isinstance(raw_m_insts, list):
                        for item in raw_m_insts:
                            if isinstance(item, dict) and item.get("id") and item.get("connector_type"):
                                inst_conn_map[str(item["id"])] = str(item["connector_type"])
                for staged_item in staged_institutions:
                    if staged_item.get("id") and staged_item.get("connector_type"):
                        inst_conn_map[str(staged_item["id"])] = str(staged_item["connector_type"])
                if credentials_only and "ledger.db" in extracted:
                    try:
                        enc_db_info = inspect_sqlite_database(extracted["ledger.db"])
                        for db_inst in enc_db_info.get("institutions") or []:
                            if db_inst.get("id") and db_inst.get("connector_type"):
                                inst_conn_map[str(db_inst["id"])] = str(db_inst["connector_type"])
                    except ValueError:
                        pass
                decrypted_entries = decrypt_credentials_envelope(
                    extracted["credentials.enc"].read_bytes(),
                    passphrase,
                    institution_connector_types=inst_conn_map,
                )
            else:
                if credentials_only:
                    raise ValueError("Passphrase is required to unlock credentials.enc.")
                encrypted_credentials_skipped = True

        # Handle credentials-only unlock path cleanly without touching DB or profile
        # (except resetting item-coupled Plaid cursors if an existing Plaid access_token changes).
        if credentials_only:
            if decrypted_entries:
                kr_status = get_secret_store_status(target_secrets)
                if not kr_status["available"]:
                    raise RuntimeError(
                        format_keyring_unavailable_message(kr_status, action="import encrypted credentials")
                    )
            creds_imported = 0
            creds_skipped_existing = 0
            failed_unlock_keys: list[str] = []
            locked_unlock_hint: str | None = None
            for entry in decrypted_entries:
                sid, fld, val = entry["secret_id"], entry["field"], entry["value"]
                if not overwrite_existing_credentials and target_secrets.has_secret(sid, fld):
                    creds_skipped_existing += 1
                    continue
                prev_token = target_secrets.get_secret(sid, fld) if fld == "access_token" else None
                try:
                    target_secrets.set_secret(sid, fld, val)
                    creds_imported += 1
                except (KeyringLocked, InitError, NoKeyringError) as exc:
                    failed_unlock_keys.append(f"{sid}:{fld}")
                    if locked_unlock_hint is None:
                        locked_unlock_hint = str(exc)
                    continue
                except Exception:  # noqa: BLE001
                    failed_unlock_keys.append(f"{sid}:{fld}")
                    continue
                if fld == "access_token" and prev_token != val:
                    _reset_plaid_item_sync_state(target_repo, sid)
            if failed_unlock_keys:
                hint_suffix = (
                    f" {locked_unlock_hint}"
                    if locked_unlock_hint
                    else " Check OS Keyring availability and try again."
                )
                raise RuntimeError(
                    f"Failed to store {len(failed_unlock_keys)} OS Keyring key(s) "
                    f"({', '.join(failed_unlock_keys[:6])}).{hint_suffix}"
                )

            live_insts = target_repo.list_institutions(enabled_only=False)
            live_gdrive = [f.model_dump(mode="json") for f in current_profile.gdrive_folders]
            post_kr_status = get_secret_store_status(target_secrets)
            checklist = build_credential_setup_checklist(
                live_insts,
                live_gdrive,
                target_secrets,
                source_required_credentials=source_required_creds,
                encrypted_credential_keys=enc_keys,
                prechecked_status=post_kr_status,
            )
            return {
                "status": "imported",
                "import_mode": "credentials_only",
                "filename": display_name,
                "pre_import_backup_path": None,
                "migrations_applied": [],
                "from_schema_version": CURRENT_SCHEMA_VERSION,
                "to_schema_version": CURRENT_SCHEMA_VERSION,
                "legacy_sessions_scrubbed": 0,
                "imported_summary": {"credentials_imported": creds_imported},
                "conflicts": [],
                "credentials_imported": creds_imported,
                "credentials_skipped_existing": creds_skipped_existing,
                "encrypted_credentials_skipped": False,
                "keyring_status": post_kr_status,
                "credential_setup_checklist": checklist,
                "credential_setup_summary": summarize_credential_checklist(checklist),
                "warnings": [],
            }

        # Auto-save secret-free pre-import safety backup of current state before mutating live files!
        safety_res = create_backup_archive(
            repo=target_repo,
            profile=current_profile,
            source_secrets=target_secrets,
            backups_dir=backups_dir,
            data_mode=active_data_mode,
            scope="full",
            include_encrypted_credentials=False,
            filename_prefix="pre-import",
        )
        pre_import_backup_path = str(safety_res["backup_path"])

        conflicts: list[str] = []
        warnings: list[str] = []
        for w in [*staged_url_warnings, *(safety_res.get("warnings") or [])]:
            if w and w not in warnings:
                warnings.append(w)
        imported_summary: dict[str, int] = {}

        # Keep a standalone rollback DB copy in staging so any mid-import failure rolls back DB + profile atomically.
        rollback_db_path = staging_dir / "rollback_pre_import.db"
        target_repo.snapshot_to_file(rollback_db_path)

        if import_mode == "full":
            if staged_db_path is None:
                raise ValueError("Full restore requires a staged ledger.db file.")

            target_repo.restore_from_file(staged_db_path)
            profile_replaced = False
            try:
                if imported_profile is not None:
                    active_profile = replace_profile_fn(imported_profile)
                    profile_replaced = True
                    # Keep SQLite allocation_targets aligned if DB table was empty while profile has targets.
                    if not target_repo.list_allocation_targets() and active_profile.allocation_targets:
                        target_repo.replace_allocation_targets(
                            [t.model_dump() for t in active_profile.allocation_targets]
                        )
                else:
                    # Raw .db import: preserve existing profile.yaml while syncing DB allocation_targets.
                    if not target_repo.list_allocation_targets() and current_profile.allocation_targets:
                        target_repo.replace_allocation_targets(
                            [t.model_dump() for t in current_profile.allocation_targets]
                        )
                        active_profile = current_profile
                    else:
                        synced_profile = _sync_raw_db_allocation_targets_to_profile(current_profile, target_repo)
                        active_profile = replace_profile_fn(synced_profile)
                        profile_replaced = True

                ensure_default_global_fn(target_repo)
                if active_data_mode == "demo" and source_data_mode == "demo" and demo_seed_version is not None:
                    target_repo.set_user_version(demo_seed_version)
            except Exception as post_exc:
                # Best-effort atomic rollback of BOTH SQLite DB and profile.yaml.
                rb_errors: list[str] = []
                try:
                    target_repo.restore_from_file(rollback_db_path)
                except Exception as rb_db_exc:  # noqa: BLE001
                    rb_errors.append(f"SQLite rollback: {rb_db_exc}")
                if profile_replaced:
                    try:
                        replace_profile_fn(current_profile)
                    except Exception as rb_prof_exc:  # noqa: BLE001
                        rb_errors.append(f"profile.yaml rollback: {rb_prof_exc}")
                if rb_errors:
                    raise RuntimeError(
                        f"Post-restore step failed ({post_exc}) and automatic rollback encountered errors "
                        f"({'; '.join(rb_errors)}). Restore manually from safety backup: {pre_import_backup_path}"
                    ) from post_exc
                raise RuntimeError(
                    f"Failed to finalize restore ({post_exc}); database and profile were automatically rolled back "
                    "to their pre-import state."
                ) from post_exc

            # Compute exact post-import summary from the live restored DB (includes market_data_global & targets).
            post_snap = staging_dir / "post_import_summary.db"
            target_repo.snapshot_to_file(post_snap)
            post_info = inspect_sqlite_database(post_snap)
            imported_summary = dict(post_info["summary"])
            imported_summary["gdrive_folders"] = len(active_profile.gdrive_folders)
        else:
            # Non-destructive connections_only merge (preserves existing local accounts/holdings/transactions).
            added_count = 0
            updated_count = 0
            skipped_conflicts = 0
            profile_replaced = False
            try:
                with target_repo.immediate_transaction() as conn:
                    for raw_inst in staged_institutions:
                        sanitized, _ = validate_and_sanitize_institution(
                            raw_inst,
                            strip_ledger_coupled=True,
                            drop_unpinned_legacy_urls=True,
                            warnings_out=warnings,
                        )
                        iid = sanitized["id"]
                        existing = target_repo.get_institution(iid, conn=conn)
                        if existing is None:
                            target_repo.upsert_institution(
                                {
                                    "id": iid,
                                    "name": sanitized["name"],
                                    "connector_type": sanitized["connector_type"],
                                    "country_group": sanitized["country_group"],
                                    "require_vpn_match": sanitized["require_vpn_match"],
                                    "enabled": sanitized["enabled"],
                                    "sync_cadence_hours": sanitized["sync_cadence_hours"],
                                    "last_synced_at": None,
                                    "last_sync_status": None,
                                    "last_sync_error": None,
                                    "consent_expires_at": None,
                                    "portal_url": sanitized["portal_url"],
                                    "config_json": json.dumps(sanitized["config"]),
                                },
                                conn=conn,
                                preserve_null_portal_url=False,
                            )
                            added_count += 1
                        else:
                            if existing["connector_type"] != sanitized["connector_type"]:
                                skipped_conflicts += 1
                                conflicts.append(
                                    f"Skipped institution '{iid}': existing connector_type is '{existing['connector_type']}', "
                                    f"backup has '{sanitized['connector_type']}'."
                                )
                                continue
                            # Preserve existing local sync cursors/state while updating configuration fields,
                            # except reset Plaid cursors/item metadata/canonical origin on environment switch.
                            existing_cfg = dict(existing.get("config") or {})
                            merged_cfg = dict(existing_cfg)
                            merged_cfg.pop("session_id", None)
                            merged_cfg.update(sanitized["config"])

                            plaid_env_changed = False
                            if sanitized["connector_type"] == "plaid":
                                prev_env = (
                                    str(existing_cfg.get("environment") or DEFAULT_PLAID_ENVIRONMENT).strip().lower()
                                    or DEFAULT_PLAID_ENVIRONMENT
                                )
                                next_env = str(merged_cfg.get("environment") or DEFAULT_PLAID_ENVIRONMENT).strip().lower()
                                plaid_env_changed = prev_env != next_env
                                if plaid_env_changed:
                                    if "api_base_url" not in sanitized["config"] and is_canonical_plaid_origin(
                                        merged_cfg.get("api_base_url")
                                    ):
                                        merged_cfg.pop("api_base_url", None)
                                    merged_cfg.pop("transactions_cursor", None)
                                    merged_cfg.pop("plaid_item_id", None)
                                    merged_cfg.pop("plaid_institution_name", None)
                                    merged_cfg.pop("pending_residual_cash_reconcile", None)
                            elif sanitized["connector_type"] == "enable_banking":
                                if merged_cfg.get("tx_lookback_days") != existing_cfg.get("tx_lookback_days"):
                                    merged_cfg.pop(EB_MAX_SUPPORTED_LOOKBACK_KEY, None)

                            # Re-validate merged config against full institution validator.
                            revalidated, _ = validate_and_sanitize_institution(
                                {**sanitized, "config": merged_cfg},
                                strip_ledger_coupled=False,
                                drop_unpinned_legacy_urls=True,
                                warnings_out=warnings,
                            )
                            upsert_payload: dict[str, Any] = {
                                "id": iid,
                                "name": revalidated["name"],
                                "connector_type": revalidated["connector_type"],
                                "country_group": revalidated["country_group"],
                                "require_vpn_match": revalidated["require_vpn_match"],
                                "enabled": revalidated["enabled"],
                                "sync_cadence_hours": revalidated["sync_cadence_hours"],
                                "portal_url": revalidated["portal_url"],
                                "config_json": json.dumps(revalidated["config"]),
                            }
                            target_repo.upsert_institution(
                                upsert_payload,
                                conn=conn,
                                preserve_null_portal_url=revalidated["portal_url"] is None,
                            )
                            if plaid_env_changed:
                                # upsert_institution()'s ON CONFLICT intentionally preserves sync timestamps;
                                # explicitly clear them when switching Plaid environments (sandbox <-> production).
                                conn.execute(
                                    """
                                    UPDATE institutions
                                    SET last_synced_at = NULL,
                                        last_sync_status = NULL,
                                        last_sync_error = NULL
                                    WHERE id = ?
                                    """,
                                    (iid,),
                                )
                            updated_count += 1

                ensure_default_global_fn(target_repo)
                if imported_profile is not None:
                    merged_profile = _merge_profiles_for_connections_only(
                        current_profile,
                        imported_profile,
                        apply_preferences=(export_scope == "connections_config"),
                    )
                    active_profile = replace_profile_fn(merged_profile)
                    profile_replaced = True
                    if export_scope == "connections_config" and active_profile.allocation_targets:
                        target_repo.replace_allocation_targets(
                            [t.model_dump() for t in active_profile.allocation_targets]
                        )
                else:
                    active_profile = current_profile
            except Exception as merge_exc:
                rb_errors = []
                try:
                    target_repo.restore_from_file(rollback_db_path)
                except Exception as rb_db_exc:  # noqa: BLE001
                    rb_errors.append(f"SQLite rollback: {rb_db_exc}")
                if profile_replaced:
                    try:
                        replace_profile_fn(current_profile)
                    except Exception as rb_prof_exc:  # noqa: BLE001
                        rb_errors.append(f"profile.yaml rollback: {rb_prof_exc}")
                if rb_errors:
                    raise RuntimeError(
                        f"Connections merge failed ({merge_exc}) and automatic rollback encountered errors "
                        f"({'; '.join(rb_errors)}). Restore manually from safety backup: {pre_import_backup_path}"
                    ) from merge_exc
                raise RuntimeError(
                    f"Failed to finalize connections merge ({merge_exc}); database and profile were automatically "
                    "rolled back to their pre-import state."
                ) from merge_exc

            imported_summary = {
                "institutions_added": added_count,
                "institutions_updated": updated_count,
                "institutions_skipped_conflicts": skipped_conflicts,
                "gdrive_folders": len(active_profile.gdrive_folders),
                "country_groups": len(active_profile.country_groups),
            }

        # Prune older pre-import-*.zip snapshots only AFTER DB + profile restore/merge commits
        # so a failed/rolled-back import never deletes an older safety backup the user was trying to restore.
        _prune_pre_import_backups(backups_dir, protected_path=Path(pre_import_backup_path))

        # Restore decrypted keyring entries (if passphrase was provided).
        # Never abort post-commit DB/profile completion if OS Keyring write fails for a key; record a redacted warning.
        creds_imported = 0
        creds_skipped_existing = 0
        failed_keyring_keys: list[str] = []
        locked_import_hint: str | None = None
        keyring_blocked_warning: str | None = None
        import_kr_status: KeyringStatus | None = None
        if decrypted_entries:
            import_kr_status = get_secret_store_status(target_secrets)
            if not import_kr_status["available"]:
                keyring_blocked_warning = (
                    f"Database/config import succeeded, but {len(decrypted_entries)} encrypted OS Keyring key(s) "
                    f"could not be saved. {format_keyring_unavailable_message(import_kr_status, action='store imported credentials')} "
                    "Re-run 'Unlock Encrypted Keys Only' once unlocked."
                )
            else:
                for entry in decrypted_entries:
                    sid, fld, val = entry["secret_id"], entry["field"], entry["value"]
                    if not overwrite_existing_credentials and target_secrets.has_secret(sid, fld):
                        creds_skipped_existing += 1
                        continue
                    prev_token = (
                        target_secrets.get_secret(sid, fld)
                        if (import_mode == "connections_only" and fld == "access_token")
                        else None
                    )
                    try:
                        target_secrets.set_secret(sid, fld, val)
                        creds_imported += 1
                    except (KeyringLocked, InitError, NoKeyringError) as exc:
                        failed_keyring_keys.append(f"{sid}:{fld}")
                        if locked_import_hint is None:
                            locked_import_hint = str(exc)
                        continue
                    except Exception:  # noqa: BLE001
                        failed_keyring_keys.append(f"{sid}:{fld}")
                        continue
                    # When connections_only replaces a Plaid access_token with a different token, drop the local
                    # machine's item-coupled Plaid metadata/cursor so the next sync never pairs mismatched items.
                    if import_mode == "connections_only" and fld == "access_token" and prev_token != val:
                        _reset_plaid_item_sync_state(target_repo, sid)

        if keyring_blocked_warning:
            warnings.append(keyring_blocked_warning)
        if failed_keyring_keys:
            lock_suffix = f" {locked_import_hint}" if locked_import_hint else ""
            warnings.append(
                f"Database/config import succeeded, but {len(failed_keyring_keys)} OS Keyring key(s) could not be saved "
                f"({', '.join(failed_keyring_keys[:6])}).{lock_suffix} "
                "Re-run 'Unlock Encrypted Keys Only' or configure them manually."
            )

        if encrypted_credentials_skipped:
            warnings.append(
                f"Backup contains {len(enc_keys or [])} passphrase-encrypted credential(s) that were not unlocked. "
                "Open the Connections tab in Financial Planner to unlock them with your passphrase or configure keys manually."
            )
        if legacy_sessions_scrubbed > 0:
            warnings.append(
                f"Stripped {legacy_sessions_scrubbed} legacy Enable Banking session_id value(s) from SQLite config_json; "
                "re-authorize SCA in the Connections tab."
            )

        live_insts = target_repo.list_institutions(enabled_only=False)
        live_gdrive = [f.model_dump(mode="json") for f in active_profile.gdrive_folders]
        post_kr_status = (
            import_kr_status
            if (import_kr_status is not None and not failed_keyring_keys)
            else get_secret_store_status(target_secrets)
        )
        checklist = build_credential_setup_checklist(
            live_insts,
            live_gdrive,
            target_secrets,
            source_required_credentials=source_required_creds,
            encrypted_credential_keys=enc_keys,
            prechecked_status=post_kr_status,
        )

        return {
            "status": "imported",
            "import_mode": import_mode,
            "filename": display_name,
            "pre_import_backup_path": pre_import_backup_path,
            "migrations_applied": list(migration_res["applied_steps"]),
            "from_schema_version": int(migration_res["from_version"]),
            "to_schema_version": int(migration_res["to_version"]),
            "legacy_sessions_scrubbed": legacy_sessions_scrubbed,
            "imported_summary": imported_summary,
            "conflicts": conflicts,
            "credentials_imported": creds_imported,
            "credentials_skipped_existing": creds_skipped_existing,
            "encrypted_credentials_skipped": encrypted_credentials_skipped,
            "keyring_status": post_kr_status,
            "credential_setup_checklist": checklist,
            "credential_setup_summary": summarize_credential_checklist(checklist),
            "warnings": warnings,
        }
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
