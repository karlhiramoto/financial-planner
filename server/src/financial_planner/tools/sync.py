"""On-demand sync and ingestion MCP tools: connection status, VPN-safe country-partitioned
`sync_sources`, the one-time Google Sheets bootstrap import, statement ingestion and verified-statement
commit, plus the demo dataset and live/demo mode switch.

These tools moved verbatim from `main.create_server` (Phase 5.11).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import StrictBool, StrictInt

from ..connectors.asset_classification import (
    canonicalize_investment_category,
)
from ..connectors.gdrive_statements import (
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
from ..profile import (
    AllocationTargetConfig,
    UserProfile,
)
from . import ToolContext


def register(ctx: ToolContext) -> None:
    mcp = ctx.mcp
    runtime = ctx.runtime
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
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"{label} is not a readable UTF-8 JSON file: {exc}") from exc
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
                    if child.is_file() and child.suffix.lower() in {".pdf", ".csv", ".tsv", ".ofx", ".qfx", ".xlsx"}:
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
            return res

    @mcp.tool(name="load_demo_data", title="Load Isolated Demo Dataset")
    def load_demo_data(reset: bool = True) -> dict[str, Any]:
        """Switch to an isolated anonymized demo ledger (`demo_ledger.db`) without touching live data."""
        with runtime._lifecycle_lock:
            runtime.assert_no_active_sync("load_demo_data")
            counts = runtime.activate_demo_mode(reset=reset)
            nw = compute_net_worth_summary(runtime.repo, persist_snapshot=True)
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
                runtime.activate_demo_mode(reset=False)
            else:
                runtime.activate_live_mode()
        return {"status": "switched", "data_mode": "demo" if runtime.demo else "live"}
