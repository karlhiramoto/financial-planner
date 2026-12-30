"""Tests for statement document review queue listing, preview, dismiss/ignore, and restore."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore


def _call(mcp: Any, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    res = asyncio.run(mcp.call_tool(name, args or {}))
    if hasattr(res, "structured_content") and isinstance(res.structured_content, dict):
        return res.structured_content
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
        return res[1]
    if isinstance(res, list) and res and hasattr(res[0], "text"):
        return json.loads(res[0].text)
    raise AssertionError(f"Unexpected tool response shape: {type(res)!r}")


def _seed_documents(tmp_path: Path) -> tuple[Any, Any, dict[str, int]]:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    repo = runtime.repo
    ids: dict[str, int] = {}
    ids["parsed"] = repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "file-parsed-1",
            "source_url": "https://drive.google.com/file/d/file-parsed-1/view",
            "filename": "synthetic_parsed_owner.pdf",
            "mime_type": "application/pdf",
            "file_hash_sha256": "a" * 64,
            "modified_time": "2026-10-01T10:00:00Z",
            "parser_used": "appfolio_pdf",
            "status": "parsed",
            "extracted_summary_json": {"record_type": "property_cashflow", "committed_count": 1},
            "raw_preview_text": "Parsed owner statement preview",
        }
    )
    ids["review_1"] = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "external_id": "file-review-1",
            "source_url": None,
            "filename": "synthetic_old_broker_2022.pdf",
            "mime_type": "application/pdf",
            "file_hash_sha256": "b" * 64,
            "modified_time": "2026-10-02T10:00:00Z",
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": {"warnings": ["Unrecognized broker layout"]},
            "raw_preview_text": "X" * 9_500,
        }
    )
    ids["review_2"] = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "external_id": "file-review-2",
            "source_url": None,
            "filename": "synthetic_notice_2025.pdf",
            "mime_type": "application/pdf",
            "file_hash_sha256": "c" * 64,
            "modified_time": "2026-10-03T10:00:00Z",
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": None,
            "raw_preview_text": "Synthetic informational notice text",
        }
    )
    return mcp, runtime, ids


def test_list_ingested_documents_filtering_pagination_and_preview_caps(tmp_path: Path) -> None:
    mcp, _, ids = _seed_documents(tmp_path)

    all_res = _call(mcp, "list_ingested_documents", {"status": "all", "limit": 10, "offset": 0})
    assert all_res["status_counts"] == {"parsed": 1, "needs_review": 2, "ignored": 0, "total": 3}
    assert all_res["total"] == 3
    assert len(all_res["documents"]) == 3
    assert "raw_preview_text" not in all_res["documents"][0]

    nr_page_1 = _call(
        mcp,
        "list_ingested_documents",
        {"status": "needs_review", "limit": 1, "offset": 0, "include_preview": True},
    )
    assert nr_page_1["total"] == 2
    assert len(nr_page_1["documents"]) == 1

    nr_page_2 = _call(
        mcp,
        "list_ingested_documents",
        {"status": "needs_review", "limit": 1, "offset": 1, "include_preview": True},
    )
    assert len(nr_page_2["documents"]) == 1
    page_ids = {nr_page_1["documents"][0]["id"], nr_page_2["documents"][0]["id"]}
    assert page_ids == {ids["review_1"], ids["review_2"]}

    # Preview text for review_1 (9,500 chars) is capped at 1,500 chars in list_ingested_documents
    all_nr = _call(
        mcp,
        "list_ingested_documents",
        {"status": "needs_review", "limit": 10, "include_preview": True},
    )
    doc1 = next(d for d in all_nr["documents"] if d["id"] == ids["review_1"])
    assert len(doc1["raw_preview_text"]) == 1_500
    assert doc1["preview_truncated"] is True


def test_dismiss_and_restore_never_alter_parsed_and_update_accounts_count(tmp_path: Path) -> None:
    mcp, _, ids = _seed_documents(tmp_path)

    # Attempting to ignore both a parsed doc and two needs_review docs only updates needs_review rows
    res = _call(
        mcp,
        "update_ingested_documents_status",
        {"document_ids": [ids["parsed"], ids["review_1"], ids["review_2"]], "action": "ignore"},
    )
    assert res["action"] == "ignore"
    assert res["requested_count"] == 3
    assert res["updated_count"] == 2
    assert res["skipped_count"] == 1
    assert res["status_counts"] == {"parsed": 1, "needs_review": 0, "ignored": 2, "total": 3}

    # Accounts overview banner count and connections counts reflect the dismissal
    acct = _call(mcp, "get_accounts_overview")
    assert acct["needs_review_documents_count"] == 0
    conn = _call(mcp, "get_connections_status")
    assert conn["document_status_counts"] == {"parsed": 1, "needs_review": 0, "ignored": 2, "total": 3}

    # Restoring parsed + one ignored doc only restores the ignored doc
    restored = _call(
        mcp,
        "update_ingested_documents_status",
        {"document_ids": [ids["parsed"], ids["review_1"]], "action": "restore"},
    )
    assert restored["updated_count"] == 1
    assert restored["skipped_count"] == 1
    assert restored["status_counts"] == {"parsed": 1, "needs_review": 1, "ignored": 1, "total": 3}

    acct_after = _call(mcp, "get_accounts_overview")
    assert acct_after["needs_review_documents_count"] == 1


def test_ignored_document_is_skipped_on_reingest_even_with_reprocess(tmp_path: Path) -> None:
    mcp, runtime, _ = _seed_documents(tmp_path)
    manual_dir = runtime.imports_dir / "manual" / "synthetic_test"
    manual_dir.mkdir(parents=True, exist_ok=True)
    unknown_csv = manual_dir / "unrecognized_notes.csv"
    unknown_csv.write_text("col_alpha,col_beta\nfoo,bar\n", encoding="utf-8")

    first = _call(
        mcp,
        "ingest_documents",
        {"source": "browser_download", "folder_path": str(manual_dir)},
    )
    assert first["needs_review_count"] == 1
    doc_id = int(first["needs_review"][0]["document_id"])

    # Dismiss the unrecognized file
    dismiss = _call(
        mcp,
        "update_ingested_documents_status",
        {"document_ids": [doc_id], "action": "ignore"},
    )
    assert dismiss["updated_count"] == 1

    # Re-ingesting the same folder (even with reprocess_needs_review=True) must skip it as duplicate
    second = _call(
        mcp,
        "ingest_documents",
        {"source": "browser_download", "folder_path": str(manual_dir), "reprocess_needs_review": True},
    )
    assert second["skipped_duplicate"] == 1
    assert second["needs_review_count"] == 0
    doc_row = runtime.repo.get_ingested_document(doc_id)
    assert doc_row is not None and doc_row["status"] == "ignored"


def test_app_document_review_tools_and_validation(tmp_path: Path) -> None:
    mcp, _, ids = _seed_documents(tmp_path)

    listed = _call(mcp, "app_list_ingested_documents", {"status": "needs_review", "limit": 50, "offset": 0})
    assert listed["total"] == 2
    assert len(listed["documents"]) == 2

    preview = _call(mcp, "app_get_ingested_document_preview", {"document_id": ids["review_1"]})
    assert preview["id"] == ids["review_1"]
    assert preview["extracted_summary"] == {"warnings": ["Unrecognized broker layout"]}
    assert len(preview["raw_preview_text"]) == 8_000
    assert preview["preview_truncated"] is True

    updated = _call(
        mcp,
        "app_update_ingested_doc_status",
        {"document_ids": [ids["review_2"]], "action": "ignore"},
    )
    assert updated["updated_count"] == 1
    assert updated["status_counts"]["ignored"] == 1

    with pytest.raises(Exception, match="not found"):
        _call(mcp, "app_get_ingested_document_preview", {"document_id": 999_999})

    with pytest.raises(Exception, match="non-empty"):
        _call(mcp, "update_ingested_documents_status", {"document_ids": [], "action": "ignore"})

    with pytest.raises(Exception, match="positive 64-bit integer"):
        _call(mcp, "update_ingested_documents_status", {"document_ids": [0], "action": "ignore"})


def test_preview_read_redacts_legacy_pii_and_enforces_page_budget(tmp_path: Path) -> None:
    mcp, runtime, _ = _seed_documents(tmp_path)
    repo = runtime.repo

    # Seed a legacy row containing unredacted SSN and IBAN in raw_preview_text
    legacy_id = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "external_id": "file-legacy-pii",
            "source_url": None,
            "filename": "synthetic_legacy_pii.pdf",
            "mime_type": "application/pdf",
            "file_hash_sha256": "d" * 64,
            "modified_time": "2026-10-04T10:00:00Z",
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": None,
            "raw_preview_text": "SSN 123-45-6789 IBAN ES9121000418450200051332 synthetic text",
        }
    )

    preview = _call(mcp, "app_get_ingested_document_preview", {"document_id": legacy_id})
    assert "123-45-6789" not in (preview["raw_preview_text"] or "")
    assert "ES9121000418450200051332" not in (preview["raw_preview_text"] or "")

    listed = _call(
        mcp,
        "list_ingested_documents",
        {"status": "needs_review", "limit": 10, "include_preview": True},
    )
    legacy_row = next(d for d in listed["documents"] if d["id"] == legacy_id)
    assert "123-45-6789" not in (legacy_row["raw_preview_text"] or "")
    assert "ES9121000418450200051332" not in (legacy_row["raw_preview_text"] or "")

    # Seed 20 large documents (each 2,000 chars) to verify 24,000-char page budget across list_ingested_documents
    for idx in range(20):
        repo.record_ingested_document(
            {
                "source_type": "browser_download",
                "external_id": f"file-big-{idx}",
                "source_url": None,
                "filename": f"synthetic_big_{idx:02d}.pdf",
                "mime_type": "application/pdf",
                "file_hash_sha256": f"{idx:064x}",
                "modified_time": "2026-10-05T10:00:00Z",
                "parser_used": None,
                "status": "needs_review",
                "extracted_summary_json": None,
                "raw_preview_text": "Z" * 2_000,
            }
        )
    big_page = _call(
        mcp,
        "list_ingested_documents",
        {"status": "needs_review", "limit": 50, "include_preview": True},
    )
    total_chars = sum(len(d.get("raw_preview_text") or "") for d in big_page["documents"])
    assert total_chars <= 24_000
    assert any(d.get("preview_truncated") is True and len(d.get("raw_preview_text") or "") == 0 for d in big_page["documents"])


def test_document_review_bounds_dedup_and_restore_reprocess(tmp_path: Path) -> None:
    mcp, runtime, ids = _seed_documents(tmp_path)

    # Duplicate IDs are deduplicated and non-existent IDs count as skipped
    res = _call(
        mcp,
        "update_ingested_documents_status",
        {"document_ids": [ids["review_1"], ids["review_1"], 999_999], "action": "ignore"},
    )
    assert res["requested_count"] == 2
    assert res["updated_count"] == 1
    assert res["skipped_count"] == 1

    # Invalid bounds rejected
    for bad_args in (
        {"status": "all", "limit": 0},
        {"status": "all", "limit": 201},
        {"status": "all", "offset": -1},
        {"status": "all", "offset": 100_001},
    ):
        with pytest.raises(Exception):
            _call(mcp, "list_ingested_documents", bad_args)

    with pytest.raises(Exception, match="200"):
        _call(mcp, "update_ingested_documents_status", {"document_ids": list(range(1, 202)), "action": "ignore"})

    # Restoring an ignored file allows re-ingesting with reprocess_needs_review=True
    manual_dir = runtime.imports_dir / "manual" / "synthetic_restore"
    manual_dir.mkdir(parents=True, exist_ok=True)
    unknown_csv = manual_dir / "unrecognized_restore.csv"
    unknown_csv.write_text("col_alpha,col_beta\n1,2\n", encoding="utf-8")
    first = _call(mcp, "ingest_documents", {"source": "browser_download", "folder_path": str(manual_dir)})
    doc_id = int(first["needs_review"][0]["document_id"])
    _call(mcp, "update_ingested_documents_status", {"document_ids": [doc_id], "action": "ignore"})
    _call(mcp, "update_ingested_documents_status", {"document_ids": [doc_id], "action": "restore"})
    reprocessed = _call(
        mcp,
        "ingest_documents",
        {"source": "browser_download", "folder_path": str(manual_dir), "reprocess_needs_review": True},
    )
    assert reprocessed["skipped_duplicate"] == 0
    assert reprocessed["needs_review_count"] == 1


def test_list_ingested_documents_by_ids_and_redact_before_truncate(tmp_path: Path) -> None:
    mcp, runtime, ids = _seed_documents(tmp_path)
    repo = runtime.repo

    # Construct a legacy preview where redacting 30 IBANs shrinks length by 270 chars
    # (900 -> 630), placing trailing_iban at raw offset 1748 (half-sliced across the old
    # 1,756-char cut point) and redacted offset 1478 (inside the 1,500-char output).
    iban_line = "IBAN ES9121000418450200051332 "  # 30 chars -> shrinks to 21 chars
    filler = ("A" * 847) + " "
    trailing_iban = "DE89370400440532013000"
    legacy_text = (iban_line * 30) + filler + trailing_iban + " " + ("B" * 500)
    shrink_id = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "external_id": "file-shrink-boundary",
            "source_url": None,
            "filename": "synthetic_shrink_boundary.pdf",
            "mime_type": "application/pdf",
            "file_hash_sha256": "e" * 64,
            "modified_time": "2026-10-06T10:00:00Z",
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": None,
            "raw_preview_text": legacy_text,
        }
    )

    # Multi-doc listing (1,500-char cap) must redact all 31 IBANs without leaking any fragment
    listed = _call(
        mcp,
        "list_ingested_documents",
        {"status": "all", "document_ids": [shrink_id, ids["review_1"]], "limit": 1, "offset": 0, "include_preview": True},
    )
    assert listed["total"] == 2
    assert len(listed["documents"]) == 1

    listed_both = _call(
        mcp,
        "list_ingested_documents",
        {"status": "all", "document_ids": [shrink_id, ids["review_1"]], "include_preview": True},
    )
    assert listed_both["total"] == 2
    shrink_row = next(d for d in listed_both["documents"] if d["id"] == shrink_id)
    assert "DE89" not in (shrink_row["raw_preview_text"] or "")
    assert "ES91" not in (shrink_row["raw_preview_text"] or "")
    assert (shrink_row["raw_preview_text"] or "").count("[REDACTED-IBAN]") == 31
    assert len(shrink_row["raw_preview_text"]) == 1_500
    assert shrink_row["preview_truncated"] is True

    # Single-doc explicit document_ids=[id] lookup returns up to 8,000 chars of redacted preview
    single = _call(
        mcp,
        "list_ingested_documents",
        {"status": "all", "document_ids": [ids["review_1"]], "include_preview": True},
    )
    assert single["total"] == 1
    assert len(single["documents"]) == 1
    assert len(single["documents"][0]["raw_preview_text"]) == 8_000
    assert single["documents"][0]["preview_truncated"] is True

    with pytest.raises(Exception, match="non-empty"):
        _call(mcp, "list_ingested_documents", {"status": "all", "document_ids": []})


def test_reviewed_holding_snapshot_refreshes_browser_fallback_portal_freshness(tmp_path: Path) -> None:
    """Preserved portal_id and explicit institution_id refresh browser_fallback freshness on commit."""
    mcp, runtime, _ = _seed_documents(tmp_path)
    repo = runtime.repo

    repo.upsert_institution(
        {
            "id": "synthetic_portal",
            "name": "Synthetic Portal",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "last_synced_at": None,
            "last_sync_status": None,
        }
    )
    repo.upsert_institution(
        {
            "id": "synthetic_payload_portal",
            "name": "Synthetic Payload Portal",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "last_synced_at": None,
            "last_sync_status": None,
        }
    )
    repo.upsert_institution(
        {
            "id": "statement_imports",
            "name": "Statement Imports",
            "connector_type": "gdrive_folder",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "enabled": True,
            "last_synced_at": None,
            "last_sync_status": None,
        }
    )
    repo.upsert_account(
        {
            "id": "synthetic_imported_acct",
            "institution_id": "statement_imports",
            "name": "Synthetic Imported Account",
            "account_type": "taxable_brokerage",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 1000.0,
            "balance_as_of": "2026-12-01",
            "active": True,
        }
    )

    # 1. Unmatched browser_download CSV preserves portal_id on needs_review without marking fresh yet.
    manual_dir = runtime.imports_dir / "manual" / "synthetic_portal"
    manual_dir.mkdir(parents=True, exist_ok=True)
    csv_path = manual_dir / "synthetic_unknown.csv"
    csv_path.write_text("col_a,col_b\nfoo,bar\n", encoding="utf-8")

    ingested = _call(
        mcp,
        "ingest_documents",
        {
            "source": "browser_download",
            "folder_path": str(manual_dir),
            "portal_id": "synthetic_portal",
        },
    )
    assert ingested["needs_review_count"] == 1
    assert ingested["needs_review"][0]["extracted_summary"] == {"portal_id": "synthetic_portal"}
    doc_id = int(ingested["needs_review"][0]["document_id"])
    doc_row = repo.get_ingested_document(doc_id)
    assert doc_row is not None
    assert doc_row["status"] == "needs_review"
    assert '"portal_id": "synthetic_portal"' in (doc_row["extracted_summary_json"] or "")
    inst_before = next(i for i in repo.list_institutions() if i["id"] == "synthetic_portal")
    assert inst_before["last_synced_at"] is None

    # 2. Committing holding_snapshot on an existing statement_imports account refreshes
    #    the preserved browser_fallback portal, while leaving statement_imports untouched.
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": doc_id,
            "record_type": "holding_snapshot",
            "payload": {
                "account_id": "synthetic_imported_acct",
                "ticker": "SYNTH-001",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "quantity": 1,
                "market_price_local": 1250.0,
                "market_value_local": 1250.0,
            },
        },
    )
    insts = {i["id"]: i for i in repo.list_institutions()}
    assert insts["synthetic_portal"]["last_sync_status"] == "ok"
    assert insts["synthetic_portal"]["last_synced_at"] is not None
    assert insts["statement_imports"]["last_synced_at"] is None
    assert insts["synthetic_payload_portal"]["last_synced_at"] is None

    # 3. Explicit payload institution_id also refreshes a browser_fallback institution
    #    for browser_download commits, but never for gdrive commits.
    doc_browser_2 = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "external_id": None,
            "source_url": None,
            "filename": "synthetic_manual_2.csv",
            "mime_type": ".csv",
            "file_hash_sha256": "f" * 64,
            "modified_time": None,
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": None,
            "raw_preview_text": "preview",
        }
    )
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": doc_browser_2,
            "record_type": "holding_snapshot",
            "payload": {
                "account_id": "synthetic_imported_acct",
                "institution_id": "synthetic_payload_portal",
                "ticker": "SYNTH-001",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "quantity": 1,
                "market_price_local": 1255.0,
                "market_value_local": 1255.0,
            },
        },
    )
    insts_after = {i["id"]: i for i in repo.list_institutions()}
    assert insts_after["synthetic_payload_portal"]["last_sync_status"] == "ok"
    assert insts_after["synthetic_payload_portal"]["last_synced_at"] is not None

    # gdrive source_type must not mark a browser_fallback institution fresh
    repo.upsert_institution(
        {
            "id": "synthetic_gdrive_guard",
            "name": "Synthetic GDrive Guard",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "last_synced_at": None,
            "last_sync_status": None,
        }
    )
    doc_gdrive = repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "file-gdrive-guard",
            "source_url": None,
            "filename": "synthetic_gdrive.csv",
            "mime_type": ".csv",
            "file_hash_sha256": "1" * 64,
            "modified_time": None,
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": '{"portal_id": "synthetic_gdrive_guard"}',
            "raw_preview_text": "preview",
        }
    )
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": doc_gdrive,
            "record_type": "holding_snapshot",
            "payload": {
                "account_id": "synthetic_imported_acct",
                "institution_id": "synthetic_gdrive_guard",
                "ticker": "SYNTH-001",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "quantity": 1,
                "market_price_local": 1260.0,
                "market_value_local": 1260.0,
            },
        },
    )
    guard_inst = next(i for i in repo.list_institutions() if i["id"] == "synthetic_gdrive_guard")
    assert guard_inst["last_synced_at"] is None

    # Direct browser_fallback account only refreshes itself, not a mismatched payload institution_id,
    # and non-string payload institution_id on an existing account is safely ignored.
    repo.upsert_institution(
        {
            "id": "synthetic_direct_portal",
            "name": "Synthetic Direct Portal",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "last_synced_at": None,
            "last_sync_status": None,
        }
    )
    repo.upsert_institution(
        {
            "id": "synthetic_other_portal",
            "name": "Synthetic Other Portal",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "last_synced_at": None,
            "last_sync_status": None,
        }
    )
    repo.upsert_account(
        {
            "id": "synthetic_direct_acct",
            "institution_id": "synthetic_direct_portal",
            "name": "Synthetic Direct Account",
            "account_type": "taxable_brokerage",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 500.0,
            "balance_as_of": "2026-12-01",
            "active": True,
        }
    )
    doc_direct = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "external_id": None,
            "source_url": None,
            "filename": "synthetic_direct.csv",
            "mime_type": ".csv",
            "file_hash_sha256": "2" * 64,
            "modified_time": None,
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": None,
            "raw_preview_text": "preview",
        }
    )
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": doc_direct,
            "record_type": "holding_snapshot",
            "payload": {
                "account_id": "synthetic_direct_acct",
                "institution_id": "synthetic_other_portal",
                "ticker": "SYNTH-002",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "quantity": 1,
                "market_price_local": 510.0,
                "market_value_local": 510.0,
            },
        },
    )
    insts_direct = {i["id"]: i for i in repo.list_institutions()}
    assert insts_direct["synthetic_direct_portal"]["last_sync_status"] == "ok"
    assert insts_direct["synthetic_direct_portal"]["last_synced_at"] is not None
    assert insts_direct["synthetic_other_portal"]["last_synced_at"] is None

    doc_nonstr = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "external_id": None,
            "source_url": None,
            "filename": "synthetic_nonstr.csv",
            "mime_type": ".csv",
            "file_hash_sha256": "3" * 64,
            "modified_time": None,
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": None,
            "raw_preview_text": "preview",
        }
    )
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": doc_nonstr,
            "record_type": "holding_snapshot",
            "payload": {
                "account_id": "synthetic_imported_acct",
                "institution_id": 12345,
                "ticker": "SYNTH-003",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "quantity": 1,
                "market_price_local": 100.0,
                "market_value_local": 100.0,
            },
        },
    )


def test_folder_inferred_portal_requires_review_and_balance_checkpoint_freshness(tmp_path: Path) -> None:
    """Folder-inferred browser_fallback portal_id, requires_review preservation, boundary guard, and balance_checkpoint."""
    mcp, runtime, _ = _seed_documents(tmp_path)
    repo = runtime.repo

    for inst_id, inst_name in (
        ("synthetic_folder_portal", "Synthetic Folder Portal"),
        ("synthetic_bofa_portal", "Synthetic BoA Portal"),
        ("synthetic_cp_direct", "Synthetic Checkpoint Direct"),
        ("synthetic_cp_other", "Synthetic Checkpoint Other"),
        ("synthetic_cp_gdrive", "Synthetic Checkpoint GDrive"),
    ):
        repo.upsert_institution(
            {
                "id": inst_id,
                "name": inst_name,
                "connector_type": "browser_fallback",
                "country_group": "US",
                "require_vpn_match": False,
                "enabled": True,
                "last_synced_at": None,
                "last_sync_status": None,
            }
        )
    repo.upsert_institution(
        {
            "id": "statement_imports",
            "name": "Statement Imports",
            "connector_type": "gdrive_folder",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "enabled": True,
            "last_synced_at": None,
            "last_sync_status": None,
        }
    )
    repo.upsert_account(
        {
            "id": "synthetic_imported_acct",
            "institution_id": "statement_imports",
            "name": "Synthetic Imported Account",
            "account_type": "taxable_brokerage",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 1000.0,
            "balance_as_of": "2026-12-01",
            "active": True,
        }
    )
    repo.upsert_account(
        {
            "id": "synthetic_cp_direct_acct",
            "institution_id": "synthetic_cp_direct",
            "name": "Synthetic Direct Checkpoint Account",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 500.0,
            "balance_as_of": "2026-12-01",
            "active": True,
        }
    )

    # 1. Mixed-case folder name matching a browser_fallback institution (no explicit portal_id)
    folder_dir = runtime.imports_dir / "manual" / "Synthetic_Folder_Portal"
    folder_dir.mkdir(parents=True, exist_ok=True)
    (folder_dir / "unknown.csv").write_text("col_a,col_b\n1,2\n", encoding="utf-8")

    ing_folder = _call(
        mcp,
        "ingest_documents",
        {"source": "browser_download", "folder_path": str(folder_dir)},
    )
    assert ing_folder["needs_review_count"] == 1
    assert ing_folder["needs_review"][0]["extracted_summary"] == {"portal_id": "synthetic_folder_portal"}
    folder_doc_id = int(ing_folder["needs_review"][0]["document_id"])
    folder_doc_row = repo.get_ingested_document(folder_doc_id)
    assert folder_doc_row is not None
    assert '"portal_id": "synthetic_folder_portal"' in (folder_doc_row["extracted_summary_json"] or "")
    inst_before = {i["id"]: i for i in repo.list_institutions()}
    assert inst_before["synthetic_folder_portal"]["last_synced_at"] is None

    # reprocess_needs_review=True preserves portal_id without marking fresh
    reproc = _call(
        mcp,
        "ingest_documents",
        {
            "source": "browser_download",
            "folder_path": str(folder_dir),
            "reprocess_needs_review": True,
        },
    )
    assert reproc["needs_review_count"] == 1
    assert reproc["needs_review"][0]["extracted_summary"] == {"portal_id": "synthetic_folder_portal"}
    reproc_doc = repo.get_ingested_document(folder_doc_id)
    assert reproc_doc is not None
    assert '"portal_id": "synthetic_folder_portal"' in (reproc_doc["extracted_summary_json"] or "")
    assert {i["id"]: i for i in repo.list_institutions()}["synthetic_folder_portal"]["last_synced_at"] is None

    # Committing holding_snapshot without payload institution_id refreshes folder-inferred portal
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": folder_doc_id,
            "record_type": "holding_snapshot",
            "payload": {
                "account_id": "synthetic_imported_acct",
                "ticker": "SYNTH-FOLDER",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "quantity": 1,
                "market_price_local": 1500.0,
                "market_value_local": 1500.0,
            },
        },
    )
    inst_after_folder = {i["id"]: i for i in repo.list_institutions()}
    assert inst_after_folder["synthetic_folder_portal"]["last_sync_status"] == "ok"
    assert inst_after_folder["synthetic_folder_portal"]["last_synced_at"] is not None
    assert inst_after_folder["statement_imports"]["last_synced_at"] is None

    # 2. Boundary guard: parent directory outside imports_dir matching a browser_fallback ID is NOT inferred
    from financial_planner.connectors.gdrive_statements import ingest_document_manifest

    outside_name = runtime.imports_dir.parent.name.lower()
    repo.upsert_institution(
        {
            "id": outside_name,
            "name": "Synthetic Outside Dir Guard",
            "connector_type": "browser_fallback",
            "country_group": "US",
            "require_vpn_match": False,
            "enabled": True,
            "last_synced_at": None,
            "last_sync_status": None,
        }
    )
    boundary_csv = runtime.imports_dir / "boundary_unknown.csv"
    boundary_csv.write_text("alpha,beta\nx,y\n", encoding="utf-8")
    boundary_res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(boundary_csv), "filename": boundary_csv.name}],
        allowed_root=runtime.imports_dir,
    )
    assert boundary_res["needs_review_count"] == 1
    assert "extracted_summary" not in boundary_res["needs_review"][0]
    boundary_doc = repo.get_ingested_document(int(boundary_res["needs_review"][0]["document_id"]))
    assert boundary_doc is not None
    assert boundary_doc["extracted_summary_json"] is None

    # 3. Parser-flagged requires_review=True (default BoA stmt.csv) preserves portal_id without marking fresh
    bofa_dir = runtime.imports_dir / "manual" / "synthetic_bofa_portal"
    bofa_dir.mkdir(parents=True, exist_ok=True)
    (bofa_dir / "stmt.csv").write_text(
        "Description,,Summary Amt.\n"
        'Beginning balance as of 06/20/2025,,"5,000.00"\n'
        'Total credits,,"1,200.50"\n'
        'Total debits,,"-450.25"\n'
        'Ending balance as of 12/18/2026,,"5,750.25"\n'
        "\n"
        "Date,Description,Amount,Running Bal.\n"
        '06/20/2025,Beginning balance as of 06/20/2025,,"5,000.00"\n'
        '06/24/2025,"PAYROLL DEPOSIT EXAMPLE CO","1,200.50","6,200.50"\n',
        encoding="utf-8",
    )
    ing_bofa = _call(
        mcp,
        "ingest_documents",
        {"source": "browser_download", "folder_path": str(bofa_dir)},
    )
    assert ing_bofa["needs_review_count"] == 1
    bofa_nr = ing_bofa["needs_review"][0]
    assert bofa_nr["parser_used"] == "bankofamerica_csv"
    assert bofa_nr["extracted_summary"]["requires_review"] is True
    assert bofa_nr["extracted_summary"]["portal_id"] == "synthetic_bofa_portal"
    bofa_doc_id = int(bofa_nr["document_id"])
    bofa_doc_row = repo.get_ingested_document(bofa_doc_id)
    assert bofa_doc_row is not None
    assert '"portal_id": "synthetic_bofa_portal"' in (bofa_doc_row["extracted_summary_json"] or "")
    assert {i["id"]: i for i in repo.list_institutions()}["synthetic_bofa_portal"]["last_synced_at"] is None

    # 4a. Committing balance_checkpoint on statement_imports account refreshes preserved portal
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": bofa_doc_id,
            "record_type": "balance_checkpoint",
            "payload": {
                "account_id": "synthetic_imported_acct",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "total_value_local": 5750.25,
            },
        },
    )
    inst_after_cp = {i["id"]: i for i in repo.list_institutions()}
    assert inst_after_cp["synthetic_bofa_portal"]["last_sync_status"] == "ok"
    assert inst_after_cp["synthetic_bofa_portal"]["last_synced_at"] is not None
    assert inst_after_cp["statement_imports"]["last_synced_at"] is None

    # 4b. Direct browser_fallback account refreshes only its owner, not mismatched payload institution_id
    doc_cp_direct = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "external_id": None,
            "source_url": None,
            "filename": "synthetic_cp_direct.csv",
            "mime_type": ".csv",
            "file_hash_sha256": "4" * 64,
            "modified_time": None,
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": None,
            "raw_preview_text": "preview",
        }
    )
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": doc_cp_direct,
            "record_type": "balance_checkpoint",
            "payload": {
                "account_id": "synthetic_cp_direct_acct",
                "institution_id": "synthetic_cp_other",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "total_value_local": 510.0,
            },
        },
    )
    inst_cp_direct = {i["id"]: i for i in repo.list_institutions()}
    assert inst_cp_direct["synthetic_cp_direct"]["last_sync_status"] == "ok"
    assert inst_cp_direct["synthetic_cp_direct"]["last_synced_at"] is not None
    assert inst_cp_direct["synthetic_cp_other"]["last_synced_at"] is None

    # 4c. gdrive source_type balance_checkpoint must NOT mark browser_fallback fresh
    doc_cp_gdrive = repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "file-cp-gdrive",
            "source_url": None,
            "filename": "synthetic_cp_gdrive.csv",
            "mime_type": ".csv",
            "file_hash_sha256": "5" * 64,
            "modified_time": None,
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": '{"portal_id": "synthetic_cp_gdrive"}',
            "raw_preview_text": "preview",
        }
    )
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": doc_cp_gdrive,
            "record_type": "balance_checkpoint",
            "payload": {
                "account_id": "synthetic_imported_acct",
                "institution_id": "synthetic_cp_gdrive",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "total_value_local": 600.0,
            },
        },
    )
    assert {i["id"]: i for i in repo.list_institutions()}["synthetic_cp_gdrive"]["last_synced_at"] is None


def test_browser_fallback_freshness_mutation_guards(tmp_path: Path) -> None:
    """Verify fallback break, source/connector folder guards, specific institution preservation, redaction, and PDF re-discovery."""
    from financial_planner.connectors.gdrive_statements import ingest_document_manifest

    mcp, runtime, _ = _seed_documents(tmp_path)
    repo = runtime.repo

    for inst_id, ctype in (
        ("synthetic_fb_payload", "browser_fallback"),
        ("synthetic_fb_doc", "browser_fallback"),
        ("synthetic_non_bf", "gdrive_folder"),
        ("statement_imports", "gdrive_folder"),
        ("bankofamerica", "browser_fallback"),
    ):
        repo.upsert_institution(
            {
                "id": inst_id,
                "name": f"Inst {inst_id}",
                "connector_type": ctype,
                "country_group": "US" if ctype == "browser_fallback" else "GLOBAL",
                "require_vpn_match": False,
                "enabled": True,
                "last_synced_at": None,
                "last_sync_status": None,
            }
        )
    repo.upsert_account(
        {
            "id": "synthetic_imported_acct",
            "institution_id": "statement_imports",
            "name": "Synthetic Imported Account",
            "account_type": "taxable_brokerage",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 1000.0,
            "balance_as_of": "2026-12-01",
            "active": True,
        }
    )

    # 1. Fallback `break`: when both payload.institution_id and doc portal_id are valid
    #    browser_fallback IDs on a statement_imports account, only payload.institution_id refreshes.
    doc_both = repo.record_ingested_document(
        {
            "source_type": "browser_download",
            "external_id": None,
            "source_url": None,
            "filename": "synthetic_both.csv",
            "mime_type": ".csv",
            "file_hash_sha256": "6" * 64,
            "modified_time": None,
            "parser_used": None,
            "status": "needs_review",
            "extracted_summary_json": '{"portal_id": "synthetic_fb_doc"}',
            "raw_preview_text": "preview",
        }
    )
    _call(
        mcp,
        "record_parsed_statement",
        {
            "document_id": doc_both,
            "record_type": "balance_checkpoint",
            "payload": {
                "account_id": "synthetic_imported_acct",
                "institution_id": "synthetic_fb_payload",
                "as_of_date": "2026-12-30",
                "currency": "USD",
                "total_value_local": 1001.0,
            },
        },
    )
    insts_both = {i["id"]: i for i in repo.list_institutions()}
    assert insts_both["synthetic_fb_payload"]["last_sync_status"] == "ok"
    assert insts_both["synthetic_fb_payload"]["last_synced_at"] is not None
    assert insts_both["synthetic_fb_doc"]["last_synced_at"] is None

    # 2. Source gate: ingesting via source="gdrive" in a folder matching a browser_fallback ID does NOT infer portal_id.
    fb_dir = runtime.imports_dir / "manual" / "synthetic_fb_doc"
    fb_dir.mkdir(parents=True, exist_ok=True)
    (fb_dir / "gdrive_unknown.csv").write_text("k,v\na,b\n", encoding="utf-8")
    ing_gdrive = _call(
        mcp,
        "ingest_documents",
        {"source": "gdrive", "folder_path": str(fb_dir)},
    )
    assert ing_gdrive["needs_review_count"] == 1
    assert "extracted_summary" not in ing_gdrive["needs_review"][0]
    gdrive_doc = repo.get_ingested_document(int(ing_gdrive["needs_review"][0]["document_id"]))
    assert gdrive_doc is not None
    assert gdrive_doc["extracted_summary_json"] is None

    # 3. connector_type='browser_fallback' filter: unmatched browser_download CSV in non-browser_fallback folder does NOT infer portal_id.
    non_bf_dir = runtime.imports_dir / "manual" / "synthetic_non_bf"
    non_bf_dir.mkdir(parents=True, exist_ok=True)
    (non_bf_dir / "unknown_non_bf.csv").write_text("k,v\nc,d\n", encoding="utf-8")
    ing_non_bf = _call(
        mcp,
        "ingest_documents",
        {"source": "browser_download", "folder_path": str(non_bf_dir)},
    )
    assert ing_non_bf["needs_review_count"] == 1
    assert "extracted_summary" not in ing_non_bf["needs_review"][0]
    non_bf_doc = repo.get_ingested_document(int(ing_non_bf["needs_review"][0]["document_id"]))
    assert non_bf_doc is not None
    assert non_bf_doc["extracted_summary_json"] is None

    # 4. allowed_root=None disables folder inference cleanly.
    unconfined_csv = fb_dir / "unconfined_unknown.csv"
    unconfined_csv.write_text("k,v\ne,f\n", encoding="utf-8")
    unconfined_res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(unconfined_csv), "filename": unconfined_csv.name}],
        allowed_root=None,
    )
    assert unconfined_res["needs_review_count"] == 1
    assert "extracted_summary" not in unconfined_res["needs_review"][0]

    # 5. Specific parser institution_id != "statement_imports" on requires_review is NOT overwritten/shadowed by folder portal_id.
    (fb_dir / "stmt.csv").write_text(
        "Description,,Summary Amt.\n"
        'Beginning balance as of 06/20/2025,,"5,000.00"\n'
        'Total credits,,"1,200.50"\n'
        'Total debits,,"-450.25"\n'
        'Ending balance as of 12/18/2026,,"5,750.25"\n'
        "\n"
        "Date,Description,Amount,Running Bal.\n"
        '06/20/2025,Beginning balance as of 06/20/2025,,"5,000.00"\n'
        '06/24/2025,"PAYROLL DEPOSIT EXAMPLE CO","1,200.50","6,200.50"\n',
        encoding="utf-8",
    )
    ing_specific = _call(
        mcp,
        "ingest_documents",
        {"source": "browser_download", "folder_path": str(fb_dir)},
    )
    stmt_entries = [e for e in ing_specific["needs_review"] if e["filename"] == "stmt.csv"]
    assert len(stmt_entries) == 1
    specific_summary = stmt_entries[0]["extracted_summary"]
    assert specific_summary["institution_id"] == "bankofamerica"
    assert "portal_id" not in specific_summary

    # 6. Redact-before-truncate on >80-char PII/secret-bearing portal_id.
    raw_pii_portal = ("p" * 74) + " 12345678901234567890"
    pii_csv = fb_dir / "pii_portal.csv"
    pii_csv.write_text("k,v\ng,h\n", encoding="utf-8")
    pii_res = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(pii_csv), "filename": pii_csv.name, "portal_id": raw_pii_portal}],
        allowed_root=runtime.imports_dir,
    )
    assert pii_res["needs_review_count"] == 1
    saved_pid = pii_res["needs_review"][0]["extracted_summary"]["portal_id"]
    assert len(saved_pid) <= 80
    assert "1234" not in saved_pid
    assert "****" in saved_pid

    # 7. Re-discovering an existing non-structured needs_review PDF preserves extracted_summary in response.
    pdf_path = fb_dir / "synthetic_unmatched.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% synthetic placeholder\n")
    first_pdf = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(pdf_path), "filename": pdf_path.name}],
        allowed_root=runtime.imports_dir,
    )
    assert first_pdf["needs_review_count"] == 1
    assert first_pdf["needs_review"][0]["extracted_summary"] == {"portal_id": "synthetic_fb_doc"}
    second_pdf = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(pdf_path), "filename": pdf_path.name}],
        allowed_root=runtime.imports_dir,
    )
    assert second_pdf["needs_review_count"] == 1
    assert second_pdf["needs_review"][0]["extracted_summary"] == {"portal_id": "synthetic_fb_doc"}
