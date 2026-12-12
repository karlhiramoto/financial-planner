"""Deterministic AppFolio Owner Statement PDF parser (`appfolio_pdf`).

Extracts monthly rental income, operating expenses, CapEx, debt service, owner draw,
owner contributions, and beginning/ending owner reserve balances via `pdfplumber`,
verifies Golden Vector #5 balance equation (`abs(expected_ending - stated_ending) <= 0.05`),
supports alias-aware and multi-property consolidated statements, and atomically upserts
into `property_cashflows` when matched to active rental properties.

Enforces `MAX_PDF_BYTES` (25 MiB) and `MAX_TEXT_CHARS` (500k) DoS caps and never crashes
on corrupt/unrecognized PDFs (returns `None` so ingestion queues `needs_review`).
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from ._common import parse_number
from .mortgage_tax_pdf import (
    MAX_PDF_BYTES,
    MAX_PDF_PAGES,
    MAX_TEXT_CHARS,
    MONEY_TOKEN,
    _OPT_PAREN_LABEL,
    _VAL_SEP,
    _extract_first_amount,
    _extract_street_signature,
    _normalize_match_key,
    _sanitize_entity_name,
)

APPFOLIO_MARKER_RE = re.compile(r"\bappfolio\b", re.IGNORECASE)
OWNER_STATEMENT_RE = re.compile(r"\bOwner\s+Statement\b", re.IGNORECASE)
PROPERTYWARE_MARKER_RE = re.compile(
    r"\bpropertyware\b|\bOwner\s+Statement\s+Detail\b|\bPortfolio\s+Balance\s+Summary\b",
    re.IGNORECASE,
)
_NATIVE_PW_HEADER_RE = re.compile(r"\bOWNER\s+STATEMENT\b", re.IGNORECASE)
NATIVE_PW_SECTION_RE = re.compile(r"^Income\s+And\s+Expenses:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


def is_native_propertyware_layout(text: str, filename: str = "") -> bool:
    """True for a native (possibly white-labeled) Propertyware Owner Statement layout.

    Native statements carry `OWNER STATEMENT` in the page header and one `Income And Expenses: <Property>`
    section per property. AppFolio-branded text is never claimed. Shared by both parsers so the
    AppFolio `auto` path declines a native statement the Propertyware parser rejected (e.g. an annual one).
    """
    bounded = text[:MAX_TEXT_CHARS]
    if APPFOLIO_MARKER_RE.search(f"{filename}\n{bounded}"):
        return False
    return bool(_NATIVE_PW_HEADER_RE.search(bounded[:1000]) and NATIVE_PW_SECTION_RE.search(bounded))


PRIMARY_PROP_HEADER_RE = re.compile(
    r"(?m)^[ \t]{0,16}(?:Property|Building|Rental[ \t]+Unit)(?:[ \t]+Name)?(?:[ \t]{0,16}:[ \t]{0,16}|[ \t]{1,16}-[ \t]{1,16})([^\r\n]+)$",
    re.IGNORECASE,
)
PORTFOLIO_HEADER_RE = re.compile(
    r"(?m)^[ \t]{0,16}Portfolio(?:[ \t]+Name)?(?:[ \t]{0,16}:[ \t]{0,16}|[ \t]{1,16}-[ \t]{1,16})([^\r\n]+)$",
    re.IGNORECASE,
)
SECTION_PROP_HEADER_RE = re.compile(
    r"(?m)^[ \t]{0,16}(?:Property|Portfolio|Building|Rental[ \t]+Unit)(?:[ \t]+Name)?(?:[ \t]{0,16}:[ \t]{0,16}|[ \t]{1,16}-[ \t]{1,16})([^\r\n]+)$",
    re.IGNORECASE,
)
_PROP_HEADER_MONEY_RE = re.compile(r"[$€£]|\b\d{1,3}(?:,\d{3})*\.\d{2}\b|\b\d+,\d{2}\b")
_PROP_HEADER_EXPENSE_PREFIX_RE = re.compile(
    r"^(?:tax(?:es)?|insurance|management|mgmt|repairs?|maintenance|hoa|reserve|utilities?|"
    r"fees?|expenses?|total|subtotal|balance|owner[ \t]+draw|distribution|income|rent)\b",
    re.IGNORECASE,
)


def _is_valid_property_header_value(raw_value: str) -> bool:
    """Reject expense/chart-of-accounts lines like `Property - Insurance: $150.00` from being treated as property headers."""
    val = raw_value.strip()
    if not val or _PROP_HEADER_MONEY_RE.search(val):
        return False
    if _PROP_HEADER_EXPENSE_PREFIX_RE.match(val):
        return False
    return bool(_sanitize_entity_name(val))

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
    m_iso = re.search(
        r"(?:Statement[ \t]+(?:Period|Month|Date)|Period|Month)[ \t]{0,16}[:\-][ \t]{0,16}(20\d{2})-(0[1-9]|1[0-2])\b",
        text,
        re.IGNORECASE,
    )
    if m_iso:
        return f"{m_iso.group(1)}-{m_iso.group(2)}"

    header_text = text[:1500]
    _mo_names = (
        r"January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
    )
    _period_lbl = (
        r"(?:Statement[ \t]{1,4})?(?:Period|Dates?)|For[ \t]{1,4}(?:the[ \t]{1,4})?Period|"
        r"Ending|Date[ \t]{1,4}Range"
    )
    # Bounded quantifiers keep these line-anchored searches linear on long whitespace runs (ReDoS guard).
    _labeled_range_prefix = (
        rf"(?m)^[ \t]{{0,16}}(?:{_period_lbl})(?:[ \t]{{0,16}}[:\-][ \t]{{0,16}}|[ \t]{{1,16}})"
    )
    _unlabeled_range_prefix = r"(?m)^[ \t]{0,16}"
    _word_date = (
        rf"(?:({_mo_names})\.?[ \t]{{1,8}}\d{{1,2}},?[ \t]{{1,8}}(20\d{{2}})"
        rf"|\d{{1,2}}[ \t]{{1,8}}({_mo_names})\.?[ \t]{{1,8}}(20\d{{2}}))"
    )

    def _match_word_range(prefix: str) -> str | None:
        m = re.search(
            rf"{prefix}{_word_date}[ \t]{{0,8}}(?:-|to|–|—)[ \t]{{0,8}}{_word_date}[ \t]{{0,16}}$",
            header_text,
            re.IGNORECASE,
        )
        if m:
            end_mo_name = m.group(5) or m.group(7)
            end_yr = m.group(6) or m.group(8)
            if end_mo_name and end_yr:
                mo = MONTH_NAME_MAP.get(end_mo_name.lower())
                if mo:
                    return f"{end_yr}-{mo:02d}"
        return None

    def _match_slash_range(prefix: str) -> str | None:
        m = re.search(
            rf"{prefix}(?:0?[1-9]|1[0-2])/\d{{1,2}}/20\d{{2}}[ \t]{{0,8}}(?:-|to|–|—)[ \t]{{0,8}}"
            rf"(0?[1-9]|1[0-2])/\d{{1,2}}/(20\d{{2}})[ \t]{{0,16}}$",
            header_text,
            re.IGNORECASE,
        )
        if m:
            return f"{m.group(2)}-{int(m.group(1)):02d}"
        return None

    # 1. Labeled date ranges and labeled single period dates take precedence over unlabeled header ranges.
    if (hit := _match_word_range(_labeled_range_prefix)) is not None:
        return hit
    if (hit := _match_slash_range(_labeled_range_prefix)) is not None:
        return hit

    m_slash = re.search(
        rf"(?:{_period_lbl})(?:[ \t]{{0,16}}[:\-][ \t]{{0,16}}|[ \t]{{1,16}})(0?[1-9]|1[0-2])/\d{{1,2}}/(20\d{{2}})",
        text,
        re.IGNORECASE,
    )
    if m_slash:
        return f"{m_slash.group(2)}-{int(m_slash.group(1)):02d}"

    m_labeled_word = re.search(
        rf"(?:{_period_lbl})(?:[ \t]{{0,16}}[:\-][ \t]{{0,16}}|[ \t]{{1,16}})(?:(?:\d{{1,2}}[ \t]{{1,8}})?({_mo_names})\.?[ \t]{{1,8}}(?:\d{{1,2}},?[ \t]{{1,8}})?(20\d{{2}}))\b",
        text,
        re.IGNORECASE,
    )
    if m_labeled_word:
        mo = MONTH_NAME_MAP.get(m_labeled_word.group(1).lower())
        if mo:
            return f"{m_labeled_word.group(2)}-{mo:02d}"

    # 2. Unlabeled standalone header date range (e.g. `Nov 10, 2026 - Dec 09, 2026` on its own line).
    if (hit := _match_word_range(_unlabeled_range_prefix)) is not None:
        return hit
    if (hit := _match_slash_range(_unlabeled_range_prefix)) is not None:
        return hit

    m_word = re.search(
        rf"\b(?:(?:\d{{1,2}}\s+)?({_mo_names})\.?\s+(?:\d{{1,2}},?\s+)?(20\d{{2}}))\b",
        text,
        re.IGNORECASE,
    )
    if m_word:
        mo = MONTH_NAME_MAP.get(m_word.group(1).lower())
        if mo:
            return f"{m_word.group(2)}-{mo:02d}"

    m_fn = re.search(r"\b(20\d{2})[-_](0[1-9]|1[0-2])\b", filename)
    if m_fn:
        return f"{m_fn.group(1)}-{m_fn.group(2)}"

    m_any = re.search(r"\b(20\d{2})-(0[1-9]|1[0-2])-\d{2}\b", text[:600])
    if m_any:
        return f"{m_any.group(1)}-{m_any.group(2)}"
    return None


def _extract_property_name(text: str) -> str | None:
    for rx in (PRIMARY_PROP_HEADER_RE, PORTFOLIO_HEADER_RE):
        for m in rx.finditer(text):
            if _is_valid_property_header_value(m.group(1)):
                cleaned = _sanitize_entity_name(m.group(1))
                if cleaned:
                    return cleaned
    return None


def _property_keys(row: sqlite3.Row) -> list[str]:
    keys: list[str] = []
    name_k = _normalize_match_key(str(row["name"] or ""))
    if name_k:
        keys.append(name_k)
    raw_aliases = row["statement_match_aliases_json"] if "statement_match_aliases_json" in row.keys() else "[]"  # noqa: SIM118 (sqlite3.Row `in` tests values)
    try:
        parsed = json.loads(raw_aliases) if isinstance(raw_aliases, str) else raw_aliases
        if isinstance(parsed, list):
            for alias in parsed:
                ak = _normalize_match_key(str(alias))
                if ak and ak not in keys:
                    keys.append(ak)
    except (TypeError, json.JSONDecodeError):
        pass
    return keys


def _resolve_matching_property_candidate(
    conn: sqlite3.Connection,
    *,
    default_property_id: str | None,
    property_name: str | None,
    raw_text: str | None = None,
    portal_id: str | None = None,
    exclude_primary: bool = True,
) -> tuple[str | None, bool]:
    """Resolve a `(property_id, is_active)` candidate across active and sold properties.

    Keeping sold (`active = 0`) properties in the disambiguation pool lets callers distinguish
    "unambiguously matched a sold property" from "no match" and prevents a sold property's late
    statements from collapsing a 2 -> 1 portal fallback onto a remaining active property.
    """
    rows = conn.execute("SELECT * FROM properties").fetchall()
    if not rows:
        return None, False
    active_by_id = {str(r["id"]): bool(r["active"]) for r in rows}

    def _result(prop_id: str | None) -> tuple[str | None, bool]:
        if prop_id is None:
            return None, False
        return prop_id, active_by_id.get(prop_id, False)

    candidates = [
        r
        for r in rows
        if not exclude_primary or str(r["property_role"] or "").strip().lower() != "primary_residence"
    ]
    if not candidates:
        return None, False

    if default_property_id:
        for r in candidates:
            if str(r["id"]) == default_property_id:
                return _result(default_property_id)
        return None, False

    def _match_pool(pool: list[sqlite3.Row]) -> str | None:
        norm_target = _normalize_match_key(property_name)
        if norm_target:
            # 1. Exact match on name or any configured alias
            exact = [str(r["id"]) for r in pool if norm_target in _property_keys(r)]
            if len(exact) == 1:
                return exact[0]
            if len(exact) > 1:
                return None

            # 2. Street number + street name signature match (e.g. '123 Main St' <-> '123 Main Street Apt 2')
            target_sig = _extract_street_signature(norm_target)
            if target_sig:
                sig_hits = [
                    str(r["id"])
                    for r in pool
                    if any(_extract_street_signature(k) == target_sig for k in _property_keys(r))
                ]
                if len(sig_hits) == 1:
                    return sig_hits[0]
                if len(sig_hits) > 1:
                    return None

            # 3. Safe >= 4-char partial substring containment
            if len(norm_target) >= 4:
                partial = [
                    str(r["id"])
                    for r in pool
                    if any(len(k) >= 4 and (norm_target in k or k in norm_target) for k in _property_keys(r))
                ]
                if len(partial) == 1:
                    return partial[0]
                if len(partial) > 1:
                    return None

        # 4. Full-text alias / street signature scan when statement omits explicit `Property:` header
        if raw_text:
            norm_body = _normalize_match_key(raw_text[:20_000])
            if norm_body:
                body_hits: list[str] = []
                for r in pool:
                    p_keys = _property_keys(r)
                    matched = False
                    for k in p_keys:
                        if len(k) >= 5 and f" {k} " in f" {norm_body} ":
                            matched = True
                            break
                        sig = _extract_street_signature(k)
                        if sig and f" {sig} " in f" {norm_body} ":
                            matched = True
                            break
                    if matched:
                        body_hits.append(str(r["id"]))
                if len(body_hits) == 1:
                    return body_hits[0]
        return None

    # Scope by portal_id first when supplied (critical for multi-property Propertyware portals!)
    if portal_id:
        clean_portal = str(portal_id).strip()
        portal_pool = [
            r
            for r in candidates
            if str(r["pm_portal_id"] or "") == clean_portal or str(r["hoa_portal_id"] or "") == clean_portal
        ]
        if portal_pool:
            hit = _match_pool(portal_pool)
            if hit is not None:
                return _result(hit)
            # If this portal manages strictly 1 property (active or sold) and the statement had no conflicting
            # property_name, attach directly; never escape a configured portal's linked pool to global properties.
            if len(portal_pool) == 1 and not _normalize_match_key(property_name):
                return _result(str(portal_pool[0]["id"]))
            return None, False

    return _result(_match_pool(candidates))


def resolve_matching_property_id(
    conn: sqlite3.Connection,
    *,
    default_property_id: str | None,
    property_name: str | None,
    raw_text: str | None = None,
    portal_id: str | None = None,
    exclude_primary: bool = True,
) -> str | None:
    """Resolve an active `properties.id` cleanly using name, aliases, street signatures, and optional portal scope."""
    prop_id, is_active = _resolve_matching_property_candidate(
        conn,
        default_property_id=default_property_id,
        property_name=property_name,
        raw_text=raw_text,
        portal_id=portal_id,
        exclude_primary=exclude_primary,
    )
    return prop_id if (prop_id is not None and is_active) else None


def upsert_owner_statement_cashflow(
    conn: sqlite3.Connection,
    *,
    property_id: str,
    summary: dict[str, Any],
    source: str,
    document_id: int,
) -> None:
    """Atomically upsert parsed owner statement fields into `property_cashflows` on caller's `conn`."""
    mo = str(summary.get("month") or "").strip()
    if not re.match(r"^(?:19|20)\d{2}-(?:0[1-9]|1[0-2])$", mo):
        raise ValueError(f"month must be YYYY-MM with month 01..12, got '{mo}'.")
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


def _split_multi_property_sections(text: str) -> list[str]:
    """Split a consolidated multi-property owner statement into per-property blocks when >= 2 distinct properties appear.

    Prefers explicit `Property:`/`Building:`/`Rental Unit:` headers over `Portfolio:` so a portfolio-level
    banner above individual properties does not create a spurious unmatched section, and merges consecutive
    continuation pages repeating the same property header.
    """
    matches = [m for m in PRIMARY_PROP_HEADER_RE.finditer(text) if _is_valid_property_header_value(m.group(1))]
    if not matches:
        matches = [m for m in PORTFOLIO_HEADER_RE.finditer(text) if _is_valid_property_header_value(m.group(1))]
    if len(matches) < 2:
        return [text]

    distinct_names = {
        _normalize_match_key(_sanitize_entity_name(m.group(1)))
        for m in matches
        if _normalize_match_key(_sanitize_entity_name(m.group(1)))
    }
    if len(distinct_names) < 2:
        return [text]

    merged_chunks: list[tuple[str, list[str]]] = []
    for idx, m in enumerate(matches):
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        chunk = text[start:end].strip()
        if not chunk:
            continue
        norm_name = _normalize_match_key(_sanitize_entity_name(m.group(1)))
        if merged_chunks and norm_name and merged_chunks[-1][0] == norm_name:
            merged_chunks[-1][1].append(chunk)
        else:
            merged_chunks.append((norm_name, [chunk]))

    sections = ["\n\n".join(parts) for _, parts in merged_chunks]
    return sections if len(sections) >= 2 else [text]


_TX_DATE_LINE_RE = re.compile(r"^\s*(\d{1,2}/\d{1,2}/\d{4})\b(.*)$")
_TX_NUM = r"(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}"
# Ledger cash amounts: plain/`-`/`$`-prefixed decimals or accounting-style parenthesized negatives `(100.00)`.
_TX_MONEY_TOKEN_RE = re.compile(rf"\([ \t]*\$?{_TX_NUM}[ \t]*\)|-?\$?-?{_TX_NUM}")
_DECIMAL_MONEY_TOKEN = rf"(\([ \t]*\$?{_TX_NUM}[ \t]*\)|-?\$?-?{_TX_NUM})"

# Ledger row classifiers: word-bounded so payee names (`Hoang`, `Block`) never collide with category keywords.
_TX_OWNER_CONTRIB_RE = re.compile(r"\b(?:owner\s+contributions?|contributions?\s+from\s+owner)\b", re.IGNORECASE)
_TX_SECURITY_DEPOSIT_RE = re.compile(r"\bsecurity\s+deposits?\b|\bdeposit\s+(?:received|held)\b", re.IGNORECASE)
_TX_REFUND_RE = re.compile(r"\b(?:refunds?|reimburse(?:d|ment|ments)?|credit\s+memo|vendor\s+credit)\b", re.IGNORECASE)
_TX_INFLOW_HINT_RE = re.compile(
    r"\b(?:receipt|rent\s+income|owner\s+contributions?|contributions?\s+from\s+owner)\b", re.IGNORECASE
)
# PM-charged insurance paperwork fees (e.g. `Insurance Administration Fee`), shared with `propertyware_pdf`. Rows naming
# a premium or a loan payment are excluded: they run through their own bucket even when they mention a processing fee.
# `\A` keeps the lookaheads from being retried at every offset.
PM_INSURANCE_FEE_PATTERN = (
    r"\A(?=.*\binsurance\b)"
    r"(?!.*\b(?:premiums?|mortgage|loan\s+payments?|debt\s+service|principal|interest)\b)"
    r".*\b(?:admin(?:\.|istrat(?:ion|ive))?|convenience|renewal|coordination|processing|handling|service)\s+fees?\b"
)
_TX_EXPENSE_CATEGORY_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("owner_draw", re.compile(r"\bowner\s+(?:distributions?|payments?|disbursements?|draws?)\b", re.IGNORECASE)),
    (
        "management_fee",
        re.compile(
            r"\b(?:management\s+fees?|mgmt\.?\s+fees?|leasing(?:\s+fees?)?|lease\s+renewal|placement(?:\s+fees?)?|"
            r"inspection(?:\s+fees?)?)\b|" + PM_INSURANCE_FEE_PATTERN,
            re.IGNORECASE,
        ),
    ),
    (
        "debt_service",
        re.compile(r"\b(?:mortgage|loan\s+payments?|debt\s+service|principal|interest)\b", re.IGNORECASE),
    ),
    (
        "taxes_ins_hoa",
        re.compile(
            r"\b(?:property\s+tax(?:es)?|real\s+estate\s+tax(?:es)?|insurance|hoa|homeowners?\s+association|"
            r"association\s+dues)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "capex",
        re.compile(r"\b(?:capital\s+(?:expenditures?|improvements?|expenses?)|capex)\b", re.IGNORECASE),
    ),
    (
        "utilities_other",
        re.compile(
            r"\b(?:utilit(?:y|ies)|water\s*(?:&|and|/)?\s*sewer|water\s+bill|sewer|trash|garbage|"
            r"electric(?:ity)?\s+(?:service|bill)|gas\s+(?:service|bill)|energy|internet)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "repairs",
        re.compile(
            r"\b(?:repairs?|maintenance|hvac|plumb\w*|electrical|electrician|clean(?:ing|ers?)?|dispatch|"
            r"carpet\w*|paint\w*|locks?|locksmith|re-?key|appliances?|handyman|landscap\w*|pest|roof\w*|"
            r"tune-?up)\b",
            re.IGNORECASE,
        ),
    ),
)


def _classify_ledger_expense(row_text: str) -> str:
    """Map a ledger outflow (or expense refund) row to its owner-statement bucket; defaults to `utilities_other`."""
    for bucket, rx in _TX_EXPENSE_CATEGORY_RES:
        if rx.search(row_text):
            return bucket
    return "utilities_other"
_SUMMARY_CASH_IN_RE = re.compile(rf"(?m)^[ \t]*Cash[ \t]+In[ \t]+({MONEY_TOKEN})[ \t]*$", re.IGNORECASE)
_SUMMARY_CASH_OUT_RE = re.compile(rf"(?m)^[ \t]*Cash[ \t]+Out[ \t]+({MONEY_TOKEN})[ \t]*$", re.IGNORECASE)
_SUMMARY_OWNER_DISB_RE = re.compile(rf"(?m)^[ \t]*Owner[ \t]+Disbursements?[ \t]+({MONEY_TOKEN})[ \t]*$", re.IGNORECASE)
_SUMMARY_BEG_BAL_RE = re.compile(rf"(?m)^[ \t]*Beginning[ \t]+Balance[ \t]+({MONEY_TOKEN})[ \t]*$", re.IGNORECASE)


def _parse_money_str(raw: str) -> float:
    return parse_number(raw)


def _parse_appfolio_cash_summary_and_transactions(
    bounded: str,
    *,
    beg_res: float | None,
) -> dict[str, Any] | None:
    """Parse AppFolio `Property Cash Summary` + `Transactions` ledger tables (single or multi-receipt).

    Returns `None` (so callers fall back to the summary-line extractors) unless at least one ledger row with an
    amount was parsed or a `Cash In`/`Cash Out` summary exists. Summary totals are a cross-check only: mismatches
    are reported in `warnings` rather than silently plugged into category buckets.
    """
    m_in = _SUMMARY_CASH_IN_RE.search(bounded)
    m_out = _SUMMARY_CASH_OUT_RE.search(bounded)
    m_disb = _SUMMARY_OWNER_DISB_RE.search(bounded)
    m_beg = _SUMMARY_BEG_BAL_RE.search(bounded)

    # `Owner Disbursements 798.00` alone also appears in colon-less summary-line layouts, so it never opts in.
    has_cash_summary = m_in is not None or m_out is not None
    tx_lines_all = bounded.splitlines()
    date_line_indices = [i for i, ln in enumerate(tx_lines_all) if _TX_DATE_LINE_RE.match(ln)]
    if not has_cash_summary and len(date_line_indices) < 1:
        return None
    if not has_cash_summary and not re.search(r"\bBeginning\s+Cash\s+Balance\b|\bTransactions\b", bounded, re.IGNORECASE):
        return None

    # Isolate ledger block between Beginning Cash Balance / Transactions header and Ending Cash Balance / Total.
    start_idx = 0
    end_idx = len(tx_lines_all)
    for i, ln in enumerate(tx_lines_all):
        low = ln.strip().lower()
        if low.startswith("beginning cash balance"):
            start_idx = i + 1
            break
        if low.startswith("date ") and ("balance" in low or "cash in" in low or "income" in low):
            start_idx = i + 1
    for i in range(start_idx, len(tx_lines_all)):
        low = tx_lines_all[i].strip().lower()
        if low.startswith("ending cash balance") or re.match(r"^total\s+", low):
            end_idx = i
            break

    ledger_lines = tx_lines_all[start_idx:end_idx]
    ledger_date_idxs = [i for i, ln in enumerate(ledger_lines) if _TX_DATE_LINE_RE.match(ln)]
    if not has_cash_summary and not ledger_date_idxs:
        return None

    prev_bal = beg_res if beg_res is not None else (_parse_money_str(m_beg.group(1)) if m_beg else None)
    buckets: dict[str, float] = {
        "gross_rent": 0.0,
        "owner_contribution": 0.0,
        "management_fee": 0.0,
        "repairs": 0.0,
        "capex": 0.0,
        "taxes_ins_hoa": 0.0,
        "utilities_other": 0.0,
        "debt_service": 0.0,
        "owner_draw": 0.0,
    }
    warnings: list[str] = []

    # Group wrapped lines around each MM/DD/YYYY row by layout:
    # - a row with wrapped lines above it (vertically centered) owns the first trailing non-date line;
    # - a row with nothing above owns all trailing lines (below-only wrap), unless the next row is itself
    #   centered (has its own trailing line), in which case the last trailing line is that row's top wrap.
    def _trailing(k: int) -> list[str]:
        start = ledger_date_idxs[k] + 1
        stop = ledger_date_idxs[k + 1] if k + 1 < len(ledger_date_idxs) else len(ledger_lines)
        return ledger_lines[start:stop]

    consumed_above_end = 0
    row_blocks: list[tuple[str, float, float | None, str]] = []
    for k, idx in enumerate(ledger_date_idxs):
        above_lines = ledger_lines[consumed_above_end:idx]
        between_lines = _trailing(k)
        if above_lines:
            n_below = 1 if between_lines else 0
        elif k + 1 < len(ledger_date_idxs) and _trailing(k + 1):
            n_below = max(0, len(between_lines) - 1)
        else:
            n_below = len(between_lines)
        below_lines = between_lines[:n_below]
        consumed_above_end = idx + 1 + n_below

        line = ledger_lines[idx]
        money_hits = _TX_MONEY_TOKEN_RE.findall(line)
        if len(money_hits) >= 2:
            tx_amt = abs(_parse_money_str(money_hits[-2]))
            new_bal: float | None = _parse_money_str(money_hits[-1])
        elif len(money_hits) == 1:
            tx_amt = abs(_parse_money_str(money_hits[-1]))
            new_bal = None
        else:
            continue

        row_text = " ".join([*above_lines, line, *below_lines])
        row_blocks.append((line, tx_amt, new_bal, row_text))

    if not row_blocks and not has_cash_summary:
        return None

    security_deposits = 0.0
    refund_total = 0.0
    for _, tx_amt, new_bal, row_text in row_blocks:
        direction: str | None = None
        if prev_bal is not None and new_bal is not None:
            delta = new_bal - prev_bal
            if abs(delta - tx_amt) <= 0.02:
                direction = "in"
            elif abs(delta + tx_amt) <= 0.02:
                direction = "out"
            prev_bal = new_bal
        elif new_bal is not None:
            prev_bal = new_bal

        if direction is None:
            direction = "in" if _TX_INFLOW_HINT_RE.search(row_text) else "out"

        if direction == "in":
            if _TX_OWNER_CONTRIB_RE.search(row_text):
                buckets["owner_contribution"] += tx_amt
            elif _TX_SECURITY_DEPOSIT_RE.search(row_text):
                # Deposits are a liability, not income: keep them out of rent/NOI but in the cash reconciliation.
                security_deposits += tx_amt
                buckets["owner_contribution"] += tx_amt
            elif _TX_REFUND_RE.search(row_text):
                # Vendor refunds / reimbursements offset the expense they reverse instead of inflating rent.
                refund_bucket = _classify_ledger_expense(row_text)
                if refund_bucket == "owner_draw":
                    refund_bucket = "utilities_other"
                buckets[refund_bucket] -= tx_amt
                refund_total += tx_amt
            else:
                buckets["gross_rent"] += tx_amt
        else:
            buckets[_classify_ledger_expense(row_text)] += tx_amt

    if security_deposits:
        warnings.append(
            f"appfolio_pdf ledger security deposit receipts of {security_deposits:.2f} were excluded from rent and "
            "recorded with owner_contribution as a non-operating inflow; review."
        )

    expense_keys = ("management_fee", "repairs", "taxes_ins_hoa", "capex", "utilities_other", "debt_service")
    if not row_blocks:
        # Summary present but no parseable ledger rows: fall back to coarse summary totals, flagged for review.
        if m_in is not None:
            buckets["gross_rent"] = abs(_parse_money_str(m_in.group(1)))
        if m_out is not None:
            buckets["utilities_other"] = abs(_parse_money_str(m_out.group(1)))
        if m_disb is not None:
            buckets["owner_draw"] = abs(_parse_money_str(m_disb.group(1)))
        warnings.append(
            "appfolio_pdf Property Cash Summary found but no Transactions rows were parsed; Cash In/Cash Out "
            "totals were used without a category breakdown."
        )
        summary_fallback = True
    else:
        summary_fallback = False
        # Cross-check against the authoritative Property Cash Summary totals; never plug silently.
        checks: list[tuple[str, re.Match[str] | None, float]] = [
            ("Cash In", m_in, buckets["gross_rent"] + buckets["owner_contribution"] + refund_total),
            ("Cash Out", m_out, sum(buckets[key] for key in expense_keys) + refund_total),
            ("Owner Disbursements", m_disb, buckets["owner_draw"]),
        ]
        for label, m_sum, parsed_total in checks:
            if m_sum is None:
                continue
            summary_total = abs(_parse_money_str(m_sum.group(1)))
            if abs(parsed_total - summary_total) > 0.02:
                warnings.append(
                    f"appfolio_pdf ledger rows total {parsed_total:.2f} but Property Cash Summary {label} is "
                    f"{summary_total:.2f}; some transaction rows may be missing or misclassified."
                )

    result: dict[str, Any] = {key: round(val, 2) for key, val in buckets.items()}
    result["warnings"] = warnings
    result["summary_fallback"] = summary_fallback
    return result


def _parse_owner_statement_fields(
    text: str,
    *,
    filename: str,
    source_tag: str,
    fallback_month: str | None = None,
) -> dict[str, Any] | None:
    """Extract canonical owner statement line items and compute Golden Vector #5 balance checksum."""
    bounded = text[:MAX_TEXT_CHARS]
    month = _extract_statement_month(bounded, filename) or fallback_month
    if not month:
        return None

    beg_res = _extract_first_amount(
        bounded,
        [
            rf"\bBeginning\s+(?:Owner\s+)?(?:Reserve(?:\s+Balance)?|Cash\s+Balance|Cash|Balance)(?:\s+as\s+of\s+\d{{1,2}}/\d{{1,2}}/\s*\d{{2,4}})?\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            # Wrapped `as of MM/DD/` header: skip an optional year token (same or next line) and require a decimal amount
            # so the year itself (e.g. `2026`) is never captured as the balance.
            rf"\bBeginning\s+Cash\s+Balance\s+as\s+of\s+\d{{1,2}}/\d{{1,2}}/(?:\s{{0,16}}\d{{2,4}}(?![\d.,]))?\s{{0,16}}{_DECIMAL_MONEY_TOKEN}",
            rf"\bOpening\s+(?:Reserve(?:\s+Balance)?|Cash\s+Balance|Cash|Balance)(?:\s+as\s+of\s+\d{{1,2}}/\d{{1,2}}/\s*\d{{2,4}})?\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    end_res = _extract_first_amount(
        bounded,
        [
            rf"\bEnding\s+(?:Owner\s+)?(?:Reserve(?:\s+Balance)?|Cash\s+Balance|Cash|Balance)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"\bClosing\s+(?:Reserve(?:\s+Balance)?|Cash\s+Balance|Cash|Balance)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"\bProperty\s+Reserve(?:\s+Balance)?\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )

    ledger_parsed = (
        _parse_appfolio_cash_summary_and_transactions(bounded, beg_res=beg_res)
        if source_tag == "appfolio_pdf"
        else None
    )
    ledger_warnings: list[str] = []
    ledger_summary_fallback = False
    if ledger_parsed is not None:
        gross_rent = ledger_parsed["gross_rent"]
        owner_contribution = ledger_parsed["owner_contribution"]
        vacancy_loss = 0.0
        management_fee = ledger_parsed["management_fee"]
        repairs = ledger_parsed["repairs"]
        capex = ledger_parsed["capex"]
        taxes_ins_hoa = ledger_parsed["taxes_ins_hoa"]
        utilities_other = ledger_parsed["utilities_other"]
        debt_service = ledger_parsed["debt_service"]
        owner_draw = ledger_parsed["owner_draw"]
        ledger_warnings = list(ledger_parsed["warnings"])
        ledger_summary_fallback = bool(ledger_parsed["summary_fallback"])
    else:
        gross_rent = abs(
            _extract_first_amount(
                bounded,
                [
                    rf"\b(?:Gross\s+Rent|Total\s+Rent(?:al)?\s+Income|Rent(?:al)?\s+Income|Total\s+Operating\s+Income|Total\s+Income|Rent\s+Collected)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                    rf"\bRent\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                ],
            )
            or 0.0
        )
        owner_contribution = abs(
            _extract_first_amount(
                bounded,
                [
                    rf"\b(?:Owner\s+Contributions?|Contribution\s+from\s+Owner)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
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
        leasing_fee = abs(
            _extract_first_amount(
                bounded,
                [
                    rf"\b(?:Leasing|Lease\s+Renewal|Placement)\s+Fees?\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                ],
            )
            or 0.0
        )
        management_fee = round(management_fee + leasing_fee, 2)

        repairs = abs(
            _extract_first_amount(
                bounded,
                [
                    rf"\b(?:Repairs?\s*(?:&|and|/)\s*Maintenance|Maintenance\s*(?:&|and|/)\s*Repairs?|Repairs?\s+Expense|Total\s+Repairs?)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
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
        combined_tih = _extract_first_amount(
            bounded,
            [
                rf"\b(?:Taxes\s*[,/&]\s*Insurance\s*[,/&]\s*HOA|Taxes/Ins/HOA)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        if combined_tih is not None:
            taxes_ins_hoa = abs(combined_tih)
        else:
            combined_ti = _extract_first_amount(
                bounded,
                [
                    rf"\b(?:Taxes\s*[,/&]\s*Insurance|Property\s+Taxes?\s*(?:&|and)\s*Insurance)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                ],
            )
            prop_hoa = abs(
                _extract_first_amount(
                    bounded,
                    [
                        rf"\b(?:HOA\s+(?:Dues?|Fees?|Assessments?)|Homeowners?\s+Association\s+(?:Dues?|Fees?))\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                    ],
                )
                or 0.0
            )
            if combined_ti is not None:
                taxes_ins_hoa = round(abs(combined_ti) + prop_hoa, 2)
            else:
                prop_tax = abs(
                    _extract_first_amount(
                        bounded,
                        [
                            rf"\b(?:Property\s+Tax(?:es)?|Real\s+Estate\s+Tax(?:es)?)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                        ],
                    )
                    or 0.0
                )
                prop_ins = abs(
                    _extract_first_amount(
                        bounded,
                        [
                            rf"\b(?:Property\s+Insurance|Landlord\s+Insurance|Hazard\s+Insurance|Homeowners?\s+Insurance|Insurance\s+Expense)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                        ],
                    )
                    or 0.0
                )
                taxes_ins_hoa = round(prop_tax + prop_ins + prop_hoa, 2)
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
                    rf"\b(?:Owner\s+Draws?|Owner\s+Distributions?|Owner\s+Disbursements?|Disbursement\s+to\s+Owner)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                ],
            )
            or 0.0
        )

    if gross_rent == 0.0 and owner_draw == 0.0 and owner_contribution == 0.0 and beg_res is None and end_res is None:
        return None

    eur_hits = len(re.findall(r"€|\bEUR\b", bounded))
    usd_hits = len(re.findall(r"\$|\bUSD\b", bounded))
    gbp_hits = len(re.findall(r"£|\bGBP\b", bounded))
    currency_explicit = max(eur_hits, usd_hits, gbp_hits) > 0
    if gbp_hits > eur_hits and gbp_hits > usd_hits:
        currency = "GBP"
    elif eur_hits > usd_hits:
        currency = "EUR"
    else:
        currency = "USD"

    warnings: list[str] = []
    checksum_discrepancy: float | None = None
    if beg_res is not None and end_res is not None:
        expected_ending = (
            beg_res
            + owner_contribution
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
    warnings.extend(ledger_warnings)
    if ledger_summary_fallback:
        # Summary-only totals balance by construction, so they never count as an independently verified checksum.
        checksum_verified = False

    noi = round(gross_rent - vacancy_loss - management_fee - repairs - taxes_ins_hoa - utilities_other, 2)
    net_cashflow = round(noi - capex - debt_service, 2)

    return {
        "record_type": "property_cashflow",
        "source": source_tag,
        "month": month,
        "property_name": _extract_property_name(bounded),
        "currency": currency,
        "currency_explicit": currency_explicit,
        "beginning_reserve": round(beg_res, 2) if beg_res is not None else None,
        "owner_contribution": round(owner_contribution, 2),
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


def parse_owner_statement_sections(
    text: str,
    *,
    filename: str,
    source_tag: str,
) -> dict[str, Any] | None:
    """Parse single- or multi-property owner statement text into a normalized summary dict."""
    bounded = text[:MAX_TEXT_CHARS]
    doc_month = _extract_statement_month(bounded, filename)
    raw_sections = _split_multi_property_sections(bounded)

    if len(raw_sections) == 1:
        return _parse_owner_statement_fields(
            bounded,
            filename=filename,
            source_tag=source_tag,
            fallback_month=doc_month,
        )

    parsed_sections: list[dict[str, Any]] = []
    for chunk in raw_sections:
        sec = _parse_owner_statement_fields(
            chunk,
            filename=filename,
            source_tag=source_tag,
            fallback_month=doc_month,
        )
        if sec is not None:
            parsed_sections.append(sec)

    if not parsed_sections:
        return _parse_owner_statement_fields(
            bounded,
            filename=filename,
            source_tag=source_tag,
            fallback_month=doc_month,
        )

    if len(parsed_sections) == 1:
        return parsed_sections[0]

    all_warnings: list[str] = []
    for sec in parsed_sections:
        for w in sec.get("warnings") or []:
            all_warnings.append(f"[{sec.get('property_name') or 'unknown'}] {w}")

    return {
        "record_type": "property_cashflow_batch",
        "source": source_tag,
        "month": doc_month or parsed_sections[0]["month"],
        "currency": parsed_sections[0]["currency"],
        "multi_property": True,
        "sections_count": len(parsed_sections),
        "sections": parsed_sections,
        "gross_rent": round(sum(float(s["gross_rent"]) for s in parsed_sections), 2),
        "noi": round(sum(float(s["noi"]) for s in parsed_sections), 2),
        "net_cashflow": round(sum(float(s["net_cashflow"]) for s in parsed_sections), 2),
        "checksum_verified": all(bool(s.get("checksum_verified")) for s in parsed_sections),
        "warnings": all_warnings,
    }


def persist_parsed_owner_summary(
    conn: sqlite3.Connection,
    *,
    summary: dict[str, Any],
    source_tag: str,
    document_id: int,
    full_text: str,
    default_property_id: str | None = None,
    portal_id: str | None = None,
) -> dict[str, Any]:
    """Match and persist single- or multi-property owner statement summary; flags `requires_review` on any miss."""
    if summary.get("multi_property") and isinstance(summary.get("sections"), list):
        matched_ids: list[str] = []
        unmatched_names: list[str] = []
        for sec in summary["sections"]:
            prop_id = resolve_matching_property_id(
                conn,
                default_property_id=None,  # Never assign all sections of a multi-property PDF to one property!
                property_name=sec.get("property_name"),
                raw_text=None,
                portal_id=portal_id,
            )
            sec["property_id"] = prop_id
            if prop_id is not None:
                if not sec.get("currency_explicit"):
                    prow = conn.execute("SELECT currency FROM properties WHERE id = ?", (prop_id,)).fetchone()
                    if prow and prow["currency"]:
                        sec["currency"] = str(prow["currency"]).upper()
                upsert_owner_statement_cashflow(
                    conn,
                    property_id=prop_id,
                    summary=sec,
                    source=source_tag,
                    document_id=document_id,
                )
                sec["persisted_to_cashflows"] = True
                matched_ids.append(prop_id)
            else:
                sec["persisted_to_cashflows"] = False
                unmatched_names.append(str(sec.get("property_name") or "unknown"))
        summary["matched_property_ids"] = matched_ids
        summary["unmatched_sections"] = unmatched_names
        summary["persisted_to_cashflows"] = len(matched_ids) > 0 and len(unmatched_names) == 0
        if unmatched_names:
            summary["requires_review"] = True
            summary.setdefault("warnings", []).append(
                f"Unmatched rental property section(s) in multi-property statement: {', '.join(unmatched_names)}. "
                "Add statement_match_aliases on the property or confirm via record_parsed_statement."
            )
        return summary

    prop_id = resolve_matching_property_id(
        conn,
        default_property_id=default_property_id,
        property_name=summary.get("property_name"),
        raw_text=full_text,
        portal_id=portal_id,
    )
    summary["property_id"] = prop_id
    if prop_id is not None:
        if not summary.get("currency_explicit"):
            prow = conn.execute("SELECT currency FROM properties WHERE id = ?", (prop_id,)).fetchone()
            if prow and prow["currency"]:
                summary["currency"] = str(prow["currency"]).upper()
        upsert_owner_statement_cashflow(
            conn,
            property_id=prop_id,
            summary=summary,
            source=source_tag,
            document_id=document_id,
        )
        summary["persisted_to_cashflows"] = True
        summary["matched_property_ids"] = [prop_id]
    else:
        summary["persisted_to_cashflows"] = False
        summary["requires_review"] = True
        summary.setdefault("warnings", []).append(
            f"Unmatched rental property '{summary.get('property_name') or 'unknown'}': "
            "statement summary recorded, but not persisted to property_cashflows."
        )
    return summary


def parse_appfolio_owner_text(
    text: str,
    filename: str = "",
    *,
    parser_hint: str = "auto",
) -> tuple[str, dict[str, Any]] | None:
    """Deterministically parse extracted AppFolio Owner Statement text (single or multi-property)."""
    if not text or not text.strip():
        return None
    hint = (parser_hint or "auto").strip().lower()
    combined = f"{filename}\n{text[:MAX_TEXT_CHARS]}"

    if hint != "appfolio_pdf":
        if PROPERTYWARE_MARKER_RE.search(combined) and not APPFOLIO_MARKER_RE.search(combined):
            return None
        if is_native_propertyware_layout(text, filename):
            return None
        if not (APPFOLIO_MARKER_RE.search(combined) or OWNER_STATEMENT_RE.search(combined)):
            return None

    summary = parse_owner_statement_sections(text, filename=filename, source_tag="appfolio_pdf")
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
    portal_id: str | None = None,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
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
    persist_parsed_owner_summary(
        conn,
        summary=summary,
        source_tag="appfolio_pdf",
        document_id=document_id,
        full_text=full_text,
        default_property_id=default_property_id,
        portal_id=portal_id,
    )
    return parser_name, summary
