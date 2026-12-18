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
        "app_update_ingested_documents_status",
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
