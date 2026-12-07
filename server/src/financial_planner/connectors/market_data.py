"""Daily market quotes, FX rates, and benchmark price connector (GLOBAL, no VPN)."""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from ..db.repository import LedgerRepository, utc_now_iso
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
PRESERVE_PREFIXES = ("CASH:", "MANUAL:", "TR-", "OPT:")
_OPTION_RAW_CLASSES = frozenset({"OPT", "FOP", "OPTION", "OPTIONS", "DERIVATIVE"})


KnownPriceSnapshot = dict[tuple[str | None, str, str], tuple[float, str, str]]


def _is_option_holding(holding: dict[str, Any]) -> bool:
    """Return True when a holding is an options contract by ticker prefix, category, or persisted raw asset class."""
    return (
        str(holding.get("normalized_ticker") or "").strip().upper().startswith("OPT:")
        or str(holding.get("asset_category") or "").strip().lower() == "options"
        or str(holding.get("raw_asset_class") or "").strip().upper() in _OPTION_RAW_CLASSES
    )


def is_unpriced_holding(holding: dict[str, Any]) -> bool:
    """Return True when a non-zero non-cash, non-option holding lacks a positive market price and value."""
    qty = float(holding.get("quantity") or 0.0)
    if not math.isfinite(qty) or abs(qty) <= 1e-9:
        return False
    norm = str(holding.get("normalized_ticker") or "").strip().upper()
    if not norm or norm.startswith("CASH:") or _is_option_holding(holding):
        return False
    px = float(holding.get("market_price_local") or 0.0)
    mv = float(holding.get("market_value_local") or 0.0)
    return (not math.isfinite(px) or px <= 1e-9) and (not math.isfinite(mv) or abs(mv) <= 1e-9)


def is_market_quoteable_holding(holding: dict[str, Any]) -> bool:
    """Return True when a holding can be quoted via Yahoo Finance (`market_data_global`)."""
    norm = str(holding.get("normalized_ticker") or "").strip().upper()
    if not norm or norm.startswith(PRESERVE_PREFIXES):
        return False
    return not _is_option_holding(holding)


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

    def _add_warn(inst_id: str | None, msg: str) -> None:
        if msg not in warnings:
            warnings.append(msg)
        if inst_id:
            bucket = warnings_by_inst.setdefault(inst_id, [])
            if msg not in bucket:
                bucket.append(msg)

    with repo.connect() as conn:
        live_snap = repo.snapshot_known_holding_prices(conn=conn)
        for h in unpriced_holdings:
            if not is_unpriced_holding(h):
                continue
            norm = str(h.get("normalized_ticker") or h.get("ticker") or "").strip()
            ccy = str(h.get("currency") or "USD").strip().upper()
            acct_id = str(h["account_id"])
            inst_id = str(h.get("institution_id") or "").strip() or None
            prior = repo.get_last_known_price(
                norm,
                ccy,
                account_id=acct_id,
                pre_snapshot=pre_snapshot,
                live_snapshot=live_snap,
                conn=conn,
            )
            if prior is None:
                _add_warn(
                    inst_id,
                    f"{norm} ({ccy}) has no market price ({reason}) and no prior price in ledger; kept $0.00.",
                )
                continue

            prior_px, prior_date, _prior_src = prior
            mv_local = float(h["quantity"]) * prior_px
            mv_usd, fx_warn = repo.convert_to_usd(mv_local, ccy)
            if fx_warn:
                _add_warn(inst_id, fx_warn)
            mv_eur = mv_usd / fx_rate if (math.isfinite(fx_rate) and fx_rate > 1e-9) else mv_usd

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
                inst_id,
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
        *,
        fallback_prices: KnownPriceSnapshot | None = None,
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
                if rate and math.isfinite(rate) and rate > 1e-9:
                    repo.upsert_fx_rate(today_str, ccy, "USD", rate, "yfinance")
                    if ccy == "EUR":
                        fx_rate = rate
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"FX {ccy}/USD degraded to cached rate: {redact_secrets(str(exc))}")

        # 2. Benchmark Series (5y monthly closes cached locally)
        for sym in self.benchmarks:
            try:
                series = await asyncio.to_thread(self._benchmark_fetcher, sym)
                for dt_str, close_val in series:
                    repo.upsert_benchmark_price(sym, dt_str, close_val, "USD", "yfinance")
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"Benchmark {sym} skipped: {redact_secrets(str(exc))}")

        # 3. Refresh Latest Holding Prices (preserving ALL holdings per updated account!)
        # Options contracts are excluded from Yahoo equity quoting because Yahoo returns
        # per-share premiums while holdings store contract quantities and contract values.
        unique_symbols = {
            h["normalized_ticker"]: normalize_ticker_for_yahoo(h["normalized_ticker"])
            for h in holdings
            if is_market_quoteable_holding(h)
        }
        fetched_prices: dict[str, float] = {}
        for norm_ticker, yahoo_sym in unique_symbols.items():
            try:
                px = await asyncio.to_thread(self._price_fetcher, yahoo_sym)
                if px and math.isfinite(px) and px > 1e-9:
                    fetched_prices[norm_ticker] = px
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"Quote {norm_ticker} unavailable (kept prior price): {redact_secrets(str(exc))}")

        # Track which accounts got at least one fresh quote so we carry forward ALL positions
        # in those accounts to `target_date` — preventing unquoted/CASH/MANUAL rows from vanishing!
        accounts_to_advance = {
            h["account_id"]
            for h in holdings
            if h["normalized_ticker"] in fetched_prices and not _is_option_holding(h)
        }
        acct_max_date: dict[str, str] = {}
        for h in holdings:
            aid = str(h["account_id"])
            dt = str(h.get("as_of_date") or "")
            if dt > acct_max_date.get(aid, ""):
                acct_max_date[aid] = dt

        remaining_unpriced: list[dict[str, Any]] = []
        with repo.connect() as conn:
            live_snap = repo.snapshot_known_holding_prices(conn=conn)
            for h in holdings:
                aid = str(h["account_id"])
                if aid not in accounts_to_advance:
                    if is_unpriced_holding(h):
                        remaining_unpriced.append(h)
                    continue
                norm = h["normalized_ticker"]
                ccy = str(h.get("currency") or "USD").strip().upper()
                is_option = _is_option_holding(h)
                target_date = max(today_str, acct_max_date.get(aid, today_str))
                if norm in fetched_prices and not is_option:
                    price_local = fetched_prices[norm]
                    src = "market_data"
                    updated_holdings += 1
                    mv_local = float(h["quantity"]) * price_local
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
                            price_local = prior[0]
                            resolved_via_fallback = True
                            updated_holdings += 1
                            date_suffix = f" from {prior[1]}" if prior[1] else ""
                            warnings.append(
                                f"Quote {norm} unavailable; fell back to last known price {price_local:.4f} {ccy}{date_suffix}."
                            )
                        else:
                            warnings.append(
                                f"Quote {norm} unavailable and no prior price in ledger; kept $0.00."
                            )
                    elif not norm.startswith(PRESERVE_PREFIXES) and not is_option:
                        warnings.append(f"Carried forward {norm} at prior price {price_local:.4f}")
                    prior_mv = float(h.get("market_value_local") or 0.0)
                    if not resolved_via_fallback and math.isfinite(prior_mv) and abs(prior_mv) > 1e-9:
                        mv_local = prior_mv
                    else:
                        mv_local = float(h["quantity"]) * price_local
                mv_usd, fx_warn = repo.convert_to_usd(mv_local, ccy)
                if fx_warn:
                    warnings.append(fx_warn)
                mv_eur = mv_usd / fx_rate if (math.isfinite(fx_rate) and fx_rate > 1e-9) else mv_usd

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

        if remaining_unpriced:
            fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                repo,
                remaining_unpriced,
                pre_snapshot=fallback_prices,
                reason="Yahoo quote unavailable",
            )
            updated_holdings += fb_updated
            for w in fb_warnings:
                if w not in warnings:
                    warnings.append(w)

        return SyncResult(
            institution_id=institution["id"],
            status="ok",
            holdings_updated=updated_holdings,
            warnings=warnings,
            synced_at=utc_now_iso(),
        )

    async def resolve_unpriced_holdings(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        *,
        unpriced_holdings: list[dict[str, Any]],
        fallback_prices: KnownPriceSnapshot | None = None,
    ) -> SyncResult:
        """Targeted fast path: fetch Yahoo quotes only for unpriced tickers (+ missing FX), with last-known fallback."""
        warnings: list[str] = []
        updated_holdings = 0
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        targets = [h for h in unpriced_holdings if is_unpriced_holding(h)]
        if not targets:
            return SyncResult(
                institution_id=institution["id"],
                status="ok",
                holdings_updated=0,
                warnings=[],
                synced_at=utc_now_iso(),
            )

        # 1. Fetch FX only for currencies missing from fx_rates
        fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
        missing_ccys: set[str] = set()
        if not repo.list_fx_rates("EUR", "USD"):
            missing_ccys.add("EUR")
        for h in targets:
            ccy = str(h.get("currency") or "USD").strip().upper()
            if ccy != "USD" and not repo.list_fx_rates(ccy, "USD"):
                missing_ccys.add(ccy)
        for ccy in sorted(missing_ccys):
            try:
                rate = await asyncio.to_thread(self._price_fetcher, f"{ccy}USD=X")
                if rate and math.isfinite(rate) and rate > 1e-9:
                    repo.upsert_fx_rate(today_str, ccy, "USD", rate, "yfinance")
                    if ccy == "EUR":
                        fx_rate = rate
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"FX {ccy}/USD degraded to cached rate: {redact_secrets(str(exc))}")

        # 2. Fetch Yahoo quotes strictly for distinct quoteable unpriced tickers
        unique_symbols = {
            h["normalized_ticker"]: normalize_ticker_for_yahoo(h["normalized_ticker"])
            for h in targets
            if is_market_quoteable_holding(h)
        }
        fetched_prices: dict[str, float] = {}
        for norm_ticker, yahoo_sym in unique_symbols.items():
            try:
                px = await asyncio.to_thread(self._price_fetcher, yahoo_sym)
                if px and math.isfinite(px) and px > 1e-9:
                    fetched_prices[norm_ticker] = px
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"Quote {norm_ticker} unavailable: {redact_secrets(str(exc))}")

        # 3. Apply fresh Yahoo prices (preserving sibling holdings if an account's as_of_date advances)
        unpriced_keys = {(str(h["account_id"]), str(h["normalized_ticker"])) for h in targets}
        quoted_accounts = {
            str(h["account_id"])
            for h in targets
            if h["normalized_ticker"] in fetched_prices
        }

        all_latest = repo.list_latest_holdings(primary_only=False) if quoted_accounts else []
        by_account: dict[str, list[dict[str, Any]]] = {}
        for row in all_latest:
            aid = str(row["account_id"])
            if aid in quoted_accounts:
                by_account.setdefault(aid, []).append(row)

        still_unpriced: list[dict[str, Any]] = []
        with repo.connect() as conn:
            live_snap = repo.snapshot_known_holding_prices(conn=conn)
            for aid, acct_rows in by_account.items():
                acct_max_date = max(str(r.get("as_of_date") or "") for r in acct_rows)
                target_date = max(today_str, acct_max_date)
                advancing_date = target_date != acct_max_date
                for row in acct_rows:
                    norm = str(row["normalized_ticker"])
                    ccy = str(row.get("currency") or "USD").strip().upper()
                    is_target = (aid, norm) in unpriced_keys
                    if is_target and norm in fetched_prices:
                        price_local = fetched_prices[norm]
                        mv_local = float(row["quantity"]) * price_local
                        mv_usd, fx_warn = repo.convert_to_usd(mv_local, ccy)
                        if fx_warn:
                            warnings.append(fx_warn)
                        mv_eur = mv_usd / fx_rate if (math.isfinite(fx_rate) and fx_rate > 1e-9) else mv_usd
                        repo.upsert_holding(
                            {
                                **row,
                                "as_of_date": target_date,
                                "market_price_local": round(price_local, 6),
                                "market_value_local": round(mv_local, 2),
                                "market_value_usd": round(mv_usd, 2),
                                "market_value_eur": round(mv_eur, 2),
                                "source": "market_data",
                            },
                            conn=conn,
                        )
                        updated_holdings += 1
                    elif advancing_date:
                        # Carry forward sibling rows to `target_date` so they never vanish
                        price_local = float(row["market_price_local"] or 0.0)
                        resolved_via_fallback = False
                        if is_target and is_unpriced_holding(row):
                            prior = repo.get_last_known_price(
                                norm,
                                ccy,
                                account_id=aid,
                                pre_snapshot=fallback_prices,
                                live_snapshot=live_snap,
                                conn=conn,
                            )
                            if prior is not None:
                                price_local = prior[0]
                                resolved_via_fallback = True
                                updated_holdings += 1
                                date_suffix = f" from {prior[1]}" if prior[1] else ""
                                warnings.append(
                                    f"{norm} missing market price (Yahoo quote unavailable); fell back to last known price {price_local:.4f} {ccy}{date_suffix}."
                                )
                            else:
                                warnings.append(
                                    f"{norm} ({ccy}) has no market price (Yahoo quote unavailable) and no prior price in ledger; kept $0.00."
                                )
                        prior_mv = float(row.get("market_value_local") or 0.0)
                        if not resolved_via_fallback and math.isfinite(prior_mv) and abs(prior_mv) > 1e-9:
                            mv_local = prior_mv
                        else:
                            mv_local = float(row["quantity"]) * price_local
                        mv_usd, fx_warn = repo.convert_to_usd(mv_local, ccy)
                        if fx_warn:
                            warnings.append(fx_warn)
                        mv_eur = mv_usd / fx_rate if (math.isfinite(fx_rate) and fx_rate > 1e-9) else mv_usd
                        repo.upsert_holding(
                            {
                                **row,
                                "as_of_date": target_date,
                                "market_price_local": round(price_local, 6),
                                "market_value_local": round(mv_local, 2),
                                "market_value_usd": round(mv_usd, 2),
                                "market_value_eur": round(mv_eur, 2),
                                "source": row["source"],
                            },
                            conn=conn,
                        )
                    elif is_target:
                        still_unpriced.append(row)

        for h in targets:
            if str(h["account_id"]) not in by_account:
                still_unpriced.append(h)

        # 4. Offline last-known-price fallback for any holdings not quoted by Yahoo
        if still_unpriced:
            fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                repo,
                still_unpriced,
                pre_snapshot=fallback_prices,
                reason="Yahoo quote unavailable",
            )
            updated_holdings += fb_updated
            for w in fb_warnings:
                if w not in warnings:
                    warnings.append(w)

        return SyncResult(
            institution_id=institution["id"],
            status="ok",
            holdings_updated=updated_holdings,
            warnings=warnings,
            synced_at=utc_now_iso(),
        )
