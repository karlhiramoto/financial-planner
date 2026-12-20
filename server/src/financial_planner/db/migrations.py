"""Canonical SQLite schema inspection and idempotent migration engine.

Single source of truth for schema versions (`v0`/`v1` -> `v2` -> `v3` -> `v4` -> `v5` -> `v6` -> `v7` -> `v8`),
shared by both `LedgerRepository._init_schema()` at startup and the staged backup
importer (`backup.py`) when inspecting or upgrading legacy database exports.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
CURRENT_SCHEMA_VERSION = 8
SQLITE_MAGIC_HEADER = b"SQLite format 3\x00"
MAX_INSPECTABLE_DB_BYTES = 250 * 1024 * 1024  # 250 MiB defensive cap
REQUIRED_CORE_TABLES = frozenset({"institutions", "accounts"})

_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([a-zA-Z0-9_]+)",
    re.IGNORECASE,
)
_CREATE_INDEX_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+([a-zA-Z0-9_]+)",
    re.IGNORECASE,
)
_CREATE_VIRTUAL_TABLE_RE = re.compile(r"\bVIRTUAL\s+TABLE\b", re.IGNORECASE)
_UNSAFE_DDL_GADGET_RE = re.compile(
    r"(--|/\*|\bCHECK\s*\(|\bGENERATED\s+ALWAYS\b|\bDEFAULT\s*\()",
    re.IGNORECASE,
)
_IF_NOT_EXISTS_RE = re.compile(r"\bIF\s+NOT\s+EXISTS\s+", re.IGNORECASE)

_ALLOWED_INSPECT_PRAGMAS = frozenset(
    {"trusted_schema", "query_only", "integrity_check", "foreign_key_check", "table_info", "table_xinfo"}
)


def _normalize_index_sql(sql: str) -> str:
    cleaned = _IF_NOT_EXISTS_RE.sub("", sql.strip().rstrip(";"))
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _readonly_inspect_authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    dbname: str | None,
    source: str | None,
) -> int:
    """Strictly read-only SQLite authorizer blocking ATTACH, writes, and unsafe PRAGMAs."""
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        pragma_name = (arg1 or "").strip().lower()
        if pragma_name in _ALLOWED_INSPECT_PRAGMAS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


class UnsupportedSchemaVersionError(ValueError):
    """Raised when a SQLite database has a newer schema version than this app supports."""

    def __init__(self, detected_version: int, supported_version: int = CURRENT_SCHEMA_VERSION) -> None:
        self.detected_version = detected_version
        self.supported_version = supported_version
        super().__init__(
            f"Database uses schema v{detected_version}, which is newer than this Financial Planner "
            f"build (supports up to v{supported_version}). Update Financial Planner before importing."
        )


def _split_schema_ddl(ddl_text: str) -> tuple[list[str], list[str], frozenset[str], frozenset[str]]:
    """Split canonical `schema.sql` into table DDLs and index DDLs preserving exact order."""
    table_stmts: list[str] = []
    index_stmts: list[str] = []
    tables: set[str] = set()
    indexes: set[str] = set()

    # Strip single-line SQL comments before splitting on semicolons.
    cleaned_lines = []
    for line in ddl_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("--"):
            continue
        cleaned_lines.append(line)
    cleaned_sql = "\n".join(cleaned_lines)

    for raw_stmt in cleaned_sql.split(";"):
        stmt = raw_stmt.strip()
        if not stmt or stmt.upper().startswith("PRAGMA "):
            continue
        tbl_match = _CREATE_TABLE_RE.search(stmt)
        if tbl_match:
            tables.add(tbl_match.group(1))
            table_stmts.append(stmt + ";")
            continue
        idx_match = _CREATE_INDEX_RE.search(stmt)
        if idx_match:
            indexes.add(idx_match.group(1))
            index_stmts.append(stmt + ";")
            continue

    return table_stmts, index_stmts, frozenset(tables), frozenset(indexes)


TABLE_DDL_STATEMENTS, INDEX_DDL_STATEMENTS, CANONICAL_TABLES, CANONICAL_INDEXES = _split_schema_ddl(
    SCHEMA_PATH.read_text(encoding="utf-8")
)

CANONICAL_INDEX_SQL_BY_NAME: dict[str, str] = {}
for _idx_stmt in INDEX_DDL_STATEMENTS:
    _m = _CREATE_INDEX_RE.search(_idx_stmt)
    if _m:
        CANONICAL_INDEX_SQL_BY_NAME[_m.group(1)] = _normalize_index_sql(_idx_stmt)


def _compute_canonical_columns_by_table() -> dict[str, frozenset[str]]:
    """Derive exact canonical column sets from `TABLE_DDL_STATEMENTS` once at import time."""
    mem = sqlite3.connect(":memory:")
    try:
        for stmt in TABLE_DDL_STATEMENTS:
            mem.execute(stmt)
        out: dict[str, frozenset[str]] = {}
        for tbl in CANONICAL_TABLES:
            cols = {str(r[1]) for r in mem.execute(f"PRAGMA table_info({tbl})").fetchall()}  # noqa: S608
            out[tbl] = frozenset(cols)
        return out
    finally:
        mem.close()


CANONICAL_COLUMNS_BY_TABLE: dict[str, frozenset[str]] = _compute_canonical_columns_by_table()

@dataclass(frozen=True)
class _ColumnMigration:
    table: str
    columns: tuple[tuple[str, str], ...]
    inspect_label: str


@dataclass(frozen=True)
class _MigrationStep:
    version: int
    label: str
    tables: tuple[str, ...] = ()
    table_kind_label: str = "table(s)"
    column_groups: tuple[_ColumnMigration, ...] = ()
    record_when_below_label: str | None = None
    stamp_on_apply: bool = True


# Single declarative source of truth for schema migrations v1 -> CURRENT_SCHEMA_VERSION (v8).
# Drives `MIGRATABLE_ADDITIVE_COLUMNS_BY_TABLE`, `run_schema_migrations`, and `inspect_sqlite_database`.
MIGRATION_STEPS: tuple[_MigrationStep, ...] = (
    _MigrationStep(
        version=2,
        label="v1 -> v2",
        column_groups=(
            _ColumnMigration(
                table="transactions",
                columns=(("category_locked", "INTEGER NOT NULL DEFAULT 0"),),
                inspect_label="transactions.category_locked column",
            ),
        ),
    ),
    _MigrationStep(
        version=3,
        label="v2 -> v3",
        column_groups=(
            _ColumnMigration(
                table="accounts",
                columns=(
                    ("display_name", "TEXT"),
                    ("account_type_locked", "INTEGER NOT NULL DEFAULT 0"),
                    ("institution_locked", "INTEGER NOT NULL DEFAULT 0"),
                    ("origin_institution_id", "TEXT"),
                ),
                inspect_label="sync-safe account override columns",
            ),
        ),
    ),
    _MigrationStep(
        version=4,
        label="v3 -> v4",
        tables=("ticker_categories",),
        table_kind_label="ticker_categories table",
        record_when_below_label="Recorded ticker_categories schema migration",
    ),
    _MigrationStep(
        version=5,
        label="v4 -> v5",
        column_groups=(
            _ColumnMigration(
                table="holdings",
                columns=(
                    ("raw_asset_class", "TEXT"),
                    ("source_category", "TEXT"),
                ),
                inspect_label="holdings classification columns",
            ),
        ),
        record_when_below_label="Recorded holdings classification schema migration",
    ),
    _MigrationStep(
        version=6,
        label="v5 -> v6",
        tables=("property_portals", "property_ledger_entries"),
        table_kind_label="real-estate table(s)",
        column_groups=(
            _ColumnMigration(
                table="properties",
                columns=(
                    ("pm_portal_id", "TEXT REFERENCES property_portals(id) ON DELETE SET NULL"),
                    ("hoa_portal_id", "TEXT REFERENCES property_portals(id) ON DELETE SET NULL"),
                    ("hoa_name", "TEXT"),
                    ("hoa_billing_frequency", "TEXT NOT NULL DEFAULT 'monthly'"),
                    ("hoa_paid_by", "TEXT NOT NULL DEFAULT 'auto'"),
                    ("tax_insurance_paid_by", "TEXT NOT NULL DEFAULT 'auto'"),
                    ("statement_match_aliases_json", "TEXT NOT NULL DEFAULT '[]'"),
                ),
                inspect_label="properties portal/HOA columns",
            ),
            _ColumnMigration(
                table="mortgages",
                columns=(
                    ("portal_id", "TEXT REFERENCES property_portals(id) ON DELETE SET NULL"),
                    ("loan_suffix", "TEXT"),
                    ("escrow_balance", "REAL"),
                    ("escrow_includes_tax", "INTEGER NOT NULL DEFAULT 1"),
                    ("escrow_includes_insurance", "INTEGER NOT NULL DEFAULT 1"),
                    ("active", "INTEGER NOT NULL DEFAULT 1"),
                ),
                inspect_label="mortgages portal/escrow columns",
            ),
        ),
        record_when_below_label="Recorded real-estate schema migration",
    ),
    _MigrationStep(
        version=7,
        label="v6 -> v7",
        tables=("account_balance_history", "security_prices", "security_splits", "property_valuations"),
        table_kind_label="history table(s)",
        column_groups=(
            _ColumnMigration(
                table="properties",
                columns=(
                    ("acquired_date", "TEXT"),
                    ("purchase_price_local", "REAL"),
                    ("disposed_date", "TEXT"),
                ),
                inspect_label="properties acquisition columns",
            ),
            _ColumnMigration(
                table="mortgages",
                columns=(
                    ("origination_date", "TEXT"),
                    ("original_principal", "REAL"),
                ),
                inspect_label="mortgages origination columns",
            ),
            _ColumnMigration(
                table="transactions",
                columns=(
                    ("normalized_ticker", "TEXT"),
                    ("quantity", "REAL"),
                ),
                inspect_label="transactions trade columns",
            ),
            _ColumnMigration(
                table="net_worth_snapshots",
                columns=(("coverage_json", "TEXT"),),
                inspect_label="net_worth_snapshots.coverage_json column",
            ),
        ),
        record_when_below_label="Recorded historical reconstruction schema migration",
    ),
    _MigrationStep(
        version=8,
        label="v7 -> v8",
        column_groups=(
            _ColumnMigration(
                table="net_worth_snapshots",
                columns=(("retirement_usd", "REAL NOT NULL DEFAULT 0.0"),),
                inspect_label="net_worth_snapshots.retirement_usd column",
            ),
        ),
        stamp_on_apply=False,
    ),
)

_VERSIONED_TABLES: frozenset[str] = frozenset(t for step in MIGRATION_STEPS for t in step.tables)


def _derive_migratable_additive_columns() -> dict[str, frozenset[str]]:
    acc: dict[str, set[str]] = defaultdict(set)
    for step in MIGRATION_STEPS:
        for grp in step.column_groups:
            for col_name, _ in grp.columns:
                acc[grp.table].add(col_name)
    return {tbl: frozenset(cols) for tbl, cols in acc.items()}


def _derive_ordered_data_tables() -> tuple[str, ...]:
    ordered: list[str] = []
    for stmt in TABLE_DDL_STATEMENTS:
        m = _CREATE_TABLE_RE.search(stmt)
        if m and m.group(1) != "schema_migrations":
            ordered.append(m.group(1))
    return tuple(ordered)


# Known additive columns added by migrations v1->v8 (absent in older legacy exports before migration).
MIGRATABLE_ADDITIVE_COLUMNS_BY_TABLE: dict[str, frozenset[str]] = _derive_migratable_additive_columns()

# Canonical data tables in FK-safe creation order (derived from schema.sql; excludes schema_migrations).
SUMMARY_COUNT_TABLES: tuple[str, ...] = _derive_ordered_data_tables()

# Reverse FK-safe deletion order for isolated demo/test resets.
DELETE_ORDER_TABLES: tuple[str, ...] = tuple(reversed(SUMMARY_COUNT_TABLES))


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    if table_name not in CANONICAL_TABLES:
        return set()
    return {
        str(row[1])
        for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()  # noqa: S608
    }


def _existing_user_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _existing_indexes(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def run_schema_migrations(conn: sqlite3.Connection, *, now_iso: str) -> dict[str, Any]:
    """Run idempotent schema upgrades (`v0`..`v7` -> `v8`) inside an active transaction.

    Ordering guarantees future schema safety:
    1. Reject unsupported future versions (`max(version) > CURRENT_SCHEMA_VERSION`) before mutating.
    2. Create any missing canonical tables (`CREATE TABLE IF NOT EXISTS`) in FK-safe topological order.
    3. Apply ordered declarative additive migrations (`MIGRATION_STEPS`).
    4. Create any missing canonical indexes (`CREATE [UNIQUE] INDEX IF NOT EXISTS`).
    5. Stamp `CURRENT_SCHEMA_VERSION` in `schema_migrations`.
    """
    before_tables = _existing_user_tables(conn)
    existing_versions: set[int] = set()
    if "schema_migrations" in before_tables:
        existing_versions = {
            int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        if existing_versions and max(existing_versions) > CURRENT_SCHEMA_VERSION:
            raise UnsupportedSchemaVersionError(max(existing_versions), CURRENT_SCHEMA_VERSION)

    from_version = max(existing_versions) if existing_versions else 0
    is_fresh_db = len(before_tables) == 0
    applied_steps: list[str] = []

    # 1. Create any missing canonical tables in FK-safe topological order
    #    (property_portals is created before properties/mortgages so v5->v6 FK columns resolve).
    for stmt in TABLE_DDL_STATEMENTS:
        conn.execute(stmt)

    after_tables = _existing_user_tables(conn)
    newly_created_tables = sorted(after_tables - before_tables)
    if not is_fresh_db:
        extra_created = [t for t in newly_created_tables if t not in _VERSIONED_TABLES]
        if extra_created:
            applied_steps.append(f"Created missing canonical table(s): {', '.join(extra_created)}")

    # 2. Apply declarative versioned migrations v2..CURRENT_SCHEMA_VERSION
    for step in MIGRATION_STEPS:
        created_step_tables = [t for t in step.tables if (not is_fresh_db) and t in newly_created_tables]
        if created_step_tables:
            if len(step.tables) == 1:
                applied_steps.append(f"{step.label}: Created {step.table_kind_label}")
            else:
                applied_steps.append(f"{step.label}: Created {step.table_kind_label}: {', '.join(created_step_tables)}")

        step_added_any_col = False
        for grp in step.column_groups:
            existing_cols = _table_columns(conn, grp.table)
            added_cols: list[str] = []
            for col_name, col_def in grp.columns:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE {grp.table} ADD COLUMN {col_name} {col_def}")  # noqa: S608
                    added_cols.append(col_name)
            if added_cols:
                step_added_any_col = True
                if len(grp.columns) == 1:
                    applied_steps.append(f"{step.label}: Added {grp.table}.{added_cols[0]} column")
                else:
                    applied_steps.append(f"{step.label}: Added {grp.table} column(s): {', '.join(added_cols)}")

        triggered_by_version = (
            step.record_when_below_label is not None and (not is_fresh_db) and from_version < step.version
        )
        if step.stamp_on_apply and (created_step_tables or step_added_any_col or triggered_by_version):
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (step.version, now_iso),
            )
            if not (created_step_tables or step_added_any_col) and step.record_when_below_label is not None:
                applied_steps.append(f"{step.label}: {step.record_when_below_label}")

    # 3. Create canonical indexes after column migrations succeed.
    before_indexes = _existing_indexes(conn)
    for stmt in INDEX_DDL_STATEMENTS:
        conn.execute(stmt)
    after_indexes = _existing_indexes(conn)
    created_indexes = sorted(after_indexes - before_indexes)
    if not is_fresh_db and created_indexes:
        applied_steps.append(f"Created missing index(es): {', '.join(created_indexes)}")

    # 10. Stamp current version.
    conn.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
        (CURRENT_SCHEMA_VERSION, now_iso),
    )

    return {
        "from_version": from_version,
        "to_version": CURRENT_SCHEMA_VERSION,
        "applied_steps": applied_steps,
    }


def inspect_sqlite_database(db_path: Path) -> dict[str, Any]:
    """Inspect a candidate SQLite database strictly read-only without mutating it.

    Checks magic bytes, file size, integrity, hostile SQLite objects (triggers, views,
    virtual tables, unknown non-canonical tables), foreign keys, schema version,
    pending migrations, legacy session_id presence, row counts, and institution rows.
    """
    path = Path(db_path)
    if not path.is_file():
        raise ValueError(f"SQLite database file not found: {path.name}")

    size_bytes = path.stat().st_size
    if size_bytes < len(SQLITE_MAGIC_HEADER):
        raise ValueError("File is too small to be a valid SQLite 3 database.")
    if size_bytes > MAX_INSPECTABLE_DB_BYTES:
        raise ValueError(
            f"SQLite database exceeds the maximum supported size ({MAX_INSPECTABLE_DB_BYTES // (1024 * 1024)} MiB)."
        )

    with path.open("rb") as fh:
        magic = fh.read(len(SQLITE_MAGIC_HEADER))
    if magic != SQLITE_MAGIC_HEADER:
        raise ValueError("File does not have a valid SQLite 3 header.")

    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        # Harden connection BEFORE reading or running integrity_check/foreign_key_check:
        # disable trusted_schema, enforce query_only, and install a strict read-only authorizer.
        conn.execute("PRAGMA trusted_schema = OFF;")
        conn.execute("PRAGMA query_only = ON;")
        conn.set_authorizer(_readonly_inspect_authorizer)

        # 1. Inspect sqlite_master FIRST before integrity_check or any data queries.
        master_rows = conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
        disallowed_objects: list[str] = []
        unsafe_ddl_objects: list[str] = []
        user_tables: set[str] = set()
        user_indexes: set[str] = set()
        index_sql_by_name: dict[str, str] = {}
        for row in master_rows:
            obj_type = str(row["type"] or "").lower()
            obj_name = str(row["name"] or "")
            obj_sql = str(row["sql"] or "")
            if obj_type in {"trigger", "view"}:
                disallowed_objects.append(f"{obj_type}:{obj_name}")
            elif obj_type == "table":
                if obj_name.startswith("sqlite_"):
                    continue
                if _CREATE_VIRTUAL_TABLE_RE.search(obj_sql):
                    disallowed_objects.append(f"virtual_table:{obj_name}")
                    continue
                if _UNSAFE_DDL_GADGET_RE.search(obj_sql):
                    unsafe_ddl_objects.append(f"table:{obj_name}")
                user_tables.add(obj_name)
            elif obj_type == "index" and not obj_name.startswith("sqlite_"):
                if _UNSAFE_DDL_GADGET_RE.search(obj_sql):
                    unsafe_ddl_objects.append(f"index:{obj_name}")
                user_indexes.add(obj_name)
                index_sql_by_name[obj_name] = obj_sql

        if disallowed_objects:
            raise ValueError(
                "Refusing SQLite database containing disallowed objects (triggers, views, or virtual tables): "
                + ", ".join(sorted(disallowed_objects)[:8])
            )

        unknown_tables = sorted(user_tables - CANONICAL_TABLES)
        if unknown_tables:
            raise ValueError(
                "Refusing SQLite database containing unexpected non-Financial-Planner table(s): "
                + ", ".join(unknown_tables[:8])
            )

        unknown_indexes = sorted(user_indexes - CANONICAL_INDEXES)
        if unknown_indexes:
            raise ValueError(
                "Refusing SQLite database containing unexpected non-canonical index(es): "
                + ", ".join(unknown_indexes[:8])
            )

        for idx_name, idx_sql in sorted(index_sql_by_name.items()):
            expected_sql = CANONICAL_INDEX_SQL_BY_NAME.get(idx_name)
            if not expected_sql or _normalize_index_sql(idx_sql) != expected_sql:
                unsafe_ddl_objects.append(f"index:{idx_name}")

        if unsafe_ddl_objects:
            raise ValueError(
                "Refusing SQLite database containing non-canonical or unsafe DDL definitions: "
                + ", ".join(sorted(unsafe_ddl_objects)[:8])
            )

        missing_core = sorted(REQUIRED_CORE_TABLES - user_tables)
        if missing_core:
            raise ValueError(
                "File is not a Financial Planner database (missing core table(s): "
                + ", ".join(missing_core)
                + ")."
            )

        # Reject generated/hidden columns (PRAGMA table_xinfo exposes hidden in {2, 3})
        # AND verify every present canonical table has its required non-migratable canonical columns.
        for tbl in sorted(user_tables):
            xinfo_rows = conn.execute(f"PRAGMA table_xinfo({tbl})").fetchall()  # noqa: S608
            hidden_cols = [str(r["name"]) for r in xinfo_rows if int(r["hidden"]) != 0]
            if hidden_cols:
                raise ValueError(
                    f"Refusing SQLite database with generated/hidden column(s) in {tbl}: "
                    + ", ".join(hidden_cols[:8])
                )
            present_cols = {str(r["name"]) for r in xinfo_rows}
            required_cols = CANONICAL_COLUMNS_BY_TABLE.get(tbl, frozenset()) - MIGRATABLE_ADDITIVE_COLUMNS_BY_TABLE.get(
                tbl, frozenset()
            )
            missing_req_cols = sorted(required_cols - present_cols)
            if missing_req_cols:
                raise ValueError(
                    f"Invalid Financial Planner database: table '{tbl}' is missing required canonical column(s): "
                    + ", ".join(missing_req_cols[:8])
                )

        # 2. Now run integrity_check safely after schema validation.
        integrity_row = conn.execute("PRAGMA integrity_check(1);").fetchone()
        integrity_status = str(integrity_row[0]) if integrity_row else "unknown"
        if integrity_status.lower() != "ok":
            raise ValueError(f"SQLite integrity check failed: {integrity_status}")

        existing_versions: list[int] = []
        if "schema_migrations" in user_tables:
            mig_cols = _table_columns(conn, "schema_migrations")
            if "version" not in mig_cols:
                raise ValueError("Invalid Financial Planner database: schema_migrations is missing 'version' column.")
            existing_versions = sorted(
                int(r[0]) for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
            )
        detected_schema_version = max(existing_versions) if existing_versions else 0
        needs_app_upgrade = detected_schema_version > CURRENT_SCHEMA_VERSION

        # Compute exact pending migrations by inspecting live columns, tables, and indexes.
        pending_migrations: list[str] = []
        if not needs_app_upgrade:
            missing_other_tables = sorted(
                t for t in (CANONICAL_TABLES - user_tables) if t not in _VERSIONED_TABLES
            )
            if missing_other_tables:
                pending_migrations.append(
                    f"Create missing canonical table(s): {', '.join(missing_other_tables)}"
                )

            cols_cache: dict[str, set[str]] = {}
            for step in MIGRATION_STEPS:
                missing_step_tables = [t for t in step.tables if t not in user_tables]
                if missing_step_tables:
                    if len(step.tables) == 1:
                        pending_migrations.append(f"{step.label}: Create {step.table_kind_label}")
                    else:
                        pending_migrations.append(
                            f"{step.label}: Create {step.table_kind_label} ({', '.join(missing_step_tables)})"
                        )

                step_missing_any_col = False
                for grp in step.column_groups:
                    if grp.table not in user_tables:
                        continue
                    existing_cols = cols_cache.setdefault(grp.table, _table_columns(conn, grp.table))
                    missing_cols = [col_name for col_name, _ in grp.columns if col_name not in existing_cols]
                    if missing_cols:
                        step_missing_any_col = True
                        if len(grp.columns) == 1:
                            pending_migrations.append(f"{step.label}: Add {grp.inspect_label}")
                        else:
                            pending_migrations.append(
                                f"{step.label}: Add {grp.inspect_label} ({', '.join(missing_cols)})"
                            )

                # Historical parity: v4/v5 emit "Record ..." inspect entries when tables/columns
                # already exist; v6/v7 did not emit version-bump-only entries during inspection.
                if (
                    step.record_when_below_label is not None
                    and not missing_step_tables
                    and not step_missing_any_col
                    and detected_schema_version < step.version
                    and step.version in {4, 5}
                ):
                    pending_migrations.append(
                        f"{step.label}: {step.record_when_below_label.replace('Recorded', 'Record')}"
                    )

            missing_indexes = sorted(CANONICAL_INDEXES - user_indexes)
            if missing_indexes:
                pending_migrations.append(
                    f"Create missing canonical index(es): {', '.join(missing_indexes)}"
                )

            if not pending_migrations and detected_schema_version < CURRENT_SCHEMA_VERSION:
                pending_migrations.append(
                    f"Record schema version v{detected_schema_version} -> v{CURRENT_SCHEMA_VERSION}"
                )

        # Foreign key check (read-only).
        fk_rows = conn.execute("PRAGMA foreign_key_check;").fetchall()
        fk_tables = sorted({str(r[0]) for r in fk_rows})

        # Table row counts.
        summary_counts: dict[str, int] = {}
        for tbl in SUMMARY_COUNT_TABLES:
            if tbl in user_tables:
                cnt_row = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()  # noqa: S608
                summary_counts[tbl] = int(cnt_row[0]) if cnt_row else 0
            else:
                summary_counts[tbl] = 0

        # Read institutions for preview & legacy session_id detection (never expose session_id).
        inst_cols = _table_columns(conn, "institutions")
        missing_inst_cols = sorted({"id", "name", "connector_type"} - inst_cols)
        if missing_inst_cols:
            raise ValueError(
                "Invalid Financial Planner database: institutions table is missing required column(s): "
                + ", ".join(missing_inst_cols)
            )
        order_col = "country_group, name" if "country_group" in inst_cols else "name"
        institutions: list[dict[str, Any]] = []
        legacy_session_ids_found = 0
        for row in conn.execute(f"SELECT * FROM institutions ORDER BY {order_col}").fetchall():  # noqa: S608
            item = dict(row)
            raw_cfg_json = item.get("config_json") if "config_json" in inst_cols else "{}"
            try:
                parsed_cfg = json.loads(raw_cfg_json or "{}")
                if not isinstance(parsed_cfg, dict):
                    parsed_cfg = {}
            except (TypeError, ValueError):
                parsed_cfg = {}
            if str(parsed_cfg.get("session_id") or "").strip():
                legacy_session_ids_found += 1
            safe_cfg = {k: v for k, v in parsed_cfg.items() if k != "session_id"}
            institutions.append(
                {
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "connector_type": str(item.get("connector_type") or ""),
                    "country_group": str(item.get("country_group") or "GLOBAL"),
                    "require_vpn_match": bool(item.get("require_vpn_match", 0)),
                    "enabled": bool(item.get("enabled", 1)),
                    "sync_cadence_hours": int(item.get("sync_cadence_hours") or 24),
                    "portal_url": item.get("portal_url"),
                    "config": safe_cfg,
                }
            )

        # Read real-estate property_portals rows when present so backup inspection/import
        # can validate slug IDs, portal kinds, parser hints, and clickable http/https URLs before restoring.
        property_portals: list[dict[str, Any]] = []
        if "property_portals" in user_tables:
            for prow in conn.execute(
                """
                SELECT id, name, portal_kind, platform, portal_url,
                       country_group, require_vpn_match, parser_hint, notes
                FROM property_portals
                ORDER BY id
                """
            ).fetchall():
                property_portals.append(
                    {
                        "id": prow["id"],
                        "name": prow["name"],
                        "portal_kind": prow["portal_kind"],
                        "platform": prow["platform"],
                        "portal_url": prow["portal_url"],
                        "country_group": prow["country_group"],
                        "require_vpn_match": prow["require_vpn_match"],
                        "parser_hint": prow["parser_hint"],
                        "notes": prow["notes"],
                    }
                )

        return {
            "compatible": (not needs_app_upgrade) and (len(fk_rows) == 0),
            "needs_app_upgrade": needs_app_upgrade,
            "detected_schema_version": detected_schema_version,
            "current_schema_version": CURRENT_SCHEMA_VERSION,
            "migration_required": (not needs_app_upgrade)
            and (detected_schema_version < CURRENT_SCHEMA_VERSION or bool(pending_migrations)),
            "pending_migrations": pending_migrations,
            "foreign_key_violations_count": len(fk_rows),
            "foreign_key_violation_tables": fk_tables,
            "legacy_session_ids_found": legacy_session_ids_found,
            "summary": summary_counts,
            "institutions": institutions,
            "property_portals": property_portals,
            "size_bytes": size_bytes,
        }
    except sqlite3.Error as exc:
        raise ValueError(f"Invalid or corrupted SQLite database: {exc}") from None
    finally:
        conn.close()
