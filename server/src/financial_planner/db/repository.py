"""Typed SQLite repository for the local Financial Planner ledger."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timedelta, UTC
from pathlib import Path
from typing import Any

from ..util.currency import (
    DEFAULT_FX_USD_PER_CCY,
    DEFAULT_FX_USD_PER_EUR,
    DISPLAY_CURRENCY_ORDER,
    format_fx_fallback_warning,
)
from ..util.dates import (
    ISO_DATE_RE,
)
from ..util.dates import (
    normalize_iso_utc as normalize_iso_utc,
)
from ..util.dates import (
    parse_iso_utc as parse_iso_utc,
)
from ..util.dates import (
    utc_now_iso as utc_now_iso,
)
from ..util.text import CONTROL_CHAR_RE as _CONTROL_CHAR_RE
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
    INVESTABLE_ACCOUNT_TYPES as INVESTABLE_ACCOUNT_TYPES,
)
from .enums import (
    RETIREMENT_ACCOUNT_TYPES as RETIREMENT_ACCOUNT_TYPES,
)
from .enums import (
    RETIREMENT_TAX_BUCKETS as RETIREMENT_TAX_BUCKETS,
)
from .enums import (
    STANDALONE_DEBT_TYPES as STANDALONE_DEBT_TYPES,
)
from .migrations import (
    CURRENT_SCHEMA_VERSION as CURRENT_SCHEMA_VERSION,
)
from .migrations import (
    DELETE_ORDER_TABLES,
    run_schema_migrations,
)
from .migrations import (
    SCHEMA_PATH as SCHEMA_PATH,
)
from .migrations import (
    UnsupportedSchemaVersionError as UnsupportedSchemaVersionError,
)

MAX_BULK_TICKER_CATEGORIES = 1000
MAX_TICKER_LEN = 64
MAX_TICKER_SOURCE_LEN = 40

ALLOWED_PROPERTY_ROLES = frozenset({"primary_residence", "managed_rental", "self_managed_rental"})
ALLOWED_HOA_BILLING_FREQUENCIES = frozenset({"none", "monthly", "quarterly", "semi_annual", "annual"})
ALLOWED_HOA_PAID_BY = frozenset({"auto", "none", "owner_direct", "property_manager", "escrow"})
ALLOWED_TAX_INS_PAID_BY = frozenset({"auto", "escrow", "owner_direct", "property_manager", "mixed"})
ALLOWED_PORTAL_KINDS = frozenset(
    {"property_manager", "mortgage_servicer", "hoa", "tax_authority", "insurance", "other"}
)
ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES = frozenset(
    {
        "mortgage_payment",
        "hoa_dues",
        "hoa_assessment",
        "property_tax",
        "insurance",
        "repair",
        "capex",
        "utility",
        "other_expense",
        "rent_credit",
    }
)


def normalize_property_aliases(raw: Any) -> list[str]:
    """Normalize statement match aliases into a deduplicated list of trimmed non-control strings."""
    if raw is None:
        return []
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return []
        if cleaned.startswith("["):
            try:
                parsed = json.loads(cleaned)
                items = parsed if isinstance(parsed, list) else [cleaned]
            except json.JSONDecodeError:
                items = [part for part in cleaned.split(",")]
        else:
            items = [part for part in cleaned.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        raise ValueError("statement_match_aliases must be a list of strings or comma-separated string.")

    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError("Every statement_match_alias must be a string.")
        if _CONTROL_CHAR_RE.search(item):
            raise ValueError("statement_match_aliases cannot contain control characters.")
        val = " ".join(item.strip().split())
        if not val:
            continue
        if len(val) > 120:
            raise ValueError("Each statement_match_alias must be <= 120 characters.")
        key = val.casefold()
        if key not in seen:
            seen.add(key)
            out.append(val)
        if len(out) >= 25:
            break
    return out


def _ensure_finite_float(
    raw: Any,
    *,
    field: str,
    default: float = 0.0,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    if raw is None:
        val = default
    elif isinstance(raw, bool):
        raise ValueError(f"{field} must be a finite number, not a boolean.")
    else:
        try:
            val = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be a finite number (got {raw!r}).") from exc
    if not math.isfinite(val):
        raise ValueError(f"{field} must be finite (got {raw!r}).")
    if min_val is not None and val < min_val:
        raise ValueError(f"{field} must be >= {min_val} (got {val}).")
    if max_val is not None and val > max_val:
        raise ValueError(f"{field} must be <= {max_val} (got {val}).")
    return val


def normalize_loan_suffix(raw: Any) -> str | None:
    """Extract a masked `...last4` (or 3-4 digit) suffix so raw loan numbers are never persisted."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise ValueError("loan_suffix must be a string or integer.")
    text = str(raw).strip()
    if not text:
        return None
    if len(text) > 64:
        raise ValueError("loan_suffix must be <= 64 characters.")
    if _CONTROL_CHAR_RE.search(text):
        raise ValueError("loan_suffix cannot contain control characters.")
    digits = "".join(re.findall(r"\d", text))
    if len(digits) < 3:
        raise ValueError("loan_suffix must contain at least 3 digits (e.g. '...4321' or '4321').")
    tail = digits[-4:] if len(digits) >= 4 else digits[-3:]
    return f"...{tail}"


# A property whose scheduled sale date has arrived counts as sold even before anything rewrites `active`
_PROPERTY_SALE_REACHED_SQL = "(COALESCE(disposed_date, '') != '' AND disposed_date <= date('now'))"


def _fallback_fx_rate(base: str, quote: str) -> tuple[float, str]:
    """Return deterministic fallback FX rate for supported display currencies, else (1.0, 'missing')."""
    if base == "EUR" and quote == "USD":
        return DEFAULT_FX_USD_PER_EUR, "fallback"
    if base == "USD" and quote == "EUR":
        return 1.0 / DEFAULT_FX_USD_PER_EUR, "fallback"
    b_fb = DEFAULT_FX_USD_PER_CCY.get(base)
    q_fb = DEFAULT_FX_USD_PER_CCY.get(quote)
    if b_fb is not None and q_fb is not None and q_fb > 0:
        return b_fb / q_fb, "fallback"
    return 1.0, "missing"


def _convert_amount_to_usd(amount_local: float, currency: str, rate: float, as_of: str) -> tuple[float, str | None]:
    """Convert an amount to USD given a resolved `(rate, as_of)` pair."""
    ccy = currency.upper()
    if ccy == "USD":
        return amount_local, None
    if as_of == "missing":
        return amount_local, f"Missing FX rate for {ccy}/USD; temporarily valued at 1:1 until FX is synced."
    if as_of == "fallback":
        return amount_local * rate, format_fx_fallback_warning(ccy, rate)
    return amount_local * rate, None


class LatestFxConverter:
    """Per-call in-memory FX converter loaded in one query from ``fx_rates``."""

    def __init__(self, latest_by_pair: dict[tuple[str, str], tuple[float, str]]) -> None:
        self._latest = latest_by_pair
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}

    def _lookup_direct_or_inv(self, src: str, dst: str) -> tuple[float, str] | None:
        direct = self._latest.get((src, dst))
        if direct is not None and direct[0] > 0.0:
            return direct
        inv = self._latest.get((dst, src))
        if inv is not None and inv[0] > 0.0:
            return 1.0 / inv[0], inv[1]
        return None

    def get_latest_fx_rate(self, base_currency: str, quote_currency: str = "USD") -> tuple[float, str]:
        """Resolve ``quote_currency`` per 1 ``base_currency`` matching ``LedgerRepository.get_latest_fx_rate``."""
        b, q = base_currency.upper(), quote_currency.upper()
        if b == q:
            return 1.0, utc_now_iso()[:10]
        cached = self._cache.get((b, q))
        if cached is not None:
            return cached
        direct = self._lookup_direct_or_inv(b, q)
        if direct is not None:
            self._cache[(b, q)] = direct
            return direct
        if b != "USD" and q != "USD":
            b_usd = self._lookup_direct_or_inv(b, "USD")
            q_usd = self._lookup_direct_or_inv(q, "USD")
            if b_usd is not None and q_usd is not None and q_usd[0] > 0.0:
                cross = (b_usd[0] / q_usd[0], min(b_usd[1], q_usd[1]))
                self._cache[(b, q)] = cross
                return cross
        fb = _fallback_fx_rate(b, q)
        self._cache[(b, q)] = fb
        return fb

    def get_display_fx_rates(self) -> tuple[dict[str, float], dict[str, str]]:
        """Return ``(rates_usd_per_ccy, as_of_by_ccy)`` for every supported display currency."""
        rates: dict[str, float] = {}
        as_of_map: dict[str, str] = {}
        for ccy in DISPLAY_CURRENCY_ORDER:
            rate, as_of = self.get_latest_fx_rate(ccy, "USD")
            if not math.isfinite(rate) or rate <= 0.0:
                rate = DEFAULT_FX_USD_PER_CCY.get(ccy, 1.0)
                as_of = "fallback"
            rates[ccy] = round(rate, 8)
            as_of_map[ccy] = as_of
        return rates, as_of_map

    def convert_to_usd(self, amount_local: float, currency: str) -> tuple[float, str | None]:
        """Convert any currency to USD without opening a SQLite connection."""
        ccy = currency.upper()
        if ccy == "USD":
            return amount_local, None
        rate, as_of = self.get_latest_fx_rate(ccy, "USD")
        return _convert_amount_to_usd(amount_local, ccy, rate, as_of)


class LedgerRepository:
    """Local-only SQLite data access layer (WAL mode, FK enforced, busy timeout)."""

    def __init__(self, db_path: Path, *, init_schema: bool = True) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._tx_local = threading.local()
        if init_schema:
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

    @contextmanager
    def _use_conn(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        immediate: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        """Yield ``conn`` if provided, otherwise open a fresh ``connect()`` or ``immediate_transaction()``."""
        if conn is not None:
            yield conn
            return
        ctx = self.immediate_transaction() if immediate else self.connect()
        with ctx as c:
            yield c

    def _delete_by_id(
        self,
        table: str,
        row_id: str | int,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        """Delete a single row by ``id`` inside an immediate transaction (or caller ``conn``)."""
        if table not in DELETE_ORDER_TABLES:
            raise ValueError(f"Unsupported table for _delete_by_id: {table!r}")
        with self._use_conn(conn, immediate=True) as c:
            cur = c.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))  # noqa: S608
            return cur.rowcount > 0

    def _init_schema(self) -> None:
        # Check for unsupported future schema versions BEFORE mutating journal_mode to WAL
        # so an incompatible v7+ DB header is never modified on disk.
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
        # Idempotent v0/v1 -> v2 -> v3 -> v4 -> v5 -> v6 migrations serialized via BEGIN IMMEDIATE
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
        with self.connect() as conn:
            for table in DELETE_ORDER_TABLES:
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

    def update_default_institution_sync_cadence(self, old_cadence: int, new_cadence: int) -> int:
        """Update institutions still using `old_cadence` to `new_cadence`."""
        if old_cadence == new_cadence:
            return 0
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE institutions SET sync_cadence_hours = ? WHERE sync_cadence_hours = ?",
                (int(new_cadence), int(old_cadence)),
            )
            return int(cur.rowcount)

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
        ref = now or datetime.now(UTC)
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
                0.0 if data.get("cost_basis_local") is None else float(data["cost_basis_local"]),
                0.0 if data.get("market_price_local") is None else float(data["market_price_local"]),
                0.0 if data.get("market_value_local") is None else float(data["market_value_local"]),
                0.0 if data.get("market_value_usd") is None else float(data["market_value_usd"]),
                0.0 if data.get("market_value_eur") is None else float(data["market_value_eur"]),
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
                       a.tax_bucket, a.account_type, a.institution_id, a.origin_institution_id, a.dedup_group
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

    def snapshot_known_holding_prices(
        self,
        *,
        max_as_of_date: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> dict[tuple[str | None, str, str], tuple[float, str, str]]:
        """Capture latest positive holding prices per (account_id, canonical_ticker, currency) and globally.

        Normalizes par-quoted bond / contract-scaled holdings to effective per-unit prices (`abs(mv / qty)`),
        protects tiny fractional-share rounding residuals (`<= 0.02` local variance), excludes options and
        cash markers, restricts cross-account fallback (`account_id=None`) strictly to active accounts and
        unscaled market-traded tickers, and keeps opaque non-market prefixes (`MANUAL:`, `TR-`, `PLAID_`)
        account-local. When `max_as_of_date` is provided, considers only rows with `as_of_date <= max_as_of_date`.
        """
        from ..connectors.market_data import (  # noqa: PLC0415
            PRESERVE_PREFIXES,
            _is_bond_holding,
            _is_cash_holding,
            _is_option_holding,
            _norm_currency,
            normalize_ticker_for_yahoo,
        )

        def _exec(c: sqlite3.Connection) -> dict[tuple[str | None, str, str], tuple[float, str, str]]:
            date_clause = "AND h.as_of_date <= ?" if max_as_of_date is not None else ""
            params: tuple[Any, ...] = (max_as_of_date,) if max_as_of_date is not None else ()
            rows = c.execute(
                f"""
                SELECT h.account_id, h.normalized_ticker, h.ticker, h.asset_category, h.raw_asset_class,
                       h.currency, h.quantity, h.market_price_local, h.market_value_local,
                       h.as_of_date, h.source, a.active AS account_active
                FROM holdings h
                JOIN accounts a ON a.id = h.account_id
                WHERE h.market_price_local > 1e-9
                  AND ABS(h.quantity) > 1e-9
                  {date_clause}
                ORDER BY h.as_of_date DESC, a.active DESC, h.id DESC
                """,  # noqa: S608
                params,
            ).fetchall()
            out: dict[tuple[str | None, str, str], tuple[float, str, str]] = {}
            for r in rows:
                row_dict = dict(r)
                if _is_option_holding(row_dict) or _is_cash_holding(row_dict):
                    continue
                px = float(row_dict["market_price_local"] or 0.0)
                qty = float(row_dict["quantity"] or 0.0)
                mv = float(row_dict["market_value_local"] or 0.0)
                if not (math.isfinite(px) and px > 1e-9 and math.isfinite(qty) and abs(qty) > 1e-9):
                    continue
                is_bond = _is_bond_holding(row_dict)
                is_contract_scaled = (
                    (not is_bond)
                    and math.isfinite(mv)
                    and abs(mv) > 1e-9
                    and abs(abs(mv) - abs(qty) * px) > 0.02
                    and (abs((abs(mv) / abs(qty)) - px) / px > 0.10)
                )
                if is_bond or is_contract_scaled:
                    if not (math.isfinite(mv) and abs(mv) > 1e-9):
                        # Never cache raw par-percentage bond price without a matching market value
                        continue
                    effective_px = abs(mv) / abs(qty)
                    if not (math.isfinite(effective_px) and effective_px > 1e-9):
                        continue
                    px = effective_px

                raw_sym = str(row_dict["normalized_ticker"] or row_dict["ticker"] or "").strip()
                if not raw_sym or raw_sym.upper().startswith("CASH:"):
                    continue
                canon = normalize_ticker_for_yahoo(raw_sym)
                if not canon or canon.startswith("CASH:"):
                    continue
                ccy = _norm_currency(row_dict.get("currency"))
                as_of = str(row_dict["as_of_date"] or "")
                src = str(row_dict["source"] or "unknown")
                acct_id = str(row_dict["account_id"])
                acct_key = (acct_id, canon, ccy)
                if acct_key not in out:
                    out[acct_key] = (px, as_of, src)
                if (
                    bool(row_dict.get("account_active", 1))
                    and not canon.startswith(PRESERVE_PREFIXES)
                    and not is_bond
                    and not is_contract_scaled
                ):
                    global_key = (None, canon, ccy)
                    if global_key not in out:
                        out[global_key] = (px, as_of, src)
            return out

        if conn is not None:
            return _exec(conn)
        with self.connect() as c:
            return _exec(c)

    def get_last_known_price(
        self,
        normalized_ticker: str,
        currency: str,
        *,
        account_id: str | None = None,
        pre_snapshot: dict[tuple[str | None, str, str], tuple[float, str, str]] | None = None,
        live_snapshot: dict[tuple[str | None, str, str], tuple[float, str, str]] | None = None,
        max_as_of_date: str | None = None,
        bounded_snapshots: dict[str, dict[tuple[str | None, str, str], tuple[float, str, str]]] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[float, str, str] | None:
        """Return the newest positive `(price_local, as_of_date, source)` for a ticker in matching currency.

        Checks both current SQLite `holdings` and an optional `pre_snapshot` (to survive same-day
        re-sync overwrites that temporarily wrote `0.0`). Non-market opaque prefixes (`MANUAL:`, `TR-`,
        `PLAID_`) are restricted to same-account history only; market-traded tickers prefer the newest
        `as_of_date` across active accounts (breaking ties in favor of same-account history). When
        `max_as_of_date` is set, prices newer than `max_as_of_date` are excluded so future prices are
        never stamped onto backdated historical snapshots; callers running a batch loop may pass
        `bounded_snapshots` to cache per-date bounded snapshots across rows.
        """
        from ..connectors.market_data import (  # noqa: PLC0415
            PRESERVE_PREFIXES,
            _norm_currency,
            normalize_ticker_for_yahoo,
        )

        raw_sym = str(normalized_ticker or "").strip()
        if not raw_sym:
            return None
        canon = normalize_ticker_for_yahoo(raw_sym)
        if not canon or canon.startswith("CASH:"):
            return None
        ccy = _norm_currency(currency)
        live_snap = live_snapshot if live_snapshot is not None else self.snapshot_known_holding_prices(conn=conn)
        local_bounded_cache: dict[str, dict[tuple[str | None, str, str], tuple[float, str, str]]] = (
            bounded_snapshots if bounded_snapshots is not None else {}
        )

        def _within_bound(entry: tuple[float, str, str] | None) -> tuple[float, str, str] | None:
            if entry is None:
                return None
            if max_as_of_date is not None and entry[1] and entry[1] > max_as_of_date:
                return None
            return entry

        def _pick(key: tuple[str | None, str, str]) -> tuple[float, str, str] | None:
            raw_live = live_snap.get(key)
            if max_as_of_date is not None and raw_live is not None and raw_live[1] > max_as_of_date:
                bounded_snap = local_bounded_cache.get(max_as_of_date)
                if bounded_snap is None:
                    bounded_snap = self.snapshot_known_holding_prices(
                        max_as_of_date=max_as_of_date,
                        conn=conn,
                    )
                    local_bounded_cache[max_as_of_date] = bounded_snap
                live_entry = _within_bound(bounded_snap.get(key))
            else:
                live_entry = _within_bound(raw_live)
            pre_entry = _within_bound(pre_snapshot.get(key) if pre_snapshot else None)
            if live_entry and pre_entry:
                # Prefer the newer as_of_date; on tie prefer live_entry (both are positive)
                return live_entry if live_entry[1] >= pre_entry[1] else pre_entry
            return live_entry or pre_entry

        same_acct = _pick((account_id, canon, ccy)) if account_id else None
        if canon.startswith(PRESERVE_PREFIXES):
            return same_acct
        global_entry = _pick((None, canon, ccy))
        if same_acct is not None and global_entry is not None:
            return same_acct if same_acct[1] >= global_entry[1] else global_entry
        return same_acct or global_entry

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
        raw_norm_ticker = data.get("normalized_ticker")
        norm_ticker = str(raw_norm_ticker).strip() if isinstance(raw_norm_ticker, str) and raw_norm_ticker.strip() else None
        raw_qty = data.get("quantity")
        qty_val: float | None = None
        if raw_qty is not None and not isinstance(raw_qty, bool):
            try:
                parsed_q = float(raw_qty)
                if math.isfinite(parsed_q):
                    qty_val = parsed_q
            except (TypeError, ValueError):
                qty_val = None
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
            norm_ticker,
            qty_val,
            data.get("source", "manual"),
            data.get("source_document_id"),
        )
        sql = """
            INSERT INTO transactions (
                account_id, external_tx_id, booking_date, amount_local, currency,
                amount_usd, amount_eur, merchant, description, category, category_locked,
                tx_type, is_internal_transfer, transfer_pair_tx_id, is_recurring,
                property_id, normalized_ticker, quantity, source, source_document_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, external_tx_id) DO UPDATE SET
                booking_date = excluded.booking_date,
                amount_local = excluded.amount_local,
                amount_usd = COALESCE(excluded.amount_usd, transactions.amount_usd),
                amount_eur = COALESCE(excluded.amount_eur, transactions.amount_eur),
                merchant = COALESCE(excluded.merchant, transactions.merchant),
                description = COALESCE(excluded.description, transactions.description),
                category = CASE
                    WHEN excluded.tx_type IN ('buy', 'sell', 'dividend', 'interest', 'corporate_action') THEN excluded.category
                    WHEN transactions.category_locked = 1 THEN transactions.category
                    WHEN TRIM(transactions.category) = '' OR LOWER(TRIM(transactions.category)) = 'uncategorized' THEN excluded.category
                    ELSE transactions.category
                END,
                tx_type = CASE
                    WHEN transactions.category_locked = 1
                         AND transactions.tx_type != 'pending'
                         AND excluded.tx_type NOT IN ('buy', 'sell', 'dividend', 'interest', 'corporate_action')
                    THEN transactions.tx_type
                    ELSE excluded.tx_type
                END,
                normalized_ticker = COALESCE(excluded.normalized_ticker, transactions.normalized_ticker),
                quantity = COALESCE(excluded.quantity, transactions.quantity),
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
        conn: sqlite3.Connection | None = None,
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
        with self._use_conn(conn) as c:
            rows = c.execute(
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
        with self._use_conn(conn) as c:
            row = c.execute("SELECT * FROM category_rules WHERE id = ?", (rule_id,)).fetchone()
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
        property_id: str | None = None,
        property_id_supplied: bool = False,
        priority: int | None = None,
        rule_id: int | None = None,
        enabled: bool = True,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        """Insert or update a category rule case-insensitively, returning `(rule_id, previous_rule_snapshot)`."""

        def _resolve_rule_property(c: sqlite3.Connection, existing_prop: str | None) -> str | None:
            if tx_type not in {"property_expense", "rent"}:
                return None
            if not property_id_supplied:
                return existing_prop
            clean_prop = str(property_id).strip() if isinstance(property_id, str) and property_id.strip() else None
            if clean_prop is None:
                return None
            found = c.execute("SELECT 1 FROM properties WHERE id = ?", (clean_prop,)).fetchone()
            if found is None:
                raise ValueError(f"Property '{clean_prop}' not found.")
            return clean_prop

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
                eff_property_id = _resolve_rule_property(c, existing.get("property_id"))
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
                eff_property_id = _resolve_rule_property(c, primary_match.get("property_id"))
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
            eff_property_id = _resolve_rule_property(c, None)
            cur = c.execute(
                """
                INSERT INTO category_rules(pattern, category, tx_type, property_id, priority, enabled)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pattern, category, tx_type, eff_property_id, eff_priority, int(bool(enabled))),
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
        property_id: str | None = None,
        property_id_supplied: bool = False,
        lock: bool = True,
        banking_account_types: set[str] | frozenset[str],
        protected_tx_types: set[str] | frozenset[str],
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Atomically update category (and optional non-pending tx_type / property_id) on banking transactions."""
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
            validated_prop: str | None = None
            if property_id_supplied:
                clean_p = str(property_id).strip() if isinstance(property_id, str) and property_id.strip() else None
                if clean_p is not None:
                    found = c.execute("SELECT 1 FROM properties WHERE id = ?", (clean_p,)).fetchone()
                    if found is None:
                        raise ValueError(f"Property '{clean_p}' not found.")
                    validated_prop = clean_p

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

                next_prop = validated_prop if property_id_supplied else cur_prop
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

    # ── Property Portals, Properties, Mortgages, Cashflows & Ledger ───────

    @staticmethod
    def _normalize_portal_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["require_vpn_match"] = bool(item.get("require_vpn_match", 1))
        item["active"] = bool(item.get("active", 1))
        return item

    @staticmethod
    def _normalize_property_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["active"] = bool(item.get("active", 1))
        raw_aliases = item.get("statement_match_aliases_json") or "[]"
        try:
            parsed = json.loads(raw_aliases) if isinstance(raw_aliases, str) else raw_aliases
            item["statement_match_aliases"] = [str(a) for a in parsed if str(a).strip()] if isinstance(parsed, list) else []
        except (TypeError, json.JSONDecodeError):
            item["statement_match_aliases"] = []
        item["hoa_billing_frequency"] = str(item.get("hoa_billing_frequency") or "monthly")
        item["hoa_paid_by"] = str(item.get("hoa_paid_by") or "auto")
        item["tax_insurance_paid_by"] = str(item.get("tax_insurance_paid_by") or "auto")
        return item

    @staticmethod
    def _normalize_mortgage_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["escrow_includes_tax"] = bool(item.get("escrow_includes_tax", 1))
        item["escrow_includes_insurance"] = bool(item.get("escrow_includes_insurance", 1))
        item["active"] = bool(item.get("active", 1))
        return item

    def upsert_property_portal(
        self,
        data: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        portal_kind = str(data.get("portal_kind") or "property_manager").strip().lower()
        if portal_kind not in ALLOWED_PORTAL_KINDS:
            raise ValueError(
                f"Unsupported portal_kind '{portal_kind}'. Expected one of {sorted(ALLOWED_PORTAL_KINDS)}."
            )
        has_platform = "platform" in data
        has_country_group = data.get("country_group") is not None
        has_require_vpn = data.get("require_vpn_match") is not None
        has_parser_hint = data.get("parser_hint") is not None
        has_last_synced = "last_synced_at" in data
        has_last_status = "last_sync_status" in data
        has_notes = "notes" in data
        has_active = data.get("active") is not None
        params = (
            str(data["id"]).strip(),
            str(data["name"]).strip(),
            portal_kind,
            (str(data["platform"]).strip().lower() if data.get("platform") else None),
            str(data["portal_url"]).strip(),
            str(data.get("country_group") or "US").strip().upper(),
            int(True if data.get("require_vpn_match") is None else bool(data["require_vpn_match"])),
            str(data.get("parser_hint") or "auto").strip().lower(),
            data.get("last_synced_at"),
            data.get("last_sync_status"),
            data.get("notes"),
            int(True if data.get("active") is None else bool(data["active"])),
            int(has_platform),
            int(has_country_group),
            int(has_require_vpn),
            int(has_parser_hint),
            int(has_last_synced),
            int(has_last_status),
            int(has_notes),
            int(has_active),
        )
        sql = """
            INSERT INTO property_portals (
                id, name, portal_kind, platform, portal_url, country_group,
                require_vpn_match, parser_hint, last_synced_at, last_sync_status,
                notes, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                portal_kind = excluded.portal_kind,
                platform = CASE WHEN ? = 1 THEN excluded.platform ELSE property_portals.platform END,
                portal_url = excluded.portal_url,
                country_group = CASE WHEN ? = 1 THEN excluded.country_group ELSE property_portals.country_group END,
                require_vpn_match = CASE WHEN ? = 1 THEN excluded.require_vpn_match ELSE property_portals.require_vpn_match END,
                parser_hint = CASE WHEN ? = 1 THEN excluded.parser_hint ELSE property_portals.parser_hint END,
                last_synced_at = CASE WHEN ? = 1 THEN excluded.last_synced_at ELSE property_portals.last_synced_at END,
                last_sync_status = CASE WHEN ? = 1 THEN excluded.last_sync_status ELSE property_portals.last_sync_status END,
                notes = CASE WHEN ? = 1 THEN excluded.notes ELSE property_portals.notes END,
                active = CASE WHEN ? = 1 THEN excluded.active ELSE property_portals.active END
        """

        def _exec(c: sqlite3.Connection) -> dict[str, Any]:
            c.execute(sql, params)
            row = c.execute("SELECT * FROM property_portals WHERE id = ?", (params[0],)).fetchone()
            if row is None:
                raise RuntimeError(f"Property portal {params[0]!r} missing after upsert.")
            return self._normalize_portal_row(row)

        if conn is not None:
            return _exec(conn)
        with self.connect() as c:
            return _exec(c)

    def get_property_portal(
        self,
        portal_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        sql = "SELECT * FROM property_portals WHERE id = ?"
        if conn is not None:
            row = conn.execute(sql, (portal_id,)).fetchone()
        else:
            with self.connect() as c:
                row = c.execute(sql, (portal_id,)).fetchone()
        return self._normalize_portal_row(row) if row else None

    def list_property_portals(
        self,
        *,
        active_only: bool = True,
        portal_kind: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("active = 1")
        if portal_kind:
            clauses.append("portal_kind = ?")
            params.append(portal_kind.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM property_portals {where} ORDER BY portal_kind, name"  # noqa: S608
        if conn is not None:
            rows = conn.execute(sql, params).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql, params).fetchall()
        return [self._normalize_portal_row(r) for r in rows]

    def update_property_portal_sync_state(
        self,
        portal_id: str,
        *,
        status: str,
        synced_at: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        sql = """
            UPDATE property_portals
            SET last_sync_status = ?,
                last_synced_at = COALESCE(?, last_synced_at)
            WHERE id = ?
        """
        params = (status, synced_at, portal_id)
        if conn is not None:
            return conn.execute(sql, params).rowcount > 0
        with self.connect() as c:
            return c.execute(sql, params).rowcount > 0

    def delete_property_portal(
        self,
        portal_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        return self._delete_by_id("property_portals", portal_id, conn=conn)

    def upsert_property(
        self,
        data: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        role = str(data["property_role"]).strip().lower()
        if role not in ALLOWED_PROPERTY_ROLES:
            raise ValueError(f"Unsupported property_role '{role}'. Expected one of {sorted(ALLOWED_PROPERTY_ROLES)}.")

        has_currency = data.get("currency") is not None
        has_estimated_value = data.get("estimated_value") is not None
        has_valuation_as_of = "valuation_as_of" in data
        has_property_manager = "property_manager" in data
        has_pm_portal = "pm_portal_id" in data
        has_hoa_portal = "hoa_portal_id" in data
        has_hoa_name = "hoa_name" in data
        has_hoa_freq = data.get("hoa_billing_frequency") is not None
        has_hoa_paid_by = data.get("hoa_paid_by") is not None
        has_tax_ins_paid_by = data.get("tax_insurance_paid_by") is not None
        has_aliases = ("statement_match_aliases" in data) or ("statement_match_aliases_json" in data)
        has_monthly_rent = data.get("monthly_rent_target") is not None
        has_annual_tax = data.get("annual_property_tax") is not None
        has_annual_ins = data.get("annual_insurance") is not None
        has_monthly_hoa = data.get("monthly_hoa") is not None
        has_acquired_date = "acquired_date" in data
        has_purchase_price = "purchase_price_local" in data
        has_disposed_date = "disposed_date" in data
        has_active = data.get("active") is not None

        hoa_freq = str(data.get("hoa_billing_frequency") or "monthly").strip().lower()
        if hoa_freq not in ALLOWED_HOA_BILLING_FREQUENCIES:
            raise ValueError(
                f"Unsupported hoa_billing_frequency '{hoa_freq}'. Expected one of {sorted(ALLOWED_HOA_BILLING_FREQUENCIES)}."
            )
        hoa_paid_by = str(data.get("hoa_paid_by") or "auto").strip().lower()
        if hoa_paid_by not in ALLOWED_HOA_PAID_BY:
            raise ValueError(f"Unsupported hoa_paid_by '{hoa_paid_by}'. Expected one of {sorted(ALLOWED_HOA_PAID_BY)}.")
        tax_ins_paid_by = str(data.get("tax_insurance_paid_by") or "auto").strip().lower()
        if tax_ins_paid_by not in ALLOWED_TAX_INS_PAID_BY:
            raise ValueError(
                f"Unsupported tax_insurance_paid_by '{tax_ins_paid_by}'. Expected one of {sorted(ALLOWED_TAX_INS_PAID_BY)}."
            )

        raw_aliases = (
            data.get("statement_match_aliases")
            if "statement_match_aliases" in data
            else data.get("statement_match_aliases_json")
        )
        aliases_json = json.dumps(normalize_property_aliases(raw_aliases)) if has_aliases else "[]"

        pm_portal_id = (str(data["pm_portal_id"]).strip() or None) if data.get("pm_portal_id") else None
        hoa_portal_id = (str(data["hoa_portal_id"]).strip() or None) if data.get("hoa_portal_id") else None
        hoa_name = (str(data["hoa_name"]).strip() or None) if data.get("hoa_name") else None

        def _parse_opt_iso_date(raw_val: Any, field: str) -> str | None:
            if raw_val is None or str(raw_val).strip() == "":
                return None
            cleaned = str(raw_val).strip()[:10]
            if not ISO_DATE_RE.match(cleaned):
                raise ValueError(f"{field} must be YYYY-MM-DD (got {raw_val!r}).")
            try:
                date.fromisoformat(cleaned)
            except ValueError as exc:
                raise ValueError(f"{field} must be a valid YYYY-MM-DD calendar date (got {raw_val!r}).") from exc
            return cleaned

        acquired_date = _parse_opt_iso_date(data.get("acquired_date"), "acquired_date") if has_acquired_date else None
        disposed_date = _parse_opt_iso_date(data.get("disposed_date"), "disposed_date") if has_disposed_date else None
        raw_purchase_price = data.get("purchase_price_local")
        purchase_price_local = (
            _ensure_finite_float(raw_purchase_price, field="purchase_price_local", min_val=0.0, max_val=1e12)
            if (has_purchase_price and raw_purchase_price is not None and str(raw_purchase_price).strip() != "")
            else None
        )

        est_val = _ensure_finite_float(data.get("estimated_value"), field="estimated_value", default=0.0, min_val=0.0, max_val=1e12)
        mo_rent = _ensure_finite_float(data.get("monthly_rent_target"), field="monthly_rent_target", default=0.0, min_val=0.0, max_val=1e12)
        ann_tax = _ensure_finite_float(data.get("annual_property_tax"), field="annual_property_tax", default=0.0, min_val=0.0, max_val=1e12)
        ann_ins = _ensure_finite_float(data.get("annual_insurance"), field="annual_insurance", default=0.0, min_val=0.0, max_val=1e12)
        mo_hoa = _ensure_finite_float(data.get("monthly_hoa"), field="monthly_hoa", default=0.0, min_val=0.0, max_val=1e12)

        params = (
            str(data["id"]).strip(),
            str(data["name"]).strip(),
            role,
            str(data["country"]).strip().upper(),
            str(data.get("currency") or "USD").strip().upper(),
            est_val,
            data.get("valuation_as_of"),
            data.get("property_manager"),
            pm_portal_id,
            hoa_portal_id,
            hoa_name,
            hoa_freq,
            hoa_paid_by,
            tax_ins_paid_by,
            aliases_json,
            mo_rent,
            ann_tax,
            ann_ins,
            mo_hoa,
            acquired_date,
            purchase_price_local,
            disposed_date,
            int(True if data.get("active") is None else bool(data["active"])),
            int(has_currency),
            int(has_estimated_value),
            int(has_valuation_as_of),
            int(has_property_manager),
            int(has_pm_portal),
            int(has_hoa_portal),
            int(has_hoa_name),
            int(has_hoa_freq),
            int(has_hoa_paid_by),
            int(has_tax_ins_paid_by),
            int(has_aliases),
            int(has_monthly_rent),
            int(has_annual_tax),
            int(has_annual_ins),
            int(has_monthly_hoa),
            int(has_acquired_date),
            int(has_purchase_price),
            int(has_disposed_date),
            int(has_active),
        )
        sql = """
            INSERT INTO properties (
                id, name, property_role, country, currency, estimated_value,
                valuation_as_of, property_manager, pm_portal_id, hoa_portal_id,
                hoa_name, hoa_billing_frequency, hoa_paid_by, tax_insurance_paid_by,
                statement_match_aliases_json, monthly_rent_target,
                annual_property_tax, annual_insurance, monthly_hoa,
                acquired_date, purchase_price_local, disposed_date, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                property_role = excluded.property_role,
                country = excluded.country,
                currency = CASE WHEN ? = 1 THEN excluded.currency ELSE properties.currency END,
                estimated_value = CASE WHEN ? = 1 THEN excluded.estimated_value ELSE properties.estimated_value END,
                valuation_as_of = CASE WHEN ? = 1 THEN excluded.valuation_as_of ELSE properties.valuation_as_of END,
                property_manager = CASE WHEN ? = 1 THEN excluded.property_manager ELSE properties.property_manager END,
                pm_portal_id = CASE WHEN ? = 1 THEN excluded.pm_portal_id ELSE properties.pm_portal_id END,
                hoa_portal_id = CASE WHEN ? = 1 THEN excluded.hoa_portal_id ELSE properties.hoa_portal_id END,
                hoa_name = CASE WHEN ? = 1 THEN excluded.hoa_name ELSE properties.hoa_name END,
                hoa_billing_frequency = CASE WHEN ? = 1 THEN excluded.hoa_billing_frequency ELSE properties.hoa_billing_frequency END,
                hoa_paid_by = CASE WHEN ? = 1 THEN excluded.hoa_paid_by ELSE properties.hoa_paid_by END,
                tax_insurance_paid_by = CASE WHEN ? = 1 THEN excluded.tax_insurance_paid_by ELSE properties.tax_insurance_paid_by END,
                statement_match_aliases_json = CASE WHEN ? = 1 THEN excluded.statement_match_aliases_json ELSE properties.statement_match_aliases_json END,
                monthly_rent_target = CASE WHEN ? = 1 THEN excluded.monthly_rent_target ELSE properties.monthly_rent_target END,
                annual_property_tax = CASE WHEN ? = 1 THEN excluded.annual_property_tax ELSE properties.annual_property_tax END,
                annual_insurance = CASE WHEN ? = 1 THEN excluded.annual_insurance ELSE properties.annual_insurance END,
                monthly_hoa = CASE WHEN ? = 1 THEN excluded.monthly_hoa ELSE properties.monthly_hoa END,
                acquired_date = CASE WHEN ? = 1 THEN excluded.acquired_date ELSE properties.acquired_date END,
                purchase_price_local = CASE WHEN ? = 1 THEN excluded.purchase_price_local ELSE properties.purchase_price_local END,
                disposed_date = CASE WHEN ? = 1 THEN excluded.disposed_date ELSE properties.disposed_date END,
                active = CASE WHEN ? = 1 THEN excluded.active ELSE properties.active END
        """

        def _exec(c: sqlite3.Connection) -> dict[str, Any]:
            c.execute(sql, params)
            row = c.execute("SELECT * FROM properties WHERE id = ?", (params[0],)).fetchone()
            if row is None:
                raise RuntimeError(f"Property {params[0]!r} missing after upsert.")
            return self._normalize_property_row(row)

        if conn is not None:
            return _exec(conn)
        with self.connect() as c:
            return _exec(c)

    def get_property(
        self,
        property_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        sql = "SELECT * FROM properties WHERE id = ?"
        if conn is not None:
            row = conn.execute(sql, (property_id,)).fetchone()
        else:
            with self.connect() as c:
                row = c.execute(sql, (property_id,)).fetchone()
        return self._normalize_property_row(row) if row else None

    def delete_property(
        self,
        property_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        return self._delete_by_id("properties", property_id, conn=conn)

    def upsert_mortgage(
        self,
        data: dict[str, Any],
        *,
        monotonic_balance_date: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        """Upsert a mortgage row. When `monotonic_balance_date=True`, older statements never overwrite newer balances."""
        has_servicer = "servicer" in data
        has_portal_id = "portal_id" in data
        has_loan_suffix = "loan_suffix" in data
        has_currency = data.get("currency") is not None
        has_principal = data.get("principal_balance") is not None
        has_rate = data.get("interest_rate_pct") is not None
        has_pi = data.get("monthly_pi") is not None
        has_escrow = data.get("monthly_escrow") is not None
        has_escrow_bal = "escrow_balance" in data
        has_escrow_tax = data.get("escrow_includes_tax") is not None
        has_escrow_ins = data.get("escrow_includes_insurance") is not None
        has_maturity = "maturity_date" in data
        has_origination = "origination_date" in data
        has_original_principal = "original_principal" in data
        has_balance_as_of = "balance_as_of" in data
        has_active = data.get("active") is not None

        mid = str(data["id"]).strip()
        portal_id = (str(data["portal_id"]).strip() or None) if data.get("portal_id") else None
        loan_suffix = normalize_loan_suffix(data.get("loan_suffix")) if has_loan_suffix else None
        raw_esc_bal = data.get("escrow_balance")
        escrow_balance = (
            _ensure_finite_float(raw_esc_bal, field="escrow_balance", min_val=-1e12, max_val=1e12)
            if raw_esc_bal is not None
            else None
        )
        origination_date: str | None = None
        if has_origination and data.get("origination_date") is not None and str(data.get("origination_date")).strip():
            cleaned_orig = str(data["origination_date"]).strip()[:10]
            if not ISO_DATE_RE.match(cleaned_orig):
                raise ValueError(f"origination_date must be YYYY-MM-DD (got {data.get('origination_date')!r}).")
            try:
                date.fromisoformat(cleaned_orig)
            except ValueError as exc:
                raise ValueError(f"origination_date must be a valid YYYY-MM-DD date (got {cleaned_orig!r}).") from exc
            origination_date = cleaned_orig
        raw_orig_prin = data.get("original_principal")
        original_principal = (
            _ensure_finite_float(raw_orig_prin, field="original_principal", min_val=0.0, max_val=1e12)
            if (has_original_principal and raw_orig_prin is not None and str(raw_orig_prin).strip() != "")
            else None
        )
        principal_balance = _ensure_finite_float(data.get("principal_balance"), field="principal_balance", default=0.0, min_val=0.0, max_val=1e12)
        interest_rate_pct = _ensure_finite_float(data.get("interest_rate_pct"), field="interest_rate_pct", default=0.0, min_val=0.0, max_val=50.0)
        monthly_pi = _ensure_finite_float(data.get("monthly_pi"), field="monthly_pi", default=0.0, min_val=0.0, max_val=1e12)
        monthly_escrow = _ensure_finite_float(data.get("monthly_escrow"), field="monthly_escrow", default=0.0, min_val=0.0, max_val=1e12)
        incoming_as_of = str(data.get("balance_as_of") or "").strip()[:10] or None

        def _exec(c: sqlite3.Connection) -> bool:
            if monotonic_balance_date:
                existing = c.execute(
                    "SELECT balance_as_of FROM mortgages WHERE id = ?",
                    (mid,),
                ).fetchone()
                if existing is not None:
                    prev_as_of = str(existing["balance_as_of"] or "").strip()[:10]
                    if prev_as_of and incoming_as_of and incoming_as_of < prev_as_of:
                        return False
                    if prev_as_of and not incoming_as_of:
                        return False

            c.execute(
                """
                INSERT INTO mortgages (
                    id, property_id, servicer, portal_id, loan_suffix, currency,
                    principal_balance, interest_rate_pct, monthly_pi, monthly_escrow,
                    escrow_balance, escrow_includes_tax, escrow_includes_insurance,
                    maturity_date, origination_date, original_principal,
                    balance_as_of, source_document_id, active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    property_id = excluded.property_id,
                    servicer = CASE WHEN ? = 1 THEN excluded.servicer ELSE mortgages.servicer END,
                    portal_id = CASE WHEN ? = 1 THEN excluded.portal_id ELSE mortgages.portal_id END,
                    loan_suffix = CASE WHEN ? = 1 THEN excluded.loan_suffix ELSE mortgages.loan_suffix END,
                    currency = CASE WHEN ? = 1 THEN excluded.currency ELSE mortgages.currency END,
                    principal_balance = CASE WHEN ? = 1 THEN excluded.principal_balance ELSE mortgages.principal_balance END,
                    interest_rate_pct = CASE WHEN ? = 1 THEN excluded.interest_rate_pct ELSE mortgages.interest_rate_pct END,
                    monthly_pi = CASE WHEN ? = 1 THEN excluded.monthly_pi ELSE mortgages.monthly_pi END,
                    monthly_escrow = CASE WHEN ? = 1 THEN excluded.monthly_escrow ELSE mortgages.monthly_escrow END,
                    escrow_balance = CASE WHEN ? = 1 THEN excluded.escrow_balance ELSE mortgages.escrow_balance END,
                    escrow_includes_tax = CASE WHEN ? = 1 THEN excluded.escrow_includes_tax ELSE mortgages.escrow_includes_tax END,
                    escrow_includes_insurance = CASE WHEN ? = 1 THEN excluded.escrow_includes_insurance ELSE mortgages.escrow_includes_insurance END,
                    maturity_date = CASE WHEN ? = 1 THEN excluded.maturity_date ELSE mortgages.maturity_date END,
                    origination_date = CASE WHEN ? = 1 THEN excluded.origination_date ELSE mortgages.origination_date END,
                    original_principal = CASE WHEN ? = 1 THEN excluded.original_principal ELSE mortgages.original_principal END,
                    balance_as_of = CASE WHEN ? = 1 THEN excluded.balance_as_of ELSE mortgages.balance_as_of END,
                    source_document_id = COALESCE(excluded.source_document_id, mortgages.source_document_id),
                    active = CASE WHEN ? = 1 THEN excluded.active ELSE mortgages.active END
                """,
                (
                    mid,
                    str(data["property_id"]).strip(),
                    data.get("servicer"),
                    portal_id,
                    loan_suffix,
                    str(data.get("currency") or "USD").strip().upper(),
                    principal_balance,
                    interest_rate_pct,
                    monthly_pi,
                    monthly_escrow,
                    escrow_balance,
                    int(True if data.get("escrow_includes_tax") is None else bool(data["escrow_includes_tax"])),
                    int(True if data.get("escrow_includes_insurance") is None else bool(data["escrow_includes_insurance"])),
                    data.get("maturity_date"),
                    origination_date,
                    original_principal,
                    incoming_as_of,
                    data.get("source_document_id"),
                    int(True if data.get("active") is None else bool(data["active"])),
                    int(has_servicer),
                    int(has_portal_id),
                    int(has_loan_suffix),
                    int(has_currency),
                    int(has_principal),
                    int(has_rate),
                    int(has_pi),
                    int(has_escrow),
                    int(has_escrow_bal),
                    int(has_escrow_tax),
                    int(has_escrow_ins),
                    int(has_maturity),
                    int(has_origination),
                    int(has_original_principal),
                    int(has_balance_as_of),
                    int(has_active),
                ),
            )
            return True

        if conn is not None:
            return _exec(conn)
        if monotonic_balance_date:
            with self.immediate_transaction() as c:
                return _exec(c)
        with self.connect() as c:
            return _exec(c)

    def get_mortgage(
        self,
        mortgage_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        sql = "SELECT * FROM mortgages WHERE id = ?"
        if conn is not None:
            row = conn.execute(sql, (mortgage_id,)).fetchone()
        else:
            with self.connect() as c:
                row = c.execute(sql, (mortgage_id,)).fetchone()
        return self._normalize_mortgage_row(row) if row else None

    def list_mortgages(
        self,
        *,
        property_id: str | None = None,
        active_only: bool = True,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("active = 1")
        if property_id:
            clauses.append("property_id = ?")
            params.append(property_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM mortgages {where} ORDER BY property_id, id"  # noqa: S608
        if conn is not None:
            rows = conn.execute(sql, params).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql, params).fetchall()
        return [self._normalize_mortgage_row(r) for r in rows]

    def delete_mortgage(
        self,
        mortgage_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        return self._delete_by_id("mortgages", mortgage_id, conn=conn)

    def upsert_property_cashflow(
        self,
        data: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        mo = str(data.get("month") or "").strip()
        if not re.match(r"^(?:19|20)\d{2}-(?:0[1-9]|1[0-2])$", mo):
            raise ValueError(f"month must be YYYY-MM with month 01..12, got '{mo}'.")
        params = (
            data["property_id"],
            mo,
            str(data.get("currency") or "USD").strip().upper(),
            _ensure_finite_float(data.get("gross_rent"), field="gross_rent", default=0.0, min_val=0.0, max_val=1e12),
            _ensure_finite_float(data.get("vacancy_loss"), field="vacancy_loss", default=0.0, min_val=0.0, max_val=1e12),
            _ensure_finite_float(data.get("management_fee"), field="management_fee", default=0.0, min_val=0.0, max_val=1e12),
            _ensure_finite_float(data.get("repairs_maintenance"), field="repairs_maintenance", default=0.0, min_val=0.0, max_val=1e12),
            _ensure_finite_float(data.get("capex"), field="capex", default=0.0, min_val=0.0, max_val=1e12),
            _ensure_finite_float(data.get("taxes_insurance_hoa"), field="taxes_insurance_hoa", default=0.0, min_val=0.0, max_val=1e12),
            _ensure_finite_float(data.get("utilities_other"), field="utilities_other", default=0.0, min_val=0.0, max_val=1e12),
            _ensure_finite_float(data.get("debt_service"), field="debt_service", default=0.0, min_val=0.0, max_val=1e12),
            _ensure_finite_float(data.get("owner_draw"), field="owner_draw", default=0.0, min_val=0.0, max_val=1e12),
            (
                _ensure_finite_float(data.get("beginning_reserve"), field="beginning_reserve", max_val=1e12)
                if data.get("beginning_reserve") is not None
                else None
            ),
            (
                _ensure_finite_float(data.get("ending_reserve"), field="ending_reserve", max_val=1e12)
                if data.get("ending_reserve") is not None
                else None
            ),
            int(bool(data.get("checksum_verified", False))),
            data.get("source", "manual"),
            data.get("source_document_id"),
        )
        sql = """
            INSERT INTO property_cashflows (
                property_id, month, currency, gross_rent, vacancy_loss,
                management_fee, repairs_maintenance, capex, taxes_insurance_hoa,
                utilities_other, debt_service, owner_draw, beginning_reserve,
                ending_reserve, checksum_verified, source, source_document_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(property_id, month, source) DO UPDATE SET
                currency = excluded.currency,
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
        """
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as c:
            c.execute(sql, params)

    def upsert_property_ledger_entry(
        self,
        data: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        """Atomically upsert a mortgage, HOA, or direct property ledger entry with deterministic deduplication."""
        prop_id = str(data["property_id"]).strip()
        raw_entry_date = str(data.get("entry_date") or "").strip()
        if not ISO_DATE_RE.match(raw_entry_date):
            raise ValueError(f"entry_date must be YYYY-MM-DD (got {data.get('entry_date')!r}).")
        try:
            date.fromisoformat(raw_entry_date)
        except ValueError as exc:
            raise ValueError(f"entry_date must be a valid YYYY-MM-DD calendar date (got {raw_entry_date!r}).") from exc
        entry_date = raw_entry_date

        raw_period_month = str(data.get("period_month") or entry_date[:7]).strip()
        if not re.match(r"^(?:19|20)\d{2}-(?:0[1-9]|1[0-2])$", raw_period_month):
            raise ValueError(f"period_month must be YYYY-MM with month 01..12 (got {raw_period_month!r}).")
        period_month = raw_period_month

        entry_type = str(data["entry_type"]).strip().lower()
        if entry_type not in ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES:
            raise ValueError(
                f"Unsupported entry_type '{entry_type}'. Expected one of {sorted(ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES)}."
            )

        mortgage_id = (str(data["mortgage_id"]).strip() or None) if data.get("mortgage_id") else None
        currency = str(data.get("currency") or "USD").strip().upper()
        if len(currency) != 3 or not currency.isalpha():
            raise ValueError(f"currency must be a 3-letter ISO-4217 code (got {currency!r}).")
        amount_total = round(
            _ensure_finite_float(data.get("amount_total"), field="amount_total", min_val=0.01, max_val=1e12),
            2,
        )
        principal_amount = round(
            _ensure_finite_float(data.get("principal_amount"), field="principal_amount", default=0.0, min_val=0.0, max_val=1e12),
            2,
        )
        interest_amount = round(
            _ensure_finite_float(data.get("interest_amount"), field="interest_amount", default=0.0, min_val=0.0, max_val=1e12),
            2,
        )
        escrow_amount = round(
            _ensure_finite_float(data.get("escrow_amount"), field="escrow_amount", default=0.0, min_val=0.0, max_val=1e12),
            2,
        )
        fee_amount = round(
            _ensure_finite_float(data.get("fee_amount"), field="fee_amount", default=0.0, min_val=0.0, max_val=1e12),
            2,
        )
        raw_end_bal = data.get("ending_balance")
        ending_balance = (
            round(_ensure_finite_float(raw_end_bal, field="ending_balance", min_val=-1e12, max_val=1e12), 2)
            if raw_end_bal is not None
            else None
        )
        payee = (str(data["payee"]).strip()[:120] or None) if data.get("payee") else None
        description = (str(data["description"]).strip()[:240] or None) if data.get("description") else None
        source = str(data.get("source") or "manual").strip()

        raw_ref = str(data.get("external_ref") or "").strip()
        if raw_ref:
            external_ref = raw_ref[:120]
        else:
            fp = (
                f"{prop_id}|{mortgage_id or ''}|{entry_date}|{entry_type}|"
                f"{amount_total:.2f}|{principal_amount:.2f}|{interest_amount:.2f}|{escrow_amount:.2f}|"
                f"{(payee or '').casefold()}|{(description or '').casefold()}"
            )
            external_ref = f"auto:{hashlib.sha256(fp.encode('utf-8')).hexdigest()[:24]}"

        params = (
            prop_id,
            mortgage_id,
            entry_date,
            period_month,
            entry_type,
            currency,
            amount_total,
            principal_amount,
            interest_amount,
            escrow_amount,
            fee_amount,
            ending_balance,
            payee,
            description,
            external_ref,
            source,
            data.get("source_document_id"),
        )
        sql = """
            INSERT INTO property_ledger_entries (
                property_id, mortgage_id, entry_date, period_month, entry_type,
                currency, amount_total, principal_amount, interest_amount,
                escrow_amount, fee_amount, ending_balance, payee, description,
                external_ref, source, source_document_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(property_id, entry_date, entry_type, external_ref) DO UPDATE SET
                mortgage_id = COALESCE(excluded.mortgage_id, property_ledger_entries.mortgage_id),
                period_month = excluded.period_month,
                currency = excluded.currency,
                amount_total = excluded.amount_total,
                principal_amount = excluded.principal_amount,
                interest_amount = excluded.interest_amount,
                escrow_amount = excluded.escrow_amount,
                fee_amount = excluded.fee_amount,
                ending_balance = COALESCE(excluded.ending_balance, property_ledger_entries.ending_balance),
                payee = COALESCE(excluded.payee, property_ledger_entries.payee),
                description = COALESCE(excluded.description, property_ledger_entries.description),
                source = excluded.source,
                source_document_id = COALESCE(excluded.source_document_id, property_ledger_entries.source_document_id)
        """

        def _exec(c: sqlite3.Connection) -> int:
            c.execute(sql, params)
            row = c.execute(
                """
                SELECT id FROM property_ledger_entries
                WHERE property_id = ? AND entry_date = ? AND entry_type = ? AND external_ref = ?
                """,
                (prop_id, entry_date, entry_type, external_ref),
            ).fetchone()
            if row is None:
                raise RuntimeError("Property ledger entry missing after upsert.")
            return int(row["id"])

        if conn is not None:
            return _exec(conn)
        with self.connect() as c:
            return _exec(c)

    def list_property_ledger_entries(
        self,
        *,
        property_id: str | None = None,
        entry_type: str | None = None,
        start_month: str | None = None,
        end_month: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if property_id:
            clauses.append("ple.property_id = ?")
            params.append(property_id)
        if entry_type:
            clauses.append("ple.entry_type = ?")
            params.append(entry_type.strip().lower())
        if start_month:
            clauses.append("ple.period_month >= ?")
            params.append(start_month)
        if end_month:
            clauses.append("ple.period_month <= ?")
            params.append(end_month)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT ple.*, d.filename AS doc_filename, d.source_url AS doc_source_url
            FROM property_ledger_entries ple
            LEFT JOIN ingested_documents d ON d.id = ple.source_document_id
            {where}
            ORDER BY ple.entry_date DESC, ple.id DESC
        """  # noqa: S608
        if conn is not None:
            rows = conn.execute(sql, params).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def delete_property_ledger_entry(
        self,
        entry_id: int,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        return self._delete_by_id("property_ledger_entries", entry_id, conn=conn)

    def list_sold_properties(self, *, include_disposed_date: bool = False) -> list[dict[str, Any]]:
        """Return `id`, `name`, and `property_role` (and optionally `disposed_date`) of sold properties.

        Sold means `active = 0`, or a scheduled `disposed_date` that has been reached.
        """
        cols = "id, name, property_role, disposed_date" if include_disposed_date else "id, name, property_role"
        with self.connect() as c:
            rows = c.execute(
                f"SELECT {cols} FROM properties WHERE active = 0 OR {_PROPERTY_SALE_REACHED_SQL} ORDER BY name, id"  # noqa: S608
            ).fetchall()
        return [dict(r) for r in rows]

    def list_properties_with_mortgages(
        self,
        *,
        active_only: bool = True,
        include_inactive_mortgages: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        prop_where = f"WHERE active = 1 AND NOT {_PROPERTY_SALE_REACHED_SQL}" if active_only else ""
        mtg_where = "" if include_inactive_mortgages else "WHERE active = 1"

        def _query(c: sqlite3.Connection) -> list[dict[str, Any]]:
            props = [
                self._normalize_property_row(r)
                for r in c.execute(f"SELECT * FROM properties {prop_where} ORDER BY property_role, name").fetchall()  # noqa: S608
            ]
            mortgages = [
                self._normalize_mortgage_row(r)
                for r in c.execute(f"SELECT * FROM mortgages {mtg_where} ORDER BY id").fetchall()  # noqa: S608
            ]
            by_prop: dict[str, list[dict[str, Any]]] = {}
            for m in mortgages:
                by_prop.setdefault(str(m["property_id"]), []).append(m)
            for p in props:
                p["mortgages"] = by_prop.get(str(p["id"]), [])
            return props

        if conn is not None:
            return _query(conn)
        with self.connect() as c:
            return _query(c)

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

    def count_ingested_documents(
        self,
        status: str | None = None,
        *,
        document_ids: Sequence[int] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if document_ids is not None:
            unique_ids = list(dict.fromkeys(int(i) for i in document_ids))
            if not unique_ids:
                return 0
            placeholders = ",".join("?" for _ in unique_ids)
            clauses.append(f"id IN ({placeholders})")
            params.extend(unique_ids)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT COUNT(*) FROM ingested_documents {where}"  # noqa: S608
        if conn is not None:
            row = conn.execute(sql, params).fetchone()
        else:
            with self.connect() as c:
                row = c.execute(sql, params).fetchone()
        return int(row[0]) if row else 0

    def count_ingested_documents_by_status(
        self,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, int]:
        counts: dict[str, int] = {"parsed": 0, "needs_review": 0, "ignored": 0}
        sql = "SELECT status, COUNT(*) AS cnt FROM ingested_documents GROUP BY status"
        if conn is not None:
            rows = conn.execute(sql).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql).fetchall()
        total = 0
        for r in rows:
            st = str(r["status"] or "")
            cnt = int(r["cnt"] or 0)
            counts[st] = cnt
            total += cnt
        counts["total"] = total
        return counts

    def bulk_update_ingested_document_status(
        self,
        document_ids: Sequence[int],
        *,
        status: str,
        allowed_from_statuses: Sequence[str] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        unique_ids = list(dict.fromkeys(int(i) for i in document_ids))
        if not unique_ids:
            return 0
        id_placeholders = ",".join("?" for _ in unique_ids)
        params: list[Any] = [status, *unique_ids]
        sql = f"UPDATE ingested_documents SET status = ? WHERE id IN ({id_placeholders})"  # noqa: S608
        if allowed_from_statuses:
            from_list = list(dict.fromkeys(str(s) for s in allowed_from_statuses))
            st_placeholders = ",".join("?" for _ in from_list)
            sql += f" AND status IN ({st_placeholders})"
            params.extend(from_list)
        if conn is not None:
            cur = conn.execute(sql, params)
            return int(cur.rowcount)
        with self.connect() as c:
            cur = c.execute(sql, params)
            return int(cur.rowcount)

    def list_ingested_documents(
        self,
        limit: int = 50,
        status: str | None = None,
        *,
        document_ids: Sequence[int] | None = None,
        offset: int = 0,
        include_preview: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        cols = (
            "*"
            if include_preview
            else "id, source_type, external_id, source_url, folder_id, filename, mime_type, "
            "file_hash_sha256, modified_time, parser_used, status, extracted_summary_json, ingested_at"
        )
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if document_ids is not None:
            unique_ids = list(dict.fromkeys(int(i) for i in document_ids))
            if not unique_ids:
                return []
            placeholders = ",".join("?" for _ in unique_ids)
            clauses.append(f"id IN ({placeholders})")
            params.extend(unique_ids)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, max(0, int(offset))])
        sql = f"SELECT {cols} FROM ingested_documents {where} ORDER BY ingested_at DESC, id DESC LIMIT ? OFFSET ?"  # noqa: S608
        if conn is not None:
            rows = conn.execute(sql, params).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql, params).fetchall()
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

    def get_latest_fx_rate(
        self,
        base_currency: str = "EUR",
        quote_currency: str = "USD",
        *,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[float, str]:
        """Return (rate, as_of_date) where rate = quote_currency per 1 base_currency.

        Resolves in order: direct ``(b, q)`` row, inverse ``(q, b)`` row, USD cross-rate when
        both legs are cached, deterministic fallback for supported display currencies
        (``USD``, ``EUR``, ``GBP``, ``CHF``, ``JPY``), and ``(1.0, "missing")`` for other
        uncached currencies so callers can surface a clear missing-FX warning.
        """
        b, q = base_currency.upper(), quote_currency.upper()
        if b == q:
            return 1.0, utc_now_iso()[:10]
        with self._use_conn(conn) as c:
            def _lookup_one(src: str, dst: str) -> sqlite3.Row | None:
                return c.execute(
                    """
                    SELECT rate, as_of_date, base_currency, quote_currency FROM fx_rates
                    WHERE UPPER(base_currency) = ? AND UPPER(quote_currency) = ?
                      AND typeof(rate) IN ('integer', 'real')
                      AND rate > 0 AND rate < 1e308
                    ORDER BY as_of_date DESC,
                             (CASE WHEN base_currency = UPPER(base_currency) AND quote_currency = UPPER(quote_currency) THEN 0 ELSE 1 END) ASC
                    LIMIT 1
                    """,
                    (src, dst),
                ).fetchone()

            def _lookup_direct_or_inv(src: str, dst: str) -> tuple[float, str] | None:
                row = _lookup_one(src, dst)
                if row is not None:
                    r_val = float(row["rate"])
                    if math.isfinite(r_val) and r_val > 0.0:
                        return r_val, str(row["as_of_date"])
                inv = _lookup_one(dst, src)
                if inv is not None:
                    inv_val = float(inv["rate"])
                    if math.isfinite(inv_val) and inv_val > 0.0:
                        return 1.0 / inv_val, str(inv["as_of_date"])
                return None

            direct = _lookup_direct_or_inv(b, q)
            if direct is not None:
                return direct

            if b != "USD" and q != "USD":
                b_usd = _lookup_direct_or_inv(b, "USD")
                q_usd = _lookup_direct_or_inv(q, "USD")
                if b_usd is not None and q_usd is not None and q_usd[0] > 0:
                    return b_usd[0] / q_usd[0], min(b_usd[1], q_usd[1])

        return _fallback_fx_rate(b, q)

    def get_display_fx_rates(
        self,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[dict[str, float], dict[str, str]]:
        """Return ``(rates_usd_per_ccy, as_of_by_ccy)`` for every supported display currency."""
        rates: dict[str, float] = {}
        as_of_map: dict[str, str] = {}
        with self._use_conn(conn) as c:
            for ccy in DISPLAY_CURRENCY_ORDER:
                try:
                    rate, as_of = self.get_latest_fx_rate(ccy, "USD", conn=c)
                except TypeError:
                    rate, as_of = self.get_latest_fx_rate(ccy, "USD")
                if not math.isfinite(rate) or rate <= 0.0:
                    rate = DEFAULT_FX_USD_PER_CCY.get(ccy, 1.0)
                    as_of = "fallback"
                rates[ccy] = round(rate, 8)
                as_of_map[ccy] = as_of
        return rates, as_of_map

    def list_fx_rates_to_usd(
        self,
        currency: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Return chronological FX history normalized to USD per 1 unit of ``currency``."""
        ccy = currency.upper()
        if ccy == "USD":
            return []
        with self._use_conn(conn) as c:
            rows = c.execute(
                """
                SELECT as_of_date, base_currency, quote_currency, rate, source
                FROM fx_rates
                WHERE (base_currency = ? AND quote_currency = 'USD')
                   OR (base_currency = 'USD' AND quote_currency = ?)
                ORDER BY as_of_date ASC
                """,
                (ccy, ccy),
            ).fetchall()
        by_date: dict[str, dict[str, Any]] = {}
        for r in rows:
            raw_rate = float(r["rate"])
            if not math.isfinite(raw_rate) or raw_rate <= 1e-9:
                continue
            dt_s = str(r["as_of_date"])[:10]
            if str(r["base_currency"]).upper() == ccy:
                # Direct row takes precedence over an inverse row on the same date.
                by_date[dt_s] = {"as_of_date": dt_s, "rate": raw_rate, "source": str(r["source"])}
            elif dt_s not in by_date:
                by_date[dt_s] = {"as_of_date": dt_s, "rate": 1.0 / raw_rate, "source": str(r["source"])}
        return [by_date[d] for d in sorted(by_date)]

    def make_fx_converter(self, *, conn: sqlite3.Connection | None = None) -> LatestFxConverter:
        """Load the latest cached FX rate per pair once and return an in-memory converter."""
        latest_by_pair: dict[tuple[str, str], tuple[float, str]] = {}
        with self._use_conn(conn) as c:
            rows = c.execute(
                """
                SELECT base_currency, quote_currency, rate, as_of_date
                FROM (
                    SELECT base_currency, quote_currency, rate, as_of_date,
                           ROW_NUMBER() OVER (
                               PARTITION BY UPPER(base_currency), UPPER(quote_currency)
                               ORDER BY as_of_date DESC,
                                        (CASE WHEN base_currency = UPPER(base_currency) AND quote_currency = UPPER(quote_currency) THEN 0 ELSE 1 END) ASC
                           ) AS rn
                    FROM fx_rates
                    WHERE typeof(rate) IN ('integer', 'real')
                      AND rate > 0 AND rate < 1e308
                )
                WHERE rn = 1
                """
            ).fetchall()
        for r in rows:
            rate = float(r["rate"])
            if not math.isfinite(rate) or rate <= 0.0:
                continue
            latest_by_pair[(str(r["base_currency"]).upper(), str(r["quote_currency"]).upper())] = (
                rate,
                str(r["as_of_date"]),
            )
        return LatestFxConverter(latest_by_pair)

    def convert_to_usd(
        self,
        amount_local: float,
        currency: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[float, str | None]:
        """Convert any currency to USD using cached `fx_rates`, returning `(usd_value, warning)`."""
        ccy = currency.upper()
        if ccy == "USD":
            return amount_local, None
        rate, as_of = self.get_latest_fx_rate(ccy, "USD", conn=conn)
        return _convert_amount_to_usd(amount_local, ccy, rate, as_of)

    def list_fx_rates(
        self,
        base_currency: str = "EUR",
        quote_currency: str = "USD",
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        with self._use_conn(conn) as c:
            rows = c.execute(
                """
                SELECT as_of_date, rate, source FROM fx_rates
                WHERE base_currency = ? AND quote_currency = ?
                ORDER BY as_of_date ASC
                """,
                (base_currency.upper(), quote_currency.upper()),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_all_fx_rates(self, *, conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        """Return all cached ``fx_rates`` rows ordered chronologically by ``as_of_date``."""
        with self._use_conn(conn) as c:
            rows = c.execute(
                "SELECT base_currency, quote_currency, as_of_date, rate, source FROM fx_rates ORDER BY as_of_date ASC"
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

    def upsert_net_worth_snapshot(
        self,
        data: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        cov_json = data.get("coverage_json")
        if cov_json is None and isinstance(data.get("coverage"), dict):
            cov_json = json.dumps(data["coverage"], separators=(",", ":"))
        params = (
            data["as_of_date"],
            float(data["fx_usd_per_eur"]),
            float(data.get("brokers_usd", 0.0)),
            float(data.get("retirement_usd", 0.0)),
            float(data.get("cash_usd", 0.0)),
            float(data.get("primary_residence_net_usd", 0.0)),
            float(data.get("rental_real_estate_net_usd", 0.0)),
            float(data.get("total_debt_usd", 0.0)),
            float(data.get("total_usd", 0.0)),
            float(data.get("total_eur", 0.0)),
            data.get("source", "computed"),
            cov_json,
        )
        sql = """
            INSERT INTO net_worth_snapshots (
                as_of_date, fx_usd_per_eur, brokers_usd, retirement_usd, cash_usd,
                primary_residence_net_usd, rental_real_estate_net_usd,
                total_debt_usd, total_usd, total_eur, source, coverage_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(as_of_date) DO UPDATE SET
                fx_usd_per_eur = excluded.fx_usd_per_eur,
                brokers_usd = excluded.brokers_usd,
                retirement_usd = excluded.retirement_usd,
                cash_usd = excluded.cash_usd,
                primary_residence_net_usd = excluded.primary_residence_net_usd,
                rental_real_estate_net_usd = excluded.rental_real_estate_net_usd,
                total_debt_usd = excluded.total_debt_usd,
                total_usd = excluded.total_usd,
                total_eur = excluded.total_eur,
                source = excluded.source,
                coverage_json = COALESCE(excluded.coverage_json, net_worth_snapshots.coverage_json)
        """
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as c:
            c.execute(sql, params)

    def has_reconstructed_snapshots(self) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM net_worth_snapshots WHERE source = 'reconstructed' LIMIT 1"
            ).fetchone()
        return row is not None

    def replace_reconstructed_snapshots(
        self,
        snapshots: list[dict[str, Any]],
        *,
        overwrite_bootstrap: bool = False,
        today_str: str | None = None,
        keep_dates: set[str] | None = None,
    ) -> int:
        """Atomically replace reconstructed/stale-onboarding snapshots while protecting bootstrap/demo rows.

        Reconstructed rows are derived, so all of them are replaced. Recorded rows (`computed`, plus the imported
        ones when `overwrite_bootstrap`) cannot be regenerated: they are only removed from the first rebuilt date
        onward, and never on `keep_dates`.
        """
        keep = set(keep_dates or ())
        end_excl = today_str or "9999-12-31"
        with self.immediate_transaction() as conn:
            conn.execute(
                "DELETE FROM net_worth_snapshots WHERE as_of_date < ? AND source = 'reconstructed'",
                (end_excl,),
            )
            if snapshots:
                first_rebuilt = min(str(s["as_of_date"]) for s in snapshots)
                source_filter = "source != 'demo'" if overwrite_bootstrap else "source = 'computed'"
                stale = conn.execute(
                    f"SELECT as_of_date FROM net_worth_snapshots WHERE as_of_date >= ? AND as_of_date < ? AND {source_filter}",  # noqa: S608
                    (first_rebuilt, end_excl),
                ).fetchall()
                conn.executemany(
                    "DELETE FROM net_worth_snapshots WHERE as_of_date = ?",
                    [(r["as_of_date"],) for r in stale if str(r["as_of_date"]) not in keep],
                )

            protected_sources = ("demo",) if overwrite_bootstrap else ("sheets_bootstrap", "demo")
            placeholders = ",".join("?" for _ in protected_sources)
            rows = conn.execute(
                f"SELECT as_of_date FROM net_worth_snapshots WHERE source IN ({placeholders})",  # noqa: S608
                protected_sources,
            ).fetchall()
            protected_dates = {str(r["as_of_date"]) for r in rows} | keep

            written = 0
            for snap in snapshots:
                dt = str(snap["as_of_date"])
                if dt in protected_dates:
                    continue
                self.upsert_net_worth_snapshot(snap, conn=conn)
                written += 1
            return written

    # ── Historical Net Worth Reconstruction Tables (Schema v7) ────────────

    def upsert_fx_rates_bulk(
        self,
        rows: list[tuple[str, str, str, float, str]],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        if not rows:
            return 0
        sql = """
            INSERT INTO fx_rates(as_of_date, base_currency, quote_currency, rate, source)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(as_of_date, base_currency, quote_currency) DO UPDATE SET
                rate = excluded.rate,
                source = excluded.source
        """
        cleaned = [
            (str(d)[:10], str(b).upper(), str(q).upper(), float(r), str(s))
            for d, b, q, r, s in rows
            if math.isfinite(float(r)) and float(r) > 1e-9
        ]
        if not cleaned:
            return 0
        if conn is not None:
            conn.executemany(sql, cleaned)
            return len(cleaned)
        with self.connect() as c:
            c.executemany(sql, cleaned)
            return len(cleaned)

    def upsert_account_balance_history(
        self,
        data: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        raw_date = str(data.get("as_of_date") or "").strip()[:10]
        if not ISO_DATE_RE.match(raw_date):
            raise ValueError(f"as_of_date must be YYYY-MM-DD (got {data.get('as_of_date')!r}).")
        date.fromisoformat(raw_date)
        ccy = str(data.get("currency") or "USD").strip().upper()
        raw_cash = data.get("cash_balance_local") if data.get("cash_balance_local") is not None else data.get("cash_local")
        raw_hold = data.get("holdings_value_local") if data.get("holdings_value_local") is not None else data.get("holdings_local")
        raw_total = data.get("total_value_local") if data.get("total_value_local") is not None else data.get("total_local")
        cash_bal = _ensure_finite_float(raw_cash, field="cash_balance_local", default=0.0, min_val=-1e12, max_val=1e12)
        hold_val = _ensure_finite_float(raw_hold, field="holdings_value_local", default=0.0, min_val=-1e12, max_val=1e12)
        total_val = _ensure_finite_float(
            raw_total,
            field="total_value_local",
            default=cash_bal + hold_val,
            min_val=-1e12,
            max_val=1e12,
        )
        params = (
            str(data["account_id"]).strip(),
            raw_date,
            ccy,
            round(cash_bal, 2),
            round(hold_val, 2),
            round(total_val, 2),
            str(data.get("source") or "manual").strip(),
            data.get("source_document_id"),
        )
        sql = """
            INSERT INTO account_balance_history (
                account_id, as_of_date, currency, cash_balance_local,
                holdings_value_local, total_value_local, source, source_document_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, as_of_date, source) DO UPDATE SET
                currency = excluded.currency,
                cash_balance_local = excluded.cash_balance_local,
                holdings_value_local = excluded.holdings_value_local,
                total_value_local = excluded.total_value_local,
                source_document_id = COALESCE(excluded.source_document_id, account_balance_history.source_document_id)
        """
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as c:
            c.execute(sql, params)

    def list_account_balance_history(
        self,
        *,
        account_id: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        if start_date:
            clauses.append("as_of_date >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("as_of_date <= ?")
            params.append(end_date)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM account_balance_history {where} ORDER BY account_id ASC, as_of_date ASC, id ASC"  # noqa: S608
        if conn is not None:
            rows = conn.execute(sql, params).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def upsert_security_prices_bulk(
        self,
        rows: list[tuple[str, str, float, float | None, str, str]],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        if not rows:
            return 0
        sql = """
            INSERT INTO security_prices(symbol, as_of_date, close_price, adj_close, currency, source)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, as_of_date) DO UPDATE SET
                close_price = excluded.close_price,
                adj_close = COALESCE(excluded.adj_close, security_prices.adj_close),
                currency = excluded.currency,
                source = excluded.source
        """
        cleaned: list[tuple[str, str, float, float | None, str, str]] = []
        for sym, dt, close_px, adj_px, ccy, src in rows:
            if not math.isfinite(float(close_px)) or float(close_px) <= 1e-9:
                continue
            adj_val = float(adj_px) if (adj_px is not None and math.isfinite(float(adj_px)) and float(adj_px) > 1e-9) else None
            cleaned.append((str(sym).strip(), str(dt)[:10], float(close_px), adj_val, str(ccy or "USD").upper(), str(src)))
        if not cleaned:
            return 0
        if conn is not None:
            conn.executemany(sql, cleaned)
            return len(cleaned)
        with self.connect() as c:
            c.executemany(sql, cleaned)
            return len(cleaned)

    def list_security_prices(
        self,
        symbol: str | None = None,
        *,
        start_date: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol)
        if start_date:
            clauses.append("as_of_date >= ?")
            params.append(start_date)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM security_prices {where} ORDER BY symbol ASC, as_of_date ASC",  # noqa: S608
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_security_splits_bulk(
        self,
        rows: list[tuple[str, str, float, str]],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        if not rows:
            return 0
        sql = """
            INSERT INTO security_splits(symbol, split_date, ratio, source)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(symbol, split_date) DO UPDATE SET
                ratio = excluded.ratio,
                source = excluded.source
        """
        cleaned = [
            (str(sym).strip(), str(dt)[:10], float(ratio), str(src or "yfinance"))
            for sym, dt, ratio, src in rows
            if math.isfinite(float(ratio)) and float(ratio) > 1e-9 and abs(float(ratio) - 1.0) > 1e-9
        ]
        if not cleaned:
            return 0
        if conn is not None:
            conn.executemany(sql, cleaned)
            return len(cleaned)
        with self.connect() as c:
            c.executemany(sql, cleaned)
            return len(cleaned)

    def list_security_splits(self, symbol: str | None = None) -> list[dict[str, Any]]:
        where = "WHERE symbol = ?" if symbol else ""
        params: list[Any] = [symbol] if symbol else []
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM security_splits {where} ORDER BY symbol ASC, split_date ASC",  # noqa: S608
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_property_valuation(
        self,
        data: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        raw_date = str(data.get("as_of_date") or "").strip()[:10]
        if not ISO_DATE_RE.match(raw_date):
            raise ValueError(f"as_of_date must be YYYY-MM-DD (got {data.get('as_of_date')!r}).")
        date.fromisoformat(raw_date)
        val_local = _ensure_finite_float(data.get("value_local"), field="value_local", min_val=0.0, max_val=1e12)
        params = (
            str(data["property_id"]).strip(),
            raw_date,
            round(val_local, 2),
            str(data.get("currency") or "USD").strip().upper(),
            str(data.get("source") or "manual").strip(),
            (str(data["notes"]).strip()[:240] or None) if data.get("notes") else None,
        )
        sql = """
            INSERT INTO property_valuations (
                property_id, as_of_date, value_local, currency, source, notes
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(property_id, as_of_date) DO UPDATE SET
                value_local = excluded.value_local,
                currency = excluded.currency,
                source = excluded.source,
                notes = COALESCE(excluded.notes, property_valuations.notes)
        """
        if conn is not None:
            conn.execute(sql, params)
            return
        with self.connect() as c:
            c.execute(sql, params)

    def list_property_valuations(
        self,
        *,
        property_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        where = "WHERE property_id = ?" if property_id else ""
        params: list[Any] = [property_id] if property_id else []
        sql = f"SELECT * FROM property_valuations {where} ORDER BY property_id ASC, as_of_date ASC"  # noqa: S608
        if conn is not None:
            rows = conn.execute(sql, params).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def list_all_holdings_history(self, *, primary_only: bool = True) -> list[dict[str, Any]]:
        dedup_clause = "AND a.is_dedup_primary = 1 AND a.include_in_net_worth = 1" if primary_only else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT h.*, a.account_type, a.tax_bucket, a.institution_id, a.currency AS account_currency
                FROM holdings h
                JOIN accounts a ON a.id = h.account_id
                WHERE a.active = 1 {dedup_clause}
                ORDER BY h.account_id ASC, h.as_of_date ASC, h.normalized_ticker ASC
                """,  # noqa: S608
            ).fetchall()
        return [dict(r) for r in rows]

    def list_all_tax_lots(self, *, primary_only: bool = True) -> list[dict[str, Any]]:
        dedup_clause = "AND a.is_dedup_primary = 1 AND a.include_in_net_worth = 1" if primary_only else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT tl.*, a.account_type, a.institution_id, a.currency AS account_currency
                FROM tax_lots tl
                JOIN accounts a ON a.id = tl.account_id
                WHERE a.active = 1 {dedup_clause}
                ORDER BY tl.account_id ASC, tl.acquired_date ASC, tl.id ASC
                """,  # noqa: S608
            ).fetchall()
        return [dict(r) for r in rows]

    def list_all_property_cashflows(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM property_cashflows ORDER BY property_id ASC, month ASC"
            ).fetchall()
        return [dict(r) for r in rows]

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

    # ── Engine-Oriented Typed Read Helpers ────────────────────────────────

    def list_property_cashflows_with_documents(
        self,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Return all ``property_cashflows`` joined with their source document filename/URL."""
        with self._use_conn(conn) as c:
            rows = c.execute(
                """
                SELECT pc.*, d.filename AS doc_filename, d.source_url AS doc_source_url
                FROM property_cashflows pc
                LEFT JOIN ingested_documents d ON d.id = pc.source_document_id
                ORDER BY pc.month DESC, pc.id DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def list_property_bank_transactions(
        self,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Return active, dedup-primary, non-internal ``rent``/``property_expense`` bank transactions."""
        with self._use_conn(conn) as c:
            rows = c.execute(
                """
                SELECT t.property_id, t.booking_date, t.amount_local, t.currency, t.tx_type
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                WHERE t.property_id IS NOT NULL
                  AND t.is_internal_transfer = 0
                  AND t.tx_type IN ('rent', 'property_expense')
                  AND a.active = 1
                  AND a.is_dedup_primary = 1
                ORDER BY t.booking_date DESC, t.id DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def list_closed_tax_lots(
        self,
        *,
        start_date: str,
        end_date: str,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Return closed tax lots in active, included, taxable dedup-primary accounts for a date range."""
        with self._use_conn(conn) as c:
            rows = c.execute(
                """
                SELECT tl.id, tl.normalized_ticker, tl.acquired_date, tl.disposed_date,
                       tl.cost_basis_usd, tl.proceeds_usd
                FROM tax_lots tl
                JOIN accounts a ON a.id = tl.account_id
                WHERE tl.is_open = 0
                  AND a.active = 1
                  AND a.is_dedup_primary = 1
                  AND a.include_in_net_worth = 1
                  AND a.tax_bucket = 'taxable'
                  AND tl.disposed_date IS NOT NULL
                  AND tl.disposed_date >= ?
                  AND tl.disposed_date <= ?
                """,
                (start_date, end_date),
            ).fetchall()
        return [dict(r) for r in rows]
