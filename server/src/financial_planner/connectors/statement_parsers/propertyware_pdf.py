"""Deterministic Propertyware Owner Statement Detail PDF parser (`propertyware_pdf`).

Extracts monthly rental income, operating expenses, CapEx, debt service, owner draw,
owner contributions, and beginning/ending reserve balances via `pdfplumber`, supports
both single-property and consolidated multi-property owner statements (e.g. one manager
reporting 2+ rental homes in a single PDF), verifies Golden Vector #5 balance checksums,
and atomically upserts into `property_cashflows` when matched to active rental properties.

Enforces `MAX_PDF_BYTES` (25 MiB) and `MAX_TEXT_CHARS` (500k) DoS caps and never crashes
on corrupt/unrecognized PDFs (returns `None` so ingestion queues `needs_review`).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from .appfolio_pdf import (
    PROPERTYWARE_MARKER_RE,
    extract_pdf_text_bounded,
    parse_owner_statement_sections,
    persist_parsed_owner_summary,
)
from .mortgage_tax_pdf import MAX_TEXT_CHARS


def parse_propertyware_owner_text(
    text: str,
    filename: str = "",
    *,
    parser_hint: str = "auto",
) -> tuple[str, dict[str, Any]] | None:
    """Deterministically parse extracted Propertyware Owner Statement Detail text (single or multi-property)."""
    if not text or not text.strip():
        return None
    hint = (parser_hint or "auto").strip().lower()
    combined = f"{filename}\n{text[:MAX_TEXT_CHARS]}"

    if hint != "propertyware_pdf" and not PROPERTYWARE_MARKER_RE.search(combined):
        return None

    summary = parse_owner_statement_sections(text, filename=filename, source_tag="propertyware_pdf")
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
    portal_id: str | None = None,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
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
    persist_parsed_owner_summary(
        conn,
        summary=summary,
        source_tag="propertyware_pdf",
        document_id=document_id,
        full_text=full_text,
        default_property_id=default_property_id,
        portal_id=portal_id,
    )
    return parser_name, summary
