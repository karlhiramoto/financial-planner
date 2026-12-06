"""Daily market quotes, FX rates, and benchmark price connector (GLOBAL, no VPN)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from ..db.repository import LedgerRepository, utc_now_iso
from .base import HealthStatus, SyncResult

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
PRESERVE_PREFIXES = ("CASH:", "MANUAL:", "TR-", "OPT:")
_OPTION_RAW_CLASSES = frozenset({"OPT", "FOP", "OPTION", "OPTIONS", "DERIVATIVE"})


def _is_option_holding(holding: dict[str, Any]) -> bool:
    """Return True when a holding is an options contract by ticker prefix, category, or persisted raw asset class."""
    return (
        str(holding.get("normalized_ticker") or "").strip().upper().startswith("OPT:")
        or str(holding.get("asset_category") or "").strip().lower() == "options"
        or str(holding.get("raw_asset_class") or "").strip().upper() in _OPTION_RAW_CLASSES
    )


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

    Preserves synthetic non-market prefixes (`CASH:`, `MANUAL:`, `TR-`, `OPT:`) verbatim.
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


def _default_price_fetcher(yahoo_symbol: str) -> float | None:
    import yfinance as yf  # noqa: PLC0415

    hist = yf.Ticker(yahoo_symbol).history(period="5d")
    if hist.empty:
        return None
    px = float(hist["Close"].dropna().iloc[-1])
    return px if px > 0 else None


def _default_benchmark_fetcher(symbol: str) -> list[tuple[str, float]]:
    import yfinance as yf  # noqa: PLC0415

    hist = yf.Ticker(symbol).history(period="5y", interval="1mo")
    if hist.empty:
        return []
    out: list[tuple[str, float]] = []
    for idx, row in hist.iterrows():
        close_val = float(row["Close"])
        if close_val > 0:
            out.append((idx.strftime("%Y-%m-%d"), close_val))
    return out


class MarketDataConnector:
    """Fetches daily FX, benchmark series, and holding quotes with offline carry-forward."""

    connector_type = "market_data"

    def __init__(
        self,
        benchmarks: list[str] | None = None,
        price_fetcher: Callable[[str], float | None] | None = None,
        benchmark_fetcher: Callable[[str], list[tuple[str, float]]] | None = None,
    ) -> None:
        self.benchmarks = benchmarks or list(DEFAULT_BENCHMARKS)
        self._price_fetcher = price_fetcher or _default_price_fetcher
        self._benchmark_fetcher = benchmark_fetcher or _default_benchmark_fetcher

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        return HealthStatus(
            institution_id=institution["id"],
            ok=True,
            has_credentials=True,
            message="Public daily market data & FX feed (no credentials required).",
        )

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        del force
        warnings: list[str] = []
        updated_holdings = 0
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # 1. Refresh FX rates for EUR/USD plus any non-USD account/holding currencies
        fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
        currencies_needed = {"EUR"}
        for acc in repo.list_accounts(active_only=True):
            ccy = str(acc["currency"]).upper()
            if ccy != "USD":
                currencies_needed.add(ccy)
        holdings = repo.list_latest_holdings(primary_only=False)
        for h in holdings:
            ccy = str(h["currency"]).upper()
            if ccy != "USD":
                currencies_needed.add(ccy)

        for ccy in sorted(currencies_needed):
            try:
                rate = await asyncio.to_thread(self._price_fetcher, f"{ccy}USD=X")
                if rate and rate > 0:
                    repo.upsert_fx_rate(today_str, ccy, "USD", rate, "yfinance")
                    if ccy == "EUR":
                        fx_rate = rate
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"FX {ccy}/USD degraded to cached rate: {exc}")

        # 2. Benchmark Series (5y monthly closes cached locally)
        for sym in self.benchmarks:
            try:
                series = await asyncio.to_thread(self._benchmark_fetcher, sym)
                for dt_str, close_val in series:
                    repo.upsert_benchmark_price(sym, dt_str, close_val, "USD", "yfinance")
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"Benchmark {sym} skipped: {exc}")

        # 3. Refresh Latest Holding Prices (preserving ALL holdings per updated account!)
        # Options contracts are excluded from Yahoo equity quoting because Yahoo returns
        # per-share premiums while holdings store contract quantities and contract values.
        unique_symbols = {
            h["normalized_ticker"]: normalize_ticker_for_yahoo(h["normalized_ticker"])
            for h in holdings
            if not h["normalized_ticker"].startswith(PRESERVE_PREFIXES)
            and not _is_option_holding(h)
        }
        fetched_prices: dict[str, float] = {}
        for norm_ticker, yahoo_sym in unique_symbols.items():
            try:
                px = await asyncio.to_thread(self._price_fetcher, yahoo_sym)
                if px and px > 0:
                    fetched_prices[norm_ticker] = px
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"Quote {norm_ticker} unavailable (kept prior price): {exc}")

        # Track which accounts got at least one fresh quote so we carry forward ALL positions
        # in those accounts to `today_str` — preventing unquoted/CASH/MANUAL rows from vanishing!
        accounts_to_advance = {
            h["account_id"]
            for h in holdings
            if h["normalized_ticker"] in fetched_prices and not _is_option_holding(h)
        }

        with repo.connect() as conn:
            for h in holdings:
                if h["account_id"] not in accounts_to_advance:
                    continue
                norm = h["normalized_ticker"]
                is_option = _is_option_holding(h)
                if norm in fetched_prices and not is_option:
                    price_local = fetched_prices[norm]
                    src = "market_data"
                    updated_holdings += 1
                    mv_local = float(h["quantity"]) * price_local
                else:
                    price_local = float(h["market_price_local"])
                    src = h["source"]
                    mv_local = (
                        float(h["market_value_local"])
                        if is_option and float(h.get("market_value_local") or 0.0) != 0.0
                        else float(h["quantity"]) * price_local
                    )
                    if not norm.startswith(PRESERVE_PREFIXES) and not is_option:
                        warnings.append(f"Carried forward {norm} at prior price {price_local:.4f}")
                mv_usd, fx_warn = repo.convert_to_usd(mv_local, h["currency"])
                if fx_warn:
                    warnings.append(fx_warn)
                mv_eur = mv_usd / fx_rate if fx_rate > 0 else mv_usd

                repo.upsert_holding(
                    {
                        **h,
                        "as_of_date": today_str,
                        "market_price_local": round(price_local, 6),
                        "market_value_local": round(mv_local, 2),
                        "market_value_usd": round(mv_usd, 2),
                        "market_value_eur": round(mv_eur, 2),
                        "source": src,
                    },
                    conn=conn,
                )

        return SyncResult(
            institution_id=institution["id"],
            status="ok",
            holdings_updated=updated_holdings,
            warnings=warnings,
            synced_at=utc_now_iso(),
        )
