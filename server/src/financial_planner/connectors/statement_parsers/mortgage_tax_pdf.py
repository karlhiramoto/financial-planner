"""Deterministic PDF statement parser for IRS tax forms (1099-DIV/INT/B, 1098) and mortgage statements.

Uses `pdfplumber` for offline local text extraction and provides a pure-text parser
(`parse_tax_or_mortgage_text`) for deterministic unit testing and dispatch.
Never crashes on malformed, oversized, or encrypted PDFs (returns `None` so ingestion queues `needs_review`).
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository, normalize_loan_suffix
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from ...util.text import EIN_RE, PII_LONG_DIGITS_RE, SSN_RE
from ._common import ISO_DATE_RE, normalize_date_str, parse_number

MAX_PDF_PAGES = 25
MAX_PDF_BYTES = 25 * 1024 * 1024  # 25 MiB DoS cap before opening with pdfplumber
MAX_TEXT_CHARS = 500_000          # 500k character cap before running regex extractors

_CCY = r"(?:[$€£]|USD|EUR|GBP)"
# Require explicit thousands separator in grouped branches and (?!\d) so 4+ digit uncomma'd numbers never truncate
_NUM_CORE = r"(?:\d{1,3}(?:\.\d{3})+,\d{2}|\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+(?:[.,]\d{2})?)(?!\d)"

MONEY_TOKEN = (
    rf"((?:{_CCY}[ \t]{{0,8}})?\([ \t]{{0,4}}(?:{_CCY}[ \t]{{0,8}})?{_NUM_CORE}(?:[ \t]{{0,4}}{_CCY})?[ \t]{{0,4}}\)"
    rf"|[+-]?[ \t]{{0,4}}(?:{_CCY}[ \t]{{0,8}})?[+-]?{_NUM_CORE}(?:[ \t]{{0,4}}{_CCY})?)"
)
SIGNED_MONEY_TOKEN = MONEY_TOKEN

# Tight bounded non-prose separator between a label and its value (never swallows '(' or '-' or '$')
_VAL_SEP = r"[:.\t ]{1,32}"
_OPT_PAREN_LABEL = r"(?:[ \t]{0,8}\([^)\r\n]{1,40}\))?"

_STREET_SUFFIX_MAP = {
    "street": "st",
    "avenue": "ave",
    "drive": "dr",
    "road": "rd",
    "lane": "ln",
    "court": "ct",
    "boulevard": "blvd",
    "circle": "cir",
    "parkway": "pkwy",
    "place": "pl",
    "terrace": "ter",
    "trail": "trl",
    "way": "way",
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
}


def _normalize_match_key(raw: str | None) -> str:
    tokens = re.sub(r"[^a-z0-9]+", " ", str(raw or "").lower()).strip().split()
    normalized = [_STREET_SUFFIX_MAP.get(tok, tok) for tok in tokens]
    return " ".join(normalized)


def _extract_street_signature(norm_text: str) -> str | None:
    """Return canonical '<house_number> <street_word>' signature when text starts with/contains a US street address."""
    m = re.search(r"\b(\d{1,6})\s+(?:[nsew]\s+)?([a-z]{3,})\b", norm_text)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    return None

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


def _extract_first_amount(
    text: str,
    patterns: list[str],
    *,
    reject_bare_int_before_alpha: bool = False,
) -> float | None:
    """Match ordered regex patterns and return the parsed numeric value of group 1.

    Skips false positives preceded by `OMB No.` / `Form ` / `Box ` / `Line ` or followed by `-####`.
    When `reject_bare_int_before_alpha` is True, also skips bare integers (e.g. IRS box numbers `3 Mortgage...`).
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
            if (
                reject_bare_int_before_alpha
                and re.fullmatch(r"\d{1,2}", raw)
                and re.match(r"^[ \t]+[A-Za-z]", suffix)
            ):
                continue
            val = parse_number(raw)
            return round(val, 2)
    return None


def _extract_tax_year(text: str, filename: str) -> int | None:
    year_patterns = [
        r"(?:Tax\s+Year|For\s+calendar\s+year|Calendar\s+Year)[:\s]+(20\d{2})\b",
        r"\b(20\d{2})\s+(?:Consolidated\s+)?Form\s+109[89]",
        r"\bForm\s+109[89](?:-[A-Z]+)?\s+(?:for\s+)?(20\d{2})\b",
        r"(?:\(Rev\.[^\r\n]{1,40}\)|Form\s+109[89])[^\r\n]*\r?\n[ \t]*(20\d{2})[ \t]*(?:\r?\n|$)",
        r"\b(20\d{2})\s+Tax\s+(?:Statement|Reporting|Summary)\b",
    ]
    for pat in year_patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return int(m.group(1))
    m_fn = re.search(r"(?<![A-Za-z0-9])(20\d{2})(?!\d)", filename)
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
        r"\b(?:SSN|SS#|Tax[ ]?ID|FEIN|TIN|EIN|Acct\.?|Account|Loan)"
        r"(?:[ ]?(?:#|No\.?|Number|ID)(?:[ ]?:)?|[ ]?:|[ ](?=\d)).*$",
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
    cleaned = SSN_RE.sub("", cleaned)
    cleaned = EIN_RE.sub("", cleaned)
    cleaned = PII_LONG_DIGITS_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" :-|,")
    return cleaned[:100] if cleaned else None


def _extract_payer_or_servicer(text: str) -> str | None:
    patterns = [
        r"(?:Payer(?:['’]s)?|Recipient(?:['’]s)?[ \t]+Lender|Lender(?:['’]s)?|Mortgage[ \t]+Servicer|Servicer)(?:[ \t]+Name)?[ \t]{0,16}[:\-][ \t]{0,16}([^\r\n]+)",
        r"PAYER['’]S[ \t]+name[^\r\n]*\r?\n[ \t]*([^\r\n]+)",
        r"RECIPIENT['’]S/LENDER['’]S[ \t]+name[^\r\n]*\r?\n[ \t]*([^\r\n]+)",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            candidate = _sanitize_entity_name(m.group(1))
            if candidate and not re.match(
                r"^(?:P\.?O\.?\s*BOX|OMB\s+No|foreign\s+postal\s+code|city\s+or\s+town|state\s+or\s+province)",
                candidate,
                re.IGNORECASE,
            ):
                return candidate
    return None


# Servicer letterhead/remit-to lines (line start only, so inline transfer-notice mentions never match)
_ROCKET_LETTERHEAD_RE = re.compile(r"^[ \t]*Rocket[ \t]+Mortgage\b", re.IGNORECASE | re.MULTILINE)
# NewRez legal-entity letterhead line only (e.g. `NEWREZ LLC`, `NEWREZLLCDBA ...`); a wrapped transfer sentence such as
# "NewRez LLC on 01/01/2027." never matches because the rest of the line must be empty or a `DBA` clause.
_NEWREZ_LETTERHEAD_RE = re.compile(
    r"^[ \t]*New[ \t]?Rez(?:[ \t]*LLC)?(?:[ \t]*,?[ \t]*(?:DBA|D/B/A)\b[^\r\n]*)?[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)
_NEWREZ_DOMAIN_RE = re.compile(r"\bwww\.newrez\.com\b", re.IGNORECASE)


def _infer_mortgage_servicer(text: str) -> str | None:
    """Infer a mortgage statement's servicer from a letterhead line (or NewRez's statement domain) in the header.

    Returns `None` when no brand or more than one brand matches, so a statement from one servicer that
    references another (e.g. a servicing-transfer notice) is never attributed to either.
    """
    header = text[:5000]
    brands = set()
    if _ROCKET_LETTERHEAD_RE.search(header):
        brands.add("Rocket Mortgage")
    if _NEWREZ_LETTERHEAD_RE.search(header) or _NEWREZ_DOMAIN_RE.search(header):
        brands.add("NewRez")
    return brands.pop() if len(brands) == 1 else None


def _infer_tax_payer(text: str) -> str | None:
    """Fallback 1098 payer from a NewRez legal-entity line at the start of a line (e.g. `NEWREZ LLC DBA ...`).

    Inline mentions (e.g. "servicing transferred to NewRez") never match, and Rocket Mortgage is never inferred
    for tax forms. Payer is display-only metadata on `tax_document_summary`.
    """
    return "NewRez" if _NEWREZ_LETTERHEAD_RE.search(text[:5000]) else None


_LABELED_LOAN_SUFFIX_RE = re.compile(
    r"\b(?:Loan|Account|Acct\.?|Mortgage)"
    r"(?:[ \t]{0,8}(?:Number|No\.?|#|ID)(?:[ \t]{0,8}[:\-_][ \t]{0,8}|[ \t]{1,8})"
    r"|[ \t]{0,8}:[ \t]{0,8})"
    r"([X*•.\-0-9]{3,28}(?:[ \t][X*•0-9]{2,6}(?![-/]\d)){0,5})",
    re.IGNORECASE,
)
_LOOSE_LOAN_SUFFIX_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:Loan|Account|Acct|Mortgage)(?:[ \t]{1,8}|[_:\-])"
    r"([X*•.\-0-9]{4,28}(?:[ \t][X*•0-9]{2,6}(?![-/]\d)){0,5})(?![ \t\-]*years?\b)",
    re.IGNORECASE,
)
_BARE_YEAR_OR_YM_RE = re.compile(r"^(?:19|20)\d{2}(?:[-_](?:0[1-9]|1[0-2])(?:[-_]\d{2})?)?$")


def extract_loan_suffix_from_text(text: str) -> str | None:
    """Extract a masked last-4 loan suffix in linear time without misreading years or loan terms."""
    if not text:
        return None
    for m in _LABELED_LOAN_SUFFIX_RE.finditer(text):
        try:
            suffix = normalize_loan_suffix(m.group(1))
            if suffix:
                return suffix
        except ValueError:
            continue
    for m in _LOOSE_LOAN_SUFFIX_RE.finditer(text):
        raw = m.group(1).strip()
        if _BARE_YEAR_OR_YM_RE.fullmatch(raw):
            continue
        try:
            suffix = normalize_loan_suffix(raw)
            if suffix:
                return suffix
        except ValueError:
            continue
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
    if ISO_DATE_RE.match(norm):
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
                rf"(?:Box\s*)?1\b\s+M\s*ortgage\s+interest\s+received(?:\s+from\s+payer(?:\(s\))?/?borrower(?:\(s\))?)?{_VAL_SEP}{MONEY_TOKEN}",
                rf"M\s*ortgage\s+interest\s+received(?:\s+from\s+payer(?:\(s\))?/?borrower(?:\(s\))?)?{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Box\s*)?1\b\s+M\s*ortgage\s+interest\s+received[^\r\n]*\r?\n[ \t]*(\$\s*{_NUM_CORE}(?![/-]\d))",
            ],
        ),
        (
            "outstanding_mortgage_principal_usd",
            [
                rf"(?:Box\s*)?2\b\s+Outstanding\s+mortgage\s+principal{_VAL_SEP}{MONEY_TOKEN}",
                rf"Outstanding\s+mortgage\s+principal{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
                rf"(?:Box\s*)?2\b\s+Outstanding\s+mortgage\s+principal[^\r\n]*\r?\n[ \t]*(\$\s*{_NUM_CORE}(?![/-]\d))",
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
                rf"(?:Box\s*)?10\b\s+(?:Real\s+estate|Property)\s+taxes[^\r\n]*\r?\n[ \t]*(\$\s*{_NUM_CORE}(?![/-]\d))",
            ],
        ),
    ]
    for key, pats in specs:
        val = _extract_first_amount(text, pats, reject_bare_int_before_alpha=True)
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
            rf"(?:Unpaid|Outstanding|Remaining|Current)\s*Principal\s*Balance{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"Outstanding\s*Principal{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"(?<!Total\s)(?<!Deferred\s)\bPrincipal\s*Balance{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    if principal is None or principal <= 0.0:
        return None

    rate_m = re.search(r"Interest\s*Rate[:.\t ]+(\d{1,2}(?:[.,]\d{1,4})?)\s*%", text, re.IGNORECASE)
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
            rf"(?:Monthly\s+)?Escrow\s*(?:Payment|Amount|Deposit){_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            rf"Escrow\s*\(Taxes\s*(?:&|and)\s*Insurance\){_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    # Derive P&I from `Regular Monthly Payment - Escrow` only when no explicit P&I line exists. `Total Monthly
    # Payment` is never used because it can include fees, optional insurance, or past-due amounts, and `New`/`Revised`
    # regular payments (escrow analyses) are never paired with the current escrow. A derived value is flagged so
    # `parse_mortgage_or_tax_pdf` never overwrites a configured `mortgages.monthly_pi` with it.
    monthly_pi_derived = False
    if monthly_pi is None and monthly_escrow is not None and monthly_escrow >= 0.0:
        regular_monthly = _extract_first_amount(
            text,
            [
                rf"(?<!New )(?<!Revised )\bRegular\s*Monthly\s*Payment{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
            ],
        )
        if regular_monthly is not None and regular_monthly > monthly_escrow:
            monthly_pi = round(regular_monthly - monthly_escrow, 2)
            monthly_pi_derived = True
    escrow_balance = _extract_first_amount(
        text,
        [
            rf"Escrow\s*Balance{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )

    maturity_m = re.search(
        r"Maturity\s{0,16}Date(?:[ \t]{0,16}[:\-][ \t]{0,16}(?:\r?\n[ \t]{0,16})?|[ \t]{0,16}\r?\n[ \t]{0,16}|[ \t]{1,16})"
        r"([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})",
        text,
        re.IGNORECASE,
    )
    maturity_date = _parse_human_date(maturity_m.group(1)) if maturity_m else None

    stmt_m = re.search(
        r"Statement\s{0,16}Date[ \t]{0,16}(?:[:\-][ \t]{0,16}(?:\r?\n[ \t]{0,16})?|\r?\n[ \t]{0,16})"
        r"([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})",
        text,
        re.IGNORECASE,
    )
    statement_date = _parse_human_date(stmt_m.group(1)) if stmt_m else None

    # Masked loan suffix (last 4 digits only — never persist full loan numbers!)
    loan_suffix = extract_loan_suffix_from_text(text)

    prop_addr_m = re.search(r"Property\s*Address\s*[:\-]\s*([^\r\n]+)", text, re.IGNORECASE)
    property_address = _sanitize_entity_name(prop_addr_m.group(1)) if prop_addr_m else None

    last_pay_date_m = re.search(
        r"(?:Last\s+Payment\s+Date|Payment\s+(?:Received|Posted)\s+Date|Payment\s+Date)\s*[:\-]\s*"
        r"([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})",
        text,
        re.IGNORECASE,
    )
    last_payment_date = _parse_human_date(last_pay_date_m.group(1)) if last_pay_date_m else None
    last_principal_paid = _extract_first_amount(
        text,
        [
            rf"(?:Last\s+Payment\s+)?(?:Applied\s+to\s+Principal|Principal\s+Paid){_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    last_interest_paid = _extract_first_amount(
        text,
        [
            rf"(?:Last\s+Payment\s+)?(?:Applied\s+to\s+Interest|Interest\s+Paid){_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    last_escrow_paid = _extract_first_amount(
        text,
        [
            rf"(?:Last\s+Payment\s+)?(?:Applied\s+to\s+Escrow|Escrow\s+Paid){_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    last_total_payment = _extract_first_amount(
        text,
        [
            rf"(?:Last\s+Payment\s+Amount|Total\s+Payment\s+Received|Total\s+Monthly\s+Payment|(?<!New )(?<!Revised )\bRegular\s*Monthly\s*Payment){_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )

    if last_payment_date is None:
        tx_m = re.search(
            r"Transaction[ \t]*Activity[^\r\n]*\r?\n[^\r\n]*\r?\n[ \t]*(\d{1,2}/\d{1,2}/\d{4})[ \t]+Regular[ \t]*Payment"
            r"[^\r\n]*?(\$[ \t]*[\d,]+\.\d{2})[ \t]+(\$[ \t]*[\d,]+\.\d{2})",
            text,
            re.IGNORECASE,
        )
        if tx_m:
            last_payment_date = _parse_human_date(tx_m.group(1))
            if last_total_payment is None:
                last_total_payment = round(parse_number(tx_m.group(3)), 2)

    # Two-column `Past Payments Breakdown` rows (`Label <paid last month> <paid year to date>`): anchor to the two
    # trailing amounts at the end of the line so an interleaved `Explanation of Amount Due` column is never read.
    past_m = re.search(r"Past\s*Payments\s*Breakdown([\s\S]{0,500})", text, re.IGNORECASE)
    if past_m:
        past_block = past_m.group(1)
        _col_amt = rf"(?:[$€£][ \t]{{0,4}})?{_NUM_CORE}(?![/-]\d)"

        def _past_row(label: str) -> float | None:
            return _extract_first_amount(
                past_block, [rf"(?m)\b{label}[ \t]+({_col_amt})[ \t]+{_col_amt}[ \t]*\r?$"]
            )

        if last_principal_paid is None:
            last_principal_paid = _past_row("Principal")
        if last_interest_paid is None:
            last_interest_paid = _past_row("Interest")
        if last_escrow_paid is None:
            last_escrow_paid = _past_row("Escrow")
        if last_total_payment is None:
            last_total_payment = _past_row("Total")

    # Require at least one secondary mortgage attribute alongside principal balance for high confidence
    if all(v is None for v in (interest_rate_pct, monthly_pi, monthly_escrow, escrow_balance, maturity_date)):
        return None

    eur_hits = len(re.findall(r"€|\bEUR\b", text))
    usd_hits = len(re.findall(r"\$|\bUSD\b", text))
    currency = "EUR" if eur_hits > usd_hits else "USD"

    servicer = _extract_payer_or_servicer(text)
    # Letterhead/remit-to fallback (`_infer_mortgage_servicer`): only a line that starts with a known servicer name
    # (or NewRez's statement domain) counts, and two different brands cancel out, so another servicer's transfer
    # notice is never attributed (or matched) to Rocket or NewRez. An inferred servicer is non-authoritative:
    # `parse_mortgage_or_tax_pdf` keeps a matched mortgage's servicer.
    servicer_inferred = False
    if servicer is None:
        servicer = _infer_mortgage_servicer(text)
        servicer_inferred = servicer is not None

    return (
        "mortgage_pdf",
        {
            "record_type": "mortgage_statement",
            "servicer": servicer,
            "servicer_inferred": servicer_inferred,
            "loan_suffix": loan_suffix,
            "property_address": property_address,
            "currency": currency,
            "principal_balance": principal,
            "interest_rate_pct": interest_rate_pct,
            "monthly_pi": monthly_pi,
            "monthly_pi_derived": monthly_pi_derived,
            "monthly_escrow": monthly_escrow,
            "escrow_balance": escrow_balance,
            "maturity_date": maturity_date,
            "statement_date": statement_date,
            "last_payment_date": last_payment_date,
            "last_principal_paid": abs(last_principal_paid) if last_principal_paid is not None else None,
            "last_interest_paid": abs(last_interest_paid) if last_interest_paid is not None else None,
            "last_escrow_paid": abs(last_escrow_paid) if last_escrow_paid is not None else None,
            "last_total_payment": abs(last_total_payment) if last_total_payment is not None else None,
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
                "payer": _extract_payer_or_servicer(bounded_text) or _infer_tax_payer(bounded_text),
                "totals": totals,
            },
        )

    # Try mortgage servicer statement if hint allows or mortgage keywords appear
    if hint in {"auto", "mortgage_pdf"} and (hint == "mortgage_pdf" or MORTGAGE_KEYWORDS_RE.search(combined)):
        return _parse_mortgage_statement_text(bounded_text)

    return None


def _norm_token_str(raw: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(raw or "").lower()).strip()


def resolve_matching_mortgage(
    conn: sqlite3.Connection,
    *,
    default_property_id: str | None = None,
    portal_id: str | None = None,
    loan_suffix: str | None = None,
    servicer: str | None = None,
    property_address: str | None = None,
    raw_text: str | None = None,
) -> dict[str, Any] | None:
    """Resolve an active `mortgages` row unambiguously using property_id, loan_suffix, portal_id, address/aliases, or servicer.

    Inactive mortgages (`mortgages.active = 0`), mortgages on sold properties (`properties.active = 0`),
    and mortgages with conflicting loan suffixes remain in the disambiguation pool so late or re-synced
    statements cannot collapse a 2 -> 1 servicer/portal fallback onto an unrelated active mortgage.
    Any match resolving to an inactive/sold/conflicting-suffix mortgage returns `None`.
    """
    rows = conn.execute(
        """
        SELECT m.*, p.name AS property_name, p.statement_match_aliases_json AS property_aliases_json,
               p.active AS property_active
        FROM mortgages m
        JOIN properties p ON p.id = m.property_id
        ORDER BY m.id ASC
        """
    ).fetchall()
    if not rows:
        return None

    def _norm_suffix(raw: Any) -> str | None:
        text = str(raw or "").strip()
        if not text:
            return None
        try:
            return normalize_loan_suffix(text)
        except ValueError:
            return text

    all_mtgs = [dict(r) for r in rows]
    clean_suffix = _norm_suffix(loan_suffix)

    def _active_or_none(m: dict[str, Any] | None) -> dict[str, Any] | None:
        if m is None or not m.get("active") or not m.get("property_active"):
            return None
        if clean_suffix:
            stored_suffix = _norm_suffix(m.get("loan_suffix"))
            if stored_suffix and stored_suffix != clean_suffix:
                return None
        out = dict(m)
        out.pop("property_active", None)
        return out

    def _matches_servicer(m: dict[str, Any], srv: str | None) -> bool:
        ns = _norm_token_str(srv)
        ms = _norm_token_str(m.get("servicer"))
        if len(ns) < 4 or len(ms) < 4:
            return False
        return ns in ms or ms in ns

    def _prop_keys(m: dict[str, Any]) -> list[str]:
        keys = []
        nk = _normalize_match_key(m.get("property_name"))
        if nk:
            keys.append(nk)
        try:
            parsed = json.loads(m.get("property_aliases_json") or "[]")
            if isinstance(parsed, list):
                for a in parsed:
                    ak = _normalize_match_key(str(a))
                    if ak and ak not in keys:
                        keys.append(ak)
        except (TypeError, json.JSONDecodeError):
            pass
        return keys

    def _narrow_by_details(pool: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not pool:
            return None
        if clean_suffix:
            sfx_hits = [m for m in pool if _norm_suffix(m.get("loan_suffix")) == clean_suffix]
            if len(sfx_hits) == 1:
                return sfx_hits[0]
            if len(sfx_hits) > 1 and servicer:
                srv_sub = [m for m in sfx_hits if _matches_servicer(m, servicer)]
                if len(srv_sub) == 1:
                    return srv_sub[0]
            if len(sfx_hits) > 1:
                return None

        if property_address:
            addr_norm = _normalize_match_key(property_address)
            if len(addr_norm) >= 4:
                addr_sig = _extract_street_signature(addr_norm)
                addr_hits = [
                    m
                    for m in pool
                    if any(
                        (addr_sig is not None and _extract_street_signature(k) == addr_sig)
                        or (len(k) >= 4 and (k in addr_norm or addr_norm in k))
                        for k in _prop_keys(m)
                    )
                ]
                if len(addr_hits) == 1:
                    return addr_hits[0]
                if len(addr_hits) > 1 and servicer:
                    srv_sub = [m for m in addr_hits if _matches_servicer(m, servicer)]
                    if len(srv_sub) == 1:
                        return srv_sub[0]
                if len(addr_hits) > 1:
                    return None

        if raw_text:
            body_norm = f" {_normalize_match_key(raw_text[:20_000])} "
            body_hits = [
                m
                for m in pool
                if any(
                    (len(k) >= 5 and f" {k} " in body_norm)
                    or ((sig := _extract_street_signature(k)) is not None and f" {sig} " in body_norm)
                    for k in _prop_keys(m)
                )
            ]
            if len(body_hits) == 1:
                return body_hits[0]
            if len(body_hits) > 1 and servicer:
                srv_sub = [m for m in body_hits if _matches_servicer(m, servicer)]
                if len(srv_sub) == 1:
                    return srv_sub[0]
            if len(body_hits) > 1:
                return None

        if servicer:
            srv_hits = [m for m in pool if _matches_servicer(m, servicer)]
            if len(srv_hits) == 1:
                return srv_hits[0]
        return None

    if default_property_id:
        p_pool = [m for m in all_mtgs if str(m["property_id"]) == default_property_id]
        if not p_pool:
            return None
        if len(p_pool) == 1:
            return _active_or_none(p_pool[0])
        return _active_or_none(_narrow_by_details(p_pool))

    if portal_id:
        clean_pt = str(portal_id).strip()
        pt_pool = [m for m in all_mtgs if str(m.get("portal_id") or "") == clean_pt]
        if pt_pool:
            hit = _narrow_by_details(pt_pool)
            if hit is not None:
                return _active_or_none(hit)
            if len(pt_pool) == 1 and not clean_suffix and not property_address:
                return _active_or_none(pt_pool[0])
            return None

    return _active_or_none(_narrow_by_details(all_mtgs))


def parse_mortgage_or_tax_pdf(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    default_account_id: str | None = None,
    default_property_id: str | None = None,
    portal_id: str | None = None,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Extract text from a local PDF via `pdfplumber` and parse tax (1099/1098) or mortgage statements.

    When a mortgage statement unambiguously matches an active `mortgages` row, monotonically updates
    the loan balance (never letting older historical PDFs overwrite a newer balance) and records
    monthly P/I/Escrow history in `property_ledger_entries`.
    """
    _ = (default_account_id, fx_usd_per_eur)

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

    parsed = parse_tax_or_mortgage_text(full_text, filename=path.name, parser_hint=parser_hint)
    if parsed is None:
        return None

    parser_name, summary = parsed
    if parser_name == "mortgage_pdf":
        matched_mtg = resolve_matching_mortgage(
            conn,
            default_property_id=default_property_id,
            portal_id=portal_id,
            loan_suffix=summary.get("loan_suffix"),
            servicer=summary.get("servicer"),
            property_address=summary.get("property_address"),
            raw_text=full_text,
        )
        if matched_mtg is not None:
            stmt_date = summary.get("statement_date")
            balance_as_of = stmt_date or summary.get("last_payment_date")
            stored_pi = float(matched_mtg.get("monthly_pi") or 0.0)
            keep_stored_pi = bool(summary.get("monthly_pi_derived")) and stored_pi > 0.0
            stored_servicer = matched_mtg.get("servicer")
            parsed_servicer = summary.get("servicer")
            if summary.get("servicer_inferred") and stored_servicer:
                parsed_servicer = None
            update_payload: dict[str, Any] = {
                "id": matched_mtg["id"],
                "property_id": matched_mtg["property_id"],
                "servicer": parsed_servicer or stored_servicer,
                "currency": matched_mtg.get("currency") or summary.get("currency") or "USD",
                "principal_balance": float(summary["principal_balance"]),
                "interest_rate_pct": (
                    float(summary["interest_rate_pct"])
                    if summary.get("interest_rate_pct") is not None
                    else float(matched_mtg.get("interest_rate_pct") or 0.0)
                ),
                "monthly_pi": (
                    float(summary["monthly_pi"])
                    if summary.get("monthly_pi") is not None and not keep_stored_pi
                    else stored_pi
                ),
                "monthly_escrow": (
                    float(summary["monthly_escrow"])
                    if summary.get("monthly_escrow") is not None
                    else float(matched_mtg.get("monthly_escrow") or 0.0)
                ),
                "maturity_date": summary.get("maturity_date") or matched_mtg.get("maturity_date"),
                "balance_as_of": balance_as_of,
                "source_document_id": document_id,
            }
            if summary.get("escrow_balance") is not None:
                update_payload["escrow_balance"] = float(summary["escrow_balance"])
            if summary.get("loan_suffix") and not matched_mtg.get("loan_suffix"):
                update_payload["loan_suffix"] = summary["loan_suffix"]

            balance_updated = repo.upsert_mortgage(
                update_payload,
                monotonic_balance_date=True,
                conn=conn,
            )

            pay_date = summary.get("last_payment_date") or stmt_date
            p_paid = float(summary.get("last_principal_paid") or 0.0)
            i_paid = float(summary.get("last_interest_paid") or 0.0)
            last_esc = summary.get("last_escrow_paid")
            esc_paid = float(last_esc if last_esc is not None else (summary.get("monthly_escrow") or 0.0))
            pi_fallback = float(summary.get("monthly_pi") or 0.0)
            last_total = summary.get("last_total_payment")
            total_paid = float(
                last_total
                if last_total is not None
                else ((p_paid + i_paid + esc_paid) if (p_paid + i_paid) > 0.0 else (pi_fallback + esc_paid))
            )
            ledger_recorded = False
            if pay_date and total_paid > 0.01:
                total_rounded = round(total_paid, 2)
                repo.upsert_property_ledger_entry(
                    {
                        "property_id": matched_mtg["property_id"],
                        "mortgage_id": matched_mtg["id"],
                        "entry_date": pay_date,
                        "period_month": pay_date[:7],
                        "entry_type": "mortgage_payment",
                        "currency": update_payload["currency"],
                        "amount_total": total_rounded,
                        "principal_amount": round(p_paid, 2),
                        "interest_amount": round(i_paid, 2),
                        "escrow_amount": round(esc_paid, 2),
                        "ending_balance": round(float(summary["principal_balance"]), 2),
                        "payee": update_payload["servicer"],
                        "description": f"Mortgage Statement ({pay_date[:7]})",
                        "external_ref": f"mtg_pdf:{matched_mtg['id']}:{pay_date}:{total_rounded:.2f}",
                        "source": "mortgage_pdf",
                        "source_document_id": document_id,
                    },
                    conn=conn,
                )
                ledger_recorded = True

            summary["mortgage_id"] = matched_mtg["id"]
            summary["property_id"] = matched_mtg["property_id"]
            summary["persisted_to_mortgage"] = True
            summary["balance_updated"] = balance_updated
            summary["ledger_entry_recorded"] = ledger_recorded
        else:
            summary["mortgage_id"] = None
            summary["property_id"] = None
            summary["persisted_to_mortgage"] = False
            summary["requires_review"] = True
            summary.setdefault("warnings", []).append(
                f"Unmatched mortgage statement (servicer '{summary.get('servicer') or 'unknown'}', "
                f"suffix '{summary.get('loan_suffix') or 'none'}'): add loan_suffix or confirm via record_parsed_statement."
            )

    return parser_name, summary
