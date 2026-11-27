"""Deterministic AppFolio Owner Statement PDF parser (`appfolio_pdf`).

Extracts monthly rental income, operating expenses, CapEx, debt service, owner draw,
and beginning/ending owner reserve balances via `pdfplumber`, verifies Golden Vector #5
balance equation (`abs(expected_ending - stated_ending) <= 0.05`), and atomically upserts
into `property_cashflows` when matched to an active property.

Enforces `MAX_PDF_BYTES` (25 MiB) and `MAX_TEXT_CHARS` (500k) DoS caps and never crashes
on corrupt/unrecognized PDFs (returns `None` so ingestion queues `needs_review`).
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from .mortgage_tax_pdf import (
    MAX_PDF_BYTES,
    MAX_PDF_PAGES,
    MAX_TEXT_CHARS,
    MONEY_TOKEN,
    _OPT_PAREN_LABEL,
    _VAL_SEP,
    _extract_first_amount,
    _sanitize_entity_name,
)

APPFOLIO_MARKER_RE = re.compile(r"\bappfolio\b", re.IGNORECASE)
OWNER_STATEMENT_RE = re.compile(r"\bOwner\s+Statement\b", re.IGNORECASE)
PROPERTYWARE_MARKER_RE = re.compile(
    r"\bpropertyware\b|\bOwner\s+Statement\s+Detail\b|\bPortfolio\s+Balance\s+Summary\b",
    re.IGNORECASE,
)

MONTH_NAME_MAP = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}


def _extract_statement_month(text: str, filename: str) -> str | None:
    """Extract statement period as `YYYY-MM` from statement text or filename."""
    # Explicit YYYY-MM in text or filename
    m_iso = re.search(r"(?:Statement\s+(?:Period|Month|Date)|Period|Month)\s*[:\-]\s*(20\d{2})-(0[1-9]|1[0-2])\b", text, re.IGNORECASE)
    if m_iso:
        return f"{m_iso.group(1)}-{m_iso.group(2)}"

    # Date range e.g. 05/01/2026 - 05/31/2026 or 2026-05-01 to 2026-05-31
    m_slash = re.search(r"(?:Statement\s+Period|Period|For\s+Period|Ending)\s*[:\-]?\s*(0?[1-9]|1[0-2])/\d{1,2}/(20\d{2})", text, re.IGNORECASE)
    if m_slash:
        return f"{m_slash.group(2)}-{int(m_slash.group(1)):02d}"

    # Month name + year (e.g. "May 2026" or "May 31, 2026")
    m_word = re.search(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+(?:\d{1,2},?\s+)?(20\d{2})\b",
        text,
        re.IGNORECASE,
    )
    if m_word:
        mo = MONTH_NAME_MAP.get(m_word.group(1).lower())
        if mo:
            return f"{m_word.group(2)}-{mo:02d}"

    # Filename fallback (e.g. 2026-05_Owner_Statement.pdf or 2026_05_...)
    m_fn = re.search(r"\b(20\d{2})[-_](0[1-9]|1[0-2])\b", filename)
    if m_fn:
        return f"{m_fn.group(1)}-{m_fn.group(2)}"

    # Fallback ISO date anywhere near top
    m_any = re.search(r"\b(20\d{2})-(0[1-9]|1[0-2])-\d{2}\b", text[:600])
    if m_any:
        return f"{m_any.group(1)}-{m_any.group(2)}"
    return None


def _extract_property_name(text: str) -> str | None:
    patterns = [
        r"(?:Property|Portfolio|Building|Rental\s+Unit)\s*(?:Name)?\s*[:\-]\s*([^\r\n]+)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            cleaned = _sanitize_entity_name(m.group(1))
            if cleaned:
                return cleaned
    return None


def _normalize_match_key(raw: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(raw or "").lower()).strip()


def resolve_matching_property_id(
    conn: sqlite3.Connection,
    *,
    default_property_id: str | None,
    property_name: str | None,
) -> str | None:
    """Resolve an active rental `properties.id` cleanly without matching primary residences or tiny substrings."""
    rows = conn.execute("SELECT id, name, property_role FROM properties WHERE active = 1").fetchall()
    active = [(str(r["id"]), str(r["name"]), str(r["property_role"] or "").strip().lower()) for r in rows]
    if not active:
        return None
    if default_property_id and any(pid == default_property_id for pid, _, _ in active):
        return default_property_id

    norm_target = _normalize_match_key(property_name)
    if not norm_target:
        return None

    # Exclude primary residences from automatic rental owner-statement name matching
    rentals = [(pid, pname) for pid, pname, role in active if role != "primary_residence"]
    if not rentals:
        return None

    exact = [pid for pid, pname in rentals if _normalize_match_key(pname) == norm_target]
    if len(exact) == 1:
        return exact[0]

    if len(norm_target) < 4:
        return None

    partial = [
        pid
        for pid, pname in rentals
        if len(_normalize_match_key(pname)) >= 4
        and (norm_target in _normalize_match_key(pname) or _normalize_match_key(pname) in norm_target)
    ]
    if len(partial) == 1:
        return partial[0]
    return None


def upsert_owner_statement_cashflow(
    conn: sqlite3.Connection,
    *,
    property_id: str,
    summary: dict[str, Any],
    source: str,
    document_id: int,
) -> None:
    """Atomically upsert parsed owner statement fields into `property_cashflows` on caller's `conn`."""
    conn.execute(
        """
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
        """,
        (
            property_id,
            summary["month"],
            summary["currency"],
            float(summary["gross_rent"]),
            float(summary["vacancy_loss"]),
            float(summary["management_fee"]),
            float(summary["repairs_maintenance"]),
            float(summary["capex"]),
            float(summary["taxes_insurance_hoa"]),
            float(summary["utilities_other"]),
            float(summary["debt_service"]),
            float(summary["owner_draw"]),
            summary.get("beginning_reserve"),
            summary.get("ending_reserve"),
            int(bool(summary.get("checksum_verified", False))),
            source,
            document_id,
        ),
    )


def extract_pdf_text_bounded(path: Path) -> str | None:
    """Safely extract bounded PDF text via `pdfplumber` respecting DoS size and page caps."""
    try:
        if path.stat().st_size > MAX_PDF_BYTES:
            return None
    except OSError:
        return None

    try:
        import pdfplumber  # noqa: PLC0415

        chunks: list[str] = []
        total_chars = 0
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages[:MAX_PDF_PAGES]:
                page_text = page.extract_text() or ""
                if page_text.strip():
                    chunks.append(page_text)
                    total_chars += len(page_text)
                    if total_chars >= MAX_TEXT_CHARS:
                        break
        full_text = "\n\n".join(chunks)[:MAX_TEXT_CHARS]
        return full_text if full_text.strip() else None
    except Exception:  # noqa: BLE001
        return None


def _parse_owner_statement_fields(
    text: str,
    *,
    filename: str,
    source_tag: str,
) -> dict[str, Any] | None:
    """Extract canonical owner statement line items and compute Golden Vector #5 balance checksum."""
    bounded = text[:MAX_TEXT_CHARS]
    month = _extract_statement_month(bounded, filename)
    if not month:
        return None

    beg_res = _extract_first_amount(
        bounded,
        [
            rf"\bBeginning\s+(?:Owner\s+)?(?:Reserve|Cash\s+Balance|Balance)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"\bOpening\s+(?:Reserve|Cash\s+Balance|Balance)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    end_res = _extract_first_amount(
        bounded,
        [
            rf"\bEnding\s+(?:Owner\s+)?(?:Reserve|Cash\s+Balance|Balance)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"\bClosing\s+(?:Reserve|Cash\s+Balance|Balance)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )

    gross_rent = abs(
        _extract_first_amount(
            bounded,
            [
                rf"\b(?:Gross\s+Rent|Total\s+Rent(?:al)?\s+Income|Rent(?:al)?\s+Income|Total\s+Operating\s+Income|Rent\s+Collected)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"\bRent\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        or 0.0
    )
    vacancy_loss = abs(
        _extract_first_amount(
            bounded,
            [
                rf"\b(?:Vacancy\s+Loss|Rent\s+Concessions?)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"\bVacancy\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        or 0.0
    )
    management_fee = abs(
        _extract_first_amount(
            bounded,
            [
                rf"\b(?:Property\s+)?(?:Management|Mgmt\.?)\s+Fees?\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        or 0.0
    )
    repairs = abs(
        _extract_first_amount(
            bounded,
            [
                rf"\b(?:Repairs?\s*(?:&|and|/)\s*Maintenance|Maintenance\s*(?:&|and|/)\s*Repairs?|Repairs?\s+Expense)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"\bRepairs\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        or 0.0
    )
    capex = abs(
        _extract_first_amount(
            bounded,
            [
                rf"\b(?:Capital\s+Expenditures?|Capital\s+Improvements?|CapEx)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        or 0.0
    )
    taxes_ins_hoa = abs(
        _extract_first_amount(
            bounded,
            [
                rf"\b(?:Taxes\s*[,/&]\s*Insurance(?:\s*[,/&]\s*HOA)?|Taxes/Ins/HOA|Property\s+Taxes?\s*(?:&|and)\s*Insurance|HOA\s+Dues?)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        or 0.0
    )
    utilities_other = abs(
        _extract_first_amount(
            bounded,
            [
                rf"\b(?:Utilities\s*(?:&|and|/)\s*Other|Other\s+Operating\s+Expenses?|Other\s+Expenses?)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"\bUtilities\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        or 0.0
    )
    debt_service = abs(
        _extract_first_amount(
            bounded,
            [
                rf"\b(?:Debt\s+Service|Mortgage\s+Payment)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        or 0.0
    )
    owner_draw = abs(
        _extract_first_amount(
            bounded,
            [
                rf"\b(?:Owner\s+Draw|Owner\s+Distributions?|Owner\s+Disbursements?|Disbursement\s+to\s+Owner)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        or 0.0
    )

    # Confidence guard: must find at least one financial line item alongside a valid month
    if gross_rent == 0.0 and owner_draw == 0.0 and beg_res is None and end_res is None:
        return None

    eur_hits = len(re.findall(r"€|\bEUR\b", bounded))
    usd_hits = len(re.findall(r"\$|\bUSD\b", bounded))
    currency = "EUR" if eur_hits > usd_hits else "USD"

    warnings: list[str] = []
    checksum_discrepancy: float | None = None
    if beg_res is not None and end_res is not None:
        expected_ending = (
            beg_res
            + gross_rent
            - vacancy_loss
            - management_fee
            - repairs
            - capex
            - taxes_ins_hoa
            - utilities_other
            - debt_service
            - owner_draw
        )
        checksum_discrepancy = round(expected_ending - end_res, 2)
        checksum_verified = abs(checksum_discrepancy) <= 0.05
        if not checksum_verified:
            warnings.append(
                f"{source_tag} reserve balance checksum mismatch of {checksum_discrepancy:+.2f} {currency} "
                f"(expected ending reserve {expected_ending:.2f}, stated {end_res:.2f})."
            )
    else:
        checksum_verified = False
        warnings.append(
            f"{source_tag} statement omitted beginning or ending reserve balance; checksum could not be verified."
        )

    noi = round(gross_rent - vacancy_loss - management_fee - repairs - taxes_ins_hoa - utilities_other, 2)
    net_cashflow = round(noi - capex - debt_service, 2)

    return {
        "record_type": "property_cashflow",
        "source": source_tag,
        "month": month,
        "property_name": _extract_property_name(bounded),
        "currency": currency,
        "beginning_reserve": round(beg_res, 2) if beg_res is not None else None,
        "gross_rent": round(gross_rent, 2),
        "vacancy_loss": round(vacancy_loss, 2),
        "management_fee": round(management_fee, 2),
        "repairs_maintenance": round(repairs, 2),
        "capex": round(capex, 2),
        "taxes_insurance_hoa": round(taxes_ins_hoa, 2),
        "utilities_other": round(utilities_other, 2),
        "debt_service": round(debt_service, 2),
        "owner_draw": round(owner_draw, 2),
        "ending_reserve": round(end_res, 2) if end_res is not None else None,
        "noi": noi,
        "net_cashflow": net_cashflow,
        "checksum_verified": checksum_verified,
        "checksum_discrepancy": checksum_discrepancy,
        "warnings": warnings,
    }


def parse_appfolio_owner_text(
    text: str,
    filename: str = "",
    *,
    parser_hint: str = "auto",
) -> tuple[str, dict[str, Any]] | None:
    """Deterministically parse extracted AppFolio Owner Statement text."""
    if not text or not text.strip():
        return None
    hint = (parser_hint or "auto").strip().lower()
    combined = f"{filename}\n{text[:MAX_TEXT_CHARS]}"

    if hint != "appfolio_pdf":
        if PROPERTYWARE_MARKER_RE.search(combined) and not APPFOLIO_MARKER_RE.search(combined):
            return None
        if not (APPFOLIO_MARKER_RE.search(combined) or OWNER_STATEMENT_RE.search(combined)):
            return None

    summary = _parse_owner_statement_fields(text, filename=filename, source_tag="appfolio_pdf")
    if summary is None:
        return None
    return "appfolio_pdf", summary


def parse_appfolio_owner_pdf(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    default_property_id: str | None = None,
    fx_usd_per_eur: float = 1.10,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Extract and parse an AppFolio Owner Statement PDF, upserting into `property_cashflows` on match."""
    _ = (repo, fx_usd_per_eur)
    full_text = extract_pdf_text_bounded(path)
    if not full_text:
        return None

    parsed = parse_appfolio_owner_text(full_text, filename=path.name, parser_hint=parser_hint)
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
            source="appfolio_pdf",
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
