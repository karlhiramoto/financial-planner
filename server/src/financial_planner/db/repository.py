"""Typed SQLite repository for the local Financial Planner ledger."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .enums import (
    BROKER_ACCOUNT_TYPES as BROKER_ACCOUNT_TYPES,
)
from .enums import (
    CASH_ACCOUNT_TYPES as CASH_ACCOUNT_TYPES,
)
from .enums import (
    CREDIT_CARD_TYPES as CREDIT_CARD_TYPES,
)
from .enums import (
    DEFAULT_TAX_BUCKET_BY_TYPE,
    AccountType,
    TaxBucket,
    parse_account_type,
    parse_tax_bucket,
)
from .enums import (
    STANDALONE_DEBT_TYPES as STANDALONE_DEBT_TYPES,
)
from .migrations import (
    CURRENT_SCHEMA_VERSION as CURRENT_SCHEMA_VERSION,
)
from .migrations import (
    SCHEMA_PATH as SCHEMA_PATH,
)
from .migrations import (
    UnsupportedSchemaVersionError as UnsupportedSchemaVersionError,
)
from .migrations import (
    run_schema_migrations,
)

_LONG_FRACTIONAL_SEC_RE = re.compile(r"(\.\d{6})\d+")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
MAX_BULK_TICKER_CATEGORIES = 1000
MAX_TICKER_LEN = 64
MAX_TICKER_SOURCE_LEN = 40


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(value: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string safely (including >6-digit fractional seconds on Python 3.10+)."""
    if not value:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    normalized = _LONG_FRACTIONAL_SEC_RE.sub(r"\1", cleaned.replace("Z", "+00:00").replace("z", "+00:00"))
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_iso_utc(value: str | None) -> str | None:
    """Normalize any parseable ISO-8601 timestamp string to canonical UTC `YYYY-MM-DDTHH:MM:SSZ`."""
    dt = parse_iso_utc(value)
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class LedgerRepository:
    """Local-only SQLite data access layer (WAL mode, FK enforced, busy timeout)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._tx_local = threading.local()
        self._init_schema()

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Acquire a cross-process SQLite write lock (`BEGIN IMMEDIATE`) across nested repo calls.

        Nested `immediate_transaction()` and `connect()` calls on the same thread reuse this
        connection without SAVEPOINTs (so swallowed inner exceptions will not roll back partial
        writes). Do not enter `immediate_transaction()` inside an active non-immediate `connect()`
        block on the same thread, as that opens a second connection and contends on the write lock.
        """
        existing: sqlite3.Connection | None = getattr(self._tx_local, "conn", None)
        if existing is not None:
            yield existing
            return
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 15000;")
            conn.execute("BEGIN IMMEDIATE;")
            self._tx_local.conn = conn
            try:
                yield conn
                conn.execute("COMMIT;")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
            finally:
                self._tx_local.conn = None
        finally:
            conn.close()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        existing: sqlite3.Connection | None = getattr(self._tx_local, "conn", None)
        if existing is not None:
            yield existing
            return
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 15000;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        # Check for unsupported future schema versions BEFORE mutating journal_mode to WAL
        # so an incompatible v6+ DB header is never modified on disk.
        if self.db_path.is_file() and self.db_path.stat().st_size > 0:
            check_conn = sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=15.0)
            try:
                check_conn.execute("PRAGMA trusted_schema = OFF;")
                has_mig = check_conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
                ).fetchone()
                if has_mig:
                    versions = [
                        int(r[0]) for r in check_conn.execute("SELECT version FROM schema_migrations").fetchall()
                    ]
                    if versions and max(versions) > CURRENT_SCHEMA_VERSION:
                        raise UnsupportedSchemaVersionError(max(versions), CURRENT_SCHEMA_VERSION)
            finally:
                check_conn.close()

        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
        # Idempotent v0/v1 -> v2 -> v3 -> v4 -> v5 migrations serialized via BEGIN IMMEDIATE
        # to prevent multi-process TOCTOU and reject future unsupported schema versions before DDL.
        with self.immediate_transaction() as tx_conn:
            run_schema_migrations(tx_conn, now_iso=utc_now_iso())

    def snapshot_to_file(self, dest_path: Path) -> None:
        """Create a consistent, self-contained single-file SQLite snapshot (WAL-safe, DELETE mode)."""
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        src_conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        dst_conn = sqlite3.connect(str(target), timeout=15.0)
        succeeded = False
        try:
            src_conn.execute("PRAGMA busy_timeout = 15000;")
            dst_conn.execute("PRAGMA busy_timeout = 15000;")
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode = DELETE;")
            dst_conn.commit()
            chk = dst_conn.execute("PRAGMA integrity_check(1);").fetchone()
            if not chk or str(chk[0]).lower() != "ok":
                raise RuntimeError(f"Snapshot SQLite integrity check failed: {chk[0] if chk else 'unknown'}")
            succeeded = True
        finally:
            dst_conn.close()
            src_conn.close()
            if not succeeded:
                target.unlink(missing_ok=True)

    def restore_from_file(self, staged_db_path: Path) -> None:
        """Atomically replace this SQLite ledger from a validated, migrated single-file snapshot.

        Uses SQLite's online Backup API (`src.backup(dst)`) so live WAL-mode databases on
        Windows/macOS/Linux swap safely without file-lock replace errors, then restores WAL mode.
        """
        if getattr(self._tx_local, "conn", None) is not None:
            raise RuntimeError("restore_from_file() cannot be called inside an open immediate_transaction().")
        src_path = Path(staged_db_path).resolve()
        src_conn = sqlite3.connect(f"{src_path.as_uri()}?mode=ro", uri=True, timeout=15.0)
        dst_conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        try:
            src_conn.execute("PRAGMA trusted_schema = OFF;")
            dst_conn.execute("PRAGMA trusted_schema = OFF;")
            src_conn.execute("PRAGMA busy_timeout = 15000;")
            dst_conn.execute("PRAGMA busy_timeout = 15000;")
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode = WAL;")
            dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            chk = dst_conn.execute("PRAGMA integrity_check(1);").fetchone()
            if not chk or str(chk[0]).lower() != "ok":
                raise RuntimeError(f"Restored SQLite integrity check failed: {chk[0] if chk else 'unknown'}")
        finally:
            dst_conn.close()
            src_conn.close()

    def clear_all_data(self) -> None:
        """Delete all rows across tables (used strictly for isolated demo DB resets or tests)."""
        tables = [
            "sync_runs",
            "property_cashflows",
            "mortgages",
            "transactions",
            "category_rules",
            "tax_lots",
            "holdings",
            "accounts",
            "properties",
            "ingested_documents",
            "net_worth_snapshots",
            "fx_rates",
            "benchmark_prices",
            "allocation_targets",
            "ticker_categories",
            "institutions",
        ]
        with self.connect() as conn:
            for table in tables:
                conn.execute(f"DELETE FROM {table}")  # noqa: S608
            conn.execute("PRAGMA user_version = 0;")

    def get_user_version(self) -> int:
        """Read SQLite's built-in 32-bit `PRAGMA user_version` integer."""
        with self.connect() as conn:
            row = conn.execute("PRAGMA user_version;").fetchone()
        return int(row[0]) if row else 0

    def set_user_version(self, version: int) -> None:
        """Write SQLite's built-in 32-bit `PRAGMA user_version` integer."""
        if type(version) is not int or not (0 <= version <= 2_147_483_647):
            raise ValueError("user_version must be an integer between 0 and 2147483647.")
        with self.connect() as conn:
            conn.execute(f"PRAGMA user_version = {int(version)};")

    # ── Institutions ──────────────────────────────────────────────────────

    def upsert_institution(
        self,
        data: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
        preserve_null_portal_url: bool = True,
    ) -> None:
        config_json = data.get("config_json")
        if not isinstance(config_json, str):
            config_json = json.dumps(config_json or {})
        params = (
            data["id"],
            data["name"],
            data["connector_type"],
            data.get("country_group", "GLOBAL"),
            int(bool(data.get("require_vpn_match", False))),
            int(bool(data.get("enabled", True))),
            int(data.get("sync_cadence_hours", 24)),
            data.get("last_synced_at"),
            data.get("last_sync_status"),
            data.get("last_sync_error"),
            data.get("consent_expires_at"),
            data.get("portal_url"),
            config_json,
        )
        portal_update = (
            "COALESCE(excluded.portal_url, institutions.portal_url)"
            if preserve_null_portal_url
            else "excluded.portal_url"
        )
        sql = f"""
            INSERT INTO institutions (
                id, name, connector_type, country_group, require_vpn_match,
                enabled, sync_cadence_hours, last_synced_at, last_sync_status,
                last_sync_error, consent_expires_at, portal_url, config_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                connector_type = excluded.connector_type,
                country_group = excluded.country_group,
                require_vpn_match = excluded.require_vpn_match,
                enabled = excluded.enabled,
                sync_cadence_hours = excluded.sync_cadence_hours,
                portal_url = {portal_update},
                config_json = excluded.config_json
        """  # noqa: S608
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as c:
            c.execute(sql, params)

    def get_institution(
        self,
        institution_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        if conn is not None:
            row = conn.execute("SELECT * FROM institutions WHERE id = ?", (institution_id,)).fetchone()
        else:
            with self.connect() as c:
                row = c.execute("SELECT * FROM institutions WHERE id = ?", (institution_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["config"] = json.loads(item.get("config_json") or "{}")
        item["enabled"] = bool(item["enabled"])
        item["require_vpn_match"] = bool(item["require_vpn_match"])
        return item

    def ensure_dedup_group_primaries(self, conn: sqlite3.Connection, groups: list[str] | set[str]) -> None:
        """Ensure every affected `dedup_group` with at least one active account has an active primary."""
        for group in sorted({str(g) for g in groups if g}):
            has_primary = conn.execute(
                """
                SELECT 1 FROM accounts
                WHERE dedup_group = ? AND is_dedup_primary = 1 AND active = 1
                LIMIT 1
                """,
                (group,),
            ).fetchone()
            if not has_primary:
                candidate = conn.execute(
                    """
                    SELECT id FROM accounts
                    WHERE dedup_group = ? AND active = 1
                    ORDER BY id ASC
                    LIMIT 1
                    """,
                    (group,),
                ).fetchone()
                if candidate:
                    conn.execute(
                        "UPDATE accounts SET is_dedup_primary = 1 WHERE id = ?",
                        (candidate["id"],),
                    )

    def prepare_account_reactivation(self, conn: sqlite3.Connection, account_id: str) -> None:
        """Maintain the unique active dedup-primary invariant before reactivating an inactive account.

        If an inactive account still carries `is_dedup_primary = 1` in a `dedup_group` where another
        member was promoted while it was inactive, demotes it to `is_dedup_primary = 0` so setting
        `active = 1` never violates `idx_accounts_dedup_primary`. Conversely, if no active primary
        exists in that group, promotes it to `is_dedup_primary = 1`.
        """
        row = conn.execute(
            "SELECT dedup_group, is_dedup_primary, active FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
        if not row or row["active"] or not row["dedup_group"]:
            return
        group = str(row["dedup_group"])
        other_primary = conn.execute(
            """
            SELECT 1 FROM accounts
            WHERE dedup_group = ? AND is_dedup_primary = 1 AND active = 1 AND id != ?
            LIMIT 1
            """,
            (group, account_id),
        ).fetchone()
        if other_primary and row["is_dedup_primary"]:
            conn.execute("UPDATE accounts SET is_dedup_primary = 0 WHERE id = ?", (account_id,))
        elif not other_primary and not row["is_dedup_primary"]:
            conn.execute("UPDATE accounts SET is_dedup_primary = 1 WHERE id = ?", (account_id,))

    def deactivate_missing_institution_accounts(
        self,
        conn: sqlite3.Connection,
        institution_id: str,
        returned_account_ids: list[str],
    ) -> int:
        """Mark accounts under `institution_id` not in `returned_account_ids` inactive and promote dedup primaries."""
        if not returned_account_ids:
            return 0
        placeholders = ",".join("?" for _ in returned_account_ids)
        params: list[Any] = [institution_id, *returned_account_ids]
        affected_groups = [
            str(r["dedup_group"])
            for r in conn.execute(
                f"""
                SELECT DISTINCT dedup_group FROM accounts
                WHERE institution_id = ?
                  AND id NOT IN ({placeholders})
                  AND dedup_group IS NOT NULL
                  AND is_dedup_primary = 1
                  AND active = 1
                  AND institution_locked = 0
                """,  # noqa: S608
                params,
            ).fetchall()
        ]
        cur = conn.execute(
            f"""
            UPDATE accounts
            SET active = 0
            WHERE institution_id = ?
              AND id NOT IN ({placeholders})
              AND active = 1
              AND institution_locked = 0
            """,  # noqa: S608
            params,
        )
        self.ensure_dedup_group_primaries(conn, affected_groups)
        # Demote deactivated rows whose dedup_group now has another active primary so historical
        # spending queries over inactive standalone accounts never double-count deduped groups.
        for group in affected_groups:
            has_active_primary = conn.execute(
                """
                SELECT 1 FROM accounts
                WHERE dedup_group = ? AND is_dedup_primary = 1 AND active = 1
                LIMIT 1
                """,
                (group,),
            ).fetchone()
            if has_active_primary:
                conn.execute(
                    f"""
                    UPDATE accounts
                    SET is_dedup_primary = 0
                    WHERE institution_id = ?
                      AND id NOT IN ({placeholders})
                      AND dedup_group = ?
                      AND active = 0
                      AND institution_locked = 0
                    """,  # noqa: S608
                    [*params, group],
                )
        return cur.rowcount

    def delete_institution(self, institution_id: str) -> tuple[bool, int]:
        """Delete an institution and its cascaded accounts atomically, returning (deleted, accounts_deleted).

        If any deleted account was the active `is_dedup_primary = 1` representative of a `dedup_group`,
        promotes another active account in that group inside the same transaction so the group stays
        visible in net-worth totals.
        """
        with self.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE institution_id = ?",
                (institution_id,),
            ).fetchone()
            accounts_count = int(row[0]) if row else 0
            affected_groups = [
                str(r["dedup_group"])
                for r in conn.execute(
                    """
                    SELECT DISTINCT dedup_group FROM accounts
                    WHERE institution_id = ?
                      AND dedup_group IS NOT NULL
                      AND is_dedup_primary = 1
                      AND active = 1
                    """,
                    (institution_id,),
                ).fetchall()
            ]
            cur = conn.execute("DELETE FROM institutions WHERE id = ?", (institution_id,))
            deleted = cur.rowcount > 0
            if deleted:
                self.ensure_dedup_group_primaries(conn, affected_groups)
            return deleted, accounts_count if deleted else 0

    def count_accounts_by_institution(self) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT institution_id, COUNT(*) AS cnt FROM accounts GROUP BY institution_id"
            ).fetchall()
        return {str(r["institution_id"]): int(r["cnt"]) for r in rows}

    def set_institution_enabled(self, institution_id: str, enabled: bool) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE institutions SET enabled = ? WHERE id = ?",
                (int(bool(enabled)), institution_id),
            )
            return cur.rowcount > 0

    def update_institution_sync_state(
        self,
        institution_id: str,
        *,
        status: str,
        synced_at: str | None = None,
        error: str | None = None,
        consent_expires_at: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        sql = """
            UPDATE institutions
            SET last_sync_status = ?,
                last_synced_at = COALESCE(?, last_synced_at),
                last_sync_error = ?,
                consent_expires_at = COALESCE(?, consent_expires_at)
            WHERE id = ?
        """
        params = (status, synced_at, error, consent_expires_at, institution_id)
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as local_conn:
            local_conn.execute(sql, params)

    def list_institutions(
        self,
        country_group: str | None = None,
        enabled_only: bool = False,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if country_group:
            clauses.append("UPPER(country_group) = UPPER(?)")
            params.append(country_group)
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM institutions {where} ORDER BY country_group, name"  # noqa: S608
        if conn is not None:
            rows = conn.execute(sql, params).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql, params).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["config"] = json.loads(item.get("config_json") or "{}")
            item["enabled"] = bool(item["enabled"])
            item["require_vpn_match"] = bool(item["require_vpn_match"])
            result.append(item)
        return result

    def is_institution_fresh(self, institution: dict[str, Any], now: datetime | None = None) -> bool:
        """Return True if institution was successfully synced within its cadence window."""
        last_dt = parse_iso_utc(institution.get("last_synced_at"))
        if last_dt is None:
            return False
        if institution.get("last_sync_status") not in {"ok", "skipped_fresh"}:
            return False
        ref = now or datetime.now(timezone.utc)
        cadence_hours = int(institution.get("sync_cadence_hours") or 24)
        return (ref - last_dt) < timedelta(hours=cadence_hours)

    # ── Accounts ──────────────────────────────────────────────────────────

    @staticmethod
    def _normalize_account_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["is_dedup_primary"] = bool(item["is_dedup_primary"])
        item["include_in_net_worth"] = bool(item["include_in_net_worth"])
        item["active"] = bool(item["active"])
        item["account_type_locked"] = bool(item.get("account_type_locked", 0))
        item["institution_locked"] = bool(item.get("institution_locked", 0))
        return item

    def upsert_account(self, data: dict[str, Any], *, conn: sqlite3.Connection | None = None) -> None:
        has_dedup_group = "dedup_group" in data
        has_dedup_primary = "is_dedup_primary" in data
        has_include_in_net_worth = "include_in_net_worth" in data
        raw_acct_type = data["account_type"]
        acct_type_str = (
            None
            if raw_acct_type is None
            else (raw_acct_type.value if isinstance(raw_acct_type, AccountType) else str(raw_acct_type))
        )
        raw_tax_bucket = data.get("tax_bucket") or TaxBucket.TAXABLE.value
        tax_bucket_str = raw_tax_bucket.value if isinstance(raw_tax_bucket, TaxBucket) else str(raw_tax_bucket)
        raw_origin = data.get("origin_institution_id")
        origin_inst_id = (
            raw_origin.strip() if isinstance(raw_origin, str) and raw_origin.strip() else None
        ) or data["institution_id"]
        inst_locked_int = int(bool(data.get("institution_locked", False)))
        params = (
            data["id"],
            data["institution_id"],
            origin_inst_id,
            data.get("external_id"),
            data["name"],
            acct_type_str,
            tax_bucket_str,
            inst_locked_int,
            data.get("currency", "USD"),
            float(data.get("balance_local", 0.0)),
            data.get("balance_as_of"),
            data.get("dedup_group"),
            int(bool(data.get("is_dedup_primary", True))),
            int(bool(data.get("include_in_net_worth", True))),
            int(bool(data.get("active", True))),
            int(has_dedup_group),
            int(has_dedup_primary),
            int(has_include_in_net_worth),
        )
        sql = """
            INSERT INTO accounts (
                id, institution_id, origin_institution_id, external_id, name, account_type, tax_bucket,
                institution_locked, currency, balance_local, balance_as_of, dedup_group,
                is_dedup_primary, include_in_net_worth, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                institution_id = CASE
                    WHEN accounts.institution_locked = 1 THEN accounts.institution_id
                    ELSE excluded.institution_id
                END,
                origin_institution_id = CASE
                    WHEN NULLIF(TRIM(accounts.origin_institution_id), '') IS NOT NULL
                        THEN NULLIF(TRIM(accounts.origin_institution_id), '')
                    WHEN accounts.institution_locked = 1
                        AND COALESCE(NULLIF(TRIM(excluded.origin_institution_id), ''), excluded.institution_id) = accounts.institution_id
                        THEN NULL
                    ELSE COALESCE(
                        NULLIF(TRIM(excluded.origin_institution_id), ''),
                        excluded.institution_id
                    )
                END,
                external_id = COALESCE(excluded.external_id, accounts.external_id),
                name = excluded.name,
                account_type = CASE
                    WHEN accounts.account_type_locked = 1 THEN accounts.account_type
                    ELSE excluded.account_type
                END,
                tax_bucket = CASE
                    WHEN accounts.account_type_locked = 1 THEN accounts.tax_bucket
                    ELSE excluded.tax_bucket
                END,
                currency = excluded.currency,
                balance_local = excluded.balance_local,
                balance_as_of = excluded.balance_as_of,
                dedup_group = CASE WHEN ? = 1 THEN excluded.dedup_group ELSE accounts.dedup_group END,
                is_dedup_primary = CASE WHEN ? = 1 THEN excluded.is_dedup_primary ELSE accounts.is_dedup_primary END,
                include_in_net_worth = CASE WHEN ? = 1 THEN excluded.include_in_net_worth ELSE accounts.include_in_net_worth END,
                active = excluded.active
        """
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as c:
            c.execute(sql, params)

    def get_account(
        self,
        account_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        sql = "SELECT * FROM accounts WHERE id = ?"
        if conn is not None:
            row = conn.execute(sql, (account_id,)).fetchone()
        else:
            with self.connect() as c:
                row = c.execute(sql, (account_id,)).fetchone()
        return self._normalize_account_row(row) if row else None

    def update_account_metadata(
        self,
        account_id: str,
        *,
        display_name: str | None = None,
        account_type: AccountType | str | None = None,
        tax_bucket: TaxBucket | str | None = None,
        institution_id: str | None = None,
        include_in_net_worth: bool | None = None,
        reset_overrides: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Atomically update sync-safe account overrides (nickname, classification, institution, inclusion)."""
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("account_id must be a non-empty string.")
        clean_id = account_id.strip()

        if not isinstance(reset_overrides, bool):
            raise ValueError("reset_overrides must be a boolean.")
        if include_in_net_worth is not None and not isinstance(include_in_net_worth, bool):
            raise ValueError("include_in_net_worth must be a boolean.")

        parsed_display_name: str | None = None
        has_display_name = display_name is not None
        if has_display_name:
            if not isinstance(display_name, str):
                raise ValueError("display_name must be a string or null.")
            if _CONTROL_CHAR_RE.search(display_name):
                raise ValueError("display_name cannot contain control characters.")
            trimmed = display_name.strip()
            if len(trimmed) > 80:
                raise ValueError("display_name must be <= 80 characters.")
            parsed_display_name = trimmed if trimmed else None

        parsed_type: AccountType | None = None
        if account_type is not None:
            parsed_type = parse_account_type(account_type, strict=True)

        parsed_bucket: TaxBucket | None = None
        if tax_bucket is not None:
            parsed_bucket = parse_tax_bucket(tax_bucket, strict=True)

        clean_inst_id: str | None = None
        if institution_id is not None:
            if not isinstance(institution_id, str) or not institution_id.strip():
                raise ValueError("institution_id must be a non-empty string.")
            clean_inst_id = institution_id.strip()
            if clean_inst_id == "market_data_global":
                raise ValueError("Accounts cannot be assigned to built-in 'market_data_global'.")

        def _exec(c: sqlite3.Connection) -> dict[str, Any]:
            existing = self.get_account(clean_id, conn=c)
            if existing is None:
                raise ValueError(f"Account '{clean_id}' not found.")

            if clean_inst_id is not None:
                target_inst = self.get_institution(clean_inst_id, conn=c)
                if target_inst is None:
                    raise ValueError(f"Institution '{clean_inst_id}' not found.")
                if target_inst.get("connector_type") == "market_data":
                    raise ValueError(
                        f"Accounts cannot be assigned to market_data institution '{clean_inst_id}'."
                    )

            next_display_name = existing.get("display_name")
            next_account_type = str(existing["account_type"])
            next_tax_bucket = str(existing["tax_bucket"])
            cur_inst = str(existing["institution_id"])
            next_institution_id = cur_inst
            raw_origin = existing.get("origin_institution_id")
            next_origin_institution_id = (
                raw_origin.strip() if isinstance(raw_origin, str) and raw_origin.strip() else None
            )
            next_include_nw = bool(existing["include_in_net_worth"])
            next_type_locked = bool(existing["account_type_locked"])
            next_inst_locked = bool(existing["institution_locked"])

            recreate_statement_imports = False
            if reset_overrides:
                next_display_name = None
                next_type_locked = False
                if next_origin_institution_id and next_origin_institution_id != cur_inst:
                    origin_row = self.get_institution(next_origin_institution_id, conn=c)
                    if origin_row is not None and origin_row.get("connector_type") != "market_data":
                        next_institution_id = next_origin_institution_id
                        next_inst_locked = False
                    elif next_origin_institution_id == "statement_imports":
                        recreate_statement_imports = True
                        next_institution_id = "statement_imports"
                        next_inst_locked = False
                    else:
                        next_institution_id = cur_inst
                        next_inst_locked = True
                elif next_origin_institution_id is None and existing["institution_locked"]:
                    next_inst_locked = True
                else:
                    next_inst_locked = False

            if has_display_name:
                next_display_name = parsed_display_name

            if parsed_type is not None:
                type_changed = parsed_type.value != next_account_type
                next_account_type = parsed_type.value
                if parsed_bucket is not None:
                    next_tax_bucket = parsed_bucket.value
                elif type_changed:
                    next_tax_bucket = DEFAULT_TAX_BUCKET_BY_TYPE[parsed_type].value
                if type_changed or next_tax_bucket != str(existing["tax_bucket"]):
                    next_type_locked = True
            elif parsed_bucket is not None:
                if parsed_bucket.value != next_tax_bucket:
                    next_tax_bucket = parsed_bucket.value
                    next_type_locked = True

            if clean_inst_id is not None:
                if clean_inst_id != next_institution_id:
                    if next_origin_institution_id is None and not existing["institution_locked"]:
                        next_origin_institution_id = next_institution_id
                    next_institution_id = clean_inst_id
                    next_inst_locked = True

            if recreate_statement_imports and next_institution_id == "statement_imports":
                self.upsert_institution(
                    {
                        "id": "statement_imports",
                        "name": "Statement Imports (Drive / Local)",
                        "connector_type": "gdrive_folder",
                        "country_group": "GLOBAL",
                        "require_vpn_match": False,
                    },
                    conn=c,
                )

            if include_in_net_worth is not None:
                next_include_nw = include_in_net_worth

            c.execute(
                """
                UPDATE accounts
                SET display_name = ?,
                    account_type = ?,
                    tax_bucket = ?,
                    account_type_locked = ?,
                    institution_id = ?,
                    origin_institution_id = ?,
                    institution_locked = ?,
                    include_in_net_worth = ?
                WHERE id = ?
                """,
                (
                    next_display_name,
                    next_account_type,
                    next_tax_bucket,
                    int(next_type_locked),
                    next_institution_id,
                    next_origin_institution_id,
                    int(next_inst_locked),
                    int(next_include_nw),
                    clean_id,
                ),
            )
            updated = self.get_account(clean_id, conn=c)
            if updated is None:
                raise RuntimeError(f"Updated account '{clean_id}' vanished mid-transaction.")
            return updated

        if conn is not None:
            return _exec(conn)
        with self.immediate_transaction() as tx_conn:
            return _exec(tx_conn)

    def list_accounts(self, active_only: bool = True, *, conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        where = "WHERE active = 1" if active_only else ""
        sql = f"SELECT * FROM accounts {where} ORDER BY institution_id, name"  # noqa: S608
        if conn is not None:
            rows = conn.execute(sql).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql).fetchall()
        return [self._normalize_account_row(r) for r in rows]

    # ── Holdings & Tax Lots ───────────────────────────────────────────────

    def upsert_holding(
        self,
        data: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
        respect_ticker_overrides: bool = True,
    ) -> None:
        from ..connectors.asset_classification import extract_explicit_source_category  # noqa: PLC0415
        from ..connectors.market_data import normalize_ticker_for_yahoo  # noqa: PLC0415

        sql = """
            INSERT INTO holdings (
                account_id, as_of_date, ticker, normalized_ticker, name,
                asset_category, raw_asset_class, source_category, currency, quantity,
                cost_basis_local, market_price_local, market_value_local,
                market_value_usd, market_value_eur, expense_ratio_bps,
                dividend_yield_pct, geography, sector, source, source_document_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, as_of_date, normalized_ticker) DO UPDATE SET
                ticker = excluded.ticker,
                name = COALESCE(excluded.name, holdings.name),
                asset_category = excluded.asset_category,
                raw_asset_class = COALESCE(excluded.raw_asset_class, holdings.raw_asset_class),
                source_category = COALESCE(excluded.source_category, holdings.source_category),
                currency = excluded.currency,
                quantity = excluded.quantity,
                cost_basis_local = excluded.cost_basis_local,
                market_price_local = excluded.market_price_local,
                market_value_local = excluded.market_value_local,
                market_value_usd = excluded.market_value_usd,
                market_value_eur = excluded.market_value_eur,
                expense_ratio_bps = COALESCE(excluded.expense_ratio_bps, holdings.expense_ratio_bps),
                dividend_yield_pct = COALESCE(excluded.dividend_yield_pct, holdings.dividend_yield_pct),
                geography = COALESCE(excluded.geography, holdings.geography),
                sector = COALESCE(excluded.sector, holdings.sector),
                source = excluded.source,
                source_document_id = COALESCE(excluded.source_document_id, holdings.source_document_id)
        """

        def _exec(c: sqlite3.Connection) -> None:
            resolved_category = data.get("asset_category") or "Uncategorized"
            raw_cls_in = data.get("raw_asset_class")
            norm_raw_asset_class: str | None = None
            if isinstance(raw_cls_in, str) and not _CONTROL_CHAR_RE.search(raw_cls_in):
                cleaned_raw = re.sub(r"\s+", " ", raw_cls_in).strip().upper()
                if cleaned_raw:
                    norm_raw_asset_class = cleaned_raw[:64]
            raw_src_in = data.get("source_category")
            norm_source_category = (
                extract_explicit_source_category(raw_src_in)
                if isinstance(raw_src_in, str)
                else None
            )
            if respect_ticker_overrides:
                raw_norm = str(data.get("normalized_ticker") or data.get("ticker") or "").strip()
                if raw_norm:
                    canon = normalize_ticker_for_yahoo(raw_norm)
                    override_row = c.execute(
                        "SELECT category FROM ticker_categories WHERE normalized_ticker = ?",
                        (canon,),
                    ).fetchone()
                    if override_row is not None:
                        resolved_category = str(override_row["category"])
            params = (
                data["account_id"],
                data["as_of_date"],
                data["ticker"],
                data["normalized_ticker"],
                data.get("name"),
                resolved_category,
                norm_raw_asset_class,
                norm_source_category,
                data.get("currency", "USD"),
                float(data["quantity"]),
                float(data.get("cost_basis_local", 0.0)),
                float(data.get("market_price_local", 0.0)),
                float(data.get("market_value_local", 0.0)),
                float(data.get("market_value_usd", 0.0)),
                float(data.get("market_value_eur", 0.0)),
                data.get("expense_ratio_bps"),
                data.get("dividend_yield_pct"),
                data.get("geography"),
                data.get("sector"),
                data.get("source", "manual"),
                data.get("source_document_id"),
            )
            c.execute(sql, params)

        if conn is not None:
            _exec(conn)
            return
        with self.connect() as c:
            _exec(c)

    # ── Sync-Safe Ticker Category Overrides ───────────────────────────────

    @staticmethod
    def _normalize_override_ticker(raw_ticker: Any) -> str:
        from ..connectors.market_data import normalize_ticker_for_yahoo  # noqa: PLC0415

        if not isinstance(raw_ticker, str):
            raise ValueError("ticker must be a non-empty string.")
        if _CONTROL_CHAR_RE.search(raw_ticker):
            raise ValueError("ticker cannot contain control characters.")
        trimmed = raw_ticker.strip()
        if not trimmed:
            raise ValueError("ticker must be a non-empty string.")
        canon = normalize_ticker_for_yahoo(trimmed)
        if not canon or len(canon) > MAX_TICKER_LEN:
            raise ValueError(f"ticker must be a non-empty symbol <= {MAX_TICKER_LEN} characters.")
        return canon

    @staticmethod
    def _normalize_override_source(source: Any) -> str:
        if not isinstance(source, str):
            raise ValueError("source must be a string.")
        if _CONTROL_CHAR_RE.search(source):
            raise ValueError("source cannot contain control characters.")
        cleaned = source.strip()
        if not cleaned or len(cleaned) > MAX_TICKER_SOURCE_LEN:
            raise ValueError(f"source must be 1..{MAX_TICKER_SOURCE_LEN} characters.")
        return cleaned

    @staticmethod
    def _list_active_latest_holding_rows(
        c: sqlite3.Connection,
        *,
        account_id: str | None = None,
    ) -> list[sqlite3.Row]:
        acct_clause = "AND h.account_id = ?" if account_id is not None else ""
        params: tuple[Any, ...] = (account_id,) if account_id is not None else ()
        return c.execute(
            f"""
            SELECT h.id, h.account_id, h.as_of_date, h.ticker, h.normalized_ticker,
                   h.name, h.asset_category, h.raw_asset_class, h.source_category, h.currency
            FROM holdings h
            JOIN accounts a ON a.id = h.account_id
            JOIN (
                SELECT account_id, MAX(as_of_date) AS max_date
                FROM holdings
                GROUP BY account_id
            ) latest
              ON latest.account_id = h.account_id
             AND latest.max_date = h.as_of_date
            WHERE a.active = 1
              AND ABS(h.quantity) > 1e-9
              {acct_clause}
            ORDER BY h.account_id ASC, h.normalized_ticker ASC
            """,  # noqa: S608
            params,
        ).fetchall()

    def list_ticker_categories(
        self,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT normalized_ticker, category, source, updated_at
            FROM ticker_categories
            ORDER BY normalized_ticker ASC
        """
        if conn is not None:
            rows = conn.execute(sql).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def get_ticker_category_map(
        self,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, str]:
        sql = "SELECT normalized_ticker, category FROM ticker_categories"
        if conn is not None:
            rows = conn.execute(sql).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql).fetchall()
        return {str(r["normalized_ticker"]): str(r["category"]) for r in rows}

    def set_ticker_category(
        self,
        ticker: str,
        category: str,
        *,
        source: str = "user",
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Atomically persist a sync-safe ticker category override and apply it to matching latest holdings."""
        from ..connectors.asset_classification import validate_investment_category_label  # noqa: PLC0415
        from ..connectors.market_data import normalize_ticker_for_yahoo  # noqa: PLC0415

        canon = self._normalize_override_ticker(ticker)
        clean_source = self._normalize_override_source(source)

        def _exec(c: sqlite3.Connection) -> dict[str, Any]:
            known = self.list_available_investment_categories(conn=c)
            clean_cat = validate_investment_category_label(
                category,
                allow_uncategorized=False,
                known_categories=known,
            )
            now = utc_now_iso()
            c.execute(
                """
                INSERT INTO ticker_categories (normalized_ticker, category, source, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(normalized_ticker) DO UPDATE SET
                    category = excluded.category,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (canon, clean_cat, clean_source, now),
            )
            # Count every matching active latest holding bound to this sync-locked override.
            holdings_updated = 0
            for h in self._list_active_latest_holding_rows(c):
                h_canon = normalize_ticker_for_yahoo(str(h["normalized_ticker"] or h["ticker"]))
                if h_canon == canon:
                    c.execute(
                        "UPDATE holdings SET asset_category = ? WHERE id = ?",
                        (clean_cat, h["id"]),
                    )
                    holdings_updated += 1
            return {
                "normalized_ticker": canon,
                "category": clean_cat,
                "source": clean_source,
                "holdings_updated": holdings_updated,
            }

        if conn is not None:
            return _exec(conn)
        with self.immediate_transaction() as tx_conn:
            return _exec(tx_conn)

    @staticmethod
    def _preserved_raw_asset_class(
        current_category: str,
        canon_ticker: str,
        ticker_asset_categories: dict[str, str],
    ) -> str | None:
        """Map stored non-equity holding categories to `raw_asset_class` for unlocked re-inference.

        Only applies when `canon_ticker` is NOT in `TICKER_ASSET_CATEGORIES` so mislabeled known
        ETFs/funds still reclassify cleanly, while unlisted MMFs, individual bond CUSIPs,
        options, and crypto holdings retain their asset class across Auto-Categorize.
        """
        if canon_ticker in ticker_asset_categories:
            return None
        curr_cf = current_category.casefold()
        if curr_cf == "options":
            return "OPT"
        if curr_cf == "crypto":
            return "CRYPTO"
        if curr_cf == "cash":
            return "CASH"
        if curr_cf == "us fixed income":
            return "FIXED_INCOME"
        return None

    def delete_ticker_category(
        self,
        ticker: str,
        *,
        reclassify: bool = True,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Delete a ticker category override and optionally reclassify matching latest holdings.

        Restores stored `source_category` and `raw_asset_class` metadata cleanly without feeding a
        deleted override's own category back into `infer_asset_category`.
        `holdings_updated` counts matching holdings whose stored `asset_category` changed.
        """
        from ..connectors.asset_classification import (  # noqa: PLC0415
            TICKER_ASSET_CATEGORIES,
            extract_explicit_source_category,
            infer_asset_category,
        )
        from ..connectors.market_data import normalize_ticker_for_yahoo  # noqa: PLC0415

        if not isinstance(reclassify, bool):
            raise ValueError("reclassify must be a boolean.")
        canon = self._normalize_override_ticker(ticker)

        def _exec(c: sqlite3.Connection) -> dict[str, Any]:
            cur = c.execute(
                "DELETE FROM ticker_categories WHERE normalized_ticker = ?",
                (canon,),
            )
            deleted = cur.rowcount > 0
            holdings_updated = 0
            new_category: str | None = None
            if reclassify:
                matched_any = False
                for h in self._list_active_latest_holding_rows(c):
                    h_canon = normalize_ticker_for_yahoo(str(h["normalized_ticker"] or h["ticker"]))
                    if h_canon != canon:
                        continue
                    matched_any = True
                    curr = str(h["asset_category"] or "Uncategorized").strip()
                    stored_source = extract_explicit_source_category(h["source_category"])
                    stored_raw = str(h["raw_asset_class"] or "").strip().upper() or None
                    if deleted:
                        effective_raw = stored_raw
                    else:
                        effective_raw = stored_raw or self._preserved_raw_asset_class(
                            curr, h_canon, TICKER_ASSET_CATEGORIES
                        )
                    inferred = infer_asset_category(
                        str(h["ticker"] or h["normalized_ticker"]),
                        raw_asset_class=effective_raw,
                        description=h["name"],
                        currency=str(h["currency"] or "USD"),
                        existing_category=stored_source,
                    )
                    if new_category is None:
                        new_category = inferred
                    if curr != inferred:
                        c.execute(
                            "UPDATE holdings SET asset_category = ? WHERE id = ?",
                            (inferred, h["id"]),
                        )
                        holdings_updated += 1
                if not matched_any and deleted:
                    new_category = infer_asset_category(canon)
            return {
                "normalized_ticker": canon,
                "deleted": deleted,
                "new_category": new_category,
                "holdings_updated": holdings_updated,
            }

        if conn is not None:
            return _exec(conn)
        with self.immediate_transaction() as tx_conn:
            return _exec(tx_conn)

    def bulk_upsert_ticker_categories(
        self,
        mappings: list[dict[str, str]],
        *,
        source: str = "user",
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Atomically validate, upsert (up to 1,000), and apply ticker category overrides."""
        from ..connectors.asset_classification import validate_investment_category_label  # noqa: PLC0415
        from ..connectors.market_data import normalize_ticker_for_yahoo  # noqa: PLC0415

        if not isinstance(mappings, list):
            raise ValueError("mappings must be a list of {ticker, category} dicts.")
        if len(mappings) > MAX_BULK_TICKER_CATEGORIES:
            raise ValueError(
                f"Cannot import more than {MAX_BULK_TICKER_CATEGORIES} ticker category mappings at once."
            )
        clean_source = self._normalize_override_source(source)

        def _exec(c: sqlite3.Connection) -> dict[str, Any]:
            if not mappings:
                return {"imported_count": 0, "holdings_updated": 0, "mappings": []}
            batch_known = self.list_available_investment_categories(conn=c)
            batch_known_cf = {cat.casefold() for cat in batch_known}
            deduped: dict[str, str] = {}
            for idx, item in enumerate(mappings):
                if not isinstance(item, dict):
                    raise ValueError(f"Mapping at index {idx} must be an object.")
                raw_ticker = (
                    item.get("ticker")
                    if item.get("ticker") is not None
                    else item.get("normalized_ticker")
                )
                canon = self._normalize_override_ticker(raw_ticker)
                clean_cat = validate_investment_category_label(
                    item.get("category"),
                    allow_uncategorized=False,
                    known_categories=batch_known,
                )
                if clean_cat.casefold() not in batch_known_cf:
                    batch_known.append(clean_cat)
                    batch_known_cf.add(clean_cat.casefold())
                deduped[canon] = clean_cat

            now = utc_now_iso()
            for canon, clean_cat in deduped.items():
                c.execute(
                    """
                    INSERT INTO ticker_categories (normalized_ticker, category, source, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(normalized_ticker) DO UPDATE SET
                        category = excluded.category,
                        source = excluded.source,
                        updated_at = excluded.updated_at
                    """,
                    (canon, clean_cat, clean_source, now),
                )

            holdings_updated = 0
            for h in self._list_active_latest_holding_rows(c):
                h_canon = normalize_ticker_for_yahoo(str(h["normalized_ticker"] or h["ticker"]))
                if h_canon in deduped:
                    c.execute(
                        "UPDATE holdings SET asset_category = ? WHERE id = ?",
                        (deduped[h_canon], h["id"]),
                    )
                    holdings_updated += 1

            return {
                "imported_count": len(deduped),
                "holdings_updated": holdings_updated,
                "mappings": [
                    {"normalized_ticker": k, "category": v}
                    for k, v in deduped.items()
                ],
            }

        if conn is not None:
            return _exec(conn)
        with self.immediate_transaction() as tx_conn:
            return _exec(tx_conn)

    def reclassify_unlocked_holdings(
        self,
        *,
        account_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Apply `ticker_categories` overrides where present and re-infer unlocked latest holdings."""
        from ..connectors.asset_classification import (  # noqa: PLC0415
            STANDARD_INVESTMENT_CATEGORIES,
            TICKER_ASSET_CATEGORIES,
            extract_explicit_source_category,
            infer_asset_category,
        )
        from ..connectors.market_data import normalize_ticker_for_yahoo  # noqa: PLC0415

        standard_categories_cf = {cat.casefold() for cat in STANDARD_INVESTMENT_CATEGORIES}

        def _exec(c: sqlite3.Connection) -> dict[str, Any]:
            override_map = self.get_ticker_category_map(conn=c)
            rows = self._list_active_latest_holding_rows(c, account_id=account_id)
            updated_count = 0
            unchanged_count = 0
            locked_count = 0
            changes: list[dict[str, Any]] = []

            for h in rows:
                curr = str(h["asset_category"] or "Uncategorized").strip()
                canon = normalize_ticker_for_yahoo(str(h["normalized_ticker"] or h["ticker"]))
                if canon in override_map:
                    locked_count += 1
                    next_cat = override_map[canon]
                    is_locked = True
                else:
                    stored_source = extract_explicit_source_category(h["source_category"])
                    stored_raw = str(h["raw_asset_class"] or "").strip().upper() or None
                    if stored_source is not None:
                        next_cat = stored_source
                    elif (
                        h["source_category"] is None
                        and stored_raw is None
                        and extract_explicit_source_category(curr) is not None
                        and curr.casefold() not in standard_categories_cf
                    ):
                        next_cat = curr
                    else:
                        effective_raw = stored_raw or self._preserved_raw_asset_class(
                            curr, canon, TICKER_ASSET_CATEGORIES
                        )
                        next_cat = infer_asset_category(
                            str(h["ticker"] or h["normalized_ticker"]),
                            raw_asset_class=effective_raw,
                            description=h["name"],
                            currency=str(h["currency"] or "USD"),
                            existing_category=None,
                        )
                    is_locked = False

                if next_cat != curr:
                    c.execute(
                        "UPDATE holdings SET asset_category = ? WHERE id = ?",
                        (next_cat, h["id"]),
                    )
                    updated_count += 1
                    changes.append(
                        {
                            "account_id": str(h["account_id"]),
                            "ticker": str(h["ticker"]),
                            "normalized_ticker": canon,
                            "old_category": curr,
                            "new_category": next_cat,
                            "locked": is_locked,
                        }
                    )
                else:
                    unchanged_count += 1

            return {
                "updated_count": updated_count,
                "unchanged_count": unchanged_count,
                "locked_count": locked_count,
                "changes": changes,
            }

        if conn is not None:
            return _exec(conn)
        with self.immediate_transaction() as tx_conn:
            return _exec(tx_conn)

    def list_available_investment_categories(
        self,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[str]:
        """Return case-insensitively deduplicated union of targets, standards, overrides, and active holdings."""
        from ..connectors.asset_classification import STANDARD_INVESTMENT_CATEGORIES  # noqa: PLC0415

        def _exec(c: sqlite3.Connection) -> list[str]:
            ordered: list[str] = []
            seen: set[str] = set()

            def _add(raw_cat: Any) -> None:
                if not isinstance(raw_cat, str):
                    return
                cleaned = re.sub(r"\s+", " ", raw_cat).strip()
                if not cleaned:
                    return
                cf = cleaned.casefold()
                if cf == "uncategorized" or cf in seen:
                    return
                seen.add(cf)
                ordered.append(cleaned)

            for r in c.execute(
                "SELECT category FROM allocation_targets ORDER BY target_pct DESC, category ASC"
            ).fetchall():
                _add(r["category"])

            for std in STANDARD_INVESTMENT_CATEGORIES:
                _add(std)

            for r in c.execute(
                "SELECT DISTINCT category FROM ticker_categories ORDER BY category ASC"
            ).fetchall():
                _add(r["category"])

            for r in c.execute(
                """
                SELECT DISTINCT h.asset_category AS category
                FROM holdings h
                JOIN accounts a ON a.id = h.account_id
                JOIN (
                    SELECT account_id, MAX(as_of_date) AS max_date
                    FROM holdings
                    GROUP BY account_id
                ) latest
                  ON latest.account_id = h.account_id
                 AND latest.max_date = h.as_of_date
                WHERE a.active = 1
                  AND ABS(h.quantity) > 1e-9
                  AND h.asset_category IS NOT NULL
                  AND TRIM(h.asset_category) != ''
                ORDER BY h.asset_category ASC
                """
            ).fetchall():
                _add(r["category"])

            return ordered

        if conn is not None:
            return _exec(conn)
        with self.connect() as c:
            return _exec(c)

    def list_latest_holdings(
        self,
        primary_only: bool = True,
        *,
        include_inactive: bool = False,
    ) -> list[dict[str, Any]]:
        """Return the latest as_of_date holdings per account."""
        active_clause = "" if include_inactive else "AND a.active = 1"
        dedup_clause = "AND a.is_dedup_primary = 1 AND a.include_in_net_worth = 1" if primary_only else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT h.*, COALESCE(NULLIF(TRIM(a.display_name), ''), a.name) AS account_name,
                       a.tax_bucket, a.account_type, a.institution_id, a.dedup_group
                FROM holdings h
                JOIN accounts a ON a.id = h.account_id
                JOIN (
                    SELECT account_id, MAX(as_of_date) AS max_date
                    FROM holdings
                    GROUP BY account_id
                ) latest
                  ON latest.account_id = h.account_id
                 AND latest.max_date = h.as_of_date
                WHERE 1 = 1 {active_clause} {dedup_clause}
                  AND ABS(h.quantity) > 1e-9
                ORDER BY h.market_value_usd DESC
                """,  # noqa: S608
            ).fetchall()
        return [dict(r) for r in rows]

    def insert_tax_lot(self, data: dict[str, Any]) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tax_lots (
                    account_id, normalized_ticker, acquired_date, quantity,
                    cost_basis_local, currency, fx_rate_at_acquisition,
                    cost_basis_usd, is_open, disposed_date, proceeds_usd,
                    source, source_document_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["account_id"],
                    data["normalized_ticker"],
                    data["acquired_date"],
                    float(data["quantity"]),
                    float(data["cost_basis_local"]),
                    data.get("currency", "USD"),
                    data.get("fx_rate_at_acquisition"),
                    float(data["cost_basis_usd"]),
                    int(bool(data.get("is_open", True))),
                    data.get("disposed_date"),
                    data.get("proceeds_usd"),
                    data.get("source", "manual"),
                    data.get("source_document_id"),
                ),
            )
            if cur.lastrowid is None:
                raise sqlite3.OperationalError("INSERT into tax_lots did not return lastrowid.")
            return int(cur.lastrowid)

    def list_open_tax_lots(self, primary_only: bool = True) -> list[dict[str, Any]]:
        dedup_clause = "AND a.is_dedup_primary = 1 AND a.include_in_net_worth = 1" if primary_only else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT tl.*, COALESCE(NULLIF(TRIM(a.display_name), ''), a.name) AS account_name,
                       a.tax_bucket
                FROM tax_lots tl
                JOIN accounts a ON a.id = tl.account_id
                WHERE tl.is_open = 1 AND a.active = 1 {dedup_clause}
                ORDER BY tl.acquired_date ASC
                """  # noqa: S608
            ).fetchall()
        return [dict(r) for r in rows]

    # ── Transactions & Category Rules ─────────────────────────────────────

    def upsert_transaction(self, data: dict[str, Any], *, conn: sqlite3.Connection | None = None) -> None:
        params = (
            data["account_id"],
            data.get("external_tx_id"),
            data["booking_date"],
            float(data["amount_local"]),
            data.get("currency", "USD"),
            data.get("amount_usd"),
            data.get("amount_eur"),
            data.get("merchant"),
            data.get("description"),
            data.get("category", "Uncategorized"),
            int(bool(data.get("category_locked", False))),
            data.get("tx_type", "spend"),
            int(bool(data.get("is_internal_transfer", False))),
            data.get("transfer_pair_tx_id"),
            int(bool(data.get("is_recurring", False))),
            data.get("property_id"),
            data.get("source", "manual"),
            data.get("source_document_id"),
        )
        sql = """
            INSERT INTO transactions (
                account_id, external_tx_id, booking_date, amount_local, currency,
                amount_usd, amount_eur, merchant, description, category, category_locked,
                tx_type, is_internal_transfer, transfer_pair_tx_id, is_recurring,
                property_id, source, source_document_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, external_tx_id) DO UPDATE SET
                booking_date = excluded.booking_date,
                amount_local = excluded.amount_local,
                amount_usd = COALESCE(excluded.amount_usd, transactions.amount_usd),
                amount_eur = COALESCE(excluded.amount_eur, transactions.amount_eur),
                merchant = COALESCE(excluded.merchant, transactions.merchant),
                description = COALESCE(excluded.description, transactions.description),
                category = CASE
                    WHEN transactions.category_locked = 1 THEN transactions.category
                    WHEN TRIM(transactions.category) = '' OR LOWER(TRIM(transactions.category)) = 'uncategorized' THEN excluded.category
                    ELSE transactions.category
                END,
                tx_type = CASE
                    WHEN transactions.category_locked = 1
                         AND transactions.tx_type != 'pending'
                         AND excluded.tx_type NOT IN ('buy', 'sell', 'dividend', 'interest')
                    THEN transactions.tx_type
                    ELSE excluded.tx_type
                END,
                source_document_id = COALESCE(excluded.source_document_id, transactions.source_document_id)
        """
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as c:
            c.execute(sql, params)

    def list_transactions(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        account_ids: list[str] | None = None,
        tx_types: list[str] | None = None,
        exclude_internal: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if start_date:
            clauses.append("booking_date >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("booking_date <= ?")
            params.append(end_date)
        if account_ids:
            placeholders = ",".join("?" for _ in account_ids)
            clauses.append(f"account_id IN ({placeholders})")
            params.extend(account_ids)
        if tx_types:
            placeholders = ",".join("?" for _ in tx_types)
            clauses.append(f"tx_type IN ({placeholders})")
            params.extend(tx_types)
        if exclude_internal:
            clauses.append("is_internal_transfer = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM transactions {where} ORDER BY booking_date ASC, id ASC",  # noqa: S608
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def get_category_rule(
        self,
        rule_id: int,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        sql = "SELECT * FROM category_rules WHERE id = ?"
        if conn is not None:
            row = conn.execute(sql, (rule_id,)).fetchone()
        else:
            with self.connect() as c:
                row = c.execute(sql, (rule_id,)).fetchone()
        return dict(row) if row else None

    def list_category_rules(
        self,
        *,
        enabled_only: bool = True,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        where = "WHERE enabled = 1" if enabled_only else ""
        sql = f"SELECT id, pattern, category, tx_type, property_id, priority, enabled FROM category_rules {where} ORDER BY priority ASC, id ASC"  # noqa: S608
        if conn is not None:
            rows = conn.execute(sql).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def save_category_rule(
        self,
        pattern: str,
        category: str,
        *,
        tx_type: str | None = None,
        priority: int | None = None,
        rule_id: int | None = None,
        enabled: bool = True,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        """Insert or update a category rule case-insensitively, returning `(rule_id, previous_rule_snapshot)`."""

        def _exec(c: sqlite3.Connection) -> tuple[int, dict[str, Any] | None]:
            all_rules = [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM category_rules ORDER BY priority ASC, id ASC"
                ).fetchall()
            ]
            pat_cf = pattern.casefold()

            if rule_id is not None:
                existing = next((r for r in all_rules if int(r["id"]) == rule_id), None)
                if existing is None:
                    raise ValueError(f"Category rule {rule_id} not found.")
                existing_cf = str(existing["pattern"]).casefold()
                conflicts = [
                    r
                    for r in all_rules
                    if int(r["id"]) != rule_id and str(r["pattern"]).casefold() == pat_cf
                ]
                if conflicts and pat_cf != existing_cf:
                    raise ValueError(f"A category rule with pattern '{pattern}' already exists.")
                eff_priority = int(existing["priority"]) if priority is None else int(priority)
                eff_property_id = (
                    existing.get("property_id")
                    if tx_type in {"property_expense", "rent"}
                    else None
                )
                c.execute(
                    """
                    UPDATE category_rules
                    SET pattern = ?, category = ?, tx_type = ?, property_id = ?, priority = ?, enabled = ?
                    WHERE id = ?
                    """,
                    (pattern, category, tx_type, eff_property_id, eff_priority, int(bool(enabled)), rule_id),
                )
                return int(rule_id), dict(existing)

            matches = [r for r in all_rules if str(r["pattern"]).casefold() == pat_cf]
            if matches:
                # Prefer an already-enabled rule over a disabled legacy duplicate so prior state is tracked accurately
                matches.sort(
                    key=lambda r: (
                        0 if int(r.get("enabled") or 0) else 1,
                        int(r.get("priority") or 100),
                        int(r["id"]),
                    )
                )
                primary_match = matches[0]
                eff_priority = int(primary_match["priority"]) if priority is None else int(priority)
                eff_property_id = (
                    primary_match.get("property_id")
                    if tx_type in {"property_expense", "rent"}
                    else None
                )
                c.execute(
                    """
                    UPDATE category_rules
                    SET pattern = ?, category = ?, tx_type = ?, property_id = ?, priority = ?, enabled = ?
                    WHERE id = ?
                    """,
                    (pattern, category, tx_type, eff_property_id, eff_priority, int(bool(enabled)), primary_match["id"]),
                )
                replaced_dups: list[dict[str, Any]] = []
                for dup in matches[1:]:
                    c.execute("DELETE FROM category_rules WHERE id = ?", (dup["id"],))
                    replaced_dups.append(dict(dup))
                prev_snapshot = dict(primary_match)
                if replaced_dups:
                    prev_snapshot["_replaced_duplicates"] = replaced_dups
                return int(primary_match["id"]), prev_snapshot

            eff_priority = 100 if priority is None else int(priority)
            cur = c.execute(
                """
                INSERT INTO category_rules(pattern, category, tx_type, priority, enabled)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pattern, category, tx_type, eff_priority, int(bool(enabled))),
            )
            if cur.lastrowid is None:
                raise sqlite3.OperationalError("INSERT into category_rules did not return lastrowid.")
            return int(cur.lastrowid), None

        if conn is not None:
            return _exec(conn)
        with self.connect() as c:
            return _exec(c)

    def upsert_category_rule(
        self,
        pattern: str,
        category: str,
        tx_type: str | None = None,
        priority: int | None = None,
    ) -> int:
        saved_id, _ = self.save_category_rule(
            pattern=pattern,
            category=category,
            tx_type=tx_type,
            priority=priority,
            enabled=True,
        )
        return saved_id

    def delete_category_rule(
        self,
        rule_id: int,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        """Delete a category rule by ID, returning the deleted row snapshot or None if missing."""

        def _exec(c: sqlite3.Connection) -> dict[str, Any] | None:
            row = c.execute("SELECT * FROM category_rules WHERE id = ?", (rule_id,)).fetchone()
            if not row:
                return None
            c.execute("DELETE FROM category_rules WHERE id = ?", (rule_id,))
            return dict(row)

        if conn is not None:
            return _exec(conn)
        with self.connect() as c:
            return _exec(c)

    def categorize_transactions(
        self,
        transaction_ids: list[int],
        category: str,
        *,
        tx_type: str | None = None,
        lock: bool = True,
        banking_account_types: set[str] | frozenset[str],
        protected_tx_types: set[str] | frozenset[str],
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Atomically update category (and optional non-pending tx_type) on banking transactions."""
        unique_ids: list[int] = []
        seen: set[int] = set()
        for tid in transaction_ids:
            if tid not in seen:
                seen.add(tid)
                unique_ids.append(tid)
        if not unique_ids:
            raise ValueError("transaction_ids must contain at least one transaction ID.")
        if category.strip().lower() == "uncategorized" and lock:
            raise ValueError(
                "Cannot lock 'Uncategorized'; pass lock=False to unlock for automatic rules, or pick a category such as 'Other'."
            )

        placeholders = ",".join("?" for _ in unique_ids)

        def _exec(c: sqlite3.Connection) -> dict[str, Any]:
            rows = c.execute(
                f"""
                SELECT t.id, t.tx_type, t.is_internal_transfer, t.amount_local, t.property_id,
                       a.account_type
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                WHERE t.id IN ({placeholders})
                """,  # noqa: S608
                unique_ids,
            ).fetchall()
            by_id = {int(r["id"]): dict(r) for r in rows}
            missing = [tid for tid in unique_ids if tid not in by_id]
            if missing:
                raise ValueError(f"Transaction(s) not found: {missing[:10]}")

            for tid in unique_ids:
                row = by_id[tid]
                acc_type = str(row.get("account_type") or "").lower()
                cur_type = str(row.get("tx_type") or "spend").strip().lower()
                if acc_type not in banking_account_types or cur_type in protected_tx_types:
                    raise ValueError(
                        f"Transaction {tid} belongs to a protected brokerage/investment record and cannot be categorized here."
                    )

            skipped_pending = 0
            skipped_internal = 0
            lock_int = int(bool(lock))
            is_unlock_uncat = (not lock) and category.strip().lower() == "uncategorized"
            for tid in unique_ids:
                row = by_id[tid]
                cur_type = str(row.get("tx_type") or "spend").strip().lower()
                is_paired_internal = bool(row.get("is_internal_transfer"))
                amt_local = float(row.get("amount_local") or 0.0)
                cur_prop = row.get("property_id")

                next_type = cur_type
                if tx_type is not None:
                    if cur_type == "pending":
                        skipped_pending += 1
                    elif is_paired_internal:
                        skipped_internal += 1
                    else:
                        next_type = tx_type
                elif is_unlock_uncat and cur_type != "pending" and not is_paired_internal:
                    # Unlocking a non-spend/income row (e.g. manual transfer/property_expense) restores baseline cashflow type
                    # while preserving existing 'spend' (including positive credit-card refunds) and 'income' rows.
                    if cur_type not in {"spend", "income"}:
                        next_type = "income" if amt_local > 0.0 else "spend"

                next_prop = cur_prop
                if is_unlock_uncat or next_type not in {"property_expense", "rent"}:
                    next_prop = None

                clear_recurring = is_unlock_uncat or next_type != "spend"
                if clear_recurring:
                    c.execute(
                        """
                        UPDATE transactions
                        SET category = ?, category_locked = ?, tx_type = ?, property_id = ?, is_recurring = 0
                        WHERE id = ?
                        """,
                        (category, lock_int, next_type, next_prop, tid),
                    )
                else:
                    c.execute(
                        """
                        UPDATE transactions
                        SET category = ?, category_locked = ?, tx_type = ?, property_id = ?
                        WHERE id = ?
                        """,
                        (category, lock_int, next_type, next_prop, tid),
                    )
            return {
                "updated_count": len(unique_ids),
                "skipped_pending_tx_type_count": skipped_pending,
                "skipped_internal_transfer_tx_type_count": skipped_internal,
            }

        if conn is not None:
            return _exec(conn)
        with self.connect() as c:
            return _exec(c)

    def list_distinct_transaction_categories(
        self,
        *,
        banking_account_types: set[str] | frozenset[str],
        account_ids: set[str] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[str]:
        """Return sorted distinct non-empty category names across primary banking transactions and enabled rules."""
        acc_placeholders = ",".join("?" for _ in banking_account_types)
        acc_params: list[Any] = sorted(banking_account_types)

        def _exec(c: sqlite3.Connection) -> list[str]:
            if account_ids is not None and not account_ids:
                tx_rows: list[Any] = []
            else:
                acct_clause = ""
                query_params = list(acc_params)
                if account_ids is not None:
                    sorted_ids = sorted(account_ids)
                    id_placeholders = ",".join("?" for _ in sorted_ids)
                    acct_clause = f"AND t.account_id IN ({id_placeholders})"
                    query_params.extend(sorted_ids)
                tx_rows = c.execute(
                    f"""
                    SELECT DISTINCT TRIM(t.category) AS cat
                    FROM transactions t
                    JOIN accounts a ON a.id = t.account_id
                    WHERE LOWER(a.account_type) IN ({acc_placeholders})
                      {acct_clause}
                      AND t.category IS NOT NULL
                      AND TRIM(t.category) != ''
                    """,  # noqa: S608
                    query_params,
                ).fetchall()
            rule_rows = c.execute(
                """
                SELECT DISTINCT TRIM(category) AS cat
                FROM category_rules
                WHERE enabled = 1
                  AND category IS NOT NULL
                  AND TRIM(category) != ''
                """
            ).fetchall()
            cats = {
                str(r["cat"])
                for r in (*tx_rows, *rule_rows)
                if str(r["cat"]).strip() and str(r["cat"]).strip().lower() != "uncategorized"
            }
            return sorted(cats, key=lambda s: s.lower())

        if conn is not None:
            return _exec(conn)
        with self.connect() as c:
            return _exec(c)

    # ── Properties, Mortgages & Cashflows ─────────────────────────────────

    def upsert_property(self, data: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO properties (
                    id, name, property_role, country, currency, estimated_value,
                    valuation_as_of, property_manager, monthly_rent_target,
                    annual_property_tax, annual_insurance, monthly_hoa, active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    property_role = excluded.property_role,
                    country = excluded.country,
                    currency = excluded.currency,
                    estimated_value = excluded.estimated_value,
                    valuation_as_of = excluded.valuation_as_of,
                    property_manager = excluded.property_manager,
                    monthly_rent_target = excluded.monthly_rent_target,
                    annual_property_tax = excluded.annual_property_tax,
                    annual_insurance = excluded.annual_insurance,
                    monthly_hoa = excluded.monthly_hoa,
                    active = excluded.active
                """,
                (
                    data["id"],
                    data["name"],
                    data["property_role"],
                    data["country"],
                    data.get("currency", "USD"),
                    float(data.get("estimated_value", 0.0)),
                    data.get("valuation_as_of"),
                    data.get("property_manager"),
                    float(data.get("monthly_rent_target", 0.0)),
                    float(data.get("annual_property_tax", 0.0)),
                    float(data.get("annual_insurance", 0.0)),
                    float(data.get("monthly_hoa", 0.0)),
                    int(bool(data.get("active", True))),
                ),
            )

    def upsert_mortgage(self, data: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO mortgages (
                    id, property_id, servicer, currency, principal_balance,
                    interest_rate_pct, monthly_pi, monthly_escrow,
                    maturity_date, balance_as_of, source_document_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    property_id = excluded.property_id,
                    servicer = excluded.servicer,
                    currency = excluded.currency,
                    principal_balance = excluded.principal_balance,
                    interest_rate_pct = excluded.interest_rate_pct,
                    monthly_pi = excluded.monthly_pi,
                    monthly_escrow = excluded.monthly_escrow,
                    maturity_date = excluded.maturity_date,
                    balance_as_of = excluded.balance_as_of,
                    source_document_id = COALESCE(excluded.source_document_id, mortgages.source_document_id)
                """,
                (
                    data["id"],
                    data["property_id"],
                    data.get("servicer"),
                    data.get("currency", "USD"),
                    float(data.get("principal_balance", 0.0)),
                    float(data.get("interest_rate_pct", 0.0)),
                    float(data.get("monthly_pi", 0.0)),
                    float(data.get("monthly_escrow", 0.0)),
                    data.get("maturity_date"),
                    data.get("balance_as_of"),
                    data.get("source_document_id"),
                ),
            )

    def upsert_property_cashflow(self, data: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO property_cashflows (
                    property_id, month, currency, gross_rent, vacancy_loss,
                    management_fee, repairs_maintenance, capex, taxes_insurance_hoa,
                    utilities_other, debt_service, owner_draw, beginning_reserve,
                    ending_reserve, checksum_verified, source, source_document_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(property_id, month, source) DO UPDATE SET
                    gross_rent = excluded.gross_rent,
                    vacancy_loss = excluded.vacancy_loss,
                    management_fee = excluded.management_fee,
                    repairs_maintenance = excluded.repairs_maintenance,
                    capex = excluded.capex,
                    taxes_insurance_hoa = excluded.taxes_insurance_hoa,
                    utilities_other = excluded.utilities_other,
                    debt_service = excluded.debt_service,
                    owner_draw = excluded.owner_draw,
                    beginning_reserve = excluded.beginning_reserve,
                    ending_reserve = excluded.ending_reserve,
                    checksum_verified = excluded.checksum_verified,
                    source_document_id = COALESCE(excluded.source_document_id, property_cashflows.source_document_id)
                """,
                (
                    data["property_id"],
                    data["month"],
                    data.get("currency", "USD"),
                    float(data.get("gross_rent", 0.0)),
                    float(data.get("vacancy_loss", 0.0)),
                    float(data.get("management_fee", 0.0)),
                    float(data.get("repairs_maintenance", 0.0)),
                    float(data.get("capex", 0.0)),
                    float(data.get("taxes_insurance_hoa", 0.0)),
                    float(data.get("utilities_other", 0.0)),
                    float(data.get("debt_service", 0.0)),
                    float(data.get("owner_draw", 0.0)),
                    data.get("beginning_reserve"),
                    data.get("ending_reserve"),
                    int(bool(data.get("checksum_verified", False))),
                    data.get("source", "manual"),
                    data.get("source_document_id"),
                ),
            )

    def list_properties_with_mortgages(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            props = [dict(r) for r in conn.execute("SELECT * FROM properties WHERE active = 1 ORDER BY property_role, name").fetchall()]
            mortgages = [dict(r) for r in conn.execute("SELECT * FROM mortgages").fetchall()]
        by_prop: dict[str, list[dict[str, Any]]] = {}
        for m in mortgages:
            by_prop.setdefault(m["property_id"], []).append(m)
        for p in props:
            p["mortgages"] = by_prop.get(p["id"], [])
        return props

    # ── Ingested Documents (Google Drive / Local / Browser Provenance) ────

    def find_existing_document(
        self,
        *,
        source_type: str,
        external_id: str | None,
        modified_time: str | None,
        file_hash_sha256: str,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        def _query(c: sqlite3.Connection) -> dict[str, Any] | None:
            row = c.execute(
                "SELECT * FROM ingested_documents WHERE file_hash_sha256 = ?",
                (file_hash_sha256,),
            ).fetchone()
            if row:
                return dict(row)
            if external_id and modified_time:
                row = c.execute(
                    """
                    SELECT * FROM ingested_documents
                    WHERE source_type = ? AND external_id = ? AND modified_time = ?
                    """,
                    (source_type, external_id, modified_time),
                ).fetchone()
                if row:
                    return dict(row)
            return None

        if conn is not None:
            return _query(conn)
        with self.connect() as c:
            return _query(c)

    def record_ingested_document(self, data: dict[str, Any], *, conn: sqlite3.Connection | None = None) -> int:
        summary_json = data.get("extracted_summary_json")
        if summary_json is not None and not isinstance(summary_json, str):
            summary_json = json.dumps(summary_json)
        params = (
            data["source_type"],
            data.get("external_id"),
            data.get("source_url"),
            data.get("folder_id"),
            data["filename"],
            data.get("mime_type"),
            data["file_hash_sha256"],
            data.get("modified_time"),
            data.get("parser_used"),
            data["status"],
            summary_json,
            data.get("raw_preview_text"),
            data.get("ingested_at") or utc_now_iso(),
        )
        sql = """
            INSERT INTO ingested_documents (
                source_type, external_id, source_url, folder_id, filename,
                mime_type, file_hash_sha256, modified_time, parser_used,
                status, extracted_summary_json, raw_preview_text, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        if conn is not None:
            cur = conn.execute(sql, params)
            if cur.lastrowid is None:
                raise sqlite3.OperationalError("INSERT into ingested_documents did not return lastrowid.")
            return int(cur.lastrowid)
        with self.connect() as c:
            cur = c.execute(sql, params)
            if cur.lastrowid is None:
                raise sqlite3.OperationalError("INSERT into ingested_documents did not return lastrowid.")
            return int(cur.lastrowid)

    def update_ingested_document_status(
        self,
        document_id: int,
        *,
        status: str,
        parser_used: str | None = None,
        extracted_summary: dict[str, Any] | None = None,
        raw_preview_text: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        summary_json = json.dumps(extracted_summary) if extracted_summary is not None else None
        params = (status, parser_used, summary_json, raw_preview_text, document_id)
        sql = """
            UPDATE ingested_documents
            SET status = ?,
                parser_used = COALESCE(?, parser_used),
                extracted_summary_json = COALESCE(?, extracted_summary_json),
                raw_preview_text = COALESCE(?, raw_preview_text)
            WHERE id = ?
        """
        if conn is not None:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0
        with self.connect() as c:
            cur = c.execute(sql, params)
            return cur.rowcount > 0

    def get_ingested_document(self, document_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM ingested_documents WHERE id = ?", (document_id,)).fetchone()
        return dict(row) if row else None

    def count_ingested_documents(self, status: str | None = None) -> int:
        where = "WHERE status = ?" if status else ""
        params: list[Any] = [status] if status else []
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) FROM ingested_documents {where}",  # noqa: S608
                params,
            ).fetchone()
        return int(row[0]) if row else 0

    def list_ingested_documents(
        self,
        limit: int = 50,
        status: str | None = None,
        *,
        include_preview: bool = False,
    ) -> list[dict[str, Any]]:
        cols = (
            "*"
            if include_preview
            else "id, source_type, external_id, source_url, folder_id, filename, mime_type, "
            "file_hash_sha256, modified_time, parser_used, status, extracted_summary_json, ingested_at"
        )
        where = "WHERE status = ?" if status else ""
        params: list[Any] = [status] if status else []
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {cols} FROM ingested_documents {where} ORDER BY ingested_at DESC, id DESC LIMIT ?",  # noqa: S608
                params,
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            if item.get("extracted_summary_json"):
                try:
                    item["extracted_summary"] = json.loads(item["extracted_summary_json"])
                except json.JSONDecodeError:
                    item["extracted_summary"] = None
            out.append(item)
        return out

    # ── FX, Benchmarks, Snapshots, Targets, Sync Runs ─────────────────────

    def upsert_fx_rate(self, as_of_date: str, base_currency: str, quote_currency: str, rate: float, source: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO fx_rates(as_of_date, base_currency, quote_currency, rate, source)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(as_of_date, base_currency, quote_currency) DO UPDATE SET
                    rate = excluded.rate,
                    source = excluded.source
                """,
                (as_of_date, base_currency.upper(), quote_currency.upper(), float(rate), source),
            )

    def get_latest_fx_rate(self, base_currency: str = "EUR", quote_currency: str = "USD") -> tuple[float, str]:
        """Return (rate, as_of_date) where rate = quote_currency per 1 base_currency.

        Returns `(1.0, "missing")` if a non-USD/EUR pair has no cached FX rate so
        callers can surface a clear missing-FX warning instead of failing silently.
        """
        b, q = base_currency.upper(), quote_currency.upper()
        if b == q:
            return 1.0, utc_now_iso()[:10]
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT rate, as_of_date FROM fx_rates
                WHERE base_currency = ? AND quote_currency = ?
                ORDER BY as_of_date DESC LIMIT 1
                """,
                (b, q),
            ).fetchone()
            if row:
                return float(row["rate"]), str(row["as_of_date"])
            inv = conn.execute(
                """
                SELECT rate, as_of_date FROM fx_rates
                WHERE base_currency = ? AND quote_currency = ?
                ORDER BY as_of_date DESC LIMIT 1
                """,
                (q, b),
            ).fetchone()
            if inv and float(inv["rate"]) > 0:
                return 1.0 / float(inv["rate"]), str(inv["as_of_date"])
        if b == "EUR" and q == "USD":
            return 1.10, "fallback"
        if b == "USD" and q == "EUR":
            return 1.0 / 1.10, "fallback"
        return 1.0, "missing"

    def convert_to_usd(self, amount_local: float, currency: str) -> tuple[float, str | None]:
        """Convert any currency to USD using cached `fx_rates`, returning `(usd_value, warning)`."""
        ccy = currency.upper()
        if ccy == "USD":
            return amount_local, None
        rate, as_of = self.get_latest_fx_rate(ccy, "USD")
        if as_of == "missing":
            return amount_local, f"Missing FX rate for {ccy}/USD; temporarily valued at 1:1 until FX is synced."
        return amount_local * rate, None

    def list_fx_rates(self, base_currency: str = "EUR", quote_currency: str = "USD") -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT as_of_date, rate, source FROM fx_rates
                WHERE base_currency = ? AND quote_currency = ?
                ORDER BY as_of_date ASC
                """,
                (base_currency.upper(), quote_currency.upper()),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_available_benchmarks(self) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT symbol FROM benchmark_prices ORDER BY symbol ASC"
            ).fetchall()
        return [str(r["symbol"]) for r in rows]

    def upsert_benchmark_price(
        self, symbol: str, as_of_date: str, adj_close: float, currency: str = "USD", source: str = "market_data"
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO benchmark_prices(symbol, as_of_date, adj_close, currency, source)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(symbol, as_of_date) DO UPDATE SET
                    adj_close = excluded.adj_close,
                    currency = excluded.currency,
                    source = excluded.source
                """,
                (symbol, as_of_date, float(adj_close), currency, source),
            )

    def list_benchmark_prices(self, symbol: str, start_date: str | None = None) -> list[dict[str, Any]]:
        clauses = ["symbol = ?"]
        params: list[Any] = [symbol]
        if start_date:
            clauses.append("as_of_date >= ?")
            params.append(start_date)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM benchmark_prices WHERE {' AND '.join(clauses)} ORDER BY as_of_date ASC",  # noqa: S608
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_net_worth_snapshot(self, data: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO net_worth_snapshots (
                    as_of_date, fx_usd_per_eur, brokers_usd, cash_usd,
                    primary_residence_net_usd, rental_real_estate_net_usd,
                    total_debt_usd, total_usd, total_eur, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(as_of_date) DO UPDATE SET
                    fx_usd_per_eur = excluded.fx_usd_per_eur,
                    brokers_usd = excluded.brokers_usd,
                    cash_usd = excluded.cash_usd,
                    primary_residence_net_usd = excluded.primary_residence_net_usd,
                    rental_real_estate_net_usd = excluded.rental_real_estate_net_usd,
                    total_debt_usd = excluded.total_debt_usd,
                    total_usd = excluded.total_usd,
                    total_eur = excluded.total_eur,
                    source = excluded.source
                """,
                (
                    data["as_of_date"],
                    float(data["fx_usd_per_eur"]),
                    float(data.get("brokers_usd", 0.0)),
                    float(data.get("cash_usd", 0.0)),
                    float(data.get("primary_residence_net_usd", 0.0)),
                    float(data.get("rental_real_estate_net_usd", 0.0)),
                    float(data.get("total_debt_usd", 0.0)),
                    float(data.get("total_usd", 0.0)),
                    float(data.get("total_eur", 0.0)),
                    data.get("source", "computed"),
                ),
            )

    def list_net_worth_snapshots(
        self, start_date: str | None = None, end_date: str | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if start_date:
            clauses.append("as_of_date >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("as_of_date <= ?")
            params.append(end_date)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM net_worth_snapshots {where} ORDER BY as_of_date ASC",  # noqa: S608
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def replace_allocation_targets(self, targets: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM allocation_targets")
            for t in targets:
                conn.execute(
                    """
                    INSERT INTO allocation_targets(
                        category, target_pct, drift_band_abs_pct, drift_band_rel_pct, preferred_ticker
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        t["category"],
                        float(t["target_pct"]),
                        float(t.get("drift_band_abs_pct", 2.0)),
                        float(t.get("drift_band_rel_pct", 20.0)),
                        t.get("preferred_ticker"),
                    ),
                )

    def list_allocation_targets(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM allocation_targets ORDER BY target_pct DESC, category ASC").fetchall()
        return [dict(r) for r in rows]

    def record_sync_run(
        self,
        *,
        started_at: str,
        finished_at: str,
        scope_type: str,
        scope_value: str,
        detected_ip_country: str | None,
        status: str,
        summary: dict[str, Any],
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO sync_runs (
                    started_at, finished_at, scope_type, scope_value,
                    detected_ip_country, status, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    started_at,
                    finished_at,
                    scope_type,
                    scope_value,
                    detected_ip_country,
                    status,
                    json.dumps(summary),
                ),
            )
            if cur.lastrowid is None:
                raise sqlite3.OperationalError("INSERT into sync_runs did not return lastrowid.")
            return int(cur.lastrowid)

    def list_recent_sync_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["summary"] = json.loads(item.get("summary_json") or "{}")
            out.append(item)
        return out
