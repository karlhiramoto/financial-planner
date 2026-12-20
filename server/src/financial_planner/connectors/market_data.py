"""Daily market quotes, FX rates, and benchmark price connector (GLOBAL, no VPN)."""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta, UTC
from typing import Any

from ..db.repository import LedgerRepository, utc_now_iso
from ..util.currency import SUPPORTED_DISPLAY_CURRENCIES
from ..util.currency import norm_currency as _norm_currency
from .base import HealthStatus, SyncResult, redact_secrets

DEFAULT_BENCHMARKS = ["^GSPC", "^NDX", "VT", "VGK", "AGG"]

GOOGLE_EXCHANGE_SUFFIX_MAP = {
    "BME": ".MC",   # Bolsa de Madrid (Spain)
    "ETR": ".DE",   # XETRA (Germany)
    "AMS": ".AS",   # Euronext Amsterdam
    "EPA": ".PA",   # Euronext Paris
    "LON": ".L",    # London Stock Exchange
    "BIT": ".MI",   # Borsa Italiana
    "SWX": ".SW",   # SIX Swiss Exchange
}

MIC_SUFFIX_MAP = {
    "XMCE": ".MC",  # Bolsa de Madrid / SIBE ISO 10383 MIC (Saxo / ClickTrade)
    "XMAD": ".MC",  # Bolsa de Madrid primary MIC
    "MABX": ".MC",  # BME Growth Spain MIC
    "XETR": ".DE",  # XETRA ISO 10383 MIC
    "XFRA": ".F",   # Frankfurt Stock Exchange MIC
    "XSTU": ".SG",  # Boerse Stuttgart MIC
    "XGAT": ".DE",  # Gettex Germany MIC
    "XAMS": ".AS",  # Euronext Amsterdam MIC
    "XPAR": ".PA",  # Euronext Paris MIC
    "XBRU": ".BR",  # Euronext Brussels MIC
    "XLIS": ".LS",  # Euronext Lisbon MIC
    "XLON": ".L",   # London Stock Exchange MIC
    "XDUB": ".IR",  # Euronext Dublin MIC
    "XMIL": ".MI",  # Borsa Italiana MIC
    "MTAA": ".MI",  # Borsa Italiana MTA MIC
    "XSWX": ".SW",  # SIX Swiss Exchange MIC
    "XVTX": ".SW",  # SIX Swiss Blue Chip MIC
    "XSTO": ".ST",  # Nasdaq Stockholm MIC
    "XCSE": ".CO",  # Nasdaq Copenhagen MIC
    "XOSL": ".OL",  # Oslo Bors MIC
    "XHEL": ".HE",  # Nasdaq Helsinki MIC
    "XWBO": ".VI",  # Wiener Borse MIC
    "XWAR": ".WA",  # Warsaw Stock Exchange MIC
    "XATH": ".AT",  # Athens Exchange MIC
    "XPRA": ".PR",  # Prague Stock Exchange MIC
    "XTSE": ".TO",  # Toronto Stock Exchange MIC
    "XTSX": ".V",   # TSX Venture Exchange MIC
    "XMEX": ".MX",  # Bolsa Mexicana de Valores MIC
    "XTKS": ".T",   # Tokyo Stock Exchange MIC
    "XHKG": ".HK",  # Hong Kong Exchanges MIC
    "XASX": ".AX",  # Australian Securities Exchange MIC
    "XSES": ".SI",  # Singapore Exchange MIC
    "XNZE": ".NZ",  # New Zealand Exchange MIC
}

EXCHANGE_SUFFIX_MAP = {**GOOGLE_EXCHANGE_SUFFIX_MAP, **MIC_SUFFIX_MAP}

PRESERVED_YAHOO_EXCHANGE_SUFFIXES: tuple[str, ...] = (
    ".MC",
    ".DE",
    ".F",
    ".SG",
    ".AS",
    ".PA",
    ".L",
    ".MI",
    ".SW",
    ".ST",
    ".OL",
    ".CO",
    ".HE",
    ".BR",
    ".LS",
    ".VI",
    ".WA",
    ".IR",
    ".AT",
    ".PR",
    ".TO",
    ".V",
    ".T",
    ".HK",
    ".AX",
    ".NZ",
    ".SI",
    ".KS",
    ".KQ",
    ".TW",
    ".SA",
    ".MX",
    ".NS",
    ".BO",
    ".SS",
    ".SZ",
)

GOOGLE_STRIP_PREFIXES = {"MUTF", "NYSE", "NASDAQ", "NYSEARCA", "BATS", "ARCA", "AMEX"}
MIC_STRIP_SUFFIXES = {
    "XNAS",
    "XNYS",
    "ARCX",
    "XASE",
    "XCBO",
    "XNGS",
    "XNMS",
    "XNCM",
    "IEXG",
    "EDGX",
    "EDGA",
    "BATY",
    "OTCM",
    "XOTC",
    "PINX",
}
STRIP_PREFIXES = GOOGLE_STRIP_PREFIXES | MIC_STRIP_SUFFIXES
PRESERVE_PREFIXES = ("CASH:", "MANUAL:", "TR-", "OPT:", "PLAID_")
_OPTION_RAW_CLASSES = frozenset({"OPT", "FOP", "OPTION", "OPTIONS", "DERIVATIVE"})
_BOND_RAW_CLASSES = frozenset({"BOND", "BONDS", "BILL", "DEBT", "TREASURY", "FIXED_INCOME", "FIXED INCOME"})
_CASH_RAW_CLASSES = frozenset({"CASH", "FX", "CURRENCY"})
_OCC_OPTION_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}\Z")
_SAFE_YAHOO_SYMBOL_RE = re.compile(r"^[A-Z0-9^][A-Z0-9._\-=^&]{0,23}\Z")
_ISO_CCY_RE = re.compile(r"^[A-Z]{3}\Z")
_SUBUNIT_CURRENCY_DIVISORS: dict[str, tuple[str, float]] = {
    "GBp": ("GBP", 100.0),
    "GBX": ("GBP", 100.0),
    "ZAc": ("ZAR", 100.0),
    "ZAC": ("ZAR", 100.0),
    "ILa": ("ILS", 100.0),
    "ILA": ("ILS", 100.0),
}
MAX_AUTO_QUOTE_TICKERS = 100
MAX_HISTORY_TICKERS = 150
MAX_MARKET_DATA_WARNINGS = 50
HISTORICAL_SPOT_MAX_AGE_DAYS = 7
DEFAULT_HISTORY_FETCH_START = "2019-12-01"


KnownPriceSnapshot = dict[tuple[str | None, str, str], tuple[float, str, str]]


def _append_capped_warning(warnings: list[str], msg: str, *, cap: int = MAX_MARKET_DATA_WARNINGS) -> None:
    """Append unique warning strings up to `cap`, emitting a single truncation note on overflow."""
    if msg in warnings:
        return
    if len(warnings) < cap:
        warnings.append(msg)
    else:
        trunc = f"Additional market-data warnings omitted (cap: {cap})."
        if trunc not in warnings:
            warnings.append(trunc)


def _is_option_holding(holding: dict[str, Any]) -> bool:
    """Return True when a holding is an options contract by prefix, OCC symbol, category, or raw asset class."""
    norm = str(holding.get("normalized_ticker") or holding.get("ticker") or "").strip().upper()
    return (
        norm.startswith("OPT:")
        or bool(_OCC_OPTION_RE.match(norm))
        or str(holding.get("asset_category") or "").strip().lower() == "options"
        or str(holding.get("raw_asset_class") or "").strip().upper() in _OPTION_RAW_CLASSES
    )


def _is_bond_holding(holding: dict[str, Any]) -> bool:
    """Return True when a holding is an individual bond/debt instrument (distinct from bond ETFs)."""
    return str(holding.get("raw_asset_class") or "").strip().upper() in _BOND_RAW_CLASSES


def _is_cash_holding(holding: dict[str, Any]) -> bool:
    """Return True when a holding represents a cash or FX marker rather than a market-quoted security."""
    norm = str(holding.get("normalized_ticker") or holding.get("ticker") or "").strip().upper()
    return norm.startswith("CASH:") or str(holding.get("raw_asset_class") or "").strip().upper() in _CASH_RAW_CLASSES


def _is_within_spot_window(as_of_date: str, today_str: str) -> bool:
    """Return True when `as_of_date` is recent enough (<= 7d old or <= 2d UTC+ future) for today's live spot quote."""
    try:
        orig_d = date.fromisoformat(str(as_of_date or "")[:10])
        today_d = date.fromisoformat(str(today_str or "")[:10])
    except ValueError:
        return False
    delta_days = (today_d - orig_d).days
    return -2 <= delta_days <= HISTORICAL_SPOT_MAX_AGE_DAYS


def is_unpriced_holding(holding: dict[str, Any]) -> bool:
    """Return True when a non-zero non-cash, non-option holding lacks a positive market price and value."""
    try:
        qty = float(holding.get("quantity") or 0.0)
        px = float(holding.get("market_price_local") or 0.0)
        mv = float(holding.get("market_value_local") or 0.0)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(qty) or abs(qty) <= 1e-9:
        return False
    norm = str(holding.get("normalized_ticker") or "").strip().upper()
    if not norm or _is_cash_holding(holding) or _is_option_holding(holding):
        return False
    return (not math.isfinite(px) or px <= 1e-9) and (not math.isfinite(mv) or abs(mv) <= 1e-9)


def is_market_quoteable_holding(holding: dict[str, Any]) -> bool:
    """Return True when a holding can be safely quoted via Yahoo Finance (`market_data_global`)."""
    norm = str(holding.get("normalized_ticker") or "").strip().upper()
    if (
        not norm
        or norm.startswith(PRESERVE_PREFIXES)
        or _is_option_holding(holding)
        or _is_cash_holding(holding)
        or _is_bond_holding(holding)
    ):
        return False
    yahoo_sym = normalize_ticker_for_yahoo(norm)
    return bool(yahoo_sym and ".." not in yahoo_sym and _SAFE_YAHOO_SYMBOL_RE.match(yahoo_sym))


def apply_last_known_price_fallback(
    repo: LedgerRepository,
    unpriced_holdings: list[dict[str, Any]],
    *,
    pre_snapshot: KnownPriceSnapshot | None = None,
    reason: str = "market_data_global unavailable",
) -> tuple[int, list[str], dict[str, list[str]]]:
    """Offline fallback: price unpriced holdings using the newest positive historical price in matching currency.

    Updates each matched holding in-place on its existing `as_of_date` so sibling rows are never
    hidden and `as_of_date` is never falsely advanced to today.
    """
    if not unpriced_holdings:
        return 0, [], {}

    fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
    updated = 0
    warnings: list[str] = []
    warnings_by_inst: dict[str, list[str]] = {}

    def _add_warn(inst_ids: list[str], msg: str) -> None:
        _append_capped_warning(warnings, msg)
        for iid in inst_ids:
            if iid:
                bucket = warnings_by_inst.setdefault(iid, [])
                _append_capped_warning(bucket, msg)

    with repo.connect() as conn:
        live_snap = repo.snapshot_known_holding_prices(conn=conn)
        bounded_snaps: dict[str, KnownPriceSnapshot] = {}
        for h in unpriced_holdings:
            if not is_unpriced_holding(h):
                continue
            norm = str(h.get("normalized_ticker") or h.get("ticker") or "").strip()
            ccy = _norm_currency(h.get("currency"))
            acct_id = str(h["account_id"])
            inst_ids = [
                iid
                for iid in (
                    str(h.get("institution_id") or "").strip(),
                    str(h.get("origin_institution_id") or "").strip(),
                )
                if iid
            ]
            max_as_of_date: str | None = None
            raw_as_of = str(h.get("as_of_date") or "").strip()[:10]
            if raw_as_of:
                try:
                    # Allow up to +1 day for UTC timezone skew, but never stamp future prices onto backdated snapshots
                    max_as_of_date = (date.fromisoformat(raw_as_of) + timedelta(days=1)).isoformat()
                except ValueError:
                    max_as_of_date = None
            prior = repo.get_last_known_price(
                norm,
                ccy,
                account_id=acct_id,
                pre_snapshot=pre_snapshot,
                live_snapshot=live_snap,
                max_as_of_date=max_as_of_date,
                bounded_snapshots=bounded_snaps,
                conn=conn,
            )
            if prior is None:
                _add_warn(
                    inst_ids,
                    f"{norm} ({ccy}) has no market price ({reason}) and no prior price in ledger; kept $0.00.",
                )
                continue

            prior_px, prior_date, _prior_src = prior
            mv_local = float(h["quantity"]) * prior_px
            mv_usd, fx_warn = repo.convert_to_usd(mv_local, ccy)
            if fx_warn:
                _add_warn(inst_ids, fx_warn)
            mv_eur = mv_usd / fx_rate if (math.isfinite(fx_rate) and fx_rate > 1e-9) else mv_usd
            if not (math.isfinite(mv_local) and math.isfinite(mv_usd) and math.isfinite(mv_eur)):
                _add_warn(
                    inst_ids,
                    f"{norm} ({ccy}) fallback valuation overflowed finite bounds; kept $0.00.",
                )
                continue

            repo.upsert_holding(
                {
                    **h,
                    "market_price_local": round(prior_px, 6),
                    "market_value_local": round(mv_local, 2),
                    "market_value_usd": round(mv_usd, 2),
                    "market_value_eur": round(mv_eur, 2),
                    "source": h["source"],
                },
                conn=conn,
            )
            updated += 1
            date_suffix = f" from {prior_date}" if prior_date else ""
            _add_warn(
                inst_ids,
                f"{norm} missing market price ({reason}); fell back to last known price {prior_px:.4f} {ccy}{date_suffix}.",
            )

    return updated, warnings, warnings_by_inst


_SHARE_CLASS_SPACE_RE = re.compile(r"^([A-Z0-9]+)[\s_]+([A-Z])$")
_UNKNOWN_MIC_RE = re.compile(r"^X[A-Z]{3}$")
_US_PREFERRED_RE = re.compile(r"\.PR\.[A-Z]{1,2}$")
_TOKYO_TICKER_RE = re.compile(r"^\d[A-Z0-9]*\.T$")


def _clean_exchange_base(symbol: str) -> str:
    """Normalize share-class separators and strip trailing dots/whitespace before appending an exchange suffix."""
    cleaned = _SHARE_CLASS_SPACE_RE.sub(r"\1-\2", symbol.strip())
    return re.sub(r"[\s.]+$", "", cleaned).replace(".", "-")


def _join_exchange_suffix(symbol: str, suffix: str) -> str:
    base = _clean_exchange_base(symbol)
    return f"{base}{suffix}" if base else ""


def _match_preserved_exchange_suffix(symbol: str) -> str | None:
    """Return the preserved foreign Yahoo Finance suffix if `symbol` ends with one."""
    for sfx in PRESERVED_YAHOO_EXCHANGE_SUFFIXES:
        if symbol.endswith(sfx) and len(symbol) > len(sfx):
            if sfx == ".T" and not _TOKYO_TICKER_RE.match(symbol):
                return None
            return sfx
    return None


def normalize_ticker_for_yahoo(raw_ticker: str) -> str:
    """Normalize Google Finance / broker / Saxo MIC tickers into Yahoo Finance symbols.

    Preserves synthetic non-market prefixes (`CASH:`, `MANUAL:`, `TR-`, `OPT:`, `PLAID_`) verbatim.
    Resolves 4-character ISO 10383 MIC suffixes and explicit US/MUTF exchange prefixes
    before 3-character Google Finance exchange codes so US tickers like `ETR:xnys`,
    `NYSE:ETR`, `ETR:NYSE`, `SWX:xnys`, and `BATS:xlon` are never misclassified, and
    retains known foreign Yahoo Finance exchange suffixes (e.g. `.MC`, `.DE`, `.F`, `.SG`,
    `.L`, `.SW`, `.ST`, `.AT`, `.PR`, `.TO`, `.HK`, digit-prefixed `.T`) while converting
    US share-class and 3-segment/US-qualified preferred dots (`BRK.B` -> `BRK-B`,
    `BAC.PR.L` -> `BAC-PR-L`, `NYSE:BAC.PR` -> `BAC-PR`, `NYSE:MKC.V` -> `MKC-V`,
    `XNYS:BAC.PR.L` -> `BAC-PR-L`).

    Examples:
        `BME:ANA`, `ANA:BME`, or `ANA:xmce` -> `ANA.MC`
        `ETR:DBK` or `DBK:xetr` -> `DBK.DE`
        `ETR:xnys`, `NYSE:ETR`, or `ETR:NYSE` -> `ETR`
        `AMS:PHIA` or `PHIA:xams` -> `PHIA.AS`
        `LON:BT A` or `BT A:xlon` -> `BT-A.L`
        `RR.:xlon` -> `RR.L`
        `NOVO_B:xcse` -> `NOVO-B.CO`
        `AAPL:xnas` or `NYSE:AAPL` -> `AAPL`
        `MUTF:VFIAX` -> `VFIAX`
        `BRK.B`, `BRK B`, `BRK_B:xnys`, or `BRK.B:xnys` -> `BRK-B`
        `CASH:EUR` -> `CASH:EUR`
    """
    raw_stripped = raw_ticker.strip()
    ticker = raw_stripped.upper()
    if not ticker or ticker.startswith(PRESERVE_PREFIXES):
        return ticker
    if ":" in raw_stripped:
        raw_left, raw_right = (part.strip() for part in raw_stripped.split(":", 1))
        left = raw_left.upper()
        right = raw_right.upper()
        if not left or not right:
            ticker = left or right
        # 1. Explicit 4-char ISO 10383 MIC suffix on right (Saxo / ClickTrade `SYMBOL:mic`)
        elif right in MIC_SUFFIX_MAP:
            return _join_exchange_suffix(left, MIC_SUFFIX_MAP[right])
        elif right in MIC_STRIP_SUFFIXES:
            return _clean_exchange_base(left)
        # 2. Explicit US/MUTF Google Finance prefix on left (`NYSE:ETR`, `MUTF:VFIAX`), preserving `BATS:LON -> BATS.L`
        elif left in GOOGLE_STRIP_PREFIXES and not (left == "BATS" and right == "LON"):
            return _clean_exchange_base(right)
        # 3. Explicit 4-char ISO 10383 MIC prefix on left (`XMCE:ANA`, `XNAS:AAPL`)
        elif left in MIC_SUFFIX_MAP:
            return _join_exchange_suffix(right, MIC_SUFFIX_MAP[left])
        elif left in MIC_STRIP_SUFFIXES:
            return _clean_exchange_base(right)
        # 4. Short US strip code on right (`ETR:NYSE`, `ETR:bats`), preserving `LON:BATS -> BATS.L`
        elif right in (GOOGLE_STRIP_PREFIXES - {"BATS"}) or (right == "BATS" and left != "LON"):
            return _clean_exchange_base(left)
        # 5. Short Google Finance 3-char exchange prefix/suffix (`BME:ANA`, `ANA:BME`, `LON:BATS`)
        elif left in GOOGLE_EXCHANGE_SUFFIX_MAP:
            return _join_exchange_suffix(right, GOOGLE_EXCHANGE_SUFFIX_MAP[left])
        elif right in GOOGLE_EXCHANGE_SUFFIX_MAP:
            return _join_exchange_suffix(left, GOOGLE_EXCHANGE_SUFFIX_MAP[right])
        # 6. Unknown `left:right`: preserve left symbol if right looks like a lowercase Saxo MIC
        #    or unmapped 4-char `X[A-Z]{3}` MIC so distinct equities never collide on the exchange code.
        elif (raw_right.islower() and not raw_left.islower()) or _UNKNOWN_MIC_RE.match(right):
            return _clean_exchange_base(left)
        else:
            ticker = right
    ticker = _SHARE_CLASS_SPACE_RE.sub(r"\1-\2", ticker)
    if "." in ticker:
        if _US_PREFERRED_RE.search(ticker):
            ticker = ticker.replace(".", "-")
        else:
            matched_suffix = _match_preserved_exchange_suffix(ticker)
            if matched_suffix is not None:
                stem = _clean_exchange_base(ticker[: -len(matched_suffix)])
                ticker = f"{stem}{matched_suffix}"
            else:
                ticker = ticker.replace(".", "-")
    return ticker


def _normalize_quote_currency(price: float, raw_currency: Any) -> tuple[float, str | None]:
    """Normalize Yahoo Finance sub-unit currencies (e.g. LSE `GBp`/`GBX` pence -> `GBP` / 100)."""
    if not isinstance(raw_currency, str):
        return price, None
    stripped = raw_currency.strip()
    if not stripped:
        return price, None
    subunit = _SUBUNIT_CURRENCY_DIVISORS.get(stripped)
    if subunit is not None:
        iso_ccy, divisor = subunit
        return price / divisor, iso_ccy
    upper = stripped.upper()
    return price, (upper if _ISO_CCY_RE.match(upper) else None)


def _default_quote_fetcher(yahoo_symbol: str) -> tuple[float, str | None] | None:
    """Fetch latest close price and normalized ISO currency from Yahoo Finance."""
    if not yahoo_symbol or ".." in yahoo_symbol or not _SAFE_YAHOO_SYMBOL_RE.match(yahoo_symbol):
        return None
    import yfinance as yf  # noqa: PLC0415

    ticker_obj = yf.Ticker(yahoo_symbol)
    hist = ticker_obj.history(period="5d")
    if hist.empty or "Close" not in hist:
        return None
    closes = hist["Close"].dropna()
    if closes.empty:
        return None
    px = float(closes.iloc[-1])
    if not math.isfinite(px) or px <= 1e-9:
        return None

    raw_ccy: Any = None
    try:
        fast_info = getattr(ticker_obj, "fast_info", None)
        if fast_info is not None:
            raw_ccy = fast_info.get("currency") if hasattr(fast_info, "get") else getattr(fast_info, "currency", None)
    except Exception:  # noqa: BLE001
        raw_ccy = None
    if not raw_ccy:
        try:
            meta = getattr(ticker_obj, "history_metadata", None)
            if isinstance(meta, dict):
                raw_ccy = meta.get("currency")
        except Exception:  # noqa: BLE001
            raw_ccy = None

    norm_px, norm_ccy = _normalize_quote_currency(px, raw_ccy)
    return (norm_px, norm_ccy) if (math.isfinite(norm_px) and norm_px > 1e-9) else None


def _default_price_fetcher(yahoo_symbol: str) -> float | None:
    quote = _default_quote_fetcher(yahoo_symbol)
    return quote[0] if quote is not None else None


def _default_benchmark_fetcher(symbol: str) -> list[tuple[str, float]]:
    import yfinance as yf  # noqa: PLC0415

    hist = yf.Ticker(symbol).history(start=DEFAULT_HISTORY_FETCH_START, interval="1mo")
    if hist.empty:
        return []
    out: list[tuple[str, float]] = []
    for idx, row in hist.iterrows():
        close_val = float(row["Close"])
        if math.isfinite(close_val) and close_val > 0:
            out.append((idx.strftime("%Y-%m-%d"), close_val))
    return out


def _default_fx_history_fetcher(yahoo_pair: str, start_date: str) -> list[tuple[str, float]]:
    """Fetch monthly historical FX closes (e.g., `EURUSD=X`) from Yahoo Finance."""
    if not yahoo_pair or ".." in yahoo_pair or not _SAFE_YAHOO_SYMBOL_RE.match(yahoo_pair):
        return []
    import yfinance as yf  # noqa: PLC0415

    hist = yf.Ticker(yahoo_pair).history(start=start_date, interval="1mo", auto_adjust=False)
    if hist.empty or "Close" not in hist:
        return []
    out: list[tuple[str, float]] = []
    for idx, row in hist.iterrows():
        close_val = float(row["Close"])
        if math.isfinite(close_val) and close_val > 1e-9:
            out.append((idx.strftime("%Y-%m-%d"), close_val))
    return out


def _default_security_history_fetcher(yahoo_symbol: str, start_date: str) -> dict[str, Any]:
    """Fetch split-adjusted monthly Close, Adj Close, currency, and exact Stock Splits."""
    if not yahoo_symbol or ".." in yahoo_symbol or not _SAFE_YAHOO_SYMBOL_RE.match(yahoo_symbol):
        return {"currency": None, "prices": [], "splits": []}
    import yfinance as yf  # noqa: PLC0415

    ticker_obj = yf.Ticker(yahoo_symbol)
    hist = ticker_obj.history(start=start_date, interval="1mo", auto_adjust=False, actions=True)
    if hist.empty or "Close" not in hist:
        return {"currency": None, "prices": [], "splits": []}

    raw_ccy: Any = None
    try:
        fast_info = getattr(ticker_obj, "fast_info", None)
        if fast_info is not None:
            raw_ccy = fast_info.get("currency") if hasattr(fast_info, "get") else getattr(fast_info, "currency", None)
    except Exception:  # noqa: BLE001
        raw_ccy = None
    if not raw_ccy:
        try:
            meta = getattr(ticker_obj, "history_metadata", None)
            if isinstance(meta, dict):
                raw_ccy = meta.get("currency")
        except Exception:  # noqa: BLE001
            raw_ccy = None

    _, norm_ccy = _normalize_quote_currency(1.0, raw_ccy)
    prices: list[tuple[str, float, float | None]] = []
    has_splits_in_hist = False
    for idx, row in hist.iterrows():
        raw_close = float(row["Close"])
        if not math.isfinite(raw_close) or raw_close <= 1e-9:
            continue
        norm_close, _ = _normalize_quote_currency(raw_close, raw_ccy)
        adj_val: float | None = None
        if "Adj Close" in hist:
            try:
                raw_adj = float(row["Adj Close"])
                if math.isfinite(raw_adj) and raw_adj > 1e-9:
                    adj_val, _ = _normalize_quote_currency(raw_adj, raw_ccy)
            except (TypeError, ValueError):
                adj_val = None
        if math.isfinite(norm_close) and norm_close > 1e-9:
            prices.append((idx.strftime("%Y-%m-%d"), norm_close, adj_val))
        if "Stock Splits" in hist:
            try:
                sp = float(row["Stock Splits"])
                if math.isfinite(sp) and sp > 1e-9 and abs(sp - 1.0) > 1e-9:
                    has_splits_in_hist = True
            except (TypeError, ValueError):
                pass

    splits: list[tuple[str, float]] = []
    if has_splits_in_hist:
        try:
            exact_splits = ticker_obj.splits
            if exact_splits is not None and not exact_splits.empty:
                for sp_idx, sp_val in exact_splits.items():
                    dt_s = sp_idx.strftime("%Y-%m-%d")
                    ratio = float(sp_val)
                    if dt_s >= start_date and math.isfinite(ratio) and ratio > 1e-9 and abs(ratio - 1.0) > 1e-9:
                        splits.append((dt_s, ratio))
        except Exception:  # noqa: BLE001
            # Fall back to monthly split column timestamps
            for idx, row in hist.iterrows():
                try:
                    sp = float(row["Stock Splits"])
                    if math.isfinite(sp) and sp > 1e-9 and abs(sp - 1.0) > 1e-9:
                        splits.append((idx.strftime("%Y-%m-%d"), sp))
                except (TypeError, ValueError):
                    continue

    return {"currency": norm_ccy, "prices": prices, "splits": splits}


class MarketDataConnector:
    """Fetches daily FX, benchmark series, and holding quotes with offline carry-forward."""

    connector_type = "market_data"

    def __init__(
        self,
        benchmarks: list[str] | None = None,
        price_fetcher: Callable[[str], float | None] | None = None,
        benchmark_fetcher: Callable[[str], list[tuple[str, float]]] | None = None,
        quote_fetcher: Callable[[str], tuple[float, str | None] | None] | None = None,
        fx_history_fetcher: Callable[[str, str], list[tuple[str, float]]] | None = None,
        security_history_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.benchmarks = benchmarks or list(DEFAULT_BENCHMARKS)
        self.uses_live_network = (
            price_fetcher is None
            and quote_fetcher is None
            and fx_history_fetcher is None
            and security_history_fetcher is None
        )
        self._quote_fetcher: Callable[[str], tuple[float, str | None] | None]
        self._price_fetcher: Callable[[str], float | None]
        if quote_fetcher is not None:
            self._quote_fetcher = quote_fetcher
            self._price_fetcher = (
                price_fetcher
                if price_fetcher is not None
                else (lambda sym: (q[0] if (q := quote_fetcher(sym)) is not None else None))
            )
        elif price_fetcher is not None:
            self._price_fetcher = price_fetcher
            self._quote_fetcher = lambda sym: ((px, None) if (px := price_fetcher(sym)) is not None else None)
        else:
            self._quote_fetcher = _default_quote_fetcher
            self._price_fetcher = _default_price_fetcher
        self._benchmark_fetcher: Callable[[str], list[tuple[str, float]]] | None = (
            benchmark_fetcher
            if benchmark_fetcher is not None
            else (_default_benchmark_fetcher if self.uses_live_network else None)
        )
        self._fx_history_fetcher = (
            fx_history_fetcher
            if fx_history_fetcher is not None
            else (_default_fx_history_fetcher if self.uses_live_network else None)
        )
        self._security_history_fetcher = (
            security_history_fetcher
            if security_history_fetcher is not None
            else (_default_security_history_fetcher if self.uses_live_network else None)
        )

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        return HealthStatus(
            institution_id=institution["id"],
            ok=True,
            has_credentials=True,
            message="Public daily market data & FX feed (no credentials required).",
        )

    async def _fetch_quotes_deduped(
        self,
        holdings: list[dict[str, Any]],
        *,
        max_tickers: int | None,
        warnings: list[str],
    ) -> dict[str, tuple[float, str | None]]:
        """Fetch quotes deduplicated by canonical Yahoo symbol with optional symbol-count cap."""
        yahoo_symbols: list[str] = []
        seen: set[str] = set()
        for h in holdings:
            if not is_market_quoteable_holding(h):
                continue
            yahoo_sym = normalize_ticker_for_yahoo(str(h.get("normalized_ticker") or ""))
            if yahoo_sym and yahoo_sym not in seen:
                seen.add(yahoo_sym)
                yahoo_symbols.append(yahoo_sym)

        if max_tickers is not None and len(yahoo_symbols) > max_tickers:
            omitted = len(yahoo_symbols) - max_tickers
            _append_capped_warning(
                warnings,
                f"Auto-quote capped at {max_tickers} distinct tickers ({omitted} overflow ticker(s) fell back offline).",
            )
            yahoo_symbols = yahoo_symbols[:max_tickers]

        fetched: dict[str, tuple[float, str | None]] = {}
        for yahoo_sym in yahoo_symbols:
            try:
                raw_quote = await asyncio.to_thread(self._quote_fetcher, yahoo_sym)
                if raw_quote is None:
                    continue
                px, raw_ccy = raw_quote
                norm_px, norm_ccy = _normalize_quote_currency(float(px), raw_ccy)
                if math.isfinite(norm_px) and norm_px > 1e-9:
                    fetched[yahoo_sym] = (norm_px, norm_ccy)
            except Exception as exc:  # noqa: BLE001
                _append_capped_warning(
                    warnings,
                    f"Quote {yahoo_sym} unavailable: {redact_secrets(str(exc))}",
                )
        return fetched

    @staticmethod
    def _match_quote_for_holding(
        yahoo_sym: str,
        holding_ccy: str,
        fetched_quotes: dict[str, tuple[float, str | None]],
        warnings: list[str],
    ) -> float | None:
        quote = fetched_quotes.get(yahoo_sym)
        if quote is None:
            return None
        px, quote_ccy = quote
        if quote_ccy is not None and quote_ccy != holding_ccy:
            _append_capped_warning(
                warnings,
                f"Quote {yahoo_sym} returned {quote_ccy} which does not match holding currency {holding_ccy}; skipped to avoid currency mismatch.",
            )
            return None
        return px

    async def _fetch_spot_fx_to_usd(self, ccy: str) -> float | None:
        """Fetch USD-per-1-unit spot FX rate for ``ccy``, preferring inverted ``USDJPY=X`` for JPY."""
        rate: float | None = None
        if ccy == "JPY":
            # Prefer USDJPY=X inverted for 5-digit precision (JPYUSD=X often rounds to 4 decimals).
            try:
                inv_rate = await asyncio.to_thread(self._price_fetcher, "USDJPY=X")
                if inv_rate and math.isfinite(inv_rate) and inv_rate > 1e-9:
                    rate = 1.0 / inv_rate
            except Exception:  # noqa: BLE001
                rate = None
        if rate is None:
            rate = await asyncio.to_thread(self._price_fetcher, f"{ccy}USD=X")
        if rate and math.isfinite(rate) and rate > 1e-9:
            return rate
        return None

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
        *,
        fallback_prices: KnownPriceSnapshot | None = None,
    ) -> SyncResult:
        del force
        warnings: list[str] = []
        updated_holdings = 0
        today_str = datetime.now(UTC).strftime("%Y-%m-%d")

        # 1. Refresh FX rates for all supported display currencies plus any non-USD account/holding currencies
        fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
        currencies_needed = set(SUPPORTED_DISPLAY_CURRENCIES) - {"USD"}
        for acc in repo.list_accounts(active_only=True):
            ccy = _norm_currency(acc.get("currency"))
            if ccy != "USD" and _ISO_CCY_RE.match(ccy):
                currencies_needed.add(ccy)
        holdings = repo.list_latest_holdings(primary_only=False)
        for h in holdings:
            ccy = _norm_currency(h.get("currency"))
            if ccy != "USD" and _ISO_CCY_RE.match(ccy):
                currencies_needed.add(ccy)

        for ccy in sorted(currencies_needed):
            try:
                rate = await self._fetch_spot_fx_to_usd(ccy)
                if rate is not None:
                    repo.upsert_fx_rate(today_str, ccy, "USD", rate, "yfinance")
                    if ccy == "EUR":
                        fx_rate = rate
            except Exception as exc:  # noqa: BLE001
                _append_capped_warning(warnings, f"FX {ccy}/USD degraded to cached rate: {redact_secrets(str(exc))}")

        # 2. Benchmark Series (10y monthly closes cached locally)
        if self._benchmark_fetcher is not None:
            for sym in self.benchmarks:
                try:
                    series = await asyncio.to_thread(self._benchmark_fetcher, sym)
                    for dt_str, close_val in series:
                        repo.upsert_benchmark_price(sym, dt_str, close_val, "USD", "yfinance")
                except Exception as exc:  # noqa: BLE001
                    _append_capped_warning(warnings, f"Benchmark {sym} skipped: {redact_secrets(str(exc))}")

        # 3. Refresh Latest Holding Prices (preserving ALL holdings per updated account!)
        # Options, cash markers, individual bonds, and synthetic prefixes are excluded from Yahoo quoting.
        fetched_quotes = await self._fetch_quotes_deduped(holdings, max_tickers=None, warnings=warnings)

        # Resolve per-holding matched quotes (strict currency match when Yahoo reports currency)
        matched_price_by_idx: dict[int, float] = {}
        accounts_to_advance: set[str] = set()
        for idx, h in enumerate(holdings):
            if not is_market_quoteable_holding(h):
                continue
            yahoo_sym = normalize_ticker_for_yahoo(str(h.get("normalized_ticker") or ""))
            ccy = _norm_currency(h.get("currency"))
            px = self._match_quote_for_holding(yahoo_sym, ccy, fetched_quotes, warnings)
            if px is not None:
                matched_price_by_idx[idx] = px
                accounts_to_advance.add(str(h["account_id"]))

        acct_max_date: dict[str, str] = {}
        for h in holdings:
            aid = str(h["account_id"])
            dt = str(h.get("as_of_date") or "")
            if dt > acct_max_date.get(aid, ""):
                acct_max_date[aid] = dt

        remaining_unpriced: list[dict[str, Any]] = []
        with repo.connect() as conn:
            live_snap = repo.snapshot_known_holding_prices(conn=conn)
            for idx, h in enumerate(holdings):
                aid = str(h["account_id"])
                if aid not in accounts_to_advance:
                    if is_unpriced_holding(h):
                        remaining_unpriced.append(h)
                    continue
                norm = str(h["normalized_ticker"])
                ccy = _norm_currency(h.get("currency"))
                is_option = _is_option_holding(h)
                target_date = max(today_str, acct_max_date.get(aid, today_str))
                matched_px = matched_price_by_idx.get(idx)
                did_update_holding = False
                if matched_px is not None:
                    price_local = matched_px
                    src = "market_data"
                    mv_local = float(h["quantity"]) * price_local
                    if not math.isfinite(mv_local):
                        _append_capped_warning(warnings, f"Quote {norm} valuation overflowed finite bounds; kept prior price.")
                        price_local = float(h["market_price_local"] or 0.0)
                        src = h["source"]
                        prior_mv = float(h.get("market_value_local") or 0.0)
                        mv_local = prior_mv if math.isfinite(prior_mv) else 0.0
                    else:
                        did_update_holding = True
                else:
                    price_local = float(h["market_price_local"] or 0.0)
                    src = h["source"]
                    resolved_via_fallback = False
                    if is_unpriced_holding(h):
                        prior = repo.get_last_known_price(
                            norm,
                            ccy,
                            account_id=aid,
                            pre_snapshot=fallback_prices,
                            live_snapshot=live_snap,
                            conn=conn,
                        )
                        if prior is not None:
                            cand_mv = float(h["quantity"]) * prior[0]
                            if math.isfinite(cand_mv):
                                price_local = prior[0]
                                resolved_via_fallback = True
                                did_update_holding = True
                                date_suffix = f" from {prior[1]}" if prior[1] else ""
                                _append_capped_warning(
                                    warnings,
                                    f"Quote {norm} unavailable; fell back to last known price {price_local:.4f} {ccy}{date_suffix}.",
                                )
                            else:
                                _append_capped_warning(
                                    warnings,
                                    f"{norm} ({ccy}) fallback valuation overflowed finite bounds; kept $0.00.",
                                )
                        else:
                            _append_capped_warning(
                                warnings,
                                f"Quote {norm} unavailable and no prior price in ledger; kept $0.00.",
                            )
                    elif not norm.startswith(PRESERVE_PREFIXES) and not is_option and not _is_cash_holding(h) and not _is_bond_holding(h):
                        _append_capped_warning(warnings, f"Carried forward {norm} at prior price {price_local:.4f}")
                    prior_mv = float(h.get("market_value_local") or 0.0)
                    if not resolved_via_fallback and math.isfinite(prior_mv) and abs(prior_mv) > 1e-9:
                        mv_local = prior_mv
                    else:
                        mv_local = float(h["quantity"]) * price_local
                mv_usd, fx_warn = repo.convert_to_usd(mv_local, ccy)
                if fx_warn:
                    _append_capped_warning(warnings, fx_warn)
                mv_eur = mv_usd / fx_rate if (math.isfinite(fx_rate) and fx_rate > 1e-9) else mv_usd
                if not (
                    math.isfinite(price_local)
                    and math.isfinite(mv_local)
                    and math.isfinite(mv_usd)
                    and math.isfinite(mv_eur)
                ):
                    _append_capped_warning(
                        warnings,
                        f"Holding {norm} ({ccy}) valuation overflowed finite bounds during carry-forward; retained prior finite values.",
                    )
                    did_update_holding = False
                    src = h["source"]
                    raw_px = float(h.get("market_price_local") or 0.0)
                    raw_mv = float(h.get("market_value_local") or 0.0)
                    raw_usd = float(h.get("market_value_usd") or 0.0)
                    raw_eur = float(h.get("market_value_eur") or 0.0)
                    price_local = raw_px if math.isfinite(raw_px) else 0.0
                    mv_local = raw_mv if math.isfinite(raw_mv) else 0.0
                    mv_usd = raw_usd if math.isfinite(raw_usd) else 0.0
                    mv_eur = raw_eur if math.isfinite(raw_eur) else 0.0

                repo.upsert_holding(
                    {
                        **h,
                        "as_of_date": target_date,
                        "market_price_local": round(price_local, 6),
                        "market_value_local": round(mv_local, 2),
                        "market_value_usd": round(mv_usd, 2),
                        "market_value_eur": round(mv_eur, 2),
                        "source": src,
                    },
                    conn=conn,
                )
                if did_update_holding:
                    updated_holdings += 1

        if remaining_unpriced:
            fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                repo,
                remaining_unpriced,
                pre_snapshot=fallback_prices,
                reason="Yahoo quote unavailable",
            )
            updated_holdings += fb_updated
            for w in fb_warnings:
                _append_capped_warning(warnings, w)

        return SyncResult(
            institution_id=institution["id"],
            status="ok",
            holdings_updated=updated_holdings,
            warnings=warnings,
            synced_at=utc_now_iso(),
        )

    async def sync_historical_prices(
        self,
        repo: LedgerRepository,
        *,
        start_date: str = "2020-01-01",
        include_benchmarks: bool = True,
    ) -> dict[str, Any]:
        """Fetch historical monthly FX rates, security prices, stock splits, and benchmarks back to `start_date`."""
        warnings: list[str] = []
        try:
            start_dt = date.fromisoformat(str(start_date).strip()[:10])
        except ValueError:
            start_dt = date(2020, 1, 1)
        if start_dt < date(1970, 1, 1):
            start_dt = date(1970, 1, 1)
        # Fetch 1 month earlier so the first reconstructed month-end has a valid prior price/FX anchor.
        anchor_start = (start_dt - timedelta(days=35)).isoformat()

        fx_points_added = 0
        security_price_points_added = 0
        splits_added = 0
        tickers_fetched = 0
        benchmarks_updated = 0

        # 1. Historical FX for all supported display currencies + non-USD accounts/holdings/properties/mortgages
        currencies_needed: set[str] = set(SUPPORTED_DISPLAY_CURRENCIES) - {"USD"}
        for acc in repo.list_accounts(active_only=True):
            ccy = _norm_currency(acc.get("currency"))
            if ccy != "USD" and _ISO_CCY_RE.match(ccy):
                currencies_needed.add(ccy)
        for h in repo.list_all_holdings_history(primary_only=False):
            ccy = _norm_currency(h.get("currency"))
            if ccy != "USD" and _ISO_CCY_RE.match(ccy):
                currencies_needed.add(ccy)
        for row in [*repo.list_account_balance_history(), *repo.list_property_valuations()]:
            ccy = _norm_currency(row.get("currency"))
            if ccy != "USD" and _ISO_CCY_RE.match(ccy):
                currencies_needed.add(ccy)
        # Sold properties still count toward history before their sale date
        for prop in repo.list_properties_with_mortgages(active_only=False):
            p_ccy = _norm_currency(prop.get("currency"))
            if p_ccy != "USD" and _ISO_CCY_RE.match(p_ccy):
                currencies_needed.add(p_ccy)
            for m in prop.get("mortgages", []):
                m_ccy = _norm_currency(m.get("currency"))
                if m_ccy != "USD" and _ISO_CCY_RE.match(m_ccy):
                    currencies_needed.add(m_ccy)

        if self._fx_history_fetcher is not None:
            for ccy in sorted(currencies_needed):
                try:
                    series: list[tuple[str, float]] = []
                    if ccy == "JPY":
                        try:
                            inv_series = await asyncio.to_thread(self._fx_history_fetcher, "USDJPY=X", anchor_start)
                            series = [(dt_s, 1.0 / px) for dt_s, px in inv_series if math.isfinite(px) and px > 1e-9]
                        except Exception:  # noqa: BLE001
                            series = []
                    if not series:
                        series = await asyncio.to_thread(self._fx_history_fetcher, f"{ccy}USD=X", anchor_start)
                    rows = [(dt_s, ccy, "USD", px, "yfinance_hist") for dt_s, px in series]
                    fx_points_added += repo.upsert_fx_rates_bulk(rows)
                except Exception as exc:  # noqa: BLE001
                    _append_capped_warning(
                        warnings,
                        f"Historical FX {ccy}/USD skipped: {redact_secrets(str(exc))}",
                    )

        # 2. Benchmarks (10y+ / back to DEFAULT_HISTORY_FETCH_START)
        if include_benchmarks and self._benchmark_fetcher is not None:
            for sym in self.benchmarks:
                try:
                    series = await asyncio.to_thread(self._benchmark_fetcher, sym)
                    for dt_str, close_val in series:
                        repo.upsert_benchmark_price(sym, dt_str, close_val, "USD", "yfinance")
                    if series:
                        benchmarks_updated += 1
                except Exception as exc:  # noqa: BLE001
                    _append_capped_warning(warnings, f"Benchmark {sym} skipped: {redact_secrets(str(exc))}")

        # 3. Historical split-adjusted monthly Close + exact Stock Splits for all quoteable tickers
        symbol_expected_ccy: dict[str, set[str]] = {}
        for h in repo.list_all_holdings_history(primary_only=True):
            if not is_market_quoteable_holding(h):
                continue
            yahoo_sym = normalize_ticker_for_yahoo(str(h.get("normalized_ticker") or h.get("ticker") or ""))
            if yahoo_sym and ".." not in yahoo_sym and _SAFE_YAHOO_SYMBOL_RE.match(yahoo_sym):
                symbol_expected_ccy.setdefault(yahoo_sym, set()).add(_norm_currency(h.get("currency")))

        for lot in repo.list_all_tax_lots(primary_only=True):
            raw_sym = str(lot.get("normalized_ticker") or "").strip().upper()
            if not raw_sym or raw_sym.startswith(PRESERVE_PREFIXES) or _OCC_OPTION_RE.match(raw_sym):
                continue
            yahoo_sym = normalize_ticker_for_yahoo(raw_sym)
            if yahoo_sym and ".." not in yahoo_sym and _SAFE_YAHOO_SYMBOL_RE.match(yahoo_sym):
                symbol_expected_ccy.setdefault(yahoo_sym, set()).add(_norm_currency(lot.get("currency")))

        for tx in repo.list_transactions(tx_types=["buy", "sell", "trade"]):
            raw_sym = str(tx.get("normalized_ticker") or tx.get("merchant") or "").strip().upper()
            if not raw_sym or " " in raw_sym or raw_sym.startswith(PRESERVE_PREFIXES) or _OCC_OPTION_RE.match(raw_sym):
                continue
            yahoo_sym = normalize_ticker_for_yahoo(raw_sym)
            if yahoo_sym and ".." not in yahoo_sym and _SAFE_YAHOO_SYMBOL_RE.match(yahoo_sym):
                symbol_expected_ccy.setdefault(yahoo_sym, set()).add(_norm_currency(tx.get("currency")))

        symbols_to_fetch = sorted(symbol_expected_ccy.keys())
        if len(symbols_to_fetch) > MAX_HISTORY_TICKERS:
            omitted = len(symbols_to_fetch) - MAX_HISTORY_TICKERS
            _append_capped_warning(
                warnings,
                f"Historical security price fetch capped at {MAX_HISTORY_TICKERS} tickers ({omitted} omitted).",
            )
            symbols_to_fetch = symbols_to_fetch[:MAX_HISTORY_TICKERS]

        if self._security_history_fetcher is not None:
            for yahoo_sym in symbols_to_fetch:
                try:
                    payload = await asyncio.to_thread(self._security_history_fetcher, yahoo_sym, anchor_start)
                    quote_ccy = payload.get("currency")
                    expected_ccys = symbol_expected_ccy.get(yahoo_sym, set())
                    if quote_ccy and expected_ccys and quote_ccy not in expected_ccys:
                        _append_capped_warning(
                            warnings,
                            f"Historical prices for {yahoo_sym} returned {quote_ccy} (expected {', '.join(sorted(expected_ccys))}); skipped.",
                        )
                        continue
                    resolved_ccy = quote_ccy or (next(iter(expected_ccys)) if expected_ccys else "USD")
                    price_rows = [
                        (yahoo_sym, dt_s, close_px, adj_px, resolved_ccy, "yfinance")
                        for dt_s, close_px, adj_px in (payload.get("prices") or [])
                    ]
                    split_rows = [
                        (yahoo_sym, sp_dt, ratio, "yfinance")
                        for sp_dt, ratio in (payload.get("splits") or [])
                    ]
                    if price_rows:
                        security_price_points_added += repo.upsert_security_prices_bulk(price_rows)
                        tickers_fetched += 1
                    if split_rows:
                        splits_added += repo.upsert_security_splits_bulk(split_rows)
                except Exception as exc:  # noqa: BLE001
                    _append_capped_warning(
                        warnings,
                        f"Historical prices for {yahoo_sym} unavailable: {redact_secrets(str(exc))}",
                    )

        return {
            "status": "ok",
            "start_date": start_dt.isoformat(),
            "fx_points_added": fx_points_added,
            "security_price_points_added": security_price_points_added,
            "splits_added": splits_added,
            "tickers_fetched": tickers_fetched,
            "benchmarks_updated": benchmarks_updated,
            "warnings": warnings,
        }

    async def resolve_unpriced_holdings(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        *,
        unpriced_holdings: list[dict[str, Any]],
        fallback_prices: KnownPriceSnapshot | None = None,
    ) -> SyncResult:
        """Targeted fast path: quote only recent unpriced tickers (+ missing FX) in-place, with offline fallback.

        Updates each resolved holding in-place on its existing `as_of_date` so sibling rows are never
        cloned or shadowed, T-1 broker stale-holding cleanup stays intact, and historical statements
        older than `HISTORICAL_SPOT_MAX_AGE_DAYS` are never stamped with today's live spot price.
        """
        warnings: list[str] = []
        updated_holdings = 0
        today_str = datetime.now(UTC).strftime("%Y-%m-%d")

        targets = [h for h in unpriced_holdings if is_unpriced_holding(h)]
        if not targets:
            return SyncResult(
                institution_id=institution["id"],
                status="ok",
                holdings_updated=0,
                warnings=[],
                synced_at=utc_now_iso(),
            )

        # Partition recent holdings vs out-of-window snapshots (> 7d old or > 2d future).
        # Out-of-window rows skip live spot quoting and flow separately to bounded offline fallback (`max_as_of_date`).
        spot_targets: list[dict[str, Any]] = []
        out_of_window_targets: list[dict[str, Any]] = []
        for h in targets:
            orig_date = str(h.get("as_of_date") or "")
            if _is_within_spot_window(orig_date, today_str):
                spot_targets.append(h)
            else:
                out_of_window_targets.append(h)
                norm = str(h.get("normalized_ticker") or h.get("ticker") or "").strip()
                _append_capped_warning(
                    warnings,
                    f"{norm} ({orig_date}) is outside the live spot quote window "
                    f"(> {HISTORICAL_SPOT_MAX_AGE_DAYS}d old or > 2d future); "
                    "skipped live spot quote and checked bounded offline fallback.",
                )

        spot_still_unpriced: list[dict[str, Any]] = []

        if spot_targets:
            # 1. Fetch FX only for currencies missing a real (non-fallback) cached rate (holding + parent account currency)
            fx_rate, eur_src = repo.get_latest_fx_rate("EUR", "USD")
            missing_ccys: set[str] = set()
            if eur_src in {"missing", "fallback"}:
                missing_ccys.add("EUR")
            target_acct_ids = {str(h["account_id"]) for h in spot_targets}
            acct_ccy_by_id = {
                str(a["id"]): _norm_currency(a.get("currency"))
                for a in repo.list_accounts(active_only=True)
                if str(a["id"]) in target_acct_ids
            }
            for h in spot_targets:
                for ccy in (_norm_currency(h.get("currency")), acct_ccy_by_id.get(str(h["account_id"]), "USD")):
                    if ccy != "USD" and _ISO_CCY_RE.match(ccy):
                        _, ccy_src = repo.get_latest_fx_rate(ccy, "USD")
                        if ccy_src in {"missing", "fallback"}:
                            missing_ccys.add(ccy)
            for ccy in sorted(missing_ccys):
                try:
                    rate = await self._fetch_spot_fx_to_usd(ccy)
                    if rate is not None:
                        repo.upsert_fx_rate(today_str, ccy, "USD", rate, "yfinance")
                        if ccy == "EUR":
                            fx_rate = rate
                except Exception as exc:  # noqa: BLE001
                    _append_capped_warning(warnings, f"FX {ccy}/USD degraded to cached rate: {redact_secrets(str(exc))}")

            # 2. Fetch Yahoo quotes strictly for distinct quoteable unpriced tickers (bounded)
            fetched_quotes = await self._fetch_quotes_deduped(
                spot_targets,
                max_tickers=MAX_AUTO_QUOTE_TICKERS,
                warnings=warnings,
            )

            # 3. Apply fresh Yahoo prices IN PLACE on each holding's existing `as_of_date`
            with repo.connect() as conn:
                for row in spot_targets:
                    norm = str(row["normalized_ticker"])
                    ccy = _norm_currency(row.get("currency"))
                    price_local: float | None = None
                    if is_market_quoteable_holding(row):
                        yahoo_sym = normalize_ticker_for_yahoo(norm)
                        price_local = self._match_quote_for_holding(yahoo_sym, ccy, fetched_quotes, warnings)
                    if price_local is None:
                        spot_still_unpriced.append(row)
                        continue

                    mv_local = float(row["quantity"]) * price_local
                    mv_usd, fx_warn = repo.convert_to_usd(mv_local, ccy)
                    if fx_warn:
                        _append_capped_warning(warnings, fx_warn)
                    mv_eur = mv_usd / fx_rate if (math.isfinite(fx_rate) and fx_rate > 1e-9) else mv_usd
                    if not (math.isfinite(mv_local) and math.isfinite(mv_usd) and math.isfinite(mv_eur)):
                        _append_capped_warning(
                            warnings,
                            f"Quote {norm} ({ccy}) valuation overflowed finite bounds; fell back offline.",
                        )
                        spot_still_unpriced.append(row)
                        continue

                    repo.upsert_holding(
                        {
                            **row,
                            "market_price_local": round(price_local, 6),
                            "market_value_local": round(mv_local, 2),
                            "market_value_usd": round(mv_usd, 2),
                            "market_value_eur": round(mv_eur, 2),
                            "source": "market_data",
                        },
                        conn=conn,
                    )
                    updated_holdings += 1

        # 4. Offline last-known-price fallback with distinct reasons for spot failures vs out-of-window rows
        if spot_still_unpriced:
            fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                repo,
                spot_still_unpriced,
                pre_snapshot=fallback_prices,
                reason="Yahoo quote unavailable",
            )
            updated_holdings += fb_updated
            for w in fb_warnings:
                _append_capped_warning(warnings, w)

        if out_of_window_targets:
            fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                repo,
                out_of_window_targets,
                pre_snapshot=fallback_prices,
                reason=f"outside live spot window (> {HISTORICAL_SPOT_MAX_AGE_DAYS}d old or > 2d future)",
            )
            updated_holdings += fb_updated
            for w in fb_warnings:
                _append_capped_warning(warnings, w)

        return SyncResult(
            institution_id=institution["id"],
            status="ok",
            holdings_updated=updated_holdings,
            warnings=warnings,
            synced_at=utc_now_iso(),
        )
