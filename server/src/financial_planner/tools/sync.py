"""On-demand sync and ingestion MCP tools: connection status, VPN-safe country-partitioned
`sync_sources`, the one-time Google Sheets bootstrap import, statement ingestion and verified-statement
commit, plus the demo dataset and live/demo mode switch.

These tools moved verbatim from `main.create_server` (Phase 5.11).
"""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import StrictBool, StrictInt

from ..connectors.asset_classification import (
    canonicalize_investment_category,
)
from ..connectors.base import redact_secrets
from ..connectors.gdrive_statements import (
    _redact_sensitive_preview,
    commit_reviewed_statement,
    ingest_document_manifest,
    resolve_confined_path,
)
from ..connectors.market_data import (
    KnownPriceSnapshot,
    is_unpriced_holding,
    normalize_ticker_for_yahoo,
)
from ..connectors.sheets_bootstrap import (
    import_net_worth_totals_json,
    import_tmoap_holdings_json,
    import_tmoap_setup_json,
    parse_rebalancing_targets_with_warnings,
)
from ..constants import SQLITE_MAX_INT64 as _SQLITE_MAX_INT64
from ..engines.net_worth import compute_net_worth_summary
from ..engines.net_worth_history import maybe_refresh_reconstructed_history
from ..profile import (
    AllocationTargetConfig,
    UserProfile,
)
from ..util.dates import ISO_DATE_RE
from ..util.text import CONTROL_CHAR_RE
from . import ToolContext


def register(ctx: ToolContext) -> None:
    mcp = ctx.mcp
    runtime = ctx.runtime
    _app_tool = ctx.app_tool
    _build_connections_payload = ctx.build_connections_payload

    @mcp.tool(name="get_connections_status", title="Get Financial Connections Status")
    def get_connections_status(country: str | None = None) -> dict[str, Any]:
        """List configured financial institutions, linked Google Drive folders, freshness, and consent status."""
        runtime.reload_live_profile_if_changed()
        return _build_connections_payload(country=country)

    @mcp.tool(name="sync_sources", title="Sync Financial Sources (On-Demand)")
    async def sync_sources(
        country: str | None = None,
        institution_ids: list[str] | None = None,
        force: bool = False,
        skip_vpn_check: bool = False,
    ) -> dict[str, Any]:
        """Run VPN-safe, daily-cached read-only sync for a country group or specific institutions."""
        with runtime.sync_lease(reload_profile=True) as lease:
            if force:
                clear_fn = getattr(runtime.secrets, "clear_cache", None)
                if callable(clear_fn):
                    clear_fn()
                else:
                    reset_fn = getattr(runtime.secrets, "reset_lock_state", None)
                    if callable(reset_fn):
                        reset_fn()
            if not lease.demo:
                runtime.retry_pending_live_session_migration()
            target_repo = lease.repo
            orch = lease.orchestrator
            result = await orch.run_sync(
                country=country,
                institution_ids=institution_ids,
                force=force,
                skip_vpn_check=skip_vpn_check,
            )
            if any(r["status"] == "ok" for r in result.get("results", [])):
                lease.run_if_current(lambda: compute_net_worth_summary(target_repo, persist_snapshot=True))
                lease.run_if_current(lambda: maybe_refresh_reconstructed_history(target_repo))
            return result

    @mcp.tool(name="import_sheets_bootstrap", title="Import Google Sheets Bootstrap (Read-Only)")
    async def import_sheets_bootstrap(
        net_worth_json_path: str | None = None,
        tmoap_json_path: str | None = None,
        setup_json_path: str | None = None,
        rebalancing_json_path: str | None = None,
        dedup_tickers: list[str] | None = None,
    ) -> dict[str, Any]:
        """One-time strictly read-only migration from exported `gsheets readonly` JSON inside the planner's `imports_dir` (reported by `get_connections_status`)."""
        nw_path = (
            net_worth_json_path.strip()
            if isinstance(net_worth_json_path, str) and net_worth_json_path.strip()
            else None
        )
        tmoap_path = (
            tmoap_json_path.strip()
            if isinstance(tmoap_json_path, str) and tmoap_json_path.strip()
            else None
        )
        setup_path = (
            setup_json_path.strip()
            if isinstance(setup_json_path, str) and setup_json_path.strip()
            else None
        )
        rebal_path = (
            rebalancing_json_path.strip()
            if isinstance(rebalancing_json_path, str) and rebalancing_json_path.strip()
            else None
        )
        if not any((nw_path, tmoap_path, setup_path, rebal_path)):
            raise ValueError(
                "Provide at least one of net_worth_json_path, tmoap_json_path, "
                "setup_json_path, or rebalancing_json_path"
            )

        # Pre-validate confinement, file existence, and JSON readability for ALL paths before mutating state
        def _precheck_json(raw_p: str | None, label: str) -> Path | None:
            if raw_p is None:
                return None
            resolved = resolve_confined_path(raw_p, runtime.imports_dir)
            if not resolved.is_file():
                raise ValueError(f"{label} file not found inside imports directory: '{resolved.name}'.")
            try:
                parsed_json = json.loads(resolved.read_text(encoding="utf-8"))
            except OSError as exc:
                detail = exc.strerror or type(exc).__name__
                raise ValueError(f"{label} is not a readable UTF-8 JSON file: {detail}") from exc
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                safe_err = redact_secrets(str(exc)) or type(exc).__name__
                raise ValueError(f"{label} is not a readable UTF-8 JSON file: {safe_err}") from exc
            if not (
                isinstance(parsed_json, list)
                or (isinstance(parsed_json, dict) and isinstance(parsed_json.get("values"), list))
            ):
                raise ValueError(f"Unsupported JSON sheet export format in {resolved.name}")
            return resolved

        rebal_resolved = _precheck_json(rebal_path, "rebalancing_json_path")
        nw_resolved = _precheck_json(nw_path, "net_worth_json_path")
        setup_resolved = _precheck_json(setup_path, "setup_json_path")
        tmoap_resolved = _precheck_json(tmoap_path, "tmoap_json_path")

        with runtime.sync_lease() as lease:
            target_repo = lease.repo
            orch = lease.orchestrator
            # Parse & validate rebalancing targets upfront (without mutating SQLite or profile.yaml yet)
            # and fail fast if live profile.yaml on disk is corrupt before running any SQLite imports.
            validated_targets: list[AllocationTargetConfig] = []
            rebal_warnings: list[str] = []
            if rebal_resolved is not None:
                rebal_parsed = parse_rebalancing_targets_with_warnings(
                    rebal_resolved,
                    allowed_root=runtime.imports_dir,
                    known_categories=target_repo.list_available_investment_categories(),
                )
                imported_targets = list(rebal_parsed.get("targets") or [])
                rebal_warnings = list(rebal_parsed.get("warnings") or [])
                if imported_targets:
                    validated_targets = [AllocationTargetConfig.model_validate(t) for t in imported_targets]
                    runtime.validate_live_profile_on_disk()

            pre_prices: KnownPriceSnapshot = {}
            pre_unpriced_keys: set[tuple[str, str, str]] = set()
            if tmoap_resolved is not None:
                pre_prices = target_repo.snapshot_known_holding_prices()
                pre_unpriced_keys = {
                    (str(h["account_id"]), str(h["as_of_date"]), str(h["normalized_ticker"]))
                    for h in target_repo.list_latest_holdings(primary_only=False)
                    if is_unpriced_holding(h)
                }

            summary: dict[str, Any] = {"status": "ok", "read_only": True}
            if nw_resolved is not None:
                summary["net_worth"] = import_net_worth_totals_json(
                    target_repo,
                    nw_resolved,
                    allowed_root=runtime.imports_dir,
                )
            if setup_resolved is not None:
                summary["setup"] = import_tmoap_setup_json(
                    target_repo,
                    setup_resolved,
                    allowed_root=runtime.imports_dir,
                )
            if tmoap_resolved is not None:
                portfolio_res = import_tmoap_holdings_json(
                    target_repo,
                    tmoap_resolved,
                    rebalancing_json_path=None,
                    dedup_tickers=set(dedup_tickers or []),
                    allowed_root=runtime.imports_dir,
                )
                if rebal_resolved is not None:
                    portfolio_res["targets_imported"] = len(validated_targets)
                summary["portfolio"] = portfolio_res

            # Commit allocation targets LAST, strictly after net_worth/setup/tmoap imports succeed,
            # so any failure in earlier imports leaves existing targets in profile.yaml & SQLite untouched.
            if rebal_resolved is not None:
                if validated_targets:
                    if setup_resolved is not None or tmoap_resolved is not None:
                        post_known = target_repo.list_available_investment_categories()
                        validated_targets = [
                            t.model_copy(
                                update={
                                    "category": canonicalize_investment_category(
                                        t.category, known_categories=post_known
                                    )
                                }
                            )
                            for t in validated_targets
                        ]

                    def _sync_imported_targets(profile: UserProfile) -> UserProfile:
                        data = profile.model_dump(mode="json")
                        data["allocation_targets"] = [t.model_dump(mode="json") for t in validated_targets]
                        return UserProfile.model_validate(data)

                    runtime.mutate_active_profile(_sync_imported_targets, force_sync_targets=True)
                rebal_summary: dict[str, Any] = {
                    "targets_imported": len(validated_targets),
                    "warnings": list(rebal_warnings),
                }
                summary["rebalancing_targets"] = rebal_summary
                summary["targets_imported"] = len(validated_targets)
                if rebal_warnings:
                    summary["rebalancing_warnings"] = list(rebal_warnings)

            combined_warnings = [*(summary.get("setup", {}).get("warnings") or []), *rebal_warnings]
            if combined_warnings:
                summary["warnings"] = combined_warnings
            elif rebal_resolved is not None:
                summary["warnings"] = []

            if tmoap_resolved is not None:
                price_res = await runtime.resolve_unpriced_holdings_after_write(
                    repo=target_repo,
                    orchestrator=orch,
                    is_demo=lease.demo,
                    pre_snapshot=pre_prices,
                    pre_unpriced_keys=pre_unpriced_keys,
                    explicit_sources={"sheets_bootstrap"},
                )
                if price_res is not None:
                    summary["price_resolution"] = price_res
                    if price_res.get("warnings"):
                        combined_warnings = [*combined_warnings, *price_res["warnings"]]
                        summary["warnings"] = combined_warnings

            if nw_resolved is not None or tmoap_resolved is not None:
                lease.run_if_current(lambda: compute_net_worth_summary(target_repo, persist_snapshot=True))
                lease.run_if_current(lambda: maybe_refresh_reconstructed_history(target_repo))
            return summary

    @mcp.tool(name="ingest_documents", title="Ingest Financial Statements")
    async def ingest_documents(
        source: Literal["gdrive", "local_import", "browser_download"] = "gdrive",
        manifest: list[dict[str, Any]] | None = None,
        folder_path: str | None = None,
        portal_id: str | None = None,
        property_id: str | None = None,
        parser_hint: str | None = None,
        reprocess_needs_review: StrictBool = False,
    ) -> dict[str, Any]:
        """Deduplicate and parse downloaded PDF/CSV/OFX/XLSX statements strictly within the planner's `imports_dir` (reported by `get_connections_status`)."""
        if not isinstance(reprocess_needs_review, bool):
            raise ValueError("reprocess_needs_review must be a boolean.")
        if manifest is not None and len(manifest) > 200:
            raise ValueError("manifest cannot exceed 200 items per call.")
        items: list[dict[str, Any]] = []
        for raw_entry in manifest or []:
            if not isinstance(raw_entry, dict):
                raise ValueError("Every manifest entry must be a JSON object.")
            items.append(dict(raw_entry))
        if folder_path:
            confined_dir = resolve_confined_path(folder_path, runtime.imports_dir)
            if confined_dir.is_dir():
                scanned = 0
                for child in sorted(confined_dir.rglob("*")):
                    if child.is_file() and child.suffix.lower() in {
                        ".pdf",
                        ".csv",
                        ".tsv",
                        ".ofx",
                        ".qfx",
                        ".xlsx",
                        ".xml",
                    }:
                        scanned += 1
                        if scanned > 200:
                            break
                        items.append({"local_path": str(child), "filename": child.name})
        for entry in items:
            if portal_id and "portal_id" not in entry:
                entry["portal_id"] = portal_id
            if property_id and "property_id" not in entry:
                entry["property_id"] = property_id
            if parser_hint and "parser_hint" not in entry:
                entry["parser_hint"] = parser_hint
        with runtime.sync_lease() as lease:
            target_repo = lease.repo
            orch = lease.orchestrator
            pre_prices = target_repo.snapshot_known_holding_prices()
            pre_unpriced_keys = {
                (str(h["account_id"]), str(h["as_of_date"]), str(h["normalized_ticker"]))
                for h in target_repo.list_latest_holdings(primary_only=False)
                if is_unpriced_holding(h)
            }
            parsed_doc_ids: list[int] = []
            result = ingest_document_manifest(
                target_repo,
                source=source,
                manifest=items,
                allowed_root=runtime.imports_dir,
                reprocess_needs_review=reprocess_needs_review,
                out_parsed_doc_ids=parsed_doc_ids,
            )
            if result["parsed"] > 0:
                touched_holding_keys: set[tuple[str, str, str]] = set()
                if parsed_doc_ids:
                    placeholders = ",".join("?" for _ in parsed_doc_ids)
                    with target_repo.connect() as conn:
                        touched_rows = conn.execute(
                            f"SELECT account_id, as_of_date, normalized_ticker FROM holdings "  # noqa: S608
                            f"WHERE source_document_id IN ({placeholders})",
                            parsed_doc_ids,
                        ).fetchall()
                    touched_holding_keys = {
                        (str(r["account_id"]), str(r["as_of_date"]), str(r["normalized_ticker"]))
                        for r in touched_rows
                    }
                if touched_holding_keys:
                    price_res = await runtime.resolve_unpriced_holdings_after_write(
                        repo=target_repo,
                        orchestrator=orch,
                        is_demo=lease.demo,
                        pre_snapshot=pre_prices,
                        pre_unpriced_keys=pre_unpriced_keys,
                        explicit_keys=touched_holding_keys,
                        strict_explicit=True,
                    )
                    if price_res is not None:
                        result["price_resolution"] = price_res
                lease.run_if_current(lambda: compute_net_worth_summary(target_repo, persist_snapshot=True))
                lease.run_if_current(lambda: maybe_refresh_reconstructed_history(target_repo))
            return result

    @mcp.tool(name="record_parsed_statement", title="Commit Verified Statement Data")
    async def record_parsed_statement(
        document_id: StrictInt,
        record_type: Literal[
            "property_cashflow",
            "mortgage_update",
            "property_ledger_entry",
            "holding_snapshot",
            "tax_document_summary",
            "balance_checkpoint",
        ],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Commit user-verified structured fields extracted from a `needs_review` document."""
        if isinstance(document_id, bool) or not isinstance(document_id, int) or not (1 <= document_id <= _SQLITE_MAX_INT64):
            raise ValueError("document_id must be a positive 64-bit integer.")
        with runtime.sync_lease() as lease:
            target_repo = lease.repo
            orch = lease.orchestrator
            pre_prices: KnownPriceSnapshot = {}
            pre_unpriced_keys: set[tuple[str, str, str]] = set()
            if record_type == "holding_snapshot":
                pre_prices = target_repo.snapshot_known_holding_prices()
                pre_unpriced_keys = {
                    (str(h["account_id"]), str(h["as_of_date"]), str(h["normalized_ticker"]))
                    for h in target_repo.list_latest_holdings(primary_only=False)
                    if is_unpriced_holding(h)
                }
            res = commit_reviewed_statement(
                target_repo,
                document_id=document_id,
                record_type=record_type,
                payload=payload,
            )
            if record_type == "holding_snapshot":
                snap_summary = res.get("summary") or {}
                explicit_snap_keys: set[tuple[str, str, str]] = set()
                snap_key: tuple[str, str, str] | None = None
                if snap_summary.get("account_id") and snap_summary.get("as_of_date") and snap_summary.get("ticker"):
                    snap_key = (
                        str(snap_summary["account_id"]),
                        str(snap_summary["as_of_date"]),
                        normalize_ticker_for_yahoo(str(snap_summary["ticker"])),
                    )
                    explicit_snap_keys.add(snap_key)
                price_res = await runtime.resolve_unpriced_holdings_after_write(
                    repo=target_repo,
                    orchestrator=orch,
                    is_demo=lease.demo,
                    pre_snapshot=pre_prices,
                    pre_unpriced_keys=pre_unpriced_keys,
                    explicit_keys=explicit_snap_keys,
                    strict_explicit=bool(explicit_snap_keys),
                )
                if price_res is not None:
                    res["price_resolution"] = price_res
                    if price_res.get("holdings_updated", 0) > 0 and snap_key is not None:
                        with target_repo.connect() as conn:
                            refreshed_row = conn.execute(
                                """
                                SELECT market_price_local, market_value_local
                                FROM holdings
                                WHERE account_id = ? AND as_of_date = ? AND normalized_ticker = ?
                                """,
                                snap_key,
                            ).fetchone()
                        if refreshed_row is not None and isinstance(res.get("summary"), dict):
                            res["summary"]["market_price_local"] = float(refreshed_row["market_price_local"])
                            res["summary"]["market_value_local"] = float(refreshed_row["market_value_local"])
                            lease.run_if_current(
                                lambda: target_repo.update_ingested_document_status(
                                    document_id,
                                    status="parsed",
                                    parser_used=f"verified_{record_type}",
                                    extracted_summary=res["summary"],
                                )
                            )
            lease.run_if_current(lambda: compute_net_worth_summary(target_repo, persist_snapshot=True))
            lease.run_if_current(lambda: maybe_refresh_reconstructed_history(target_repo))
            return res

    @mcp.tool(name="record_account_balance_checkpoints", title="Record Historical Account Balance Checkpoints")
    def record_account_balance_checkpoints(
        checkpoints: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Record 1..100 verified historical account balance checkpoints (e.g. year-end statement totals) locally."""
        if not isinstance(checkpoints, list) or not checkpoints:
            raise ValueError("checkpoints must be a non-empty list of checkpoint objects.")
        if len(checkpoints) > 100:
            raise ValueError("checkpoints cannot exceed 100 entries per call.")

        with runtime.sync_lease() as lease:
            accounts_by_id = {str(a["id"]): a for a in lease.repo.list_accounts(active_only=True)}
            saved = 0
            with lease.repo.immediate_transaction() as conn:
                for idx, cp in enumerate(checkpoints):
                    if not isinstance(cp, dict):
                        raise ValueError(f"checkpoints[{idx}] must be an object.")
                    acct_id = str(cp.get("account_id") or "").strip()
                    if not acct_id or acct_id not in accounts_by_id:
                        raise ValueError(f"checkpoints[{idx}]: active account '{acct_id}' not found.")
                    raw_date_val = cp.get("as_of_date")
                    raw_date = raw_date_val.strip() if isinstance(raw_date_val, str) else ""
                    if not ISO_DATE_RE.match(raw_date):
                        raise ValueError(f"checkpoints[{idx}]: as_of_date must be a valid YYYY-MM-DD date.")
                    try:
                        date.fromisoformat(raw_date)
                    except ValueError as exc:
                        raise ValueError(
                            f"checkpoints[{idx}]: as_of_date must be a valid YYYY-MM-DD date."
                        ) from exc
                    raw_total = cp.get("total_local")
                    if raw_total is None or isinstance(raw_total, bool):
                        raise ValueError(f"checkpoints[{idx}]: total_local is required and must be numeric.")
                    try:
                        total_local = float(raw_total)
                    except (TypeError, ValueError) as exc:
                        raise ValueError(f"checkpoints[{idx}]: total_local must be numeric.") from exc
                    if not math.isfinite(total_local) or abs(total_local) > 1e12:
                        raise ValueError(f"checkpoints[{idx}]: total_local must be finite and within ±1e12.")

                    def _opt_finite(key: str, _cp: dict[str, Any] = cp, _idx: int = idx) -> float | None:
                        v = _cp.get(key)
                        if v is None or v == "":
                            return None
                        if isinstance(v, bool):
                            raise ValueError(f"checkpoints[{_idx}]: {key} must be numeric.")
                        try:
                            fv = float(v)
                        except (TypeError, ValueError) as exc:
                            raise ValueError(f"checkpoints[{_idx}]: {key} must be numeric.") from exc
                        if not math.isfinite(fv) or abs(fv) > 1e12:
                            raise ValueError(f"checkpoints[{_idx}]: {key} must be finite and within ±1e12.")
                        return fv

                    cash_local = _opt_finite("cash_local")
                    holdings_local = _opt_finite("holdings_local")
                    acct_ccy = str(accounts_by_id[acct_id].get("currency") or "USD").strip().upper()
                    ccy = str(cp.get("currency") or acct_ccy).strip().upper()
                    if len(ccy) != 3 or not (ccy.isascii() and ccy.isalpha()):
                        raise ValueError(f"checkpoints[{idx}]: currency must be a 3-letter ASCII ISO-4217 code.")
                    raw_src = cp.get("source")
                    if raw_src is not None and (not isinstance(raw_src, str) or CONTROL_CHAR_RE.search(raw_src)):
                        raise ValueError(f"checkpoints[{idx}]: source cannot contain control characters.")
                    src = (raw_src.strip()[:64] if isinstance(raw_src, str) else "") or "manual_checkpoint"
                    lease.repo.upsert_account_balance_history(
                        {
                            "account_id": acct_id,
                            "as_of_date": raw_date,
                            "currency": ccy,
                            "total_value_local": total_local,
                            "cash_balance_local": cash_local,
                            "holdings_value_local": holdings_local,
                            "source": src,
                        },
                        conn=conn,
                    )
                    saved += 1

            refreshed = maybe_refresh_reconstructed_history(lease.repo)
        return {
            "status": "saved",
            "checkpoints_saved": saved,
            "history_refreshed": refreshed,
        }

    @mcp.tool(name="load_demo_data", title="Load Isolated Demo Dataset")
    def load_demo_data(reset: bool = True) -> dict[str, Any]:
        """Switch to an isolated anonymized demo ledger (`demo_ledger.db`) without touching live data."""
        with runtime._lifecycle_lock:
            runtime.assert_no_active_sync("load_demo_data")
            nw_box: dict[str, Any] = {}

            def _capture_snapshot(repo: Any, seeded_nw: dict[str, Any] | None) -> None:
                nw_box["nw"] = (
                    seeded_nw if seeded_nw is not None else compute_net_worth_summary(repo, persist_snapshot=True)
                )

            counts = runtime.activate_demo_mode(
                reset=reset, operation="load_demo_data", after_ready=_capture_snapshot
            )
            nw = nw_box["nw"]
        return {
            "status": "seeded",
            "data_mode": "demo",
            "live_ledger_untouched": True,
            "counts": counts,
            "total_usd": nw["totals"]["total_usd"],
        }

    @mcp.tool(name="switch_data_mode", title="Switch Between Live and Demo Ledger")
    def switch_data_mode(mode: Literal["live", "demo"]) -> dict[str, Any]:
        """Switch active ledger between private live `ledger.db` and isolated `demo_ledger.db`."""
        with runtime._lifecycle_lock:
            runtime.assert_no_active_sync("switch_data_mode")
            if mode == "demo":
                runtime.activate_demo_mode(reset=False, operation="switch_data_mode")
            else:
                runtime.activate_live_mode()
        return {"status": "switched", "data_mode": "demo" if runtime.demo else "live"}

    def _list_ingested_documents_impl(
        *,
        status: Literal["all", "needs_review", "parsed", "ignored"] = "needs_review",
        document_ids: list[int] | None = None,
        limit: int = 100,
        offset: int = 0,
        include_preview: bool = False,
    ) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 200):
            raise ValueError("limit must be an integer between 1 and 200.")
        if isinstance(offset, bool) or not isinstance(offset, int) or not (0 <= offset <= 100_000):
            raise ValueError("offset must be an integer between 0 and 100000.")
        if not isinstance(include_preview, bool):
            raise ValueError("include_preview must be a boolean.")
        unique_ids: list[int] | None = None
        if document_ids is not None:
            if not isinstance(document_ids, list) or not document_ids:
                raise ValueError("document_ids must be a non-empty list when provided.")
            if len(document_ids) > 200:
                raise ValueError("document_ids cannot exceed 200 items per call.")
            unique_ids = []
            seen: set[int] = set()
            for idx, raw_id in enumerate(document_ids):
                if isinstance(raw_id, bool) or not isinstance(raw_id, int) or not (1 <= raw_id <= _SQLITE_MAX_INT64):
                    raise ValueError(f"document_ids[{idx}] must be a positive 64-bit integer.")
                if raw_id not in seen:
                    seen.add(raw_id)
                    unique_ids.append(raw_id)
        status_filter = None if status == "all" else status
        with runtime._lifecycle_lock:
            target_repo = runtime.repo
            with target_repo.connect() as conn:
                status_counts = target_repo.count_ingested_documents_by_status(conn=conn)
                docs = target_repo.list_ingested_documents(
                    limit=limit,
                    status=status_filter,
                    document_ids=unique_ids,
                    offset=offset,
                    include_preview=include_preview,
                    conn=conn,
                )
                filtered_total = (
                    target_repo.count_ingested_documents(
                        status=status_filter,
                        document_ids=unique_ids,
                        conn=conn,
                    )
                    if unique_ids is not None
                    else (status_counts["total"] if status == "all" else int(status_counts.get(status, 0)))
                )
        if include_preview:
            per_doc_cap = 8_000 if (unique_ids is not None and len(unique_ids) == 1) else 1_500
            remaining_chars = 24_000
            for doc in docs:
                raw_txt = doc.get("raw_preview_text")
                if isinstance(raw_txt, str):
                    cap = min(per_doc_cap, remaining_chars)
                    # Redact full stored preview BEFORE truncating so redaction shrinkage
                    # cannot pull a half-sliced IBAN/account token back inside the cut window.
                    redacted = _redact_sensitive_preview(raw_txt) if cap > 0 else ""
                    if len(redacted) > cap or (cap == 0 and len(raw_txt) > 0):
                        doc["raw_preview_text"] = redacted[:cap]
                        doc["preview_truncated"] = True
                    else:
                        doc["raw_preview_text"] = redacted
                        doc["preview_truncated"] = False
                    remaining_chars = max(0, remaining_chars - len(doc["raw_preview_text"]))
        return {
            "status_filter": status,
            "status_counts": status_counts,
            "total": filtered_total,
            "limit": limit,
            "offset": offset,
            "documents": docs,
        }

    def _update_ingested_documents_status_impl(
        *,
        document_ids: list[int],
        action: Literal["ignore", "restore"],
    ) -> dict[str, Any]:
        if not isinstance(document_ids, list) or not document_ids:
            raise ValueError("document_ids must be a non-empty list of document IDs.")
        if len(document_ids) > 200:
            raise ValueError("document_ids cannot exceed 200 items per call.")
        unique_ids: list[int] = []
        seen: set[int] = set()
        for idx, raw_id in enumerate(document_ids):
            if isinstance(raw_id, bool) or not isinstance(raw_id, int) or not (1 <= raw_id <= _SQLITE_MAX_INT64):
                raise ValueError(f"document_ids[{idx}] must be a positive 64-bit integer.")
            if raw_id not in seen:
                seen.add(raw_id)
                unique_ids.append(raw_id)
        if action == "ignore":
            target_status = "ignored"
            allowed_from = ("needs_review",)
        elif action == "restore":
            target_status = "needs_review"
            allowed_from = ("ignored",)
        else:
            raise ValueError("action must be 'ignore' or 'restore'.")

        with runtime.sync_lease() as lease:
            target_repo = lease.repo
            with target_repo.immediate_transaction() as conn:
                updated = target_repo.bulk_update_ingested_document_status(
                    unique_ids,
                    status=target_status,
                    allowed_from_statuses=allowed_from,
                    conn=conn,
                )
                status_counts = target_repo.count_ingested_documents_by_status(conn=conn)
        return {
            "action": action,
            "requested_count": len(unique_ids),
            "updated_count": updated,
            "skipped_count": len(unique_ids) - updated,
            "status_counts": status_counts,
        }

    @mcp.tool(name="list_ingested_documents", title="List Ingested Statement Documents")
    def list_ingested_documents(
        status: Literal["all", "needs_review", "parsed", "ignored"] = "needs_review",
        document_ids: list[StrictInt] | None = None,
        limit: StrictInt = 100,
        offset: StrictInt = 0,
        include_preview: StrictBool = False,
    ) -> dict[str, Any]:
        """List ingested statement documents filtered by status and/or explicit `document_ids`."""
        return _list_ingested_documents_impl(
            status=status,
            document_ids=document_ids,
            limit=limit,
            offset=offset,
            include_preview=include_preview,
        )

    @mcp.tool(name="update_ingested_documents_status", title="Dismiss or Restore Review Statement Documents")
    def update_ingested_documents_status(
        document_ids: list[StrictInt],
        action: Literal["ignore", "restore"],
    ) -> dict[str, Any]:
        """Dismiss `needs_review` documents (`ignore`) or restore `ignored` documents back to `needs_review` (`restore`). Never alters `parsed` documents."""
        return _update_ingested_documents_status_impl(document_ids=document_ids, action=action)

    @_app_tool("app_list_ingested_documents")
    def app_list_ingested_documents(
        status: Literal["all", "needs_review", "parsed", "ignored"] = "needs_review",
        limit: StrictInt = 100,
        offset: StrictInt = 0,
    ) -> dict[str, Any]:
        """List ingested statement documents for the Connections tab review queue."""
        return _list_ingested_documents_impl(
            status=status,
            limit=limit,
            offset=offset,
            include_preview=False,
        )

    @_app_tool("app_get_ingested_document_preview")
    def app_get_ingested_document_preview(document_id: StrictInt) -> dict[str, Any]:
        """Return redacted preview text and extracted summary for one ingested document in the Connections tab UI."""
        if isinstance(document_id, bool) or not isinstance(document_id, int) or not (1 <= document_id <= _SQLITE_MAX_INT64):
            raise ValueError("document_id must be a positive 64-bit integer.")
        with runtime._lifecycle_lock:
            doc = runtime.repo.get_ingested_document(document_id)
        if doc is None:
            raise ValueError(f"Document ID {document_id} not found.")
        extracted_summary: Any = None
        raw_summary = doc.get("extracted_summary_json")
        if isinstance(raw_summary, str) and raw_summary.strip():
            try:
                extracted_summary = json.loads(raw_summary)
            except json.JSONDecodeError:
                extracted_summary = None
        raw_preview = doc.get("raw_preview_text")
        preview_truncated = False
        if isinstance(raw_preview, str):
            redacted_preview = _redact_sensitive_preview(raw_preview)
            if len(redacted_preview) > 8_000:
                raw_preview = redacted_preview[:8_000]
                preview_truncated = True
            else:
                raw_preview = redacted_preview
        return {
            "id": int(doc["id"]),
            "source_type": str(doc.get("source_type") or ""),
            "external_id": doc.get("external_id"),
            "source_url": doc.get("source_url"),
            "filename": str(doc.get("filename") or ""),
            "mime_type": doc.get("mime_type"),
            "parser_used": doc.get("parser_used"),
            "status": str(doc.get("status") or ""),
            "ingested_at": str(doc.get("ingested_at") or ""),
            "extracted_summary": extracted_summary,
            "raw_preview_text": raw_preview if isinstance(raw_preview, str) else None,
            "preview_truncated": preview_truncated,
        }

    @_app_tool("app_update_ingested_doc_status")
    def app_update_ingested_doc_status(
        document_ids: list[StrictInt],
        action: Literal["ignore", "restore"],
    ) -> dict[str, Any]:
        """Dismiss `needs_review` documents or restore `ignored` documents from the Connections tab UI."""
        return _update_ingested_documents_status_impl(document_ids=document_ids, action=action)
