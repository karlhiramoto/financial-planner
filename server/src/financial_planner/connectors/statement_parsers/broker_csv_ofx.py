"""Deterministic OFX/QFX (SGML & XML) and Brokerage/Bank CSV statement parsers.

Supports:
- OFX 1.x SGML and OFX 2.x XML investment (`INVSTMTRS`, including `<INVBANKTRAN>`) and bank/card (`STMTRS`/`CCSTMTRS`) exports
- Brokerage CSV profiles: T. Rowe Price, Vanguard, ClickTrade/EU semicolon CSVs, TSV, Schwab/Generic holdings (with duplicate-ticker aggregation)
- Bank & credit-card transaction CSVs (US comma + EU semicolon/decimal + DD/MM/YYYY date formats)
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import math
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository, utc_now_iso
from ..asset_classification import (
    extract_explicit_source_category,
    extract_generic_raw_asset_class,
    infer_asset_category,
)
from ..market_data import normalize_ticker_for_yahoo
from ..schwab import _infer_schwab_account_type_from_label
from ._common import read_bounded_text
from .troweprice_csv import (
    is_troweprice_holdings_headers,
    is_troweprice_tx_headers,
    load_institution_config,
    TrowePriceImportState,
    normalize_troweprice_tx_action_and_amount,
    resolve_troweprice_account_meta,
    troweprice_external_cash_leg,
)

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


def parse_number(raw: str | None, *, eu_locale: bool | None = None) -> float:
    """Parse US (`10,000`, `1,234.56`), EU (`1.234,56`, `+12,50`), or accounting `(123.45)` numbers safely.

    Never mistakes US whole-dollar thousands (`$10,000`, `1,234`) for European decimals, and rejects
    non-finite values (`INF`/`NaN`), underscores, embedded currency noise, conflicting signs, and
    malformed commas cleanly as `0.0`.
    """
    if raw is None:
        return 0.0
    s = str(raw).strip()
    if not s or s in {"-", "--", "–", "—", "N/A", "n/a"}:
        return 0.0
    s, had_sym, had_iso = _strip_bounded_edge_currency(s, allow_percent=True)
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s, _, _ = _strip_bounded_edge_currency(
            s[1:-1], allow_percent=True, allow_sym=not had_sym, allow_iso=not had_iso
        )
        if not s or s[0] in "+-()":
            return 0.0
    elif s.startswith("-"):
        negative = True
        s, _, _ = _strip_bounded_edge_currency(
            s[1:], allow_percent=True, allow_sym=not had_sym, allow_iso=not had_iso
        )
        if not s or s[0] in "+-()":
            return 0.0
    elif s.startswith("+"):
        s, _, _ = _strip_bounded_edge_currency(
            s[1:], allow_percent=True, allow_sym=not had_sym, allow_iso=not had_iso
        )
        if not s or s[0] in "+-()":
            return 0.0
    s = s.replace("\u00a0", "").replace(" ", "")
    if not s or "_" in s:
        return 0.0

    if EU_THOUSANDS_DECIMAL_RE.match(s):
        s = s.replace(".", "").replace(",", ".")
    elif eu_locale is True and _EU_SIMPLE_COMMA_RE.match(s):
        s = s.replace(",", ".")
    elif US_THOUSANDS_RE.match(s):
        s = s.replace(",", "")
    elif SHORT_EU_COMMA_RE.match(s):
        s = s.replace(",", ".")
    elif "," in s:
        return 0.0

    try:
        val = float(s)
    except ValueError:
        return 0.0
    if not math.isfinite(val):
        return 0.0
    signed = -abs(val) if negative else val
    return 0.0 if signed == 0.0 else signed


def mask_account_identifier(raw_acct: str, prefix: str = "acct") -> str:
    """Sanitize and mask any account number / IBAN containing > 4 digits down to its last 4 digits."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_acct.strip()).strip("_").lower()
    if not cleaned:
        return ""
    digits = re.findall(r"\d", cleaned)
    if len(digits) > 4:
        tail4 = "".join(digits[-4:])
        safe_prefix = re.sub(r"[^a-z0-9]+", "_", prefix.lower()).strip("_") or "acct"
        return f"{safe_prefix}_{tail4}"
    return cleaned[:48]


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


_INST_TOKEN_STOPWORDS: frozenset[str] = frozenset(
    {
        "bank",
        "banking",
        "financial",
        "finance",
        "group",
        "corp",
        "corporation",
        "inc",
        "llc",
        "ltd",
        "co",
        "company",
        "na",
        "fsb",
        "federal",
        "credit",
        "union",
        "trust",
        "savings",
        "checking",
        "brokerage",
        "broker",
        "securities",
        "investments",
        "investment",
        "capital",
        "wealth",
        "advisors",
        "holdings",
        "account",
        "accounts",
        "positions",
        "transactions",
        "statement",
        "statements",
        "export",
        "import",
        "imports",
        "csv",
        "tsv",
        "ofx",
        "qfx",
        "pdf",
        "us",
        "eu",
        "es",
        "uk",
        "global",
        "demo",
        "synthetic",
        "my",
        "the",
        "and",
        "of",
        "for",
        "api",
        "mcp",
        "browser",
        "fallback",
        "online",
        "personal",
        "individual",
        "joint",
        "ira",
        "roth",
        "401k",
        "main",
        "primary",
        "manual",
        "gdrive",
        "local",
        "download",
        "downloads",
        "posiciones",
        "transacciones",
        "informes",
        "cartera",
    }
)


def _inst_slug_variants(raw: str | None) -> set[str]:
    if not raw:
        return set()
    s = str(raw).strip()
    if not s:
        return set()
    direct = re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    split_slug = re.sub(r"[^a-z0-9]+", "_", spaced.lower()).strip("_")
    return {v for v in (direct, split_slug) if len(v) >= 2 and not v.isdigit()}


def _significant_inst_tokens(raw: str | None) -> set[str]:
    if not raw:
        return set()
    tokens: set[str] = set()
    text = str(raw)
    for variant in (text, re.sub(r"([a-z])([A-Z])", r"\1 \2", text)):
        for tok in re.findall(r"[a-z0-9]+", variant.lower()):
            if len(tok) >= 3 and not tok.isdigit() and tok not in _INST_TOKEN_STOPWORDS:
                tokens.add(tok)
    return tokens


def _resolve_import_institution_id(
    repo: LedgerRepository,
    *,
    conn: sqlite3.Connection,
    hints: list[str],
) -> str:
    """Match import hints unambiguously against configured institutions, else `'statement_imports'`."""
    del repo
    cleaned_hints = [str(h).strip() for h in hints if h and str(h).strip()]
    if not cleaned_hints:
        return "statement_imports"

    rows = conn.execute(
        """
        SELECT id, name, connector_type
        FROM institutions
        WHERE id NOT IN ('market_data_global', 'statement_imports')
          AND enabled = 1
          AND connector_type NOT IN ('market_data', 'gdrive_folder', 'sheets_bootstrap')
        """
    ).fetchall()
    if not rows:
        return "statement_imports"

    hint_slugs: set[str] = set()
    for h in cleaned_hints:
        hint_slugs |= _inst_slug_variants(h)

    exact_matches: set[str] = set()
    for row in rows:
        inst_id = str(row["id"])
        inst_slugs = _inst_slug_variants(inst_id) | _inst_slug_variants(row["name"])
        if hint_slugs & inst_slugs:
            exact_matches.add(inst_id)
    if len(exact_matches) == 1:
        return next(iter(exact_matches))
    if len(exact_matches) > 1:
        return "statement_imports"

    hint_tokens: set[str] = set()
    for h in cleaned_hints:
        hint_tokens |= _significant_inst_tokens(h)
    if not hint_tokens:
        return "statement_imports"

    token_matches: set[str] = set()
    for row in rows:
        inst_id = str(row["id"])
        inst_tokens = _significant_inst_tokens(inst_id) | _significant_inst_tokens(row["name"])
        if hint_tokens & inst_tokens:
            token_matches.add(inst_id)
    if len(token_matches) == 1:
        return next(iter(token_matches))
    return "statement_imports"


def _ensure_import_account(
    repo: LedgerRepository,
    account_id: str,
    *,
    name: str | None = None,
    account_type: str,
    tax_bucket: str,
    currency: str = "USD",
    balance_local: float | None = None,
    balance_as_of: str | None = None,
    preserve_existing_currency: bool = False,
    target_institution_id: str | None = None,
    allow_legacy_ofx_upgrade: bool = False,
    conn: sqlite3.Connection,
) -> str | None:
    existing = {a["id"]: a for a in repo.list_accounts(active_only=False, conn=conn)}
    prev = existing.get(account_id)
    prev_name = str(prev.get("name") or "") if prev else ""
    account_type_locked = bool(prev.get("account_type_locked")) if prev else False
    prev_inst_id = str(prev["institution_id"]) if prev else None
    prev_inst = repo.get_institution(prev_inst_id, conn=conn) if prev_inst_id else None
    prev_allows_placeholder_upgrade = bool(
        prev is not None
        and not account_type_locked
        and (
            prev_inst_id == "statement_imports"
            or prev.get("origin_institution_id") == "statement_imports"
            or (prev_inst is not None and prev_inst.get("connector_type") == "browser_fallback")
        )
    )
    is_legacy_ofx_placeholder = (
        allow_legacy_ofx_upgrade
        and prev_allows_placeholder_upgrade
        and prev is not None
        and prev.get("account_type") == "checking"
        and prev.get("tax_bucket") == "cash"
    )
    is_placeholder_name = (
        prev_allows_placeholder_upgrade
        and (
            prev_name.startswith("Schwab Account (...")
            or prev_name == account_id.replace("_", " ").title()
            or is_legacy_ofx_placeholder
        )
    )
    is_unclassified_placeholder = (
        is_placeholder_name
        and prev is not None
        and prev.get("account_type") == "taxable"
        and prev.get("tax_bucket") == "taxable"
    )
    is_upgradeable_placeholder = is_unclassified_placeholder or is_legacy_ofx_placeholder
    conflict_warning: str | None = None
    if prev is not None and not is_upgradeable_placeholder and prev.get("tax_bucket") != tax_bucket:
        conflict_warning = (
            f"Account '{account_id}' already exists with tax_bucket='{prev.get('tax_bucket')}' "
            f"(incoming '{tax_bucket}'); kept existing classification."
        )
    can_upgrade_name = (
        is_placeholder_name
        and bool(name)
        and not str(name).startswith("Schwab Account (...")
        and (is_upgradeable_placeholder or (prev is not None and prev.get("tax_bucket") == tax_bucket))
    )
    can_upgrade_type = (
        is_unclassified_placeholder and (account_type != "taxable" or tax_bucket != "taxable")
    ) or (
        is_legacy_ofx_placeholder and (account_type != "checking" or tax_bucket != "cash")
    )
    if prev is not None and balance_local is None and not can_upgrade_name and not can_upgrade_type:
        return conflict_warning

    if prev is not None:
        resolved_institution_id = str(prev["institution_id"])
    else:
        cand_inst_id = (target_institution_id or "").strip()
        cand_inst = (
            repo.get_institution(cand_inst_id, conn=conn)
            if cand_inst_id and cand_inst_id not in {"statement_imports", "market_data_global"}
            else None
        )
        if cand_inst is not None and cand_inst.get("connector_type") != "market_data":
            resolved_institution_id = cand_inst_id
        else:
            repo.upsert_institution(
                {
                    "id": "statement_imports",
                    "name": "Statement Imports (Drive / Local)",
                    "connector_type": "gdrive_folder",
                    "country_group": "GLOBAL",
                    "require_vpn_match": False,
                },
                conn=conn,
            )
            resolved_institution_id = "statement_imports"

    resolved_name = name if can_upgrade_name else (prev_name or name or account_id.replace("_", " ").title())
    resolved_acct_type = (
        account_type
        if (not account_type_locked and can_upgrade_type)
        else (prev["account_type"] if prev else account_type)
    )
    resolved_tax_bucket = (
        tax_bucket
        if (not account_type_locked and can_upgrade_type)
        else (prev["tax_bucket"] if prev else tax_bucket)
    )
    resolved_currency = (
        (prev["currency"] if prev else None) or currency or "USD"
        if preserve_existing_currency
        else (currency or (prev["currency"] if prev else "USD"))
    ).upper()
    prev_bal = float(prev["balance_local"]) if prev is not None else 0.0
    prev_as_of = str(prev.get("balance_as_of") or "") if prev else ""
    next_as_of = str(balance_as_of or "")
    keep_prev_balance = (
        prev is not None
        and balance_local is not None
        and abs(prev_bal) > 1e-9
        and bool(prev_as_of)
        and bool(next_as_of)
        and next_as_of < prev_as_of
    )
    resolved_balance = (
        prev_bal
        if keep_prev_balance
        else (float(balance_local) if balance_local is not None else prev_bal)
    )
    resolved_as_of = (
        prev_as_of
        if keep_prev_balance
        else (balance_as_of if balance_local is not None else (prev_as_of or None))
    )
    if prev is not None and not prev.get("active", True):
        repo.prepare_account_reactivation(conn, account_id)
    account_payload: dict[str, Any] = {
        "id": account_id,
        "institution_id": resolved_institution_id,
        "name": resolved_name,
        "account_type": resolved_acct_type,
        "tax_bucket": resolved_tax_bucket,
        "currency": resolved_currency,
        "balance_local": resolved_balance,
        "balance_as_of": resolved_as_of,
    }
    if prev is None and resolved_institution_id != "statement_imports":
        account_payload["institution_locked"] = True
        account_payload["origin_institution_id"] = "statement_imports"
    repo.upsert_account(account_payload, conn=conn)
    return conflict_warning


# ── OFX / QFX Parser (SGML 1.x + XML 2.x) ─────────────────────────────────


def _ofx_tag_value(block: str, tag: str) -> str | None:
    """Extract and XML-unescape scalar leaf tag value from OFX 1.x SGML or OFX 2.x XML."""
    m = re.search(rf"<{tag}>\s*([^<\r\n]+)", block, re.IGNORECASE)
    return html.unescape(m.group(1).strip()) if m else None


def _ofx_blocks(text: str, tag: str) -> list[str]:
    """Extract all `<TAG>...</TAG>` blocks from OFX text (case-insensitive)."""
    return re.findall(rf"<{tag}>(.*?)</{tag}>", text, re.IGNORECASE | re.DOTALL)


_OFX_POS_CONTAINER_MAP: dict[str, str | None] = {
    "POSSTOCK": "STK",
    "POSMF": "MUTUAL_FUND",
    "POSDEBT": "BOND",
    "POSOPT": "OPT",
    "POSOTHER": None,
}
_OFX_POS_CONTAINER_RE = re.compile(
    r"<(POSSTOCK|POSMF|POSDEBT|POSOPT|POSOTHER)>(.*?)</\1>",
    re.IGNORECASE | re.DOTALL,
)


def _extract_ofx_positions(inv_block: str) -> list[tuple[str | None, str]]:
    """Extract `(raw_asset_class, invpos_block)` pairs preserving OFX container semantics."""
    results: list[tuple[str | None, str]] = []
    consumed_spans: list[tuple[int, int]] = []
    for match in _OFX_POS_CONTAINER_RE.finditer(inv_block):
        tag = match.group(1).upper()
        raw_cls = _OFX_POS_CONTAINER_MAP.get(tag)
        invpos_list = _ofx_blocks(match.group(2), "INVPOS")
        if invpos_list:
            consumed_spans.append(match.span())
            for pos in invpos_list:
                results.append((raw_cls, pos))
    if consumed_spans:
        parts: list[str] = []
        last = 0
        for start, end in consumed_spans:
            parts.append(inv_block[last:start])
            last = end
        parts.append(inv_block[last:])
        remainder = "".join(parts)
    else:
        remainder = inv_block
    for pos in _ofx_blocks(remainder, "INVPOS"):
        results.append((None, pos))
    return results


def _ofx_secinfo_map(text: str) -> dict[str, dict[str, str]]:
    """Build security map keyed by `<UNIQUEID>` from `<SECLIST>`."""
    sec_map: dict[str, dict[str, str]] = {}
    for block in _ofx_blocks(text, "SECINFO"):
        uid = _ofx_tag_value(block, "UNIQUEID")
        if not uid:
            continue
        sec_map[uid] = {
            "ticker": (_ofx_tag_value(block, "TICKER") or uid).strip(),
            "name": (_ofx_tag_value(block, "SECNAME") or uid).strip(),
        }
    return sec_map


def _safe_ofx_suffix(raw_acct_id: str | None, fallback_idx: int) -> str:
    if not raw_acct_id:
        return str(fallback_idx)
    digits = re.findall(r"\d", raw_acct_id)
    if len(digits) >= 4:
        return "".join(digits[-4:])
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", raw_acct_id.strip().lower()).strip("_")
    return cleaned[-8:] if cleaned else str(fallback_idx)


def _extract_ofx_fi_org(raw: str) -> str | None:
    """Extract `<FI><ORG>` institution label from `<SONRS>` (SGML 1.x or XML 2.x)."""
    sonrs_blocks = _ofx_blocks(raw, "SONRS")
    search_area = sonrs_blocks[0] if sonrs_blocks else raw
    fi_blocks = _ofx_blocks(search_area, "FI")
    if not fi_blocks:
        return None
    org = _ofx_tag_value(fi_blocks[0], "ORG")
    if not org:
        return None
    cleaned = _mask_digits_in_label(re.sub(r"\s+", " ", org).strip())
    return cleaned[:60] if cleaned else None


def _map_ofx_bank_account_type(raw_acct_type: str | None) -> tuple[str, str]:
    """Map OFX `<BANKACCTFROM><ACCTTYPE>` values to `(account_type, tax_bucket)`."""
    t = (raw_acct_type or "").strip().upper()
    if t in {"SAVINGS", "MONEYMRKT"}:
        return "savings", "cash"
    if t == "CREDITLINE":
        return "loan", "debt"
    return "checking", "cash"


def parse_ofx_qfx_statement(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    default_account_id: str | None,
    fx_usd_per_eur: float,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse OFX/QFX investment or bank/card statement atomically into SQLite."""
    raw = read_bounded_text(path)
    if raw is None:
        return None
    if "<OFX>" not in raw.upper() and "OFXHEADER:" not in raw.upper():
        return None

    sec_map = _ofx_secinfo_map(raw)
    fi_org = _extract_ofx_fi_org(raw)
    target_inst_id = (
        _resolve_import_institution_id(repo, conn=conn, hints=[fi_org])
        if fi_org
        else "statement_imports"
    )
    if target_inst_id == "statement_imports" and path.stem:
        target_inst_id = _resolve_import_institution_id(repo, conn=conn, hints=[path.stem])
    preexisting_accounts = {a["id"]: a for a in repo.list_accounts(active_only=False, conn=conn)}
    name_prefix = fi_org or "OFX"
    as_of_fallback = utc_now_iso()[:10]
    holdings_ingested = 0
    txs_ingested = 0
    accounts_seen: list[str] = []
    warnings: list[str] = []

    # 1. Investment Statements (<INVSTMTRS>)
    inv_blocks = _ofx_blocks(raw, "INVSTMTRS")
    for idx, inv in enumerate(inv_blocks):
        ccy = (_ofx_tag_value(inv, "CURDEF") or "USD").upper()
        dt_asof = normalize_date_str(_ofx_tag_value(inv, "DTASOF") or as_of_fallback)
        acct_from = _ofx_blocks(inv, "INVACCTFROM")
        raw_acct_id = _ofx_tag_value(acct_from[0], "ACCTID") if acct_from else None
        suffix = _safe_ofx_suffix(raw_acct_id, idx + 1)
        acc_id = default_account_id or f"ofx_inv_{suffix}"

        inv_bal_blocks = _ofx_blocks(inv, "INVBAL")
        avail_cash: float | None = None
        if inv_bal_blocks:
            cash_raw = _ofx_tag_value(inv_bal_blocks[0], "AVAILCASH")
            if cash_raw is not None:
                avail_cash = parse_number(cash_raw, eu_locale=False)

        warn = _ensure_import_account(
            repo,
            acc_id,
            name=f"{name_prefix} Brokerage (...{suffix})",
            account_type="taxable",
            tax_bucket="taxable",
            currency=ccy,
            balance_local=avail_cash,
            balance_as_of=dt_asof,
            target_institution_id=target_inst_id,
            conn=conn,
        )
        if warn:
            warnings.append(warn)
        accounts_seen.append(acc_id)

        # Positions across POSSTOCK / POSMF / POSDEBT / POSOPT / POSOTHER / bare INVPOS
        pos_entries = _extract_ofx_positions(inv)
        for raw_asset_class, pos in pos_entries:
            uid = _ofx_tag_value(pos, "UNIQUEID") or ""
            sec = sec_map.get(uid, {})
            raw_ticker = sec.get("ticker") or uid
            qty = parse_number(_ofx_tag_value(pos, "UNITS"), eu_locale=False)
            if not raw_ticker or abs(qty) < 1e-9:
                continue
            unit_px = parse_number(_ofx_tag_value(pos, "UNITPRICE"), eu_locale=False)
            mkt_val = parse_number(_ofx_tag_value(pos, "MKTVAL"), eu_locale=False) or (qty * unit_px)
            if unit_px == 0.0 and qty != 0:
                unit_px = mkt_val / qty
            px_date = normalize_date_str(_ofx_tag_value(pos, "DTPRICEASOF") or dt_asof)
            mv_usd, _ = repo.convert_to_usd(mkt_val, ccy)
            mv_eur = mv_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else mv_usd
            sec_name = sec.get("name") or raw_ticker
            inferred_cat = infer_asset_category(
                raw_ticker,
                raw_asset_class=raw_asset_class,
                description=sec_name,
                currency=ccy,
            )

            repo.upsert_holding(
                {
                    "account_id": acc_id,
                    "as_of_date": px_date,
                    "ticker": raw_ticker,
                    "normalized_ticker": normalize_ticker_for_yahoo(raw_ticker),
                    "name": sec_name,
                    "asset_category": inferred_cat,
                    "raw_asset_class": raw_asset_class,
                    "source_category": None,
                    "currency": ccy,
                    "quantity": qty,
                    "cost_basis_local": 0.0,
                    "market_price_local": round(unit_px, 6),
                    "market_value_local": round(mkt_val, 2),
                    "market_value_usd": round(mv_usd, 2),
                    "market_value_eur": round(mv_eur, 2),
                    "source": "ofx_statement",
                    "source_document_id": document_id,
                },
                conn=conn,
            )
            holdings_ingested += 1

        # Investment transactions (<INVBUY>, <INVSELL>, <INCOME>, <REINVEST>)
        inv_fallback_seen: dict[tuple[str, str, str, str], int] = {}
        for tag_name, mapped_type, mapped_cat in (
            ("INVBUY", "buy", "Investment"),
            ("INVSELL", "sell", "Investment"),
            ("INCOME", "dividend", "Dividends"),
            ("REINVEST", "buy", "Investment"),
        ):
            for tblock in _ofx_blocks(inv, tag_name):
                fitid = _ofx_tag_value(tblock, "FITID")
                dt_trade = normalize_date_str(_ofx_tag_value(tblock, "DTTRADE") or _ofx_tag_value(tblock, "DTSETTLE") or dt_asof)
                total = parse_number(_ofx_tag_value(tblock, "TOTAL"), eu_locale=False)
                uid = _ofx_tag_value(tblock, "UNIQUEID") or ""
                sym = sec_map.get(uid, {}).get("ticker") or uid or "OFX"
                memo = _ofx_tag_value(tblock, "MEMO") or f"{mapped_type.upper()} {sym}"
                if fitid:
                    ext_id = fitid
                else:
                    sig = (dt_trade, sym, f"{total:.2f}", mapped_type)
                    occ = inv_fallback_seen.get(sig, 0) + 1
                    inv_fallback_seen[sig] = occ
                    ext_id = hashlib.sha256(f"ofx_inv:{acc_id}:{sig}:{occ}".encode()).hexdigest()[:24]
                amt_usd, _ = repo.convert_to_usd(total, ccy)
                amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd
                repo.upsert_transaction(
                    {
                        "account_id": acc_id,
                        "external_tx_id": f"ofx_{ext_id}",
                        "booking_date": dt_trade,
                        "amount_local": round(total, 2),
                        "currency": ccy,
                        "amount_usd": round(amt_usd, 2),
                        "amount_eur": round(amt_eur, 2),
                        "merchant": sym,
                        "description": memo,
                        "category": mapped_cat,
                        "tx_type": mapped_type,
                        "source": "ofx_statement",
                        "source_document_id": document_id,
                    },
                    conn=conn,
                )
                txs_ingested += 1

        # Brokerage cash transfers (<INVBANKTRAN> -> deposits & withdrawals)
        for bank_tran in _ofx_blocks(inv, "INVBANKTRAN"):
            for trn in _ofx_blocks(bank_tran, "STMTTRN"):
                dt_posted = normalize_date_str(_ofx_tag_value(trn, "DTPOSTED") or dt_asof)
                amt = parse_number(_ofx_tag_value(trn, "TRNAMT"), eu_locale=False)
                name = _ofx_tag_value(trn, "NAME") or ""
                memo = _ofx_tag_value(trn, "MEMO") or name
                fitid = _ofx_tag_value(trn, "FITID")
                if not fitid:
                    sig = (dt_posted, name, f"{amt:.2f}", "invbank")
                    occ = inv_fallback_seen.get(sig, 0) + 1
                    inv_fallback_seen[sig] = occ
                    fitid = hashlib.sha256(f"ofx_invbank:{acc_id}:{sig}:{occ}".encode()).hexdigest()[:24]
                amt_usd, _ = repo.convert_to_usd(amt, ccy)
                amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd
                repo.upsert_transaction(
                    {
                        "account_id": acc_id,
                        "external_tx_id": f"ofx_{fitid}",
                        "booking_date": dt_posted,
                        "amount_local": round(amt, 2),
                        "currency": ccy,
                        "amount_usd": round(amt_usd, 2),
                        "amount_eur": round(amt_eur, 2),
                        "merchant": name or memo or "Brokerage Cash",
                        "description": memo or name,
                        "category": "Transfer",
                        "tx_type": "deposit" if amt >= 0 else "withdrawal",
                        "source": "ofx_statement",
                        "source_document_id": document_id,
                    },
                    conn=conn,
                )
                txs_ingested += 1

    # 2. Bank & Credit Card Statements (<STMTRS>, <CCSTMTRS>)
    for stmt_tag, default_type, default_bucket in (
        ("STMTRS", "checking", "cash"),
        ("CCSTMTRS", "credit_card", "debt"),
    ):
        for idx, blk in enumerate(_ofx_blocks(raw, stmt_tag)):
            ccy = (_ofx_tag_value(blk, "CURDEF") or "USD").upper()
            acct_tag = "BANKACCTFROM" if stmt_tag == "STMTRS" else "CCACCTFROM"
            acct_nodes = _ofx_blocks(blk, acct_tag)
            raw_acct_id = _ofx_tag_value(acct_nodes[0], "ACCTID") if acct_nodes else None
            if stmt_tag == "STMTRS":
                raw_ofx_acct_type = _ofx_tag_value(acct_nodes[0], "ACCTTYPE") if acct_nodes else None
                acct_type, tax_bucket = _map_ofx_bank_account_type(raw_ofx_acct_type)
            else:
                acct_type, tax_bucket = default_type, default_bucket
            suffix = _safe_ofx_suffix(raw_acct_id, idx + 1)
            allow_legacy_ofx_upgrade = False
            if default_account_id:
                acc_id = default_account_id
            else:
                candidate_id = f"ofx_{acct_type}_{suffix}"
                legacy_checking_id = f"ofx_checking_{suffix}"
                legacy_row = preexisting_accounts.get(legacy_checking_id)
                legacy_base_eligible = (
                    stmt_tag == "STMTRS"
                    and acct_type != "checking"
                    and candidate_id not in preexisting_accounts
                    and legacy_row is not None
                    and bool(legacy_row.get("active", True))
                    and str(legacy_row.get("institution_id") or "") in {"statement_imports", target_inst_id}
                )
                is_unupgraded_legacy = legacy_base_eligible and (
                    str(legacy_row.get("name") or "") == f"OFX Checking (...{suffix})"  # type: ignore[union-attr]
                )
                is_already_upgraded_legacy = legacy_base_eligible and (
                    str(legacy_row.get("account_type") or "") == acct_type  # type: ignore[union-attr]
                    and str(legacy_row.get("tax_bucket") or "") == tax_bucket  # type: ignore[union-attr]
                )
                can_reuse_legacy_checking = is_unupgraded_legacy or is_already_upgraded_legacy
                allow_legacy_ofx_upgrade = is_unupgraded_legacy
                acc_id = legacy_checking_id if can_reuse_legacy_checking else candidate_id

            bal_nodes = _ofx_blocks(blk, "LEDGERBAL")
            bal_amt = parse_number(_ofx_tag_value(bal_nodes[0], "BALAMT"), eu_locale=False) if bal_nodes else None
            bal_dt = normalize_date_str(_ofx_tag_value(bal_nodes[0], "DTASOF")) if bal_nodes else as_of_fallback

            type_label = acct_type.replace("_", " ").title()
            warn = _ensure_import_account(
                repo,
                acc_id,
                name=f"{name_prefix} {type_label} (...{suffix})",
                account_type=acct_type,
                tax_bucket=tax_bucket,
                currency=ccy,
                balance_local=bal_amt,
                balance_as_of=bal_dt,
                target_institution_id=target_inst_id,
                allow_legacy_ofx_upgrade=allow_legacy_ofx_upgrade,
                conn=conn,
            )
            if warn:
                warnings.append(warn)
            accounts_seen.append(acc_id)

            bank_fallback_seen: dict[tuple[str, str, str], int] = {}
            for trn in _ofx_blocks(blk, "STMTTRN"):
                dt_posted = normalize_date_str(_ofx_tag_value(trn, "DTPOSTED") or bal_dt)
                amt = parse_number(_ofx_tag_value(trn, "TRNAMT"), eu_locale=False)
                name = _ofx_tag_value(trn, "NAME") or ""
                memo = _ofx_tag_value(trn, "MEMO") or name
                fitid = _ofx_tag_value(trn, "FITID")
                if not fitid:
                    bank_sig = (dt_posted, f"{amt:.2f}", (memo or name).lower())
                    occ = bank_fallback_seen.get(bank_sig, 0) + 1
                    bank_fallback_seen[bank_sig] = occ
                    fitid = hashlib.sha256(f"ofx_bank:{acc_id}:{bank_sig}:{occ}".encode()).hexdigest()[:24]
                amt_usd, _ = repo.convert_to_usd(amt, ccy)
                amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd
                repo.upsert_transaction(
                    {
                        "account_id": acc_id,
                        "external_tx_id": f"ofx_{fitid}",
                        "booking_date": dt_posted,
                        "amount_local": round(amt, 2),
                        "currency": ccy,
                        "amount_usd": round(amt_usd, 2),
                        "amount_eur": round(amt_eur, 2),
                        "merchant": name or memo,
                        "description": memo or name,
                        "category": "Uncategorized",
                        "tx_type": "income" if amt > 0 else "spend",
                        "source": "ofx_statement",
                        "source_document_id": document_id,
                    },
                    conn=conn,
                )
                txs_ingested += 1

    if holdings_ingested == 0 and txs_ingested == 0:
        return None

    parser_name = "broker_csv_ofx" if inv_blocks else "bank_csv_ofx"
    summary: dict[str, Any] = {
        "record_type": "ofx_investment" if inv_blocks else "ofx_bank",
        "accounts": sorted(set(accounts_seen)),
        "holdings_ingested": holdings_ingested,
        "transactions_ingested": txs_ingested,
    }
    if warnings:
        summary["warnings"] = warnings
    return parser_name, summary


# ── Brokerage & Bank CSV/TSV Parser (T. Rowe Price, Vanguard, ClickTrade, Generic) ──


HOLDING_TICKER_HEADERS = {
    "ticker",
    "symbol",
    "stock / etf ticker symbol",
    "security symbol",
    "isin",
    "código",
    "codigo",
    "símbolo",
    "simbolo",
    "símbolo del instrumento",
    "instrument symbol",
}
HOLDING_QTY_HEADERS = {
    "quantity",
    "qty (quantity)",
    "shares",
    "units",
    "quantity of units",
    "position",
    "cantidad",
    "títulos",
    "titulos",
}
TX_DATE_HEADERS = {
    "date",
    "booking_date",
    "transaction date",
    "trade date",
    "posting date",
    "fecha",
    "fecha operación",
    "fecha operacion",
}
TX_AMT_HEADERS = {
    "amount",
    "amount_local",
    "net amount",
    "importe",
    "monto",
}


def _pick_delimiter(line: str) -> str:
    counts = {",": line.count(","), ";": line.count(";"), "\t": line.count("\t")}
    best = max(counts, key=counts.get)  # type: ignore[arg-type]
    return best if counts[best] > 0 else ","


def _normalize_header_name(raw: str) -> str:
    """Trim quotes/NBSP and collapse whitespace for resilient CSV/XLSX header matching."""
    return re.sub(r"\s+", " ", raw.strip().strip('"').strip()).lower()


def _is_saxo_positions_headers(headers_lower: set[str]) -> bool:
    """Return True when header set contains ClickTrade / Saxo-specific Positions co-signals.

    English-only generic pairs (such as `Current Price` + `Market Value (USD)` or
    `Instrument` + `Cost Price`) are intentionally excluded unless accompanied by a
    Saxo-specific signal (`L/S`, paired `Market value (<CCY>)` + `Original value (<CCY>)`,
    Spanish headers, or a `clicktrade`/`saxo` filename/folder hint).
    """
    return bool(
        ("instrumento" in headers_lower and "precio actual" in headers_lower)
        or ("precio de coste" in headers_lower and bool(headers_lower & {"símbolo", "simbolo", "isin"}))
        or (
            bool(headers_lower & {"símbolo del instrumento", "simbolo del instrumento"})
            and bool(headers_lower & {"cantidad", "precio actual", "valor de mercado"})
        )
        or (
            "l/s" in headers_lower
            and (
                bool(headers_lower & {"open price", "current price", "cost price"})
                or any(_CCY_QUALIFIED_MV_RE.match(h) for h in headers_lower)
            )
        )
        or any(_ES_CCY_QUALIFIED_MV_RE.match(h) for h in headers_lower)
        or (
            any(_CCY_QUALIFIED_MV_RE.match(h) for h in headers_lower)
            and any(_CCY_QUALIFIED_ORIG_VAL_RE.match(h) for h in headers_lower)
        )
    )


_SAXO_PATH_HINT_RE = re.compile(
    r"(?<![a-z])saxo(?:bank|trader(?:go|pro)?|investor|markets|group)?(?![a-z])",
    re.IGNORECASE,
)
_NON_POSITIONS_TX_HEADERS: frozenset[str] = frozenset(
    TX_DATE_HEADERS
    | {
        "value date",
        "booking date",
        "settlement date",
        "fecha de transacción",
        "fecha de transaccion",
        "fecha valor",
        "event",
        "evento",
        "transaction type",
        "tipo de transacción",
        "tipo de transaccion",
        "booked amount",
        "importe liquidado",
        "action",
        "activity",
    }
)
_HOLDINGS_PRICE_OR_VAL_HEADERS: frozenset[str] = frozenset(
    {
        "current price",
        "open price",
        "cost price",
        "price",
        "market price",
        "market_price",
        "last price",
        "precio",
        "precio actual",
        "precio de coste",
        "market value",
        "market_value",
        "valor de mercado",
    }
)


def _has_clicktrade_or_saxo_path_hint(filename: str, parent_name: str) -> bool:
    """Return True if filename or parent directory explicitly names ClickTrade or Saxo."""
    combined_l = f"{filename or ''} {parent_name or ''}".lower()
    if "clicktrade" in combined_l:
        return True
    return bool(_SAXO_PATH_HINT_RE.search(filename or "") or _SAXO_PATH_HINT_RE.search(parent_name or ""))


def _can_use_saxo_amount_as_qty(col_set: set[str], *, allow_path_hint: bool) -> bool:
    """Allow `'amount'` as Saxo share quantity only when non-tx holdings valuation headers are present."""
    if "amount" not in col_set or bool(col_set & _NON_POSITIONS_TX_HEADERS):
        return False
    if _is_saxo_positions_headers(col_set):
        return True
    if not allow_path_hint:
        return False
    return bool(col_set & _HOLDINGS_PRICE_OR_VAL_HEADERS) or any(
        _CCY_QUALIFIED_MV_RE.match(h) or _CCY_QUALIFIED_ORIG_VAL_RE.match(h) for h in col_set
    )


def resolve_clicktrade_institution_id(
    repo: LedgerRepository,
    path: Path,
    *,
    conn: sqlite3.Connection,
) -> str:
    """Resolve target institution preferring parent folder, then filename stem, then `'clicktrade'`.

    Explicit Saxo-branded or ambiguous Saxo+ClickTrade paths fall back cleanly to
    `'statement_imports'` rather than attaching to `'clicktrade'` if no unique Saxo match exists.
    """
    saw_explicit_saxo_hint = False
    saw_ambiguous_brand_hint = False
    for candidate in (path.parent.name, path.stem):
        if not candidate:
            continue
        has_saxo = bool(_SAXO_PATH_HINT_RE.search(candidate))
        has_ct = "clicktrade" in candidate.lower()
        if has_saxo and has_ct:
            saw_ambiguous_brand_hint = True
            continue
        matched = _resolve_import_institution_id(repo, conn=conn, hints=[candidate])
        if matched != "statement_imports":
            return matched
        if has_saxo:
            saw_explicit_saxo_hint = True
            saxo_match = _resolve_import_institution_id(repo, conn=conn, hints=["saxo"])
            if saxo_match != "statement_imports":
                return saxo_match
        if has_ct:
            ct_match = _resolve_import_institution_id(repo, conn=conn, hints=["clicktrade"])
            if ct_match != "statement_imports":
                return ct_match
    if saw_explicit_saxo_hint or saw_ambiguous_brand_hint:
        return "statement_imports"
    return _resolve_import_institution_id(repo, conn=conn, hints=["clicktrade"])


def _detect_csv_header_and_dialect(
    raw_text: str,
    *,
    allow_saxo_amount_qty: bool = False,
) -> tuple[str, str]:
    """Skip leading broker banner/preamble rows and detect `,`, `;`, or `\\t` delimiter."""
    lines = raw_text.splitlines()
    for idx, line in enumerate(lines[:15]):
        stripped = line.strip()
        if not stripped:
            continue
        delim = _pick_delimiter(stripped)
        cols = [_normalize_header_name(c) for c in next(csv.reader([stripped], delimiter=delim))]
        col_set = set(cols)
        has_saxo_amount_qty = _can_use_saxo_amount_as_qty(col_set, allow_path_hint=allow_saxo_amount_qty)
        has_holdings = bool(col_set & HOLDING_TICKER_HEADERS) and (bool(col_set & HOLDING_QTY_HEADERS) or has_saxo_amount_qty)
        has_txs = bool(col_set & TX_DATE_HEADERS) and bool(col_set & TX_AMT_HEADERS)
        if has_holdings or has_txs:
            return "\n".join(lines[idx:]), delim
    first_non_empty = next((ln for ln in lines if ln.strip()), "")
    return raw_text, _pick_delimiter(first_non_empty)


ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
BANNER_DATE_RE = re.compile(r"(\d{4}[/-]\d{1,2}[/-]\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})\b")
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
_NAMED_DMY_DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2})[-_\s]+([A-Za-z]{3,4})\.?[-_\s]+((?:19|20)\d{2})(?!\d)"
)
_ISO_DATE_IN_NAME_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})-(\d{2})-(\d{2})(?!\d)")
_ES_CCY_QUALIFIED_MV_RE = re.compile(r"^valor de mercado\s*\(([a-z]{3})\)$")
_CCY_QUALIFIED_MV_RE = re.compile(r"^(?:valor de mercado|market value)\s*\(([a-z]{3})\)$")
_CCY_QUALIFIED_ORIG_VAL_RE = re.compile(r"^(?:valor original|original value)\s*\(([a-z]{3})\)$")
_PLACEHOLDER_CELL_VALUES: frozenset[str] = frozenset({"", "-", "--", "–", "—", "n/a", "none"})
_KNOWN_ISO_CURRENCIES: frozenset[str] = frozenset(
    {"EUR", "USD", "GBP", "CHF", "JPY", "CAD", "AUD", "NZD", "SEK", "NOK", "DKK", "PLN", "HKD", "SGD", "MXN"}
)
_TRAILING_CCY_TAG_RE = re.compile(r"[\d/_\s-]([A-Za-z]{3})$")
_ROUNDED_EU_CCY_VAL_RE = re.compile(r"^(-?[1-9]\d{0,2}(?:\.\d{3})+)\s*(?:EUR|USD|GBP|CHF|€|\$|£)$", re.IGNORECASE)
_ISO_CCY_CODE_RE = re.compile(r"^[A-Z]{3}$")


def _parse_rounded_eu_ccy_value(raw: str) -> float | None:
    """Parse rounded EU-thousands currency strings like `'25.000 EUR'` -> `25000.0`."""
    m = _ROUNDED_EU_CCY_VAL_RE.match((raw or "").strip())
    if not m:
        return None
    try:
        val = float(m.group(1).replace(".", ""))
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _extract_clicktrade_currency_tag(raw_acct: str) -> str | None:
    m = _TRAILING_CCY_TAG_RE.search((raw_acct or "").strip())
    if m:
        code = m.group(1).upper()
        if code in _KNOWN_ISO_CURRENCIES:
            return code
    return None


def mask_clicktrade_account_id(raw_acct: str) -> str:
    """Mask a ClickTrade / Saxo account ID while preserving explicit trailing currency sub-account tags."""
    base = mask_account_identifier(raw_acct, prefix="clicktrade")
    if not base:
        return ""
    ccy_tag = _extract_clicktrade_currency_tag(raw_acct)
    if ccy_tag and not base.endswith(ccy_tag.lower()):
        return f"{base}_{ccy_tag.lower()}"
    return base


def extract_statement_date_from_filename(filename: str) -> str | None:
    """Extract the latest valid calendar date (`YYYY-MM-DD`) from ClickTrade/broker filenames."""
    iso_matches = _ISO_DATE_IN_NAME_RE.findall(filename)
    for yr_s, mo_s, dy_s in reversed(iso_matches):
        try:
            return date(int(yr_s), int(mo_s), int(dy_s)).isoformat()
        except ValueError:
            continue
    dmy_matches = _NAMED_DMY_DATE_RE.findall(filename)
    for dy_s, mon_s, yr_s in reversed(dmy_matches):
        mo = _MONTH_ABBR_TO_NUM.get(mon_s.lower())
        if mo is None:
            continue
        try:
            return date(int(yr_s), mo, int(dy_s)).isoformat()
        except ValueError:
            continue
    return None


def format_clicktrade_account_name(raw_acct: str, acc_id: str) -> str:
    """Build a readable, PII-safe masked display name for a ClickTrade account."""
    ccy_tag = _extract_clicktrade_currency_tag(raw_acct)
    ccy_part = f" {ccy_tag}" if ccy_tag else ""
    digits = re.findall(r"\d", raw_acct or "")
    if len(digits) >= 4:
        return f"ClickTrade{ccy_part} (...{''.join(digits[-4:])})"
    tail_digits = re.findall(r"\d", acc_id or "")
    if len(tail_digits) >= 4:
        return f"ClickTrade{ccy_part} (...{''.join(tail_digits[-4:])})"
    return f"ClickTrade{ccy_part} Brokerage" if ccy_part else "ClickTrade Brokerage"


_EXPLICIT_CATEGORY_HEADERS: frozenset[str] = frozenset(
    {"category", "asset_category", "investment category"}
)
_EXPLICIT_CATEGORY_SPANISH_GENERIC: frozenset[str] = frozenset(
    {
        "acción",
        "acciones",
        "accion",
        "bono",
        "bonos",
        "renta fija",
        "fondo",
        "fondos",
        "productos cotizados",
        "productos cotizados (etf, etc, etn)",
        "exchange traded products (etf, etc, etn)",
        "opción",
        "opciones",
        "opcion",
        "opción sobre acciones",
        "opcion sobre acciones",
        "efectivo",
        "divisa",
        "divisas",
        "valores",
        "título",
        "títulos",
        "titulo",
        "titulos",
        "share",
        "shares",
        "etc",
    }
)


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _classify_clicktrade_raw_asset_class(raw_cat: str | None) -> str:
    """Classify ClickTrade / Saxo instrument type before allocation-bucket inference."""
    raw_str = raw_cat or ""
    if _CONTROL_CHAR_RE.search(raw_str):
        return ""
    cleaned = re.sub(r"\s+", " ", raw_str).strip()
    if len(cleaned) > 80:
        return ""
    cleaned_l = cleaned.lower()
    if cleaned_l in {"uncategorized", "__auto__", "__custom__"}:
        return ""
    if cleaned_l in _PLACEHOLDER_CELL_VALUES:
        return "STK"
    if any(k in cleaned_l for k in ("opción", "opcion", "option")):
        return "OPT"
    if any(k in cleaned_l for k in ("etf", "etc", "etn", "fondo", "fund", "productos cotizados", "exchange traded")):
        return "ETF"
    if any(k in cleaned_l for k in ("bono", "bond", "renta fija", "fixed income")):
        return "BOND"
    if any(k in cleaned_l for k in ("efectivo", "cash", "divisa")):
        return "CASH"
    if any(k in cleaned_l for k in ("acción", "accion", "stock", "share", "equit", "valores", "título", "titulo")):
        return "STK"
    return cleaned


def _map_clicktrade_asset_category(
    raw_cat: str | None,
    *,
    ticker: str,
    name: str,
    currency: str,
    raw_cls: str | None = None,
) -> str:
    """Map ClickTrade / Saxo asset classes into canonical allocation categories."""
    mapped_cls = raw_cls if raw_cls is not None else _classify_clicktrade_raw_asset_class(raw_cat)
    return infer_asset_category(
        ticker,
        raw_asset_class=mapped_cls,
        description=name,
        currency=currency,
    )


def _parse_valid_tx_date(raw_dt: str, *, day_first: bool) -> str | None:
    """Parse a transaction date string, rejecting blank/summary footer rows."""
    cleaned = raw_dt.strip()
    if not cleaned or cleaned.lower() in {"total", "totals", "transactions total", "account total"}:
        return None
    dt = normalize_date_str(cleaned, day_first=day_first)
    return dt if ISO_DATE_RE.match(dt) else None


CALENDAR_DATE_RE = re.compile(
    r"^(?:19|20)\d{2}[-/](?:0?[1-9]|1[0-2])[-/](?:0?[1-9]|[12]\d|3[01])(?:[-_]\d{6})?$"
    r"|^(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?:[-_]\d{6})?$"
)
FILENAME_DATE_TOKEN_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}[-/](?:0?[1-9]|1[0-2])[-/](?:0?[1-9]|[12]\d|3[01])(?:[-_]\d{6})?(?!\d)"
    r"|(?<!\d)(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?:[-_]\d{6})?(?!\d)"
)
SCHWAB_MASKED_TAIL_RE = re.compile(r"(?:\.{3}|(?<![Xx])X{2,})(\d{3,4})(?=\D|$)", re.IGNORECASE)
CASH_LABELS: frozenset[str] = frozenset(
    {
        "cash",
        "cash & cash investments",
        "cash and cash investments",
        "cash & money market",
        "cash and money market",
    }
)


def _mask_digits_in_label(raw_label: str) -> str:
    """Mask any contiguous, hyphenated, or space-separated >4-digit identifier down to `...<last4>`."""
    def _repl(m: re.Match[str]) -> str:
        token = m.group(0)
        if CALENDAR_DATE_RE.match(token):
            return token
        digits = re.sub(r"\D", "", token)
        return f"...{digits[-4:]}" if len(digits) > 4 else token

    return re.sub(r"(?<!\d)\d+(?:[-\s]+\d+)+(?![A-Za-z0-9])|(?<!\d)\d{5,}(?!\d)", _repl, raw_label)


def _extract_schwab_tail_match(raw: str) -> tuple[str, int] | None:
    """Extract masked 3-4 digit tail and its start offset, ignoring 4-digit years (1900-2099)."""
    m_masked = SCHWAB_MASKED_TAIL_RE.search(raw)
    if m_masked:
        return m_masked.group(1), m_masked.start()
    m_sep = re.search(r"[_-](\d{3,4})\s*$", raw)
    if m_sep:
        digits = m_sep.group(1)
        if not (len(digits) == 4 and 1900 <= int(digits) <= 2099):
            return digits, m_sep.start()
    return None


def _build_schwab_account_id(label_prefix: str, tail: str) -> str:
    """Build collision-resistant masked Schwab account ID combining normalized label slug + tail."""
    masked = _mask_digits_in_label(label_prefix)
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", masked)
    slug = re.sub(r"[^a-z0-9]+", "_", spaced.lower()).strip("_")
    slug = re.sub(r"^(?:schwab|account|acct)(?:_|$)", "", slug).strip("_")
    slug = re.sub(r"(?:^|_)(?:account|acct|positions|transactions)$", "", slug).strip("_")
    if not slug:
        return f"schwab_{tail}"
    if len(slug) > 24:
        suffix = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:4]
        slug = f"{slug[:19].rstrip('_')}_{suffix}"
    return f"schwab_{slug}_{tail}"


def _normalize_schwab_csv_asset_class(asset_type: str | None) -> str | None:
    """Normalize Schwab CSV Asset Type strings into `infer_asset_category` `raw_asset_class` tokens."""
    t = (asset_type or "").strip()
    if not t or t in {"--", "-", "N/A", "n/a"}:
        return None
    upper = t.upper()
    if "FIXED INCOME" in upper or "FIXED_INCOME" in upper or "BOND" in upper:
        return "FIXED_INCOME"
    if "CASH" in upper or "MONEY MARKET" in upper:
        return "CASH"
    return t


def _map_schwab_csv_asset_category(
    asset_type: str | None,
    *,
    ticker: str | None = None,
    description: str | None = None,
    currency: str = "USD",
) -> str:
    """Map Schwab CSV Asset Type + ticker/description into a canonical asset category."""
    return infer_asset_category(
        ticker,
        raw_asset_class=_normalize_schwab_csv_asset_class(asset_type),
        description=description,
        currency=currency,
    )


def _resolve_csv_account_id(
    raw_acct: str,
    *,
    profile_name: str,
    default_account_id: str | None,
    banner_acct_id: str | None,
    fallback: str,
) -> str:
    """Resolve and mask account identifiers consistently across banner, filename, and Account column."""
    cleaned_acct = (raw_acct or "").strip()
    if cleaned_acct.lower() in _PLACEHOLDER_CELL_VALUES:
        cleaned_acct = ""
    if cleaned_acct:
        if profile_name == "schwab_csv":
            safe_acct = _mask_digits_in_label(cleaned_acct)
            tail_match = _extract_schwab_tail_match(safe_acct)
            if tail_match:
                tail, start_idx = tail_match
                return _build_schwab_account_id(safe_acct[:start_idx], tail)
        if profile_name == "clicktrade_csv":
            return mask_clicktrade_account_id(cleaned_acct) or default_account_id or banner_acct_id or fallback
        return (
            mask_account_identifier(cleaned_acct, prefix=profile_name.split("_")[0])
            or default_account_id
            or banner_acct_id
            or fallback
        )
    return default_account_id or banner_acct_id or fallback


def _resolve_row_account_meta(
    acc_id: str,
    raw_acct: str,
    *,
    profile_name: str,
    banner_acct_id: str | None,
    banner_acct_name: str | None,
    banner_acct_type: str,
    banner_tax_bucket: str,
) -> tuple[str | None, str, str]:
    """Return `(display_name, account_type, tax_bucket)` for an import account row."""
    if acc_id == banner_acct_id or (not raw_acct and banner_acct_id and banner_acct_id != "schwab_positions"):
        return banner_acct_name, banner_acct_type, banner_tax_bucket
    if profile_name == "schwab_csv" and raw_acct:
        safe_raw = _mask_digits_in_label(raw_acct.strip())
        acct_type, tax_bucket = _infer_schwab_account_type_from_label(safe_raw)
        disp = safe_raw if "schwab" in safe_raw.lower() else f"Schwab {safe_raw}"
        return disp, acct_type, tax_bucket
    if profile_name == "clicktrade_csv":
        return format_clicktrade_account_name(raw_acct, acc_id), "taxable", "taxable"
    return None, "taxable", "taxable"


def _extract_schwab_meta(raw_text: str, filename: str) -> dict[str, Any]:
    """Extract masked account metadata and as-of date from Schwab CSV banners or filenames."""
    meta: dict[str, Any] = {"is_schwab": "schwab" in filename.lower()}
    for line in raw_text.splitlines()[:5]:
        stripped = line.strip().rstrip(",").strip().strip('"').rstrip(",").strip()
        if not stripped:
            continue
        m_banner = re.match(
            r"^(Positions|Transactions)\s+for\s+(?:account\s+)?(.+)$",
            stripped,
            re.IGNORECASE,
        )
        if m_banner:
            meta["is_schwab"] = True
            remainder = re.sub(r"\s+", " ", m_banner.group(2).strip())
            m_as_of = re.split(r" as of ", remainder, maxsplit=1, flags=re.IGNORECASE)
            if len(m_as_of) == 2:
                raw_label = m_as_of[0].strip()
                m_dt = BANNER_DATE_RE.search(m_as_of[1].strip())
                if m_dt:
                    meta["as_of_date"] = normalize_date_str(m_dt.group(1), day_first=False)
            else:
                m_from = re.split(
                    r" from \d{1,4}[/-]\d{1,2}[/-]\d{1,4} to ",
                    remainder,
                    maxsplit=1,
                    flags=re.IGNORECASE,
                )
                raw_label = m_from[0].strip()
                if len(m_from) == 2:
                    m_end_dt = BANNER_DATE_RE.search(m_from[1].strip())
                    if m_end_dt:
                        meta["as_of_date"] = normalize_date_str(m_end_dt.group(1), day_first=False)

            safe_label = _mask_digits_in_label(raw_label)
            acct_type, tax_bucket = _infer_schwab_account_type_from_label(safe_label)
            meta["account_type"] = acct_type
            meta["tax_bucket"] = tax_bucket
            tail_match = _extract_schwab_tail_match(safe_label)
            if tail_match:
                tail, start_idx = tail_match
                meta["account_id"] = _build_schwab_account_id(safe_label[:start_idx], tail)
                meta["account_name"] = safe_label if "schwab" in safe_label.lower() else f"Schwab {safe_label}"
            elif "all-accounts" not in safe_label.lower():
                meta["account_id"] = mask_account_identifier(safe_label, prefix="schwab") or "schwab_positions"
                meta["account_name"] = safe_label if "schwab" in safe_label.lower() else f"Schwab {safe_label}"
            else:
                meta["account_id"] = "schwab_positions"
                meta["account_name"] = "Schwab Positions"
            break

    if "account_id" not in meta:
        m_fn_tail = SCHWAB_MASKED_TAIL_RE.search(filename)
        if m_fn_tail:
            tail = m_fn_tail.group(1)
            raw_prefix = FILENAME_DATE_TOKEN_RE.sub("", filename[: m_fn_tail.start()]).strip(" _-.")
            meta["account_id"] = _build_schwab_account_id(raw_prefix, tail)
            meta["account_name"] = f"Schwab Account (...{tail})"
            acct_type, tax_bucket = _infer_schwab_account_type_from_label(filename)
            meta["account_type"] = acct_type
            meta["tax_bucket"] = tax_bucket

    return meta


def _map_broker_csv_action(action_raw: str, amount: float, *, has_symbol: bool = False) -> tuple[str, str]:
    """Map brokerage transaction CSV Action strings into accurate tx_type and category."""
    act = (action_raw or "").strip().lower()
    if any(k in act for k in ("buy", "reinvest shares", "reinvested shares")):
        return "buy", "Investment"
    if "sell" in act or "cash in lieu" in act:
        return "sell", "Investment"
    if re.search(r"\bdiv(?:idend)?\b", act) or "cap gain" in act:
        return "dividend", "Dividends"
    if "interest" in act:
        return "interest", "Interest"
    if "tax" in act:
        return "tax", "Taxes"
    if "fee" in act or "commission" in act or re.search(r"\badr\b", act):
        return "fee", "Investment"
    if any(
        k in act
        for k in (
            "visa",
            "debit",
            "bill pay",
            "check paid",
            "atm",
            "pos ",
            "card purchase",
        )
    ) or act == "check":
        return ("spend" if amount < 0 else "income"), "Uncategorized"
    if "purchase" in act and has_symbol:
        return "buy", "Investment"
    if any(
        k in act
        for k in (
            "journal",
            "moneylink",
            "transfer",
            "wire",
            "ach",
            "deposit",
            "withdrawal",
            "contribution",
            "distribution",
            "funds received",
        )
    ):
        return ("deposit" if amount >= 0 else "withdrawal"), "Transfer"
    if any(k in act for k in ("split", "reorg", "spin")):
        return ("buy" if amount <= 0 else "sell"), "Investment"
    return ("spend" if amount < 0 else "deposit"), "Uncategorized"


def _detect_broker_profile(
    headers_lower: set[str],
    filename: str,
    *,
    is_schwab_banner: bool = False,
    parent_name: str = "",
) -> str:
    fn = filename.lower()
    if is_schwab_banner or "qty (quantity)" in headers_lower or "mkt val (market value)" in headers_lower or "schwab" in fn:
        return "schwab_csv"
    if "investment name" in headers_lower and "share price" in headers_lower:
        return "vanguard_csv"
    if is_troweprice_tx_headers(headers_lower) or is_troweprice_holdings_headers(headers_lower, filename):
        return "t_rowe_price_csv"
    if (
        "cantidad" in headers_lower
        or "valor de mercado" in headers_lower
        or _is_saxo_positions_headers(headers_lower)
        or _has_clicktrade_or_saxo_path_hint(filename, parent_name)
    ):
        return "clicktrade_csv"
    return "broker_csv_ofx"


def _first_header(headers: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for c in candidates:
        if c in headers:
            return headers[c]
    return None


def _match_currency_qualified_header(
    headers: dict[str, str],
    pattern: re.Pattern[str],
) -> tuple[str | None, str | None]:
    for key, original in headers.items():
        m = pattern.match(key)
        if m:
            return original, m.group(1).upper()
    return None, None


def parse_broker_or_bank_csv(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    default_account_id: str | None,
    fx_usd_per_eur: float,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse brokerage holdings or bank/card transaction CSV/TSV exports inside an atomic transaction."""
    raw_text = read_bounded_text(path)
    if raw_text is None:
        return None
    schwab_meta = _extract_schwab_meta(raw_text, path.name)
    has_ct_saxo_hint = _has_clicktrade_or_saxo_path_hint(path.name, path.parent.name)
    trimmed, delim = _detect_csv_header_and_dialect(raw_text, allow_saxo_amount_qty=has_ct_saxo_hint)
    reader = csv.DictReader(io.StringIO(trimmed), delimiter=delim)
    if not reader.fieldnames:
        return None
    headers = {_normalize_header_name(h): h for h in reader.fieldnames if h and h.strip()}
    headers_lower = set(headers.keys())
    is_saxo_dot_decimal_csv = delim == "," and (
        any(_CCY_QUALIFIED_MV_RE.match(h) or _CCY_QUALIFIED_ORIG_VAL_RE.match(h) for h in headers_lower)
        or "precio actual" in headers_lower
        or "precio de coste" in headers_lower
        or ("open price" in headers_lower and "current price" in headers_lower)
    )
    eu_locale = delim == ";" or (
        bool(headers_lower & {"fecha", "fecha operación", "fecha operacion", "importe", "cantidad", "valor de mercado"})
        and not is_saxo_dot_decimal_csv
    )

    # Detect brokerage transaction history CSVs BEFORE holdings so exports containing Date+Action+Symbol+Quantity
    # are never misread as position snapshots.
    date_col = _first_header(
        headers,
        ("date", "booking_date", "transaction date", "trade date", "posting date", "fecha", "fecha operación", "fecha operacion"),
    )
    amt_col = _first_header(headers, ("amount", "amount_local", "net amount", "net dollar amount", "importe", "monto"))
    action_col = _first_header(headers, ("action", "activity", "transaction type"))
    symbol_col = _first_header(headers, ("symbol", "ticker", "account ticker", "security symbol"))
    is_schwab_file = bool(
        schwab_meta.get("is_schwab")
        or "qty (quantity)" in headers_lower
        or "mkt val (market value)" in headers_lower
        or "fees & comm" in headers_lower
    )
    is_brokerage_tx_csv = bool(
        date_col
        and amt_col
        and action_col
        and (symbol_col is not None or "fees & comm" in headers_lower)
    )

    # Case 1: Brokerage Holdings CSV (T. Rowe Price, Vanguard, ClickTrade, Schwab, Generic)
    ticker_col = _first_header(
        headers,
        (
            "ticker",
            "symbol",
            "account ticker",
            "stock / etf ticker symbol",
            "security symbol",
            "símbolo",
            "simbolo",
            "símbolo del instrumento",
            "instrument symbol",
            "isin",
        ),
    )
    isin_col = _first_header(headers, ("isin", "instrument isin"))
    qty_col = _first_header(
        headers,
        (
            "quantity",
            "qty (quantity)",
            "shares",
            "units",
            "quantity of units",
            "position",
            "cantidad",
            "títulos",
            "titulos",
        ),
    )
    if not qty_col and date_col is None and _can_use_saxo_amount_as_qty(headers_lower, allow_path_hint=has_ct_saxo_hint):
        qty_col = _first_header(headers, ("amount",))
    if not is_brokerage_tx_csv and ticker_col and qty_col:
        name_col = _first_header(
            headers,
            (
                "name",
                "investment name",
                "fund name",
                "description",
                "instrumento",
                "instrument",
                "descripción del instrumento",
                "descripcion del instrumento",
                "security",
                "nombre",
            ),
        )
        price_col = _first_header(
            headers,
            (
                "precio actual",
                "current price",
                "último precio",
                "ultimo precio",
                "price",
                "market_price",
                "market price",
                "share price",
                "last price",
                "precio",
            ),
        )
        val_col, val_col_ccy = _match_currency_qualified_header(headers, _CCY_QUALIFIED_MV_RE)
        if not val_col:
            val_col = _first_header(
                headers,
                (
                    "market_value",
                    "market value",
                    "mkt val (market value)",
                    "total value",
                    "current value",
                    "balance",
                    "value",
                    "valor de mercado",
                ),
            )
            val_col_ccy = None
        cat_col = _first_header(
            headers,
            (
                "category",
                "asset_category",
                "investment category",
                "tipo de activo",
                "asset type",
                "asset class",
                "clase de activo",
            ),
        )
        secondary_cat_col = _first_header(headers, ("asset class", "clase de activo"))
        if secondary_cat_col == cat_col:
            secondary_cat_col = None
        is_explicit_cat_col = bool(
            cat_col and _normalize_header_name(cat_col) in _EXPLICIT_CATEGORY_HEADERS
        )
        ccy_col = _first_header(headers, ("currency", "divisa", "moneda"))
        acct_col = _first_header(headers, ("account", "account_id", "account number", "cuenta", "id de cuenta"))
        cost_total_col, cost_total_ccy = _match_currency_qualified_header(headers, _CCY_QUALIFIED_ORIG_VAL_RE)
        if not cost_total_col:
            cost_total_col = _first_header(
                headers,
                ("cost_basis", "total_cost_basis", "cost basis", "coste total", "valor original"),
            )
            cost_total_ccy = None
        cost_unit_col = _first_header(
            headers,
            (
                "precio de coste",
                "cost price",
                "cost base",
                "avg_cost",
                "unit_cost",
                "average cost",
                "cost/share",
                "precio medio",
                "precio de apertura",
                "open price",
            ),
        )

        profile_name = _detect_broker_profile(
            headers_lower,
            path.name,
            is_schwab_banner=bool(schwab_meta.get("is_schwab")),
            parent_name=path.parent.name,
        )
        default_ccy = val_col_ccy or ("EUR" if (profile_name == "clicktrade_csv" or eu_locale) else "USD")
        if profile_name == "schwab_csv":
            as_of = str(schwab_meta.get("as_of_date") or utc_now_iso()[:10])
        elif profile_name == "clicktrade_csv":
            as_of = extract_statement_date_from_filename(path.name) or utc_now_iso()[:10]
        else:
            as_of = utc_now_iso()[:10]
        is_schwab_profile = profile_name == "schwab_csv"
        if profile_name == "clicktrade_csv":
            target_inst_id = resolve_clicktrade_institution_id(repo, path, conn=conn)
        else:
            csv_inst_hints: list[str] = []
            if is_schwab_profile:
                csv_inst_hints = ["schwab"]
            elif profile_name == "vanguard_csv":
                csv_inst_hints = ["vanguard"]
            elif profile_name == "t_rowe_price_csv":
                csv_inst_hints = ["troweprice", "t_rowe_price", "t rowe price"]
            target_inst_id = (
                _resolve_import_institution_id(repo, conn=conn, hints=csv_inst_hints)
                if csv_inst_hints
                else "statement_imports"
            )
            if target_inst_id == "statement_imports" and path.parent.name:
                target_inst_id = _resolve_import_institution_id(repo, conn=conn, hints=[path.parent.name])
        banner_acct_id = schwab_meta.get("account_id") if is_schwab_profile else None
        banner_acct_name = schwab_meta.get("account_name") if is_schwab_profile else None
        banner_acct_type = str(schwab_meta.get("account_type") or "taxable") if is_schwab_profile else "taxable"
        banner_tax_bucket = str(schwab_meta.get("tax_bucket") or "taxable") if is_schwab_profile else "taxable"

        # Aggregate rows sharing (account_id, normalized_ticker) so tax-lot CSVs do not overwrite earlier rows!
        is_tp_holdings = profile_name == "t_rowe_price_csv"
        tp_acct_type_col = _first_header(headers, ("account type",)) if is_tp_holdings else None
        tp_owners_col = _first_header(headers, ("owners", "owner")) if is_tp_holdings else None
        tp_state = (
            TrowePriceImportState(
                load_institution_config(repo, target_inst_id, conn=conn),
                has_account_type_col=tp_acct_type_col is not None,
            )
            if is_tp_holdings
            else None
        )
        tp_meta_by_id: dict[str, tuple[str | None, str, str]] = {}
        aggregated: dict[tuple[str, str], dict[str, Any]] = {}
        cash_by_account: dict[str, float] = {}
        cash_ccy_by_account: dict[str, str] = {}
        raw_acct_by_id: dict[str, str] = {}
        seen_cash_accounts: set[str] = set()
        for row in reader:
            raw_tp_type = (row.get(tp_acct_type_col) or "").strip() if tp_acct_type_col else ""
            if tp_state is not None and not tp_state.include_row(raw_tp_type):
                continue
            qty = parse_number(row.get(qty_col), eu_locale=eu_locale)
            raw_cat = (row.get(cat_col) or "").strip() if cat_col else ""
            if raw_cat.lower() in _PLACEHOLDER_CELL_VALUES:
                raw_cat = ""
            from_explicit_cat_col = bool(raw_cat and is_explicit_cat_col)
            if not raw_cat and secondary_cat_col:
                cand_cat = (row.get(secondary_cat_col) or "").strip()
                if cand_cat.lower() not in _PLACEHOLDER_CELL_VALUES:
                    raw_cat = cand_cat
            raw_cat_l = raw_cat.lower()

            raw_ticker = (row.get(ticker_col) or "").strip()
            if raw_ticker.lower() in _PLACEHOLDER_CELL_VALUES:
                raw_ticker = ""
            if not raw_ticker and isin_col and abs(qty) >= 1e-9:
                cand_isin = (row.get(isin_col) or "").strip()
                if cand_isin.lower() not in _PLACEHOLDER_CELL_VALUES:
                    raw_ticker = cand_isin
            is_cash_cat_zero_qty = raw_cat_l in CASH_LABELS and abs(qty) < 1e-9
            if not raw_ticker and not is_cash_cat_zero_qty:
                continue
            raw_ticker_l = raw_ticker.lower()

            if tp_state is not None and tp_acct_type_col:
                # PII-free: key by Account Type; Owners is only digested in memory for collision warnings.
                acc_id, tp_name, tp_type, tp_bucket = resolve_troweprice_account_meta(
                    raw_tp_type, default_account_id=default_account_id
                )
                tp_meta_by_id[acc_id] = (tp_name, tp_type, tp_bucket)
                tp_state.note_account(
                    acc_id, raw_tp_type, (row.get(tp_owners_col) or "") if tp_owners_col else None
                )
                raw_acct = ""
            else:
                raw_acct = (row.get(acct_col) or "").strip() if acct_col else ""
                acc_id = _resolve_csv_account_id(
                    raw_acct,
                    profile_name=profile_name,
                    default_account_id=default_account_id,
                    banner_acct_id=banner_acct_id,
                    fallback="imported_holdings",
                )
                if raw_acct and acc_id not in raw_acct_by_id:
                    raw_acct_by_id[acc_id] = raw_acct

            raw_ccy_cell = ((row.get(ccy_col) or "").strip().upper() if ccy_col else "")
            ccy = raw_ccy_cell if _ISO_CCY_CODE_RE.match(raw_ccy_cell) else default_ccy

            if raw_ticker_l in {"total", "totals", "totales", "total general", "subtotal", "positions total", "account total"}:
                continue
            is_cash_ticker = raw_ticker_l in CASH_LABELS
            if is_cash_ticker or is_cash_cat_zero_qty:
                raw_val_str = (row.get(val_col) or "").strip() if val_col else ""
                if raw_val_str and raw_val_str.lower() not in _PLACEHOLDER_CELL_VALUES:
                    cash_val = parse_number(raw_val_str, eu_locale=eu_locale)
                    cash_by_account[acc_id] = cash_by_account.get(acc_id, 0.0) + cash_val
                    cash_ccy_by_account[acc_id] = val_col_ccy or ccy
                    seen_cash_accounts.add(acc_id)
                elif is_cash_ticker and abs(qty) >= 1e-9:
                    cash_price = parse_number(row.get(price_col), eu_locale=eu_locale) if price_col else 1.0
                    cash_val = qty * (cash_price if cash_price > 0 else 1.0)
                    cash_by_account[acc_id] = cash_by_account.get(acc_id, 0.0) + cash_val
                    cash_ccy_by_account[acc_id] = ccy
                    seen_cash_accounts.add(acc_id)
                continue
            if abs(qty) < 1e-9:
                continue

            holding_name = ((row.get(name_col) or "").strip() if name_col else "") or raw_ticker
            norm_ticker = normalize_ticker_for_yahoo(raw_ticker)
            ct_raw_cls = _classify_clicktrade_raw_asset_class(raw_cat) if profile_name == "clicktrade_csv" else ""
            if profile_name == "schwab_csv":
                holding_raw_cls = _normalize_schwab_csv_asset_class(raw_cat)
                holding_src_cat = None
                mapped_cat = _map_schwab_csv_asset_category(
                    raw_cat,
                    ticker=raw_ticker,
                    description=holding_name,
                    currency=ccy,
                )
            elif profile_name == "clicktrade_csv":
                explicit_src = extract_explicit_source_category(raw_cat) if from_explicit_cat_col else None
                if (
                    explicit_src is not None
                    and explicit_src.casefold() not in _EXPLICIT_CATEGORY_SPANISH_GENERIC
                ):
                    holding_src_cat = explicit_src
                    holding_raw_cls = None
                    ct_raw_cls = ""
                    mapped_cat = infer_asset_category(
                        raw_ticker,
                        raw_asset_class=None,
                        description=holding_name,
                        currency=ccy,
                        existing_category=raw_cat,
                    )
                else:
                    if from_explicit_cat_col and explicit_src is None:
                        generic_cls = extract_generic_raw_asset_class(raw_cat)
                        ct_raw_cls = (
                            _classify_clicktrade_raw_asset_class(generic_cls)
                            if generic_cls is not None
                            else ""
                        )
                    holding_raw_cls = ct_raw_cls or None
                    holding_src_cat = None
                    mapped_cat = _map_clicktrade_asset_category(
                        raw_cat,
                        ticker=raw_ticker,
                        name=holding_name,
                        currency=ccy,
                        raw_cls=ct_raw_cls,
                    )
            else:
                holding_src_cat = extract_explicit_source_category(raw_cat)
                holding_raw_cls = extract_generic_raw_asset_class(raw_cat)
                mapped_cat = infer_asset_category(
                    raw_ticker,
                    raw_asset_class=holding_raw_cls,
                    description=holding_name,
                    currency=ccy,
                    existing_category=raw_cat or None,
                )

            price = parse_number(row.get(price_col), eu_locale=eu_locale) if price_col else 0.0
            raw_val_cell = (row.get(val_col) or "").strip() if val_col else ""
            has_val_cell = bool(raw_val_cell) and raw_val_cell.lower() not in _PLACEHOLDER_CELL_VALUES
            rounded_eu_val = (
                _parse_rounded_eu_ccy_value(raw_val_cell)
                if (has_val_cell and (profile_name == "clicktrade_csv" or eu_locale))
                else None
            )
            raw_mv_val = (
                rounded_eu_val
                if rounded_eu_val is not None
                else (parse_number(raw_val_cell, eu_locale=eu_locale) if has_val_cell else 0.0)
            )
            # Gate contract/par-scaled valuation strictly on raw instrument class (`OPT`/`BOND`),
            # NOT on inferred allocation bucket (`US Fixed Income`), so Bond ETFs stay equity-quoted in their native currency.
            is_contract_scaled_ct = profile_name == "clicktrade_csv" and (
                ct_raw_cls in {"OPT", "BOND"} or mapped_cat == "Options"
            )
            used_account_ccy_fallback = False
            if val_col and val_col_ccy and val_col_ccy != ccy:
                # Account-currency market value column (e.g. "Valor de mercado (EUR)") differs from instrument currency;
                # prefer `qty * current_price` for equities so Yahoo quotes stay currency-aligned, while preserving
                # contract-scaled account-currency valuations for Options/Fixed Income or missing prices.
                if price > 0 and not is_contract_scaled_ct:
                    mv_local = qty * price
                elif has_val_cell:
                    mv_local = raw_mv_val
                    ccy = val_col_ccy
                    used_account_ccy_fallback = True
                else:
                    mv_local = 0.0
            elif (
                profile_name == "clicktrade_csv"
                and val_col_ccy is None
                and not is_contract_scaled_ct
                and price > 0
                and (delim == "," or rounded_eu_val is not None)
            ):
                # Guard against ClickTrader CSVs (comma or re-saved semicolon) omitting "Valor de mercado (<CCY>)"
                # while keeping rounded EU-thousands "Valor de Mercado" ("25.000 EUR").
                mv_local = qty * price
            elif val_col and has_val_cell:
                mv_local = raw_mv_val
            else:
                mv_local = qty * price
            if qty != 0 and (
                price == 0.0
                or used_account_ccy_fallback
                or (is_contract_scaled_ct and val_col and has_val_cell)
            ):
                # Keep `market_price_local` consistent with `mv_local / qty` so carry-forward
                # (`quantity * market_price_local`) never explodes by 100x on Options/Bonds or FX fallbacks.
                price = mv_local / qty

            cost_unit_val = parse_number(row.get(cost_unit_col), eu_locale=eu_locale) if cost_unit_col else 0.0
            if (
                profile_name == "clicktrade_csv"
                and cost_unit_col
                and abs(cost_unit_val) > 1e-9
                and not used_account_ccy_fallback
                and not is_contract_scaled_ct
            ):
                cost_basis_local = cost_unit_val * qty
            elif cost_total_col and (not cost_total_ccy or cost_total_ccy == ccy):
                cost_basis_local = parse_number(row.get(cost_total_col), eu_locale=eu_locale)
            elif cost_unit_col and not used_account_ccy_fallback and not is_contract_scaled_ct:
                cost_basis_local = cost_unit_val * qty
            else:
                cost_basis_local = 0.0
            key = (acc_id, norm_ticker)
            if key not in aggregated:
                aggregated[key] = {
                    "account_id": acc_id,
                    "as_of_date": as_of,
                    "ticker": raw_ticker,
                    "normalized_ticker": norm_ticker,
                    "name": holding_name,
                    "asset_category": mapped_cat,
                    "raw_asset_class": holding_raw_cls,
                    "source_category": holding_src_cat,
                    "currency": ccy,
                    "quantity": 0.0,
                    "cost_basis_local": 0.0,
                    "market_price_local": price,
                    "market_value_local": 0.0,
                }
            else:
                if aggregated[key]["asset_category"] == "Uncategorized" and mapped_cat != "Uncategorized":
                    aggregated[key]["asset_category"] = mapped_cat
                if not aggregated[key].get("raw_asset_class") and holding_raw_cls:
                    aggregated[key]["raw_asset_class"] = holding_raw_cls
                if not aggregated[key].get("source_category") and holding_src_cat:
                    aggregated[key]["source_category"] = holding_src_cat
            aggregated[key]["quantity"] += qty
            aggregated[key]["cost_basis_local"] += cost_basis_local
            aggregated[key]["market_value_local"] += mv_local
            if price > 0:
                aggregated[key]["market_price_local"] = price

        ensured_accounts: set[str] = set()
        warnings: list[str] = []
        for h in aggregated.values():
            acc_id = h["account_id"]
            if acc_id not in ensured_accounts:
                if profile_name == "t_rowe_price_csv" and acc_id in tp_meta_by_id:
                    acct_name, acct_type, tax_bucket = tp_meta_by_id[acc_id]
                else:
                    acct_name, acct_type, tax_bucket = _resolve_row_account_meta(
                        acc_id,
                        raw_acct_by_id.get(acc_id, ""),
                        profile_name=profile_name,
                        banner_acct_id=banner_acct_id,
                        banner_acct_name=banner_acct_name,
                        banner_acct_type=banner_acct_type,
                        banner_tax_bucket=banner_tax_bucket,
                    )
                acct_ccy = (
                    (_extract_clicktrade_currency_tag(raw_acct_by_id.get(acc_id, "")) or val_col_ccy or h["currency"])
                    if profile_name == "clicktrade_csv"
                    else h["currency"]
                )
                warn = _ensure_import_account(
                    repo,
                    acc_id,
                    name=acct_name,
                    account_type=acct_type,
                    tax_bucket=tax_bucket,
                    currency=acct_ccy,
                    balance_local=round(cash_by_account[acc_id], 2) if acc_id in seen_cash_accounts else None,
                    balance_as_of=as_of if acc_id in seen_cash_accounts else None,
                    preserve_existing_currency=not bool(ccy_col or val_col_ccy),
                    target_institution_id=target_inst_id,
                    conn=conn,
                )
                if warn:
                    warnings.append(warn)
                ensured_accounts.add(acc_id)
            mv_local = float(h["market_value_local"])
            mv_usd, _ = repo.convert_to_usd(mv_local, h["currency"])
            mv_eur = mv_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else mv_usd
            repo.upsert_holding(
                {
                    **h,
                    "cost_basis_local": round(float(h["cost_basis_local"]), 2),
                    "market_price_local": round(float(h["market_price_local"]), 6),
                    "market_value_local": round(mv_local, 2),
                    "market_value_usd": round(mv_usd, 2),
                    "market_value_eur": round(mv_eur, 2),
                    "source": "csv_statement",
                    "source_document_id": document_id,
                },
                conn=conn,
            )

        for acc_id in seen_cash_accounts - ensured_accounts:
            if profile_name == "t_rowe_price_csv" and acc_id in tp_meta_by_id:
                acct_name, acct_type, tax_bucket = tp_meta_by_id[acc_id]
            else:
                acct_name, acct_type, tax_bucket = _resolve_row_account_meta(
                    acc_id,
                    raw_acct_by_id.get(acc_id, ""),
                    profile_name=profile_name,
                    banner_acct_id=banner_acct_id,
                    banner_acct_name=banner_acct_name,
                    banner_acct_type=banner_acct_type,
                    banner_tax_bucket=banner_tax_bucket,
                )
            warn = _ensure_import_account(
                repo,
                acc_id,
                name=acct_name,
                account_type=acct_type,
                tax_bucket=tax_bucket,
                currency=cash_ccy_by_account.get(acc_id, default_ccy),
                balance_local=round(cash_by_account[acc_id], 2),
                balance_as_of=as_of,
                preserve_existing_currency=not bool(ccy_col or val_col_ccy),
                target_institution_id=target_inst_id,
                conn=conn,
            )
            if warn:
                warnings.append(warn)

        if tp_state is not None:
            warnings.extend(tp_state.warnings())
        if aggregated or seen_cash_accounts or (tp_state is not None and tp_state.skipped_filtered_rows > 0):
            summary: dict[str, Any] = {
                "record_type": "holdings",
                "profile": profile_name,
                "accounts": sorted(ensured_accounts | seen_cash_accounts),
                "holdings_ingested": len(aggregated),
                "cash_accounts_updated": len(seen_cash_accounts),
            }
            if tp_state is not None and tp_state.skipped_filtered_rows > 0:
                summary["skipped_filtered_rows"] = tp_state.skipped_filtered_rows
            if tp_state is not None and tp_state.requires_review:
                summary["requires_review"] = True
            if warnings:
                summary["warnings"] = warnings
            return profile_name, summary

    # Case 1.5: Brokerage Transaction History CSV (Schwab, T. Rowe Price, Generic)
    if is_brokerage_tx_csv:
        desc_col = _first_header(headers, ("description", "transaction details", "memo", "concepto"))
        ccy_col = _first_header(headers, ("currency", "divisa", "moneda"))
        acct_col = _first_header(headers, ("account", "account_id", "account number", "cuenta"))
        acct_type_col = _first_header(headers, ("account type",))
        default_ccy = "EUR" if eu_locale else "USD"
        is_troweprice_tx = is_troweprice_tx_headers(headers_lower) or (
            not is_schwab_file and ("trowe" in path.name.lower() or "t_rowe" in path.name.lower())
        )
        if is_schwab_file:
            profile_name = "schwab_csv"
            target_inst_id = _resolve_import_institution_id(repo, conn=conn, hints=["schwab"])
        elif is_troweprice_tx:
            profile_name = "t_rowe_price_csv"
            target_inst_id = _resolve_import_institution_id(
                repo, conn=conn, hints=["troweprice", "t_rowe_price", "t rowe price"]
            )
            if target_inst_id == "statement_imports" and path.parent.name:
                target_inst_id = _resolve_import_institution_id(repo, conn=conn, hints=[path.parent.name])
        else:
            profile_name = "broker_csv_ofx"
            target_inst_id = "statement_imports"
        is_schwab_profile = profile_name == "schwab_csv"
        is_troweprice_profile = profile_name == "t_rowe_price_csv"
        tx_owners_col = _first_header(headers, ("owners", "owner")) if is_troweprice_profile else None
        tx_tp_state = (
            TrowePriceImportState(
                load_institution_config(repo, target_inst_id, conn=conn),
                has_account_type_col=acct_type_col is not None,
            )
            if is_troweprice_profile
            else None
        )
        banner_acct_id = schwab_meta.get("account_id") if is_schwab_profile else None
        banner_acct_name = schwab_meta.get("account_name") if is_schwab_profile else None
        banner_acct_type = str(schwab_meta.get("account_type") or "taxable") if is_schwab_profile else "taxable"
        banner_tax_bucket = str(schwab_meta.get("tax_bucket") or "taxable") if is_schwab_profile else "taxable"

        broker_day_seen: dict[tuple[str, str, str, str, str], int] = {}
        tx_ensured_accounts: set[str] = set()
        tx_acct_type_by_id: dict[str, str] = {}
        tx_warnings: list[str] = []
        count = 0
        for row in reader:
            raw_tp_type = (row.get(acct_type_col) or "").strip() if (is_troweprice_profile and acct_type_col) else ""
            if tx_tp_state is not None and not tx_tp_state.include_row(raw_tp_type):
                continue
            dt = _parse_valid_tx_date(row.get(date_col) or "", day_first=eu_locale)
            if dt is None:
                continue
            amt = parse_number(row.get(amt_col), eu_locale=eu_locale)
            action_raw = (row.get(action_col) or "").strip()
            sym = (row.get(symbol_col) or "").strip() if symbol_col else ""
            desc = (row.get(desc_col) or "").strip() if desc_col else ""
            raw_ccy_cell = ((row.get(ccy_col) or "").strip().upper() if ccy_col else "")
            ccy = raw_ccy_cell if _ISO_CCY_CODE_RE.match(raw_ccy_cell) else default_ccy

            use_tp_type_key = tx_tp_state is not None and acct_type_col is not None
            if use_tp_type_key and tx_tp_state is not None:
                # PII-free: key by Account Type; Owners is only digested in memory for collision warnings.
                acc_id, acct_name, acct_type, tax_bucket = resolve_troweprice_account_meta(
                    raw_tp_type, default_account_id=default_account_id
                )
                tx_tp_state.note_account(
                    acc_id, raw_tp_type, (row.get(tx_owners_col) or "") if tx_owners_col else None
                )
                raw_acct = ""
            else:
                raw_acct = (row.get(acct_col) or "").strip() if acct_col else ""
                acc_id = _resolve_csv_account_id(
                    raw_acct,
                    profile_name=profile_name,
                    default_account_id=default_account_id,
                    banner_acct_id=banner_acct_id,
                    fallback="imported_broker_tx",
                )

            if acc_id not in tx_ensured_accounts:
                if not use_tp_type_key:
                    acct_name, acct_type, tax_bucket = _resolve_row_account_meta(
                        acc_id,
                        raw_acct,
                        profile_name=profile_name,
                        banner_acct_id=banner_acct_id,
                        banner_acct_name=banner_acct_name,
                        banner_acct_type=banner_acct_type,
                        banner_tax_bucket=banner_tax_bucket,
                    )
                warn = _ensure_import_account(
                    repo,
                    acc_id,
                    name=acct_name,
                    account_type=acct_type,
                    tax_bucket=tax_bucket,
                    currency=ccy,
                    balance_local=None,
                    preserve_existing_currency=not bool(ccy_col),
                    target_institution_id=target_inst_id,
                    conn=conn,
                )
                if warn:
                    tx_warnings.append(warn)
                tx_ensured_accounts.add(acc_id)
                tx_acct_type_by_id[acc_id] = acct_type

            if is_troweprice_profile:
                tx_type, category, amt = normalize_troweprice_tx_action_and_amount(
                    action_raw, amt, has_symbol=bool(sym), account_type=tx_acct_type_by_id.get(acc_id)
                )
            else:
                tx_type, category = _map_broker_csv_action(action_raw, amt, has_symbol=bool(sym))
            amt_usd, _ = repo.convert_to_usd(amt, ccy)
            amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd
            merchant = sym or action_raw or "Brokerage"
            if is_troweprice_profile:
                # Keep the Transaction Type (e.g. "INCOME REINVEST") so DRIP/wash-sale detection sees it.
                full_desc = f"{action_raw}: {desc}" if (action_raw and desc) else (desc or f"{action_raw} {sym}".strip())
            else:
                full_desc = desc or f"{action_raw} {sym}".strip()
            sig = (dt, f"{amt:.2f}", action_raw.lower(), sym.lower(), full_desc.lower())
            occ = broker_day_seen.get(sig, 0) + 1
            broker_day_seen[sig] = occ
            ext_id = hashlib.sha256(
                f"broker_csv:{acc_id}:{sig[0]}:{sig[1]}:{sig[2]}:{sig[3]}:{sig[4]}:{occ}".encode("utf-8")
            ).hexdigest()[:24]
            repo.upsert_transaction(
                {
                    "account_id": acc_id,
                    "external_tx_id": f"bcsv_{ext_id}",
                    "booking_date": dt,
                    "amount_local": round(amt, 2),
                    "currency": ccy,
                    "amount_usd": round(amt_usd, 2),
                    "amount_eur": round(amt_eur, 2),
                    "merchant": merchant,
                    "description": full_desc,
                    "category": category,
                    "tx_type": tx_type,
                    "source": "csv_statement",
                    "source_document_id": document_id,
                },
                conn=conn,
            )
            count += 1
            if is_troweprice_profile and tx_type in {"buy", "sell"} and abs(amt) >= 0.005:
                cash_leg = troweprice_external_cash_leg(action_raw)
                if cash_leg is not None and (tx_type == "buy") == (cash_leg[1] > 0):
                    leg_type, leg_sign = cash_leg
                    leg_amt = round(abs(amt), 2) * leg_sign or 0.0
                    leg_usd, _ = repo.convert_to_usd(leg_amt, ccy)
                    leg_eur = leg_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else leg_usd
                    repo.upsert_transaction(
                        {
                            "account_id": acc_id,
                            "external_tx_id": f"bcsv_{ext_id}_cash",
                            "booking_date": dt,
                            "amount_local": leg_amt,
                            "currency": ccy,
                            "amount_usd": round(leg_usd, 2),
                            "amount_eur": round(leg_eur, 2),
                            "merchant": merchant,
                            "description": full_desc,
                            "category": "Transfer",
                            "tx_type": leg_type,
                            "source": "csv_statement",
                            "source_document_id": document_id,
                        },
                        conn=conn,
                    )
        if tx_tp_state is not None:
            tx_warnings.extend(tx_tp_state.warnings())
        if count > 0 or (tx_tp_state is not None and tx_tp_state.skipped_filtered_rows > 0):
            summary = {
                "record_type": "brokerage_transactions",
                "profile": profile_name,
                "accounts": sorted(tx_ensured_accounts),
                "transactions_ingested": count,
            }
            if tx_tp_state is not None and tx_tp_state.skipped_filtered_rows > 0:
                summary["skipped_filtered_rows"] = tx_tp_state.skipped_filtered_rows
            if tx_tp_state is not None and tx_tp_state.requires_review:
                summary["requires_review"] = True
            if tx_warnings:
                summary["warnings"] = tx_warnings
            return profile_name, summary

    # Case 2: Bank / Credit-Card Transaction CSV/TSV
    if not is_brokerage_tx_csv and date_col and amt_col:
        desc_col = _first_header(headers, ("description", "memo", "concepto", "merchant", "payee"))
        merch_col = _first_header(headers, ("merchant", "payee")) or desc_col
        ccy_col = _first_header(headers, ("currency", "divisa", "moneda"))
        cat_col = _first_header(headers, ("category", "categoría", "categoria"))
        default_ccy = "EUR" if eu_locale else "USD"
        acc_id = default_account_id or "imported_bank"

        # Deterministic per-day occurrence counter prevents duplicates across overlapping monthly statements
        bank_day_seen: dict[tuple[str, str, str], int] = {}
        bank_warnings: list[str] = []
        count = 0
        for row in reader:
            dt = _parse_valid_tx_date(row.get(date_col) or "", day_first=eu_locale)
            if dt is None:
                continue
            if count == 0:
                warn = _ensure_import_account(
                    repo,
                    acc_id,
                    account_type="checking",
                    tax_bucket="cash",
                    currency=default_ccy,
                    preserve_existing_currency=not bool(ccy_col),
                    conn=conn,
                )
                if warn:
                    bank_warnings.append(warn)
            amt = parse_number(row.get(amt_col), eu_locale=eu_locale)
            raw_ccy_cell = ((row.get(ccy_col) or "").strip().upper() if ccy_col else "")
            ccy = raw_ccy_cell if _ISO_CCY_CODE_RE.match(raw_ccy_cell) else default_ccy
            amt_usd, _ = repo.convert_to_usd(amt, ccy)
            amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd
            merchant = (row.get(merch_col) or "").strip() if merch_col else ""
            desc = (row.get(desc_col) or "").strip() if desc_col else merchant
            bank_sig = (dt, f"{amt:.2f}", desc.lower())
            occ = bank_day_seen.get(bank_sig, 0) + 1
            bank_day_seen[bank_sig] = occ
            ext_id = hashlib.sha256(
                f"{acc_id}:{bank_sig[0]}:{bank_sig[1]}:{bank_sig[2]}:{occ}".encode("utf-8")
            ).hexdigest()[:24]
            repo.upsert_transaction(
                {
                    "account_id": acc_id,
                    "external_tx_id": ext_id,
                    "booking_date": dt,
                    "amount_local": amt,
                    "currency": ccy,
                    "amount_usd": round(amt_usd, 2),
                    "amount_eur": round(amt_eur, 2),
                    "merchant": merchant,
                    "description": desc,
                    "category": ((row.get(cat_col) or "").strip() if cat_col else "") or "Uncategorized",
                    "tx_type": "income" if amt > 0 else "spend",
                    "source": "csv_statement",
                    "source_document_id": document_id,
                },
                conn=conn,
            )
            count += 1
        if count > 0:
            bank_summary: dict[str, Any] = {
                "record_type": "transactions",
                "accounts": [acc_id],
                "transactions_ingested": count,
            }
            if bank_warnings:
                bank_summary["warnings"] = bank_warnings
            return "bank_csv_ofx", bank_summary

    return None
