"""Deterministic PDF statement parser for IRS tax forms (1099-DIV/INT/B, 1098) and mortgage statements.

Uses `pdfplumber` for offline local text extraction and provides a pure-text parser
(`parse_tax_or_mortgage_text`) for deterministic unit testing and dispatch.
Never crashes on malformed, oversized, or encrypted PDFs (returns `None` so ingestion queues `needs_review`).
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from .broker_csv_ofx import normalize_date_str, parse_number

MAX_PDF_PAGES = 25
MAX_PDF_BYTES = 25 * 1024 * 1024  # 25 MiB DoS cap before opening with pdfplumber
MAX_TEXT_CHARS = 500_000          # 500k character cap before running regex extractors

_CCY = r"(?:[$€£]|USD|EUR|GBP)"
# Require explicit thousands separator in grouped branches and (?!\d) so 4+ digit uncomma'd numbers never truncate
_NUM_CORE = r"(?:\d{1,3}(?:\.\d{3})+,\d{2}|\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+(?:[.,]\d{2})?)(?!\d)"

MONEY_TOKEN = (
    rf"((?:{_CCY}\s*)?\(\s*(?:{_CCY}\s*)?{_NUM_CORE}(?:\s*{_CCY})?\s*\)"
    rf"|[+-]?\s*(?:{_CCY}\s*)?[+-]?{_NUM_CORE}(?:\s*{_CCY})?)"
)
SIGNED_MONEY_TOKEN = MONEY_TOKEN

# Tight non-prose separator between a label and its value (never swallows '(' or '-' or '$')
_VAL_SEP = r"[:.\t ]+"
_OPT_PAREN_LABEL = r"(?:\s*\([^)\r\n]{1,40}\))?"

# Reject numbers that are clearly IRS form/OMB/catalog identifiers rather than dollar amounts
_NOISE_PREFIX_RE = re.compile(r"(?:OMB\s+No\.?|Cat\.?\s+No\.?|Form|Box|Line)\s*$", re.IGNORECASE)
_HYPHEN_ID_SUFFIX_RE = re.compile(r"^-\d{2,}")

FORM_1099_DIV_RE = re.compile(r"\b(?:Form\s+)?1099[\s-]?DIV\b|Dividends\s+and\s+Distributions", re.IGNORECASE)
FORM_1099_INT_RE = re.compile(r"\b(?:Form\s+)?1099[\s-]?INT\b", re.IGNORECASE)
FORM_1099_B_RE = re.compile(
    r"\b(?:Form\s+)?1099[\s-]?B\b|Proceeds\s+From\s+Broker\s+and\s+Barter\s+Exchange",
    re.IGNORECASE,
)
FORM_1098_RE = re.compile(
    r"\b(?:Form\s+)?1098(?![- ]?[TE]\b)\b|Mortgage\s+Interest\s+Statement",
    re.IGNORECASE,
)

SECTION_HEADER_RE = re.compile(
    r"(?:^|\r?\n)\s*(?:Summary\s+of\s+)?(?:Form\s+)?(1099[\s-]?(?:DIV|INT|B)|1098(?![- ]?[TE]\b))\b",
    re.IGNORECASE,
)

MORTGAGE_KEYWORDS_RE = re.compile(
    r"Mortgage\s+(?:Billing\s+)?Statement|Unpaid\s+Principal\s+Balance|Loan\s+Servicer|"
    r"Escrow\s+Balance|Principal\s+(?:&|and)\s+Interest",
    re.IGNORECASE,
)

ADDITIVE_TAX_TOTAL_KEYS = {"federal_tax_withheld_usd", "foreign_tax_paid_usd"}


def _extract_first_amount(text: str, patterns: list[str]) -> float | None:
    """Match ordered regex patterns and return the parsed numeric value of group 1.

    Skips false positives preceded by `OMB No.` / `Form ` / `Box ` / `Line ` or followed by `-####`.
    """
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            raw = m.group(1).strip()
            if not raw or not re.search(r"\d", raw):
                continue
            val_start, val_end = m.start(1), m.end(1)
            prefix = text[max(0, val_start - 20) : val_start]
            suffix = text[val_end : min(len(text), val_end + 12)]
            if _NOISE_PREFIX_RE.search(prefix):
                continue
            if _HYPHEN_ID_SUFFIX_RE.match(suffix):
                continue
            val = parse_number(raw)
            return round(val, 2)
    return None


def _extract_tax_year(text: str, filename: str) -> int | None:
    year_patterns = [
        r"(?:Tax\s+Year|For\s+calendar\s+year|Calendar\s+Year)[:\s]+(20\d{2})\b",
        r"\b(20\d{2})\s+(?:Consolidated\s+)?Form\s+109[89]",
        r"\bForm\s+109[89](?:-[A-Z]+)?\s+(?:for\s+)?(20\d{2})\b",
        r"\b(20\d{2})\s+Tax\s+(?:Statement|Reporting|Summary)\b",
    ]
    for pat in year_patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return int(m.group(1))
    m_fn = re.search(r"\b(20\d{2})\b", filename)
    if m_fn:
        return int(m_fn.group(1))
    return None


def _sanitize_entity_name(raw: str | None) -> str | None:
    """Clean payer/servicer name while stripping SSN, TIN, EIN, FEIN, account/loan IDs, and bare 7+ digit sequences."""
    if not raw:
        return None
    cleaned = re.sub(r"\s+", " ", raw).strip(" :-|")
    # Strip trailing identifier clauses (preserves words like 'Loan Servicing LLC' when not followed by ID marker/digits)
    cleaned = re.sub(
        r"\b(?:SSN|SS#|Tax\s*ID|FEIN|TIN|EIN|Acct\.?|Account|Loan)\s*"
        r"(?:(?:#|No\.?|Number|ID)\s*:?\s*|:\s*|\s+(?=\d)).*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Strip any remaining SSN/SS#/Tax ID/FEIN/TIN/EIN tail (even if masked like XXX-XX-1234)
    cleaned = re.sub(
        r"\b(?:SSN|SS#|Tax\s*ID|FEIN|TIN|EIN)\b.*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Strip inline SSN (###-##-####), EIN (##-#######), and bare 7+ digit numbers
    cleaned = re.sub(r"\b\d{3}-\d{2}-\d{4}\b", "", cleaned)
    cleaned = re.sub(r"\b\d{2}-\d{7}\b", "", cleaned)
    cleaned = re.sub(r"\b\d{7,}\b", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" :-|,")
    return cleaned[:100] if cleaned else None


def _extract_payer_or_servicer(text: str) -> str | None:
    patterns = [
        r"(?:Payer(?:'s)?|Recipient(?:'s)?\s+Lender|Lender(?:'s)?|Mortgage\s+Servicer|Servicer)\s*(?:Name)?\s*[:\-]\s*([^\r\n]+)",
        r"PAYER'S\s+name[^\r\n]*\r?\n\s*([^\r\n]+)",
        r"RECIPIENT'S/LENDER'S\s+name[^\r\n]*\r?\n\s*([^\r\n]+)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            candidate = _sanitize_entity_name(m.group(1))
            if candidate:
                return candidate
    return None


def _parse_human_date(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = re.sub(r"\s+", " ", raw).strip(" .:,;")
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    norm = normalize_date_str(cleaned)
    if re.match(r"^\d{4}-\d{2}-\d{2}$", norm):
        return norm
    return None


def _extract_1099_div_totals(text: str) -> dict[str, float]:
    totals: dict[str, float] = {}
    specs: list[tuple[str, list[str]]] = [
        (
            "ordinary_dividends_usd",
            [
                rf"(?:Box\s*)?1a\b\s+Total\s+ordinary\s+dividends{_VAL_SEP}{MONEY_TOKEN}",
                rf"Total\s+ordinary\s+dividends{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Box\s*)?1a\b{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "qualified_dividends_usd",
            [
                rf"(?:Box\s*)?1b\b\s+Qualified\s+dividends{_VAL_SEP}{MONEY_TOKEN}",
                rf"Qualified\s+dividends{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Box\s*)?1b\b{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "total_capital_gain_dist_usd",
            [
                rf"(?:Box\s*)?2a\b\s+Total\s+capital\s+gain\s+distr(?:ibutions)?\.?{_VAL_SEP}{MONEY_TOKEN}",
                rf"Total\s+capital\s+gain\s+distr(?:ibutions)?\.?{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Box\s*)?2a\b{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "federal_tax_withheld_usd",
            [
                rf"(?:Box\s*)?4\b\s+Federal\s+income\s+tax\s+withheld{_VAL_SEP}{MONEY_TOKEN}",
                rf"Federal\s+income\s+tax\s+withheld{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "foreign_tax_paid_usd",
            [
                rf"(?:Box\s*)?7\b\s+Foreign\s+tax\s+paid{_VAL_SEP}{MONEY_TOKEN}",
                rf"Foreign\s+tax\s+paid{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
    ]
    for key, pats in specs:
        val = _extract_first_amount(text, pats)
        if val is not None:
            totals[key] = val
    return totals


def _extract_1099_int_totals(text: str) -> dict[str, float]:
    totals: dict[str, float] = {}
    specs: list[tuple[str, list[str]]] = [
        (
            "interest_income_usd",
            [
                rf"(?:Box\s*)?1\b\s+Interest\s+income{_VAL_SEP}{MONEY_TOKEN}",
                rf"Interest\s+income{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "us_treasury_interest_usd",
            [
                rf"(?:Box\s*)?3\b\s+Interest\s+on\s+U\.?S\.?\s+Savings\s+Bonds[^\r\n:$€£(\d+-]{{0,45}}{_VAL_SEP}{MONEY_TOKEN}",
                rf"Interest\s+on\s+U\.?S\.?\s+Savings\s+Bonds[^\r\n:$€£(\d+-]{{0,45}}{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Box\s*)?3\b\s+[^\r\n:$€£(\d+-]{{0,35}}Treasury[^\r\n:$€£(\d+-]{{0,30}}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "federal_tax_withheld_usd",
            [
                rf"(?:Box\s*)?4\b\s+Federal\s+income\s+tax\s+withheld{_VAL_SEP}{MONEY_TOKEN}",
                rf"Federal\s+income\s+tax\s+withheld{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "foreign_tax_paid_usd",
            [
                rf"(?:Box\s*)?6\b\s+Foreign\s+tax\s+paid{_VAL_SEP}{MONEY_TOKEN}",
                rf"Foreign\s+tax\s+paid{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "tax_exempt_interest_usd",
            [
                rf"(?:Box\s*)?8\b\s+Tax-exempt\s+interest{_VAL_SEP}{MONEY_TOKEN}",
                rf"Tax-exempt\s+interest{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
    ]
    for key, pats in specs:
        val = _extract_first_amount(text, pats)
        if val is not None:
            totals[key] = val
    return totals


def _extract_1099_b_totals(text: str) -> dict[str, float]:
    totals: dict[str, float] = {}
    specs: list[tuple[str, list[str]]] = [
        (
            "proceeds_usd",
            [
                rf"Total\s+Proceeds{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Box\s*)?1d\b(?:\s+Proceeds)?{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?<!1099-B\s)\bProceeds(?!\s+From\s+Broker){_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "cost_basis_usd",
            [
                rf"Total\s+Cost(?:\s+or\s+other)?\s+basis{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Box\s*)?1e\b(?:\s+Cost(?:\s+or\s+other)?\s+basis)?{_VAL_SEP}{MONEY_TOKEN}",
                rf"\bCost(?:\s+or\s+other)?\s+basis{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "wash_sale_loss_disallowed_usd",
            [
                rf"(?:Box\s*)?1g\b\s+Wash\s+sale\s+loss\s+disallowed{_VAL_SEP}{MONEY_TOKEN}",
                rf"Wash\s+sale\s+loss\s+disallowed{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Box\s*)?1g\b{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "short_term_gain_loss_usd",
            [
                rf"Short-term\s+(?:net\s+)?(?:realized\s+)?gain(?:\s*/\s*loss|\s+or\s+loss)?{_OPT_PAREN_LABEL}{_VAL_SEP}{SIGNED_MONEY_TOKEN}",
            ],
        ),
        (
            "long_term_gain_loss_usd",
            [
                rf"Long-term\s+(?:net\s+)?(?:realized\s+)?gain(?:\s*/\s*loss|\s+or\s+loss)?{_OPT_PAREN_LABEL}{_VAL_SEP}{SIGNED_MONEY_TOKEN}",
            ],
        ),
        (
            "net_gain_loss_usd",
            [
                rf"(?:Total\s+)?Net\s+(?:realized\s+)?gain(?:\s*/\s*loss|\s+or\s+loss)?{_OPT_PAREN_LABEL}{_VAL_SEP}{SIGNED_MONEY_TOKEN}",
            ],
        ),
        (
            "federal_tax_withheld_usd",
            [
                rf"(?:Box\s*)?4\b\s+Federal\s+income\s+tax\s+withheld{_VAL_SEP}{MONEY_TOKEN}",
                rf"Federal\s+income\s+tax\s+withheld{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
    ]
    for key, pats in specs:
        val = _extract_first_amount(text, pats)
        if val is not None:
            totals[key] = val

    if "net_gain_loss_usd" not in totals and "proceeds_usd" in totals and "cost_basis_usd" in totals:
        wash_addback = totals.get("wash_sale_loss_disallowed_usd", 0.0)
        totals["net_gain_loss_usd"] = round(totals["proceeds_usd"] - totals["cost_basis_usd"] + wash_addback, 2)
    return totals


def _extract_1098_totals(text: str) -> dict[str, float]:
    totals: dict[str, float] = {}
    specs: list[tuple[str, list[str]]] = [
        (
            "mortgage_interest_received_usd",
            [
                rf"(?:Box\s*)?1\b\s+Mortgage\s+interest\s+received(?:\s+from\s+payer(?:\(s\))?/?borrower(?:\(s\))?)?{_VAL_SEP}{MONEY_TOKEN}",
                rf"Mortgage\s+interest\s+received(?:\s+from\s+payer(?:\(s\))?/?borrower(?:\(s\))?)?{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "outstanding_mortgage_principal_usd",
            [
                rf"(?:Box\s*)?2\b\s+Outstanding\s+mortgage\s+principal{_VAL_SEP}{MONEY_TOKEN}",
                rf"Outstanding\s+mortgage\s+principal{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "points_paid_usd",
            [
                rf"(?:Box\s*)?6\b\s+Points\s+paid(?:\s+on\s+purchase\s+of\s+principal\s+residence)?{_VAL_SEP}{MONEY_TOKEN}",
                rf"Points\s+paid(?:\s+on\s+purchase)?{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
        (
            "property_taxes_paid_usd",
            [
                rf"(?:Box\s*)?10\b\s+(?:Real\s+estate|Property)\s+taxes(?:\s+paid)?{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Real\s+estate|Property)\s+taxes(?:\s+paid)?{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        ),
    ]
    for key, pats in specs:
        val = _extract_first_amount(text, pats)
        if val is not None:
            totals[key] = val
    return totals


def _canonical_form_code(raw: str) -> str:
    compact = re.sub(r"[\s-]+", "-", raw.strip().upper())
    if compact in {"1099DIV", "1099-DIV"}:
        return "1099-DIV"
    if compact in {"1099INT", "1099-INT"}:
        return "1099-INT"
    if compact in {"1099B", "1099-B"}:
        return "1099-B"
    return "1098"


def _split_tax_form_sections(text: str) -> dict[str, str]:
    """Slice a consolidated tax PDF into per-form sections so shared box numbers don't collide."""
    matches = list(SECTION_HEADER_RE.finditer(text))
    if not matches:
        return {}
    distinct_forms = {_canonical_form_code(m.group(1)) for m in matches}
    if len(distinct_forms) < 2:
        return {}

    sections: dict[str, list[str]] = {}
    for idx, m in enumerate(matches):
        code = _canonical_form_code(m.group(1))
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        sections.setdefault(code, []).append(text[start:end])

    return {code: "\n".join(parts) for code, parts in sections.items()}


def _merge_tax_totals(target: dict[str, float], additions: dict[str, float]) -> None:
    """Merge extracted sub-form totals, summing additive boxes (e.g. Box 4 tax withheld, Box 6/7 foreign tax)."""
    for key, value in additions.items():
        if key in ADDITIVE_TAX_TOTAL_KEYS and key in target:
            target[key] = round(target[key] + value, 2)
        else:
            target[key] = value


def _parse_mortgage_statement_text(text: str) -> tuple[str, dict[str, Any]] | None:
    principal = _extract_first_amount(
        text,
        [
            rf"(?:Unpaid|Outstanding|Remaining|Current)\s+Principal\s+Balance{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"Principal\s+Balance{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    if principal is None or principal <= 0.0:
        return None

    rate_m = re.search(r"Interest\s+Rate[:.\t ]+(\d{1,2}(?:[.,]\d{1,4})?)\s*%", text, re.IGNORECASE)
    interest_rate_pct = round(float(rate_m.group(1).replace(",", ".")), 4) if rate_m else None

    monthly_pi = _extract_first_amount(
        text,
        [
            rf"(?:Monthly\s+)?Principal\s*(?:&|and)\s*Interest(?:\s+Payment)?{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"Monthly\s+P\s*&\s*I{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    monthly_escrow = _extract_first_amount(
        text,
        [
            rf"(?:Monthly\s+)?Escrow\s+(?:Payment|Amount|Deposit){_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"Escrow\s*\(Taxes\s*(?:&|and)\s*Insurance\){_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    escrow_balance = _extract_first_amount(
        text,
        [
            rf"Escrow\s+Balance{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )

    maturity_m = re.search(
        r"Maturity\s+Date\s*[:\-]\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})",
        text,
        re.IGNORECASE,
    )
    maturity_date = _parse_human_date(maturity_m.group(1)) if maturity_m else None

    stmt_m = re.search(
        r"Statement\s+Date\s*[:\-]\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})",
        text,
        re.IGNORECASE,
    )
    statement_date = _parse_human_date(stmt_m.group(1)) if stmt_m else None

    # Require at least one secondary mortgage attribute alongside principal balance for high confidence
    if all(v is None for v in (interest_rate_pct, monthly_pi, monthly_escrow, escrow_balance, maturity_date)):
        return None

    eur_hits = len(re.findall(r"€|\bEUR\b", text))
    usd_hits = len(re.findall(r"\$|\bUSD\b", text))
    currency = "EUR" if eur_hits > usd_hits else "USD"

    return (
        "mortgage_pdf",
        {
            "record_type": "mortgage_statement",
            "servicer": _extract_payer_or_servicer(text),
            "currency": currency,
            "principal_balance": principal,
            "interest_rate_pct": interest_rate_pct,
            "monthly_pi": monthly_pi,
            "monthly_escrow": monthly_escrow,
            "escrow_balance": escrow_balance,
            "maturity_date": maturity_date,
            "statement_date": statement_date,
        },
    )


def parse_tax_or_mortgage_text(
    text: str,
    filename: str = "",
    parser_hint: str = "auto",
) -> tuple[str, dict[str, Any]] | None:
    """Deterministically parse extracted PDF text for 1099-DIV/INT/B, 1098, or mortgage statements."""
    if not text or not text.strip():
        return None

    bounded_text = text[:MAX_TEXT_CHARS]
    hint = (parser_hint or "auto").strip().lower()
    combined = f"{filename}\n{bounded_text}"

    has_div = bool(FORM_1099_DIV_RE.search(combined))
    has_int = bool(FORM_1099_INT_RE.search(combined))
    has_b = bool(FORM_1099_B_RE.search(combined))
    has_1098 = bool(FORM_1098_RE.search(combined))

    # If explicitly hinted as mortgage_pdf and not an IRS 1098 form, try mortgage statement first
    if hint == "mortgage_pdf" and not has_1098:
        mtg = _parse_mortgage_statement_text(bounded_text)
        if mtg is not None:
            return mtg

    # Scope consolidated multi-form PDFs so shared boxes (Box 4, Box 6/7) don't cross-contaminate or overwrite
    sections = _split_tax_form_sections(bounded_text)

    matched_forms: list[str] = []
    totals: dict[str, float] = {}

    extractors = [
        ("1099-DIV", has_div, _extract_1099_div_totals),
        ("1099-INT", has_int, _extract_1099_int_totals),
        ("1099-B", has_b, _extract_1099_b_totals),
        ("1098", has_1098, _extract_1098_totals),
    ]
    for code, detected, extractor in extractors:
        if not detected:
            continue
        scope_text = sections.get(code, bounded_text) if sections else bounded_text
        extracted = extractor(scope_text)
        if extracted:
            matched_forms.append(code)
            _merge_tax_totals(totals, extracted)

    if matched_forms and totals:
        if len(matched_forms) == 1:
            form_type = matched_forms[0]
        elif all(f.startswith("1099-") for f in matched_forms):
            form_type = "1099-CONSOLIDATED"
        else:
            form_type = "+".join(matched_forms)

        return (
            "tax_doc_pdf",
            {
                "record_type": "tax_document_summary",
                "form_type": form_type,
                "tax_year": _extract_tax_year(bounded_text, filename),
                "payer": _extract_payer_or_servicer(bounded_text),
                "totals": totals,
            },
        )

    # Try mortgage servicer statement if hint allows or mortgage keywords appear
    if hint in {"auto", "mortgage_pdf"} and (hint == "mortgage_pdf" or MORTGAGE_KEYWORDS_RE.search(combined)):
        return _parse_mortgage_statement_text(bounded_text)

    return None


def parse_mortgage_or_tax_pdf(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    default_account_id: str | None = None,
    fx_usd_per_eur: float = 1.10,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Extract text from a local PDF via `pdfplumber` and parse tax (1099/1098) or mortgage statements.

    Returns `("tax_doc_pdf", summary)` or `("mortgage_pdf", summary)` on deterministic match,
    or `None` on oversized/malformed/unrecognized PDFs so the ingestion pipeline queues `needs_review`.
    """
    # Parameters retained for uniform parser-registry contract
    _ = (repo, document_id, default_account_id, fx_usd_per_eur, conn)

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
    except Exception:  # noqa: BLE001
        return None

    if not full_text.strip():
        return None

    return parse_tax_or_mortgage_text(full_text, filename=path.name, parser_hint=parser_hint)
