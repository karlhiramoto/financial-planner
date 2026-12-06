"""Daily market quotes, FX rates, and benchmark price connector (GLOBAL, no VPN)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Any, Callable

from ..db.repository import LedgerRepository, utc_now_iso
from .base import HealthStatus, SyncResult

DEFAULT_BENCHMARKS = ["^GSPC", "^NDX", "VT", "VGK", "AGG"]

EXCHANGE_SUFFIX_MAP = {
    "BME": ".MC",   # Bolsa de Madrid (Spain)
    "ETR": ".DE",   # XETRA (Germany)
    "AMS": ".AS",   # Euronext Amsterdam
    "EPA": ".PA",   # Euronext Paris
    "LON": ".L",    # London Stock Exchange
    "BIT": ".MI",   # Borsa Italiana
    "SWX": ".SW",   # SIX Swiss Exchange
}

PRESERVED_YAHOO_EXCHANGE_SUFFIXES: tuple[str, ...] = (
    ".MC",
    ".DE",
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

STRIP_PREFIXES = {"MUTF", "NYSE", "NASDAQ", "NYSEARCA", "BATS", "ARCA", "AMEX"}
PRESERVE_PREFIXES = ("CASH:", "MANUAL:", "TR-", "OPT:")


_SHARE_CLASS_SPACE_RE = re.compile(r"^([A-Z0-9]+)\s+([A-Z])$")
_US_PREFERRED_RE = re.compile(r"\.PR(?:\.[A-Z]{1,2})?$")
_TOKYO_TICKER_RE = re.compile(r"^\d[A-Z0-9]*\.T$")


def _match_preserved_exchange_suffix(symbol: str) -> str | None:
    """Return the preserved foreign Yahoo Finance suffix if `symbol` ends with one."""
    for sfx in PRESERVED_YAHOO_EXCHANGE_SUFFIXES:
        if symbol.endswith(sfx) and len(symbol) > len(sfx):
            if sfx == ".T" and not _TOKYO_TICKER_RE.match(symbol):
                return None
            return sfx
    return None


def normalize_ticker_for_yahoo(raw_ticker: str) -> str:
    """Normalize Google Finance / broker tickers into Yahoo Finance symbols.

    Preserves synthetic non-market prefixes (`CASH:`, `MANUAL:`, `TR-`, `OPT:`) verbatim
    and retains known foreign Yahoo Finance exchange suffixes (e.g. `.MC`, `.L`, `.SW`,
    `.ST`, `.TO`, `.HK`, digit-prefixed `.T`) while converting US share-class and preferred
    dots (`BRK.B` -> `BRK-B`, `BAC.PR.L` -> `BAC-PR-L`, `NYSE:MKC.V` -> `MKC-V`).

    Examples:
        `BME:ANA` or `ANA:BME` -> `ANA.MC`
        `ETR:DBK` -> `DBK.DE`
        `AMS:PHIA` -> `PHIA.AS`
        `LON:BT A` -> `BT-A.L`
        `MUTF:VFIAX` -> `VFIAX`
        `BRK.B` or `BRK B` -> `BRK-B`
        `CASH:EUR` -> `CASH:EUR`
    """
    ticker = raw_ticker.strip().upper()
    if not ticker or ticker.startswith(PRESERVE_PREFIXES):
        return ticker
    had_us_prefix = False
    if ":" in ticker:
        left, right = (part.strip() for part in ticker.split(":", 1))
        if left in EXCHANGE_SUFFIX_MAP:
            base = _SHARE_CLASS_SPACE_RE.sub(r"\1-\2", right).replace(".", "-")
            return f"{base}{EXCHANGE_SUFFIX_MAP[left]}"
        if right in EXCHANGE_SUFFIX_MAP:
            base = _SHARE_CLASS_SPACE_RE.sub(r"\1-\2", left).replace(".", "-")
            return f"{base}{EXCHANGE_SUFFIX_MAP[right]}"
        if left in STRIP_PREFIXES:
            had_us_prefix = True
            ticker = right
        else:
            ticker = right
    ticker = _SHARE_CLASS_SPACE_RE.sub(r"\1-\2", ticker)
    if "." in ticker:
        if had_us_prefix or _US_PREFERRED_RE.search(ticker):
            ticker = ticker.replace(".", "-")
        else:
            matched_suffix = _match_preserved_exchange_suffix(ticker)
            if matched_suffix is not None:
                stem = ticker[: -len(matched_suffix)].replace(".", "-")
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
            and str(h.get("asset_category") or "").strip().lower() != "options"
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
            h["account_id"] for h in holdings if h["normalized_ticker"] in fetched_prices
        }

        with repo.connect() as conn:
            for h in holdings:
                if h["account_id"] not in accounts_to_advance:
                    continue
                norm = h["normalized_ticker"]
                is_option = str(h.get("asset_category") or "").strip().lower() == "options"
                if norm in fetched_prices:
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
