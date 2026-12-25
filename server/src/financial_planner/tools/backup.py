"""Backup MCP tools: secret-free database / connections export, inspection and import.

`export_database_backup`, `inspect_database_backup`, `import_database_backup`, `_decode_archive_base64`
and the `app_*` backup tools moved verbatim from `main.create_server` (Phase 5.6).
"""

from __future__ import annotations

import base64
from contextlib import AbstractContextManager
from typing import Any, Literal

from pydantic import StrictBool

from ..backup import (
    build_credential_setup_checklist,
    create_backup_archive,
    import_backup_source,
    inspect_backup_source,
    list_available_backups,
    summarize_credential_checklist,
)
from ..constants import (
    MAX_UPLOAD_ARCHIVE_B64_CHARS,
    MAX_UPLOAD_ARCHIVE_BYTES,
)
from ..db.migrations import CURRENT_SCHEMA_VERSION
from ..demo_seed import DEMO_SEED_VERSION
from ..engines.net_worth import compute_net_worth_summary
from . import ToolContext


def register(ctx: ToolContext) -> None:
    mcp = ctx.mcp
    runtime = ctx.runtime
    _app_tool = ctx.app_tool
    _build_connections_payload = ctx.build_connections_payload

    def _do_export_backup(
        *,
        scope: Literal["full", "connections_config"],
        label: str | None,
        include_encrypted_credentials: bool,
        passphrase: str | None,
        include_backup_list: bool,
    ) -> dict[str, Any]:
        with runtime._lifecycle_lock, runtime.shared_ledger("export_database_backup"):
            runtime.reload_live_profile_if_changed()
            res = create_backup_archive(
                repo=runtime.repo,
                profile=runtime.profile,
                source_secrets=runtime.secrets,
                backups_dir=runtime.backups_dir,
                data_mode=runtime.data_mode,
                scope=scope,
                label=label,
                include_encrypted_credentials=include_encrypted_credentials,
                passphrase=passphrase if include_encrypted_credentials else None,
            )
            if include_backup_list:
                res["backups"] = list_available_backups(runtime.backups_dir, runtime.imports_dir)
            return res

    def _do_inspect_backup(
        *,
        backup_path: str | None,
        archive_bytes: bytes | None = None,
        filename: str | None = None,
    ) -> dict[str, Any]:
        return inspect_backup_source(
            target_secrets=runtime.secrets,
            backups_dir=runtime.backups_dir,
            imports_dir=runtime.imports_dir,
            active_data_mode=runtime.data_mode,
            backup_path=backup_path,
            archive_bytes=archive_bytes,
            filename=filename,
        )

    def _do_import_backup(
        *,
        tool_name: str,
        backup_path: str | None,
        archive_bytes: bytes | None,
        filename: str | None,
        import_mode: Literal["full", "connections_only"],
        passphrase: str | None,
        overwrite_existing_credentials: bool,
        allow_demo_into_live: bool,
        credentials_only: bool,
    ) -> dict[str, Any]:
        if credentials_only:
            ledger_guard: AbstractContextManager[None] = runtime.shared_ledger(tool_name, runtime.repo.db_path)
        else:
            runtime.assert_no_active_sync(tool_name)
            ledger_guard = runtime.exclusive_ledger(tool_name, runtime.repo.db_path)
        with ledger_guard:
            runtime.reload_live_profile_if_changed()
            if (not credentials_only) and import_mode == "connections_only" and not runtime.demo:
                runtime.validate_live_profile_on_disk()
            res = import_backup_source(
                target_repo=runtime.repo,
                current_profile=runtime.profile,
                replace_profile_fn=runtime.replace_active_profile,
                target_secrets=runtime.secrets,
                backups_dir=runtime.backups_dir,
                imports_dir=runtime.imports_dir,
                active_data_mode=runtime.data_mode,
                ensure_default_global_fn=runtime.ensure_default_global_sources,
                backup_path=backup_path,
                archive_bytes=archive_bytes,
                filename=filename,
                import_mode=import_mode,
                passphrase=passphrase,
                overwrite_existing_credentials=overwrite_existing_credentials,
                allow_demo_into_live=allow_demo_into_live,
                credentials_only=credentials_only,
                demo_seed_version=DEMO_SEED_VERSION if runtime.demo else None,
            )
            if not credentials_only:
                runtime._restore_epoch[runtime.demo] += 1
            runtime.clear_all_pending_auth(demo=runtime.demo)
            if (not credentials_only) and import_mode == "full":
                compute_net_worth_summary(runtime.repo, persist_snapshot=True)
            return res

    @mcp.tool(name="export_database_backup", title="Export Database & Connections Backup (Secret-Free)")
    def export_database_backup(
        scope: Literal["full", "connections_config"] = "full",
        label: str | None = None,
    ) -> dict[str, Any]:
        """Export a strictly secret-free portable `.zip` backup to the planner's `backups_dir` (reported by `inspect_database_backup`).

        Includes `ledger.db` (WAL-safe snapshot, when `scope='full'`), `profile.yaml` (country groups,
        Google Drive folders, targets, planning assumptions), and `manifest.json` with SHA-256 checksums
        plus a Required Keys inventory for importing on another computer. For an optional passphrase-encrypted
        OS Keyring bundle (`credentials.enc`), use the Connections tab UI directly (bypasses chat).
        """
        res = _do_export_backup(
            scope=scope,
            label=label,
            include_encrypted_credentials=False,
            passphrase=None,
            include_backup_list=False,
        )
        res["encrypted_keyring_note"] = (
            "This chat export is strictly secret-free. To create a backup that also includes "
            "passphrase-encrypted OS Keyring credentials, use the Connections tab in Financial Planner."
        )
        return res

    @mcp.tool(name="inspect_database_backup", title="Inspect or List Financial Planner Backups")
    def inspect_database_backup(backup_path: str | None = None) -> dict[str, Any]:
        """List backups in the planner's `backups_dir` & `imports_dir`, or inspect a `.zip`/`.db` backup read-only.

        Reports schema version, required migrations (`v0`..`v7` -> `v8`), row & connection counts,
        whether an encrypted `credentials.enc` bundle is present, and a live Required Keys Setup Checklist
        compared against this computer's OS Keyring.
        """
        with runtime._lifecycle_lock:
            if not backup_path or not backup_path.strip():
                return {
                    "status": "listed",
                    "data_mode": runtime.data_mode,
                    "backups_dir": str(runtime.backups_dir),
                    "imports_dir": str(runtime.imports_dir),
                    "current_schema_version": CURRENT_SCHEMA_VERSION,
                    "backups": list_available_backups(runtime.backups_dir, runtime.imports_dir),
                }
            return _do_inspect_backup(backup_path=backup_path)

    @mcp.tool(name="import_database_backup", title="Import Database or Connections Backup (Secret-Free)")
    def import_database_backup(
        backup_path: str,
        import_mode: Literal["full", "connections_only"] = "full",
        confirm_replace: StrictBool = False,
        allow_demo_into_live: StrictBool = False,
    ) -> dict[str, Any]:
        """Import a `.zip` backup or raw legacy SQLite `.db` from the planner's `backups_dir` or `imports_dir` (reported by `inspect_database_backup`).

        Automatically upgrades older schema versions (`v0`..`v7` -> `v8`) and saves a `pre-import-*.zip`
        safety snapshot before modifying local data. Strictly secret-free (never accepts passphrases or
        decrypts `credentials.enc` via chat; unlock encrypted credentials in the Connections tab UI).
        For `import_mode='full'`, requires `confirm_replace=True` (otherwise returns a dry-run preview).
        """
        if not isinstance(confirm_replace, bool):
            raise ValueError("confirm_replace must be a boolean.")
        if not isinstance(allow_demo_into_live, bool):
            raise ValueError("allow_demo_into_live must be a boolean.")
        with runtime._lifecycle_lock:
            if import_mode == "full" and not confirm_replace:
                runtime.assert_no_active_sync("import_database_backup")
                runtime.reload_live_profile_if_changed()
                preview = _do_inspect_backup(backup_path=backup_path)
                return {
                    "status": "confirmation_required",
                    "message": (
                        "Full restore replaces the active local ledger.db and profile.yaml "
                        "(after saving an automatic pre-import safety backup). Review the preview below "
                        "and re-run with confirm_replace=True to proceed, or use import_mode='connections_only'."
                    ),
                    "preview": preview,
                }
            return _do_import_backup(
                tool_name="import_database_backup",
                backup_path=backup_path,
                archive_bytes=None,
                filename=None,
                import_mode=import_mode,
                passphrase=None,
                overwrite_existing_credentials=False,
                allow_demo_into_live=allow_demo_into_live,
                credentials_only=False,
            )

    # ── App-Only Tools (Hidden from LLM; Called Directly by MCP App UI) ───

    def _decode_archive_base64(raw_b64: str | None) -> bytes | None:
        if raw_b64 is None:
            return None
        if not isinstance(raw_b64, str):
            raise ValueError("archive_base64 must be a base64 string.")
        if len(raw_b64) > MAX_UPLOAD_ARCHIVE_B64_CHARS * 2:
            raise ValueError(
                f"Uploaded archive exceeds direct upload limit ({MAX_UPLOAD_ARCHIVE_BYTES // (1024 * 1024)} MiB). "
                f"Copy it into '{runtime.backups_dir}' and open it in Saved Local Backups instead."
            )
        compact = "".join(raw_b64.split())
        if not compact:
            raise ValueError("archive_base64 cannot be empty.")
        if len(compact) > MAX_UPLOAD_ARCHIVE_B64_CHARS:
            raise ValueError(
                f"Uploaded archive exceeds direct upload limit ({MAX_UPLOAD_ARCHIVE_BYTES // (1024 * 1024)} MiB). "
                f"Copy it into '{runtime.backups_dir}' and open it in Saved Local Backups instead."
            )
        try:
            decoded = base64.b64decode(compact.encode("ascii"), validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("Invalid base64 encoding for uploaded archive.") from exc
        if len(decoded) > MAX_UPLOAD_ARCHIVE_BYTES:
            raise ValueError(
                f"Uploaded archive exceeds direct upload limit ({MAX_UPLOAD_ARCHIVE_BYTES // (1024 * 1024)} MiB)."
            )
        return decoded

    @_app_tool("app_list_backups")
    def app_list_backups() -> dict[str, Any]:
        """List saved `.zip`/`.db` backups and live credential readiness for the Connections tab UI."""
        with runtime._lifecycle_lock:
            runtime.reload_live_profile_if_changed()
            insts = runtime.repo.list_institutions(enabled_only=False)
            gdrive_dump = [f.model_dump(mode="json") for f in runtime.profile.gdrive_folders]
            checklist = build_credential_setup_checklist(insts, gdrive_dump, runtime.secrets)
            return {
                "data_mode": runtime.data_mode,
                "backups_dir": str(runtime.backups_dir),
                "imports_dir": str(runtime.imports_dir),
                "current_schema_version": CURRENT_SCHEMA_VERSION,
                "max_upload_bytes": MAX_UPLOAD_ARCHIVE_BYTES,
                "backups": list_available_backups(runtime.backups_dir, runtime.imports_dir),
                "credential_setup_checklist": checklist,
                "credential_setup_summary": summarize_credential_checklist(checklist),
            }

    @_app_tool("app_export_backup")
    def app_export_backup(
        scope: Literal["full", "connections_config"] = "full",
        label: str | None = None,
        include_encrypted_credentials: StrictBool = False,
        passphrase: str | None = None,
    ) -> dict[str, Any]:
        """Export a portable `.zip` backup (with optional passphrase-encrypted keyring bundle; bypasses LLM)."""
        if not isinstance(include_encrypted_credentials, bool):
            raise ValueError("include_encrypted_credentials must be a boolean.")
        return _do_export_backup(
            scope=scope,
            label=label,
            include_encrypted_credentials=include_encrypted_credentials,
            passphrase=passphrase,
            include_backup_list=True,
        )

    @_app_tool("app_inspect_backup")
    def app_inspect_backup(
        backup_path: str | None = None,
        archive_base64: str | None = None,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Inspect a local backup file or UI-uploaded `.zip`/`.db` read-only with live Required Keys Checklist."""
        decoded = _decode_archive_base64(archive_base64)
        with runtime._lifecycle_lock:
            return _do_inspect_backup(backup_path=backup_path, archive_bytes=decoded, filename=filename)

    @_app_tool("app_import_backup")
    def app_import_backup(
        backup_path: str | None = None,
        archive_base64: str | None = None,
        filename: str | None = None,
        import_mode: Literal["full", "connections_only"] = "full",
        passphrase: str | None = None,
        overwrite_existing_credentials: StrictBool = False,
        allow_demo_into_live: StrictBool = False,
        credentials_only: StrictBool = False,
    ) -> dict[str, Any]:
        """Import a `.zip` backup or raw legacy `.db` (and optionally unlock `credentials.enc`; bypasses LLM)."""
        if not isinstance(overwrite_existing_credentials, bool):
            raise ValueError("overwrite_existing_credentials must be a boolean.")
        if not isinstance(allow_demo_into_live, bool):
            raise ValueError("allow_demo_into_live must be a boolean.")
        if not isinstance(credentials_only, bool):
            raise ValueError("credentials_only must be a boolean.")
        decoded = _decode_archive_base64(archive_base64)
        clean_pass = passphrase if (isinstance(passphrase, str) and passphrase != "") else None
        with runtime._lifecycle_lock:
            res = _do_import_backup(
                tool_name="app_import_backup",
                backup_path=backup_path,
                archive_bytes=decoded,
                filename=filename,
                import_mode=import_mode,
                passphrase=clean_pass,
                overwrite_existing_credentials=overwrite_existing_credentials,
                allow_demo_into_live=allow_demo_into_live,
                credentials_only=credentials_only,
            )
            res["connections"] = _build_connections_payload(include_ui_config=True)
            res["backups"] = list_available_backups(runtime.backups_dir, runtime.imports_dir)
            return res
