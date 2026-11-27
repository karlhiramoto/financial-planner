"""Deterministic Propertyware Owner Statement Detail PDF parser (`propertyware_pdf`).

Extracts monthly rental income, operating expenses, CapEx, debt service, owner draw,
and beginning/ending reserve balances via `pdfplumber`, verifies Golden Vector #5
balance checksum (`abs(expected_ending - stated_ending) <= 0.05`), and atomically
upserts into `property_cashflows` when matched to an active rental property.

Enforces `MAX_PDF_BYTES` (25 MiB) and `MAX_TEXT_CHARS` (500k) DoS caps and never crashes
on corrupt/unrecognized PDFs (returns `None` so ingestion queues `needs_review`).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from .appfolio_pdf import (
    PROPERTYWARE_MARKER_RE,
    _parse_owner_statement_fields,
    extract_pdf_text_bounded,
    resolve_matching_property_id,
    upsert_owner_statement_cashflow,
)
from .mortgage_tax_pdf import MAX_TEXT_CHARS


def parse_propertyware_owner_text(
    text: str,
    filename: str = "",
    *,
    parser_hint: str = "auto",
) -> tuple[str, dict[str, Any]] | None:
    """Deterministically parse extracted Propertyware Owner Statement Detail text."""
    if not text or not text.strip():
        return None
    hint = (parser_hint or "auto").strip().lower()
    combined = f"{filename}\n{text[:MAX_TEXT_CHARS]}"

    if hint != "propertyware_pdf" and not PROPERTYWARE_MARKER_RE.search(combined):
        return None

    summary = _parse_owner_statement_fields(text, filename=filename, source_tag="propertyware_pdf")
    if summary is None:
        return None
    return "propertyware_pdf", summary


def parse_propertyware_owner_pdf(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    default_property_id: str | None = None,
    fx_usd_per_eur: float = 1.10,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Extract and parse a Propertyware Owner Statement PDF, upserting into `property_cashflows` on match."""
    _ = (repo, fx_usd_per_eur)
    full_text = extract_pdf_text_bounded(path)
    if not full_text:
        return None

    parsed = parse_propertyware_owner_text(full_text, filename=path.name, parser_hint=parser_hint)
    if parsed is None:
        return None

    parser_name, summary = parsed
    prop_id = resolve_matching_property_id(
        conn,
        default_property_id=default_property_id,
        property_name=summary.get("property_name"),
    )
    summary["property_id"] = prop_id
    if prop_id is not None:
        upsert_owner_statement_cashflow(
            conn,
            property_id=prop_id,
            summary=summary,
            source="propertyware_pdf",
            document_id=document_id,
        )
        summary["persisted_to_cashflows"] = True
    else:
        summary["persisted_to_cashflows"] = False
        summary.setdefault("warnings", []).append(
            f"Unmatched rental property '{summary.get('property_name') or 'unknown'}': "
            "statement summary recorded, but not persisted to property_cashflows."
        )

    return parser_name, summary
