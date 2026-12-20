"""Shared low-level helpers for statement parsers.

Bounded file reads, US/EU/accounting number parsing, account-number masking, date normalization,
and shared date/cell constants used by several parser modules (and a few connectors), so parsers
stop importing each other's private names. `broker_csv_ofx` re-exports the names it still uses
for backward compatibility. Must not import any parser module (leaf module).
"""

from __future__ import annotations

import math
import os
import re
import stat
from pathlib import Path

from ...db.repository import utc_now_iso
from ...util.dates import ISO_DATE_RE as ISO_DATE_RE
from ...util.text import mask_account_identifier as mask_account_identifier

# DoS cap for text statements (OFX/QFX, broker/bank CSV), matching the 25 MiB PDF/XLSX caps.
MAX_TEXT_STATEMENT_BYTES = 25 * 1024 * 1024


def read_bounded_text(path: Path, *, max_bytes: int | None = None) -> str | None:
    """Read a UTF-8 (BOM-tolerant) text file, or return `None` if it is oversized or unreadable.

    Validates `S_ISREG` and `st_size` before opening (so oversized regular files, directories,
    and FIFOs are never opened), re-validates `os.fstat(fh.fileno())` on the open descriptor,
    and reads strictly `limit + 1` bytes before rejecting oversized payloads and decoding with
    universal-newline normalization. `max_bytes` defaults to `MAX_TEXT_STATEMENT_BYTES`, read at
    call time.
    """
    limit = MAX_TEXT_STATEMENT_BYTES if max_bytes is None else max_bytes
    if isinstance(limit, bool) or limit < 0:
        return None
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        with path.open("rb") as fh:
            fd_st = os.fstat(fh.fileno())
            if not stat.S_ISREG(fd_st.st_mode) or fd_st.st_size > limit:
                return None
            raw = fh.read(limit + 1)
    except OSError:
        return None
    if len(raw) > limit:
        return None
    return raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


# ── Number, Account Masking & Date Parsing Helpers ────────────────────────

EU_THOUSANDS_DECIMAL_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:\.\d{3})+,\d+$")
US_THOUSANDS_RE = re.compile(r"^[+-]?[1-9]\d{0,2}(?:,\d{3})+(?:\.\d+)?$")
SHORT_EU_COMMA_RE = re.compile(r"^[+-]?\d+,\d{1,2}$")
_EU_SIMPLE_COMMA_RE = re.compile(r"^[+-]?\d+,\d+$")
_EDGE_CURRENCY_SYMBOLS: frozenset[str] = frozenset({"$", "€", "£"})
_EDGE_CURRENCY_ISO_CODES: frozenset[str] = frozenset(
    {"USD", "EUR", "GBP", "CHF", "CAD", "AUD", "NZD", "JPY", "SEK", "NOK", "DKK", "PLN", "HKD", "SGD", "MXN"}
)


def _strip_bounded_edge_currency(
    text: str,
    *,
    allow_percent: bool = False,
    allow_sym: bool = True,
    allow_iso: bool = True,
) -> tuple[str, bool, bool]:
    """Strip at most one currency symbol and one 3-letter ISO code from string edges in O(1) time.

    Avoids unanchored trailing whitespace regexes (no ReDoS) and rejects conflicting multi-currency
    prefixes/suffixes like `'USD EUR 100'`, `'USD 100 EUR'`, or `'EUR -USD 100'` while accepting
    `'$100 USD'`, `'USD $100'`, `'100 EUR%'`, and `'-12.5%'`.
    Returns `(stripped_text, stripped_sym, stripped_iso)`.
    """
    orig = text.strip()
    s = orig
    if not s:
        return s, False, False

    used_sym = not allow_sym
    used_iso = not allow_iso
    stripped_sym = False
    stripped_iso = False
    used_pct = False

    # Leading side: optional symbol + optional ISO code (in either order, at most one of each)
    for _ in range(2):
        if not s:
            break
        if not used_sym and s[0] in _EDGE_CURRENCY_SYMBOLS:
            s = s[1:].strip()
            used_sym = True
            stripped_sym = True
        elif not used_iso and len(s) >= 3 and s[:3].upper() in _EDGE_CURRENCY_ISO_CODES:
            s = s[3:].strip()
            used_iso = True
            stripped_iso = True
        else:
            break

    # Trailing side: optional `%` (if enabled), optional symbol, optional ISO code (at most one of each total)
    for _ in range(3 if allow_percent else 2):
        if not s:
            break
        if allow_percent and not used_pct and s[-1] == "%":
            s = s[:-1].strip()
            used_pct = True
        elif not used_sym and s[-1] in _EDGE_CURRENCY_SYMBOLS:
            s = s[:-1].strip()
            used_sym = True
            stripped_sym = True
        elif not used_iso and len(s) >= 3 and s[-3:].upper() in _EDGE_CURRENCY_ISO_CODES:
            s = s[:-3].strip()
            used_iso = True
            stripped_iso = True
        else:
            break

    return s, stripped_sym, stripped_iso


def parse_number_optional(raw: str | None, *, eu_locale: bool | None = None) -> float | None:
    """Parse US (`10,000`, `1,234.56`), EU (`1.234,56`, `+12,50`), or accounting `(123.45)` numbers.

    Returns ``None`` for blank, placeholder (`-`, `--`, `–`, `—`, `N/A`), non-finite (`INF`/`NaN`),
    or malformed numeric text instead of silently coercing to ``0.0``.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s in {"-", "--", "–", "—", "N/A", "n/a"}:
        return None
    s, had_sym, had_iso = _strip_bounded_edge_currency(s, allow_percent=True)
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s, _, _ = _strip_bounded_edge_currency(
            s[1:-1], allow_percent=True, allow_sym=not had_sym, allow_iso=not had_iso
        )
        if not s or s[0] in "+-()":
            return None
    elif s.startswith("-"):
        negative = True
        s, _, _ = _strip_bounded_edge_currency(
            s[1:], allow_percent=True, allow_sym=not had_sym, allow_iso=not had_iso
        )
        if not s or s[0] in "+-()":
            return None
    elif s.startswith("+"):
        s, _, _ = _strip_bounded_edge_currency(
            s[1:], allow_percent=True, allow_sym=not had_sym, allow_iso=not had_iso
        )
        if not s or s[0] in "+-()":
            return None
    s = s.replace("\u00a0", "").replace(" ", "")
    if not s or "_" in s:
        return None

    if EU_THOUSANDS_DECIMAL_RE.match(s):
        s = s.replace(".", "").replace(",", ".")
    elif eu_locale is True and _EU_SIMPLE_COMMA_RE.match(s):
        s = s.replace(",", ".")
    elif US_THOUSANDS_RE.match(s):
        s = s.replace(",", "")
    elif SHORT_EU_COMMA_RE.match(s):
        s = s.replace(",", ".")
    elif "," in s:
        return None

    try:
        val = float(s)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    signed = -abs(val) if negative else val
    return 0.0 if signed == 0.0 else signed


def parse_number(raw: str | None, *, eu_locale: bool | None = None) -> float:
    """Parse US (`10,000`, `1,234.56`), EU (`1.234,56`, `+12,50`), or accounting `(123.45)` numbers safely.

    Never mistakes US whole-dollar thousands (`$10,000`, `1,234`) for European decimals, and rejects
    non-finite values (`INF`/`NaN`), underscores, embedded currency noise, conflicting signs, and
    malformed commas cleanly as `0.0`.
    """
    val = parse_number_optional(raw, eu_locale=eu_locale)
    return 0.0 if val is None else val


def normalize_date_str(raw: str | None, *, day_first: bool = False) -> str:
    """Normalize YYYYMMDD, MM/DD/YYYY, DD/MM/YYYY, or ISO dates to YYYY-MM-DD."""
    if not raw:
        return utc_now_iso()[:10]
    s = str(raw).strip()
    m_ofx = re.match(r"^(\d{4})(\d{2})(\d{2})", s)
    if m_ofx:
        return f"{m_ofx.group(1)}-{m_ofx.group(2)}-{m_ofx.group(3)}"
    m_iso = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m_iso:
        return f"{m_iso.group(1)}-{int(m_iso.group(2)):02d}-{int(m_iso.group(3)):02d}"
    m_slash = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})", s)
    if m_slash:
        a, b, yr = int(m_slash.group(1)), int(m_slash.group(2)), m_slash.group(3)
        if a > 12 and b <= 12:
            day, mo = a, b
        elif b > 12 and a <= 12:
            mo, day = a, b
        elif day_first:
            day, mo = a, b
        else:
            mo, day = a, b
        return f"{yr}-{mo:02d}-{day:02d}"
    return s[:10]


# ── Shared Date / Cell Constants ───────────────────────────────────────────

_MONTH_ABBR_TO_NUM: dict[str, int] = {
    "jan": 1,
    "ene": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "abr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "ago": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
    "dic": 12,
}
_PLACEHOLDER_CELL_VALUES: frozenset[str] = frozenset({"", "-", "--", "–", "—", "n/a", "none"})
