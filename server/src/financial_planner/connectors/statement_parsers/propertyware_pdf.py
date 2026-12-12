"""Deterministic Propertyware Owner Statement Detail PDF parser (`propertyware_pdf`).

Extracts monthly rental income, operating expenses, CapEx, debt service, owner draw,
owner contributions, and beginning/ending reserve balances via `pdfplumber`, supports
both single-property and consolidated multi-property owner statements (e.g. one manager
reporting 2+ rental homes in a single PDF via `Income And Expenses: <Property>` sections),
verifies Golden Vector #5 balance checksums, and atomically upserts into
`property_cashflows` when matched to active rental properties.

Enforces `MAX_PDF_BYTES` (25 MiB) and `MAX_TEXT_CHARS` (500k) DoS caps, rejects annual or
multi-month statements so they never corrupt a single monthly bucket, and never crashes on
corrupt/unrecognized PDFs (returns `None` so ingestion queues `needs_review`).
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from .appfolio_pdf import (
    NATIVE_PW_SECTION_RE,
    PROPERTYWARE_MARKER_RE,
    extract_pdf_text_bounded,
    is_native_propertyware_layout,
    parse_owner_statement_sections,
    persist_parsed_owner_summary,
)
from .mortgage_tax_pdf import MAX_TEXT_CHARS

_DOUBLED_FOOTER_RE = re.compile(r"^G+e+n+e+r+a+t+e+d+\s+.*P+a+g+e+\s+\d+\s*$", re.IGNORECASE)
_PERIOD_RANGE_RE = re.compile(
    r"\b(\d{2}/\d{2}/(?:19|20)\d{2})\s*-\s*(\d{2}/\d{2}/(?:19|20)\d{2})\b"
)
_MONEY_AT_END_RE = re.compile(r"\$\s*(-?[\d,]+\.\d{2})\s*$")
_TX_LINE_RE = re.compile(
    r"^(?:(?P<prefix>.+?)\s+)?(?P<dt>\d{2}/\d{2}/(?:19|20)\d{2})\s+\$\s*(?P<amt>-?[\d,]+\.\d{2})\s*$"
)

_SUBSECTION_HEADERS = frozenset({"income", "expense", "other income", "other expense"})
_TABLE_COL_HEADER_RE = re.compile(r"^Type\s+Description\s+Comments\s+Date\s*$", re.IGNORECASE)


def _strip_propertyware_footers(text: str) -> str:
    """Remove Propertyware's doubled-character `GGeenneerraatteedd ... PPaaggee` PDF footers."""
    lines = [line for line in text.splitlines() if not _DOUBLED_FOOTER_RE.match(line.strip())]
    return "\n".join(lines)


def _parse_money(raw: str) -> float:
    return round(float(raw.replace(",", "").strip()), 2)


def _extract_single_month_from_period(text: str) -> tuple[str | None, bool]:
    """Extract `YYYY-MM` from `MM/DD/YYYY - MM/DD/YYYY`; flag multi-month/annual periods.

    Returns `(month_or_none, is_multi_month)`.
    """
    m = _PERIOD_RANGE_RE.search(text[:2000])
    if not m:
        return None, False
    try:
        start_dt = datetime.strptime(m.group(1), "%m/%d/%Y")
        end_dt = datetime.strptime(m.group(2), "%m/%d/%Y")
    except ValueError:
        return None, False

    if start_dt > end_dt:
        return None, False
    if start_dt.year != end_dt.year or start_dt.month != end_dt.month or (end_dt - start_dt).days > 35:
        return None, True
    return f"{start_dt.year:04d}-{start_dt.month:02d}", False


def _extract_label_amount(block: str, label: str) -> float | None:
    """Extract the signed `$ amount` on a line starting with `label`."""
    pat = re.compile(rf"^{re.escape(label)}\s+\$\s*(-?[\d,]+\.\d{{2}})\s*$", re.IGNORECASE | re.MULTILINE)
    m = pat.search(block)
    if not m:
        return None
    return _parse_money(m.group(1))


def _parse_portfolio_summary(text: str) -> dict[str, float | bool | None]:
    """Parse Portfolio Summary balances and compute portfolio-level Golden Vector #5 check."""
    m_start = re.search(r"^Portfolio\s+Summary\s*$", text, re.IGNORECASE | re.MULTILINE)
    m_end = re.search(r"^(?:General\s+)?Income\s+And\s+Expenses\b", text, re.IGNORECASE | re.MULTILINE)
    if not m_start:
        return {"has_summary": False, "checksum_verified": False}
    end_idx = m_end.start() if m_end and m_end.start() > m_start.start() else min(len(text), m_start.start() + 3000)
    block = text[m_start.start() : end_idx]

    prev_bal = _extract_label_amount(block, "Previous Balance")
    total_inc = _extract_label_amount(block, "Total Income")
    total_exp = _extract_label_amount(block, "Total Expense")
    total_other_inc = _extract_label_amount(block, "Total Other Income") or 0.0
    total_other_exp = _extract_label_amount(block, "Total Other Expense") or 0.0
    owner_contrib = _extract_label_amount(block, "Owner Contributions")
    owner_draws_raw = _extract_label_amount(block, "Owner Draws")
    end_bal = _extract_label_amount(block, "Ending Balance")

    owner_draw = round(abs(owner_draws_raw), 2) if owner_draws_raw is not None else 0.0
    contrib = round(owner_contrib, 2) if owner_contrib is not None else 0.0

    checksum_verified = False
    discrepancy: float | None = None
    if prev_bal is not None and end_bal is not None and total_inc is not None and total_exp is not None:
        expected_end = (
            prev_bal
            + total_inc
            + total_other_inc
            - total_exp
            - total_other_exp
            + contrib
            - owner_draw
        )
        discrepancy = round(expected_end - end_bal, 2)
        checksum_verified = abs(discrepancy) <= 0.05

    return {
        "has_summary": True,
        "beginning_reserve": prev_bal,
        "ending_reserve": end_bal,
        "owner_contribution": contrib,
        "owner_draw": owner_draw,
        "total_income": round(total_inc + total_other_inc, 2) if total_inc is not None else None,
        "total_expense": round(total_exp + total_other_exp, 2) if total_exp is not None else None,
        "checksum_verified": checksum_verified,
        "checksum_discrepancy": discrepancy,
    }


# Ordered, word-bounded bucket rules (first match wins); unmatched lines fall to `utilities_other`.
_EXPENSE_BUCKET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "capex",
        re.compile(r"\bcap[\s-]?ex\b|\bcapital\s+(?:improvement|expense|expenditure)s?\b", re.IGNORECASE),
    ),
    (
        "management_fee",
        re.compile(
            r"\b(?:management|mgmt)\s+fees?\b|\blease\s+renewal\b|\b(?:leasing|placement)\s+fees?\b|"
            r"\A(?=.*\binsurance\b).*\b(?:admin(?:\.|istration)?|convenience|(?:contract\s+)?renewal|"
            r"coordination|processing|handling|service)\s+fees?\b",
            re.IGNORECASE,
        ),
    ),
    ("debt_service", re.compile(r"\bmortgage\b|\bloan\s+payment\b|\bprincipal\b|\binterest\b", re.IGNORECASE)),
    (
        "taxes_insurance_hoa",
        re.compile(
            r"\binsurance\b|\b(?:property|school|county|real\s+estate)\s+tax(?:es)?\b|\bhoa\b|\bassociation\b",
            re.IGNORECASE,
        ),
    ),
    (
        "repairs_maintenance",
        re.compile(
            r"\brepairs?\b|\bmaintenance\b|\bmove[\s-]?out\b|\binspections?\b|\bmake[\s-]?ready\b|\bcleaning\b|"
            r"\blandscap\w*|\bpest\s+control\b|\bplumbing\b|\bhvac\b|\belectrical\b|\bfoundation\b",
            re.IGNORECASE,
        ),
    ),
)
_EXPENSE_BUCKETS = (
    "management_fee",
    "repairs_maintenance",
    "capex",
    "taxes_insurance_hoa",
    "utilities_other",
    "debt_service",
)


def _classify_propertyware_expense(type_desc: str) -> str:
    """Map a Propertyware Expense Type/Description string to a canonical `property_cashflows` column."""
    for bucket, pattern in _EXPENSE_BUCKET_RULES:
        if pattern.search(type_desc):
            return bucket
    return "utilities_other"


def _parse_subsection_expenses(lines: list[str]) -> tuple[dict[str, float], float | None]:
    """Sum signed transaction lines in an Expense/Other Expense subsection into canonical buckets.

    pdfplumber splits a wrapped cell around its row's date/amount line. Lines above a row belong to
    it; a vertically centered row (one with lines above it) also owns the first line below it, unless
    that line is the only description for a following date-only row.
    """
    stated_total: float | None = None
    rows: list[tuple[list[str], float]] = []
    pending: list[str] = []
    centered_idx: int | None = None

    def _close_block() -> None:
        nonlocal centered_idx
        if centered_idx is not None and pending:
            rows[centered_idx][0].append(pending[0])
        pending.clear()
        centered_idx = None

    for raw_line in lines:
        s = raw_line.strip()
        if not s or _TABLE_COL_HEADER_RE.match(s) or s.lower() == "no items":
            _close_block()
            continue

        if s.lower().startswith(("total expense", "total other expense")):
            m_tot = _MONEY_AT_END_RE.search(s)
            if m_tot:
                stated_total = _parse_money(m_tot.group(1))
            _close_block()
            continue

        m_tx = _TX_LINE_RE.match(s)
        if m_tx:
            prefix = (m_tx.group("prefix") or "").strip()
            if centered_idx is not None and pending and (prefix or len(pending) >= 2):
                rows[centered_idx][0].append(pending.pop(0))
            rows.append(([*pending, prefix], _parse_money(m_tx.group("amt"))))
            centered_idx = len(rows) - 1 if pending else None
            pending.clear()
            continue

        pending.append(s)
    _close_block()

    buckets: dict[str, float] = dict.fromkeys(_EXPENSE_BUCKETS, 0.0)
    for parts, amt in rows:
        bucket = _classify_propertyware_expense(" ".join(p for p in parts if p))
        buckets[bucket] = round(buckets[bucket] + amt, 2)
    return buckets, stated_total


def _parse_subsection_income(lines: list[str]) -> float:
    """Extract `Total Income` (or sum signed income lines) from an Income/Other Income subsection."""
    running = 0.0
    for raw_line in lines:
        s = raw_line.strip()
        low = s.lower()
        if low.startswith(("total income", "total other income")):
            m_tot = _MONEY_AT_END_RE.search(s)
            if m_tot:
                return _parse_money(m_tot.group(1))
        m_tx = _TX_LINE_RE.match(s)
        if m_tx:
            running = round(running + _parse_money(m_tx.group("amt")), 2)
    return running


def _parse_propertyware_property_block(
    prop_name: str,
    block: str,
    *,
    month: str,
    currency: str,
    currency_explicit: bool,
    portfolio: dict[str, float | bool | None],
    is_single_property: bool,
) -> dict[str, Any]:
    """Parse a single `Income And Expenses: <Property>` section into a canonical cashflow dict."""
    subsections: dict[str, list[str]] = {
        "income": [],
        "expense": [],
        "other income": [],
        "other expense": [],
    }
    current_sub: str | None = None
    for raw_line in block.splitlines():
        s = raw_line.strip()
        low = s.lower()
        if low in _SUBSECTION_HEADERS:
            current_sub = low
            continue
        if low.startswith(("net operating income", "total net income")):
            current_sub = None
            continue
        if current_sub is not None:
            subsections[current_sub].append(raw_line)

    inc = _parse_subsection_income(subsections["income"])
    other_inc = _parse_subsection_income(subsections["other income"])
    gross_rent = round(inc + other_inc, 2)

    exp_buckets, stated_exp = _parse_subsection_expenses(subsections["expense"])
    other_buckets, stated_other_exp = _parse_subsection_expenses(subsections["other expense"])

    totals = {k: round(exp_buckets[k] + other_buckets[k], 2) for k in _EXPENSE_BUCKETS}
    mgmt = totals["management_fee"]
    repairs = totals["repairs_maintenance"]
    capex = totals["capex"]
    taxes_ins_hoa = totals["taxes_insurance_hoa"]
    utilities_other = totals["utilities_other"]
    debt_service = totals["debt_service"]

    warnings: list[str] = []
    parsed_exp_sum = round(sum(totals.values()), 2)
    expected_exp_total = round((stated_exp or 0.0) + (stated_other_exp or 0.0), 2)
    if stated_exp is not None and abs(parsed_exp_sum - expected_exp_total) > 0.05:
        warnings.append(
            f"propertyware_pdf expense total mismatch for {prop_name} "
            f"(parsed {parsed_exp_sum:.2f} vs stated {expected_exp_total:.2f})."
        )

    beg_res: float | None = None
    end_res: float | None = None
    owner_contrib = 0.0
    owner_draw = 0.0
    discrepancy: float | None = None
    if is_single_property and portfolio.get("has_summary"):
        # Golden Vector #5 on the persisted row itself: portfolio-level `General` items that are
        # missing from the property section must fail the check, not pass on portfolio totals.
        raw_beg = portfolio.get("beginning_reserve")
        raw_end = portfolio.get("ending_reserve")
        beg_res = float(raw_beg) if isinstance(raw_beg, (int, float)) else None
        end_res = float(raw_end) if isinstance(raw_end, (int, float)) else None
        owner_contrib = float(portfolio.get("owner_contribution") or 0.0)
        owner_draw = float(portfolio.get("owner_draw") or 0.0)
        if beg_res is not None and end_res is not None:
            expected_end = beg_res + gross_rent + owner_contrib - parsed_exp_sum - owner_draw
            discrepancy = round(expected_end - end_res, 2)
        checksum_verified = discrepancy is not None and abs(discrepancy) <= 0.05
        if discrepancy is None:
            warnings.append("propertyware_pdf reserve balance checksum could not be verified.")
        elif not checksum_verified:
            warnings.append(f"propertyware_pdf reserve balance checksum mismatch of {discrepancy:+.2f} {currency}.")
    else:
        checksum_verified = bool(portfolio.get("checksum_verified"))
        raw_disc = portfolio.get("checksum_discrepancy")
        discrepancy = float(raw_disc) if isinstance(raw_disc, (int, float)) else None
        if portfolio.get("has_summary") and not checksum_verified:
            warnings.append("propertyware_pdf portfolio reserve balance checksum could not be verified.")

    noi = round(gross_rent - mgmt - repairs - taxes_ins_hoa - utilities_other, 2)
    net_cashflow = round(noi - capex - debt_service, 2)

    return {
        "record_type": "property_cashflow",
        "source": "propertyware_pdf",
        "month": month,
        "property_name": prop_name,
        "currency": currency,
        "currency_explicit": currency_explicit,
        "beginning_reserve": round(beg_res, 2) if beg_res is not None else None,
        "owner_contribution": round(owner_contrib, 2),
        "gross_rent": gross_rent,
        "vacancy_loss": 0.0,
        "management_fee": mgmt,
        "repairs_maintenance": repairs,
        "capex": capex,
        "taxes_insurance_hoa": taxes_ins_hoa,
        "utilities_other": utilities_other,
        "debt_service": debt_service,
        "owner_draw": round(owner_draw, 2),
        "ending_reserve": round(end_res, 2) if end_res is not None else None,
        "noi": noi,
        "net_cashflow": net_cashflow,
        "checksum_verified": checksum_verified,
        "checksum_discrepancy": discrepancy,
        "warnings": warnings,
    }


def _reconcile_sections_to_portfolio(
    sections: list[dict[str, Any]],
    portfolio: dict[str, float | bool | None],
    *,
    currency: str,
) -> list[str]:
    """Require property sections to sum to the portfolio totals; mark every section unverified otherwise.

    Portfolio-level `General` items (or a section that failed to parse) would otherwise vanish while the
    portfolio-level reserve checksum still passes.
    """
    warnings: list[str] = []
    checks = (
        ("income", portfolio.get("total_income"), sum(float(s["gross_rent"]) for s in sections)),
        (
            "expense",
            portfolio.get("total_expense"),
            sum(float(s[k]) for s in sections for k in _EXPENSE_BUCKETS),
        ),
    )
    for label, stated, parsed in checks:
        if isinstance(stated, (int, float)) and abs(round(parsed - float(stated), 2)) > 0.05:
            warnings.append(
                f"propertyware_pdf property sections ({parsed:.2f} {currency}) do not sum to portfolio "
                f"Total {label.capitalize()} ({float(stated):.2f} {currency}); portfolio-level `General` items "
                "are not allocated to any property."
            )
    if warnings:
        for sec in sections:
            sec["checksum_verified"] = False
    return warnings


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
    cleaned = _strip_propertyware_footers(text[:MAX_TEXT_CHARS])
    combined = f"{filename}\n{cleaned}"

    # Native Propertyware Owner Statement (`OWNER STATEMENT` + `Income And Expenses:`), never AppFolio text.
    is_native_pw = is_native_propertyware_layout(cleaned, filename)
    if hint != "propertyware_pdf" and not is_native_pw and not PROPERTYWARE_MARKER_RE.search(combined):
        return None
    if is_native_pw:
        month, is_multi_month = _extract_single_month_from_period(cleaned)
        if is_multi_month or not month:
            return None

        matches = list(NATIVE_PW_SECTION_RE.finditer(cleaned))
        if not matches:
            return None

        portfolio = _parse_portfolio_summary(cleaned)
        currency_explicit = bool(re.search(r"\$|\bUSD\b", cleaned))
        currency = "USD"

        sections: list[dict[str, Any]] = []
        is_single = len(matches) == 1
        for idx, m in enumerate(matches):
            prop_name = m.group(1).strip()
            start = m.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
            block = cleaned[start:end]
            sections.append(
                _parse_propertyware_property_block(
                    prop_name,
                    block,
                    month=month,
                    currency=currency,
                    currency_explicit=currency_explicit,
                    portfolio=portfolio,
                    is_single_property=is_single,
                )
            )

        if len(sections) == 1:
            return "propertyware_pdf", sections[0]

        all_warnings: list[str] = []
        for sec in sections:
            for w in sec.get("warnings") or []:
                all_warnings.append(f"[{sec.get('property_name') or 'unknown'}] {w}")
        all_warnings.extend(_reconcile_sections_to_portfolio(sections, portfolio, currency=currency))

        return "propertyware_pdf", {
            "record_type": "property_cashflow_batch",
            "source": "propertyware_pdf",
            "month": month,
            "currency": currency,
            "multi_property": True,
            "sections_count": len(sections),
            "sections": sections,
            "gross_rent": round(sum(float(s["gross_rent"]) for s in sections), 2),
            "noi": round(sum(float(s["noi"]) for s in sections), 2),
            "net_cashflow": round(sum(float(s["net_cashflow"]) for s in sections), 2),
            "checksum_verified": all(bool(s.get("checksum_verified")) for s in sections),
            "warnings": all_warnings,
        }

    # Fallback for generic Propertyware-marked templates without `Income And Expenses:` sections.
    _, is_multi_month = _extract_single_month_from_period(cleaned)
    if is_multi_month:
        return None

    summary = parse_owner_statement_sections(cleaned, filename=filename, source_tag="propertyware_pdf")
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
