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
import re
import sqlite3
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository, utc_now_iso
from ..market_data import normalize_ticker_for_yahoo

# ── Number, Account Masking & Date Parsing Helpers ────────────────────────

EU_THOUSANDS_DECIMAL_RE = re.compile(r"^-?\d{1,3}(?:\.\d{3})+,\d+$")
US_THOUSANDS_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})+(?:\.\d+)?$")
SHORT_EU_COMMA_RE = re.compile(r"^-?\d+,\d{1,2}$")


def parse_number(raw: str | None, *, eu_locale: bool | None = None) -> float:
    """Parse US (`10,000`, `1,234.56`), EU (`1.234,56`, `120,50`), or accounting `(123.45)` numbers safely.

    Never mistakes US whole-dollar thousands (`$10,000`, `1,234`) for European decimals!
    """
    if raw is None:
        return 0.0
    s = str(raw).strip()
    if not s or s in {"-", "--", "N/A", "n/a"}:
        return 0.0
    for sym in ("$", "€", "£", "%", "USD", "EUR", "GBP", "\u00a0", " "):
        s = s.replace(sym, "")
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()
    elif s.startswith("-(") and s.endswith(")"):
        negative = True
        s = s[2:-1].strip()

    if EU_THOUSANDS_DECIMAL_RE.match(s):
        s = s.replace(".", "").replace(",", ".")
    elif eu_locale is True and "," in s and "." not in s:
        s = s.replace(",", ".")
    elif US_THOUSANDS_RE.match(s):
        s = s.replace(",", "")
    elif SHORT_EU_COMMA_RE.match(s) and "." not in s:
        s = s.replace(",", ".")
    else:
        s = s.replace(",", "")

    try:
        val = float(s)
        return -abs(val) if negative else val
    except ValueError:
        return 0.0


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
    m_iso = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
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
    conn: sqlite3.Connection,
) -> None:
    existing = {a["id"]: a for a in repo.list_accounts(active_only=False, conn=conn)}
    if account_id in existing and balance_local is None:
        return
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
    prev = existing.get(account_id)
    repo.upsert_account(
        {
            "id": account_id,
            "institution_id": prev["institution_id"] if prev else "statement_imports",
            "name": (prev["name"] if prev else None) or name or account_id.replace("_", " ").title(),
            "account_type": prev["account_type"] if prev else account_type,
            "tax_bucket": prev["tax_bucket"] if prev else tax_bucket,
            "currency": (currency or (prev["currency"] if prev else "USD")).upper(),
            "balance_local": float(balance_local) if balance_local is not None else float(prev["balance_local"] if prev else 0.0),
            "balance_as_of": balance_as_of or (prev["balance_as_of"] if prev else utc_now_iso()[:10]),
        },
        conn=conn,
    )


# ── OFX / QFX Parser (SGML 1.x + XML 2.x) ─────────────────────────────────


def _ofx_tag_value(block: str, tag: str) -> str | None:
    """Extract and XML-unescape scalar leaf tag value from OFX 1.x SGML or OFX 2.x XML."""
    m = re.search(rf"<{tag}>\s*([^<\r\n]+)", block, re.IGNORECASE)
    return html.unescape(m.group(1).strip()) if m else None


def _ofx_blocks(text: str, tag: str) -> list[str]:
    """Extract all `<TAG>...</TAG>` blocks from OFX text (case-insensitive)."""
    return re.findall(rf"<{tag}>(.*?)</{tag}>", text, re.IGNORECASE | re.DOTALL)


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
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    if "<OFX>" not in raw.upper() and "OFXHEADER:" not in raw.upper():
        return None

    sec_map = _ofx_secinfo_map(raw)
    as_of_fallback = utc_now_iso()[:10]
    holdings_ingested = 0
    txs_ingested = 0
    accounts_seen: list[str] = []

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

        _ensure_import_account(
            repo,
            acc_id,
            name=f"OFX Brokerage (...{suffix})",
            account_type="taxable",
            tax_bucket="taxable",
            currency=ccy,
            balance_local=avail_cash,
            balance_as_of=dt_asof,
            conn=conn,
        )
        accounts_seen.append(acc_id)

        # Positions across POSSTOCK / POSMF / POSDEBT / POSOTHER / INVPOS
        pos_blocks = _ofx_blocks(inv, "INVPOS")
        for pos in pos_blocks:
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

            repo.upsert_holding(
                {
                    "account_id": acc_id,
                    "as_of_date": px_date,
                    "ticker": raw_ticker,
                    "normalized_ticker": normalize_ticker_for_yahoo(raw_ticker),
                    "name": sec.get("name") or raw_ticker,
                    "asset_category": "Uncategorized",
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
    for stmt_tag, acct_type, tax_bucket in (
        ("STMTRS", "checking", "cash"),
        ("CCSTMTRS", "credit_card", "debt"),
    ):
        for idx, blk in enumerate(_ofx_blocks(raw, stmt_tag)):
            ccy = (_ofx_tag_value(blk, "CURDEF") or "USD").upper()
            acct_tag = "BANKACCTFROM" if stmt_tag == "STMTRS" else "CCACCTFROM"
            acct_nodes = _ofx_blocks(blk, acct_tag)
            raw_acct_id = _ofx_tag_value(acct_nodes[0], "ACCTID") if acct_nodes else None
            suffix = _safe_ofx_suffix(raw_acct_id, idx + 1)
            acc_id = default_account_id or f"ofx_{acct_type}_{suffix}"

            bal_nodes = _ofx_blocks(blk, "LEDGERBAL")
            bal_amt = parse_number(_ofx_tag_value(bal_nodes[0], "BALAMT"), eu_locale=False) if bal_nodes else None
            bal_dt = normalize_date_str(_ofx_tag_value(bal_nodes[0], "DTASOF")) if bal_nodes else as_of_fallback

            _ensure_import_account(
                repo,
                acc_id,
                name=f"OFX {acct_type.replace('_', ' ').title()} (...{suffix})",
                account_type=acct_type,
                tax_bucket=tax_bucket,
                currency=ccy,
                balance_local=bal_amt,
                balance_as_of=bal_dt,
                conn=conn,
            )
            accounts_seen.append(acc_id)

            bank_fallback_seen: dict[tuple[str, str, str], int] = {}
            for trn in _ofx_blocks(blk, "STMTTRN"):
                dt_posted = normalize_date_str(_ofx_tag_value(trn, "DTPOSTED") or bal_dt)
                amt = parse_number(_ofx_tag_value(trn, "TRNAMT"), eu_locale=False)
                name = _ofx_tag_value(trn, "NAME") or ""
                memo = _ofx_tag_value(trn, "MEMO") or name
                fitid = _ofx_tag_value(trn, "FITID")
                if not fitid:
                    sig = (dt_posted, f"{amt:.2f}", (memo or name).lower())
                    occ = bank_fallback_seen.get(sig, 0) + 1
                    bank_fallback_seen[sig] = occ
                    fitid = hashlib.sha256(f"ofx_bank:{acc_id}:{sig}:{occ}".encode()).hexdigest()[:24]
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
    return parser_name, {
        "record_type": "ofx_investment" if inv_blocks else "ofx_bank",
        "accounts": sorted(set(accounts_seen)),
        "holdings_ingested": holdings_ingested,
        "transactions_ingested": txs_ingested,
    }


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
}
HOLDING_QTY_HEADERS = {
    "quantity",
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


def _detect_csv_header_and_dialect(raw_text: str) -> tuple[str, str]:
    """Skip leading broker banner/preamble rows and detect `,`, `;`, or `\\t` delimiter."""
    lines = raw_text.splitlines()
    for idx, line in enumerate(lines[:15]):
        stripped = line.strip()
        if not stripped:
            continue
        delim = _pick_delimiter(stripped)
        cols = [c.strip().strip('"').lower() for c in next(csv.reader([stripped], delimiter=delim))]
        col_set = set(cols)
        has_holdings = bool(col_set & HOLDING_TICKER_HEADERS) and bool(col_set & HOLDING_QTY_HEADERS)
        has_txs = bool(col_set & TX_DATE_HEADERS) and bool(col_set & TX_AMT_HEADERS)
        if has_holdings or has_txs:
            return "\n".join(lines[idx:]), delim
    first_non_empty = next((ln for ln in lines if ln.strip()), "")
    return raw_text, _pick_delimiter(first_non_empty)


def _detect_broker_profile(headers_lower: set[str], filename: str) -> str:
    fn = filename.lower()
    if "investment name" in headers_lower and "share price" in headers_lower:
        return "vanguard_csv"
    if ("fund name" in headers_lower and "share price" in headers_lower) or "trowe" in fn or "t_rowe" in fn:
        return "t_rowe_price_csv"
    if "cantidad" in headers_lower or "valor de mercado" in headers_lower or "clicktrade" in fn:
        return "clicktrade_csv"
    return "broker_csv_ofx"


def _first_header(headers: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for c in candidates:
        if c in headers:
            return headers[c]
    return None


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
    raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
    trimmed, delim = _detect_csv_header_and_dialect(raw_text)
    reader = csv.DictReader(io.StringIO(trimmed), delimiter=delim)
    if not reader.fieldnames:
        return None
    headers = {h.strip().lower(): h for h in reader.fieldnames if h and h.strip()}
    headers_lower = set(headers.keys())
    eu_locale = (
        delim == ";"
        or bool(headers_lower & {"fecha", "fecha operación", "fecha operacion", "importe", "cantidad", "valor de mercado"})
    )

    # Case 1: Brokerage Holdings CSV (T. Rowe Price, Vanguard, ClickTrade, Schwab, Generic)
    ticker_col = _first_header(
        headers,
        ("ticker", "symbol", "stock / etf ticker symbol", "security symbol", "símbolo", "simbolo", "isin"),
    )
    qty_col = _first_header(
        headers,
        ("quantity", "shares", "units", "quantity of units", "position", "cantidad", "títulos", "titulos"),
    )
    if ticker_col and qty_col:
        name_col = _first_header(headers, ("name", "investment name", "fund name", "description", "instrument", "security", "nombre"))
        price_col = _first_header(headers, ("price", "market_price", "market price", "share price", "last price", "precio"))
        val_col = _first_header(
            headers,
            ("market_value", "market value", "total value", "current value", "balance", "value", "valor de mercado"),
        )
        cat_col = _first_header(headers, ("category", "asset_category", "investment category", "asset class"))
        ccy_col = _first_header(headers, ("currency", "divisa", "moneda"))
        acct_col = _first_header(headers, ("account", "account_id", "account number", "cuenta"))
        cost_total_col = _first_header(headers, ("cost_basis", "total_cost_basis", "cost basis", "coste total"))
        cost_unit_col = _first_header(headers, ("cost base", "avg_cost", "unit_cost", "average cost", "precio medio"))

        profile_name = _detect_broker_profile(headers_lower, path.name)
        default_ccy = "EUR" if (profile_name == "clicktrade_csv" or eu_locale) else "USD"
        as_of = utc_now_iso()[:10]

        # Aggregate rows sharing (account_id, normalized_ticker) so tax-lot CSVs do not overwrite earlier rows!
        aggregated: dict[tuple[str, str], dict[str, Any]] = {}
        for row in reader:
            raw_ticker = (row.get(ticker_col) or "").strip()
            qty = parse_number(row.get(qty_col), eu_locale=eu_locale)
            if not raw_ticker or raw_ticker.lower() in {"total", "totals", "cash"} or abs(qty) < 1e-9:
                continue

            raw_acct = (row.get(acct_col) or "").strip() if acct_col else ""
            if raw_acct:
                acc_id = (
                    mask_account_identifier(raw_acct, prefix=profile_name.split("_")[0])
                    or default_account_id
                    or "imported_holdings"
                )
            else:
                acc_id = default_account_id or "imported_holdings"

            ccy = ((row.get(ccy_col) or "").strip().upper() if ccy_col else "") or default_ccy
            price = parse_number(row.get(price_col), eu_locale=eu_locale) if price_col else 0.0
            mv_local = parse_number(row.get(val_col), eu_locale=eu_locale) if val_col else qty * price
            if price == 0.0 and qty != 0:
                price = mv_local / qty

            if cost_total_col:
                cost_basis_local = parse_number(row.get(cost_total_col), eu_locale=eu_locale)
            elif cost_unit_col:
                cost_basis_local = parse_number(row.get(cost_unit_col), eu_locale=eu_locale) * qty
            else:
                cost_basis_local = 0.0

            norm_ticker = normalize_ticker_for_yahoo(raw_ticker)
            key = (acc_id, norm_ticker)
            if key not in aggregated:
                aggregated[key] = {
                    "account_id": acc_id,
                    "as_of_date": as_of,
                    "ticker": raw_ticker,
                    "normalized_ticker": norm_ticker,
                    "name": ((row.get(name_col) or "").strip() if name_col else "") or raw_ticker,
                    "asset_category": ((row.get(cat_col) or "").strip() if cat_col else "") or "Uncategorized",
                    "currency": ccy,
                    "quantity": 0.0,
                    "cost_basis_local": 0.0,
                    "market_price_local": price,
                    "market_value_local": 0.0,
                }
            aggregated[key]["quantity"] += qty
            aggregated[key]["cost_basis_local"] += cost_basis_local
            aggregated[key]["market_value_local"] += mv_local
            if price > 0:
                aggregated[key]["market_price_local"] = price

        for h in aggregated.values():
            _ensure_import_account(
                repo,
                h["account_id"],
                account_type="taxable",
                tax_bucket="taxable",
                currency=h["currency"],
                conn=conn,
            )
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

        if aggregated:
            return profile_name, {
                "record_type": "holdings",
                "profile": profile_name,
                "holdings_ingested": len(aggregated),
            }

    # Case 2: Bank / Credit-Card Transaction CSV/TSV
    date_col = _first_header(
        headers,
        ("date", "booking_date", "transaction date", "trade date", "posting date", "fecha", "fecha operación", "fecha operacion"),
    )
    amt_col = _first_header(headers, ("amount", "amount_local", "net amount", "importe", "monto"))
    if date_col and amt_col:
        desc_col = _first_header(headers, ("description", "memo", "concepto", "merchant", "payee"))
        merch_col = _first_header(headers, ("merchant", "payee")) or desc_col
        ccy_col = _first_header(headers, ("currency", "divisa", "moneda"))
        cat_col = _first_header(headers, ("category", "categoría", "categoria"))
        default_ccy = "EUR" if eu_locale else "USD"
        acc_id = default_account_id or "imported_bank"
        _ensure_import_account(
            repo,
            acc_id,
            account_type="checking",
            tax_bucket="cash",
            currency=default_ccy,
            conn=conn,
        )

        # Deterministic per-day occurrence counter prevents duplicates across overlapping monthly statements
        day_seen: dict[tuple[str, str, str], int] = {}
        count = 0
        for row in reader:
            raw_dt = (row.get(date_col) or "").strip()
            if not raw_dt:
                continue
            dt = normalize_date_str(raw_dt, day_first=eu_locale)
            amt = parse_number(row.get(amt_col), eu_locale=eu_locale)
            ccy = ((row.get(ccy_col) or "").strip().upper() if ccy_col else "") or default_ccy
            amt_usd, _ = repo.convert_to_usd(amt, ccy)
            amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd
            merchant = (row.get(merch_col) or "").strip() if merch_col else ""
            desc = (row.get(desc_col) or "").strip() if desc_col else merchant
            sig = (dt, f"{amt:.2f}", desc.lower())
            occ = day_seen.get(sig, 0) + 1
            day_seen[sig] = occ
            ext_id = hashlib.sha256(f"{acc_id}:{sig[0]}:{sig[1]}:{sig[2]}:{occ}".encode("utf-8")).hexdigest()[:24]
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
            return "bank_csv_ofx", {"record_type": "transactions", "transactions_ingested": count}

    return None
