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
    PROPERTYWARE_MARKER_RE,
    extract_pdf_text_bounded,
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
_PROP_SECTION_RE = re.compile(r"^Income\s+And\s+Expenses:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)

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
        "checksum_verified": checksum_verified,
        "checksum_discrepancy": discrepancy,
    }


def _classify_propertyware_expense(type_desc: str) -> str:
    """Map a Propertyware Expense Type/Description string to a canonical `property_cashflows` column."""
    low = type_desc.lower()
    if any(k in low for k in ("capex", "capital improvement", "capital expense", "capital expenditure")):
        return "capex"
    if any(k in low for k in ("management fee", "mgmt fee", "lease renewal", "leasing fee", "placement fee")):
        return "management_fee"
    if any(k in low for k in ("insurance", "property tax", "school tax", "county tax", "hoa", "association")):
        return "taxes_insurance_hoa"
    if any(
        k in low
        for k in (
            "repairs",
            "repair",
            "maintenance",
            "move out",
            "home inspection",
            "inspection",
            "make ready",
            "cleaning",
            "landscap",
            "pest control",
            "plumbing",
            "hvac",
            "electrical",
            "foundation",
        )
    ):
        return "repairs_maintenance"
    return "utilities_other"


def _parse_subsection_expenses(lines: list[str]) -> tuple[dict[str, float], float | None]:
    """Sum signed transaction lines in an Expense/Other Expense subsection into canonical buckets."""
    buckets: dict[str, float] = {
        "management_fee": 0.0,
        "repairs_maintenance": 0.0,
        "capex": 0.0,
        "taxes_insurance_hoa": 0.0,
        "utilities_other": 0.0,
    }
    stated_total: float | None = None
    pending: list[str] = []

    for raw_line in lines:
        s = raw_line.strip()
        if not s or _TABLE_COL_HEADER_RE.match(s) or s.lower() == "no items":
            pending.clear()
            continue

        low = s.lower()
        if low.startswith(("total expense", "total other expense")):
            m_tot = _MONEY_AT_END_RE.search(s)
            if m_tot:
                stated_total = _parse_money(m_tot.group(1))
            pending.clear()
            continue

        m_tx = _TX_LINE_RE.match(s)
        if m_tx:
            amt = _parse_money(m_tx.group("amt"))
            parts = [*pending, (m_tx.group("prefix") or "").strip()]
            bucket = _classify_propertyware_expense(" ".join(p for p in parts if p))
            buckets[bucket] = round(buckets[bucket] + amt, 2)
            pending.clear()
            continue

        pending.append(s)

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

    mgmt = round(exp_buckets["management_fee"] + other_buckets["management_fee"], 2)
    repairs = round(exp_buckets["repairs_maintenance"] + other_buckets["repairs_maintenance"], 2)
    capex = round(exp_buckets["capex"] + other_buckets["capex"], 2)
    taxes_ins_hoa = round(exp_buckets["taxes_insurance_hoa"] + other_buckets["taxes_insurance_hoa"], 2)
    utilities_other = round(exp_buckets["utilities_other"] + other_buckets["utilities_other"], 2)

    warnings: list[str] = []
    parsed_exp_sum = round(mgmt + repairs + capex + taxes_ins_hoa + utilities_other, 2)
    expected_exp_total = round((stated_exp or 0.0) + (stated_other_exp or 0.0), 2)
    if stated_exp is not None and abs(parsed_exp_sum - expected_exp_total) > 0.05:
        warnings.append(
            f"propertyware_pdf expense total mismatch for {prop_name} "
            f"(parsed {parsed_exp_sum:.2f} vs stated {expected_exp_total:.2f})."
        )

    if is_single_property and portfolio.get("has_summary"):
        beg_res = portfolio.get("beginning_reserve")
        end_res = portfolio.get("ending_reserve")
        owner_contrib = float(portfolio.get("owner_contribution") or 0.0)
        owner_draw = float(portfolio.get("owner_draw") or 0.0)
        checksum_verified = bool(portfolio.get("checksum_verified"))
        discrepancy = portfolio.get("checksum_discrepancy")
        if not checksum_verified:
            if isinstance(discrepancy, (int, float)):
                warnings.append(
                    f"propertyware_pdf reserve balance checksum mismatch of {discrepancy:+.2f} {currency}."
                )
            else:
                warnings.append(
                    "propertyware_pdf portfolio reserve balance checksum could not be verified."
                )
    else:
        beg_res = None
        end_res = None
        owner_contrib = 0.0
        owner_draw = 0.0
        checksum_verified = bool(portfolio.get("checksum_verified"))
        discrepancy = portfolio.get("checksum_discrepancy")
        if portfolio.get("has_summary") and not checksum_verified:
            warnings.append(
                "propertyware_pdf portfolio reserve balance checksum could not be verified."
            )

    noi = round(gross_rent - mgmt - repairs - taxes_ins_hoa - utilities_other, 2)
    net_cashflow = round(noi - capex, 2)

    return {
        "record_type": "property_cashflow",
        "source": "propertyware_pdf",
        "month": month,
        "property_name": prop_name,
        "currency": currency,
        "currency_explicit": currency_explicit,
        "beginning_reserve": round(float(beg_res), 2) if isinstance(beg_res, (int, float)) else None,
        "owner_contribution": round(owner_contrib, 2),
        "gross_rent": gross_rent,
        "vacancy_loss": 0.0,
        "management_fee": mgmt,
        "repairs_maintenance": repairs,
        "capex": capex,
        "taxes_insurance_hoa": taxes_ins_hoa,
        "utilities_other": utilities_other,
        "debt_service": 0.0,
        "owner_draw": round(owner_draw, 2),
        "ending_reserve": round(float(end_res), 2) if isinstance(end_res, (int, float)) else None,
        "noi": noi,
        "net_cashflow": net_cashflow,
        "checksum_verified": checksum_verified,
        "checksum_discrepancy": discrepancy if isinstance(discrepancy, (int, float)) else None,
        "warnings": warnings,
    }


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

    # Detect native Propertyware Owner Statement format (`OWNER STATEMENT` + `Income And Expenses:`).
    is_native_pw = bool(
        re.search(r"\bOWNER\s+STATEMENT\b", cleaned[:1000], re.IGNORECASE)
        and _PROP_SECTION_RE.search(cleaned)
    )
    if hint != "propertyware_pdf" and not is_native_pw and not PROPERTYWARE_MARKER_RE.search(combined):
        return None
    if is_native_pw:
        month, is_multi_month = _extract_single_month_from_period(cleaned)
        if is_multi_month or not month:
            return None

        matches = list(_PROP_SECTION_RE.finditer(cleaned))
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
