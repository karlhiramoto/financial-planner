"""Deterministic asset-category inference for brokerage holdings (IBKR Flex / MCP).

Maps well-known ETFs, index funds, bond funds, REITs, and description keywords into
the canonical allocation categories aligned with `profile.py`'s default targets
(`S&P 500`, `Growth`, `US Fixed Income`, `International Equity`, `European Equity`,
`REIT`, `Cash`, `Single Stock`).
"""

from __future__ import annotations

import re

from .market_data import normalize_ticker_for_yahoo

GENERIC_ASSET_CATEGORIES: frozenset[str] = frozenset(
    {
        "",
        "uncategorized",
        "equity",
        "equities",
        "etf",
        "etfs",
        "etn",
        "etns",
        "etp",
        "etps",
        "stk",
        "stock",
        "stocks",
        "fund",
        "funds",
        "mutual_fund",
        "mutual fund",
        "mutualfund",
        "cef",
        "closed_end_fund",
        "closed end fund",
        "closed-end fund",
        "collective_investment",
        "collective investment",
        "index_fund",
        "index fund",
        "index",
        "unit_trust",
        "unit trust",
        "etfs & closed end funds",
        "etfs & closed-end funds",
    }
)

_EQUITY_ASSET_CLASSES: frozenset[str] = frozenset(
    {
        "STK",
        "EQUITY",
        "EQUITIES",
        "STOCK",
        "STOCKS",
        "COMMON_STOCK",
        "COMMON STOCK",
    }
)

_FIXED_INCOME_ASSET_CLASSES: frozenset[str] = frozenset(
    {"BOND", "BILL", "FIXED_INCOME", "FIXED INCOME"}
)

_CASH_ASSET_CLASSES: frozenset[str] = frozenset(
    {"CASH", "CASH_EQUIVALENT", "CASH EQUIVALENT"}
)

_OPTION_ASSET_CLASSES: frozenset[str] = frozenset(
    {"OPT", "FOP", "OPTION", "OPTIONS"}
)

_CRYPTO_ASSET_CLASSES: frozenset[str] = frozenset({"CRYPTO", "CRYPTOCURRENCY"})

_CATEGORY_TICKERS: dict[str, tuple[str, ...]] = {
    "S&P 500": (
        "VOO",
        "SPY",
        "IVV",
        "SPYM",
        "SPLG",
        "RSP",
        "VTI",
        "ITOT",
        "SCHB",
        "VBR",
        "VLUE",
        "VTWO",
        "SLYG",
        "VFIAX",
        "FXAIX",
        "SWPPX",
        "VTSAX",
        "FSKAX",
        "SWTSX",
        "IWM",
        "VB",
        "VO",
        "IJH",
        "IJR",
        "SCHX",
        "SCHA",
        "SCHD",
        "VTV",
        "VYM",
        "VIG",
        "DIA",
        "MDY",
    ),
    "Growth": (
        "QQQ",
        "QQQM",
        "QQQJ",
        "VUG",
        "SCHG",
        "VGT",
        "IWF",
        "IVW",
        "MGK",
        "VOOG",
        "SPYG",
        "XLK",
        "SOXX",
        "SMH",
        "TRBCX",
        "VONG",
    ),
    "US Fixed Income": (
        "BND",
        "AGG",
        "SCHZ",
        "SHV",
        "SGOV",
        "TLT",
        "SCYB",
        "VBTLX",
        "BSV",
        "BIV",
        "BLV",
        "IEF",
        "IEI",
        "SHY",
        "TIP",
        "SCHP",
        "VTIP",
        "BIL",
        "USFR",
        "TFLO",
        "VGSH",
        "VGIT",
        "VGLT",
        "VCIT",
        "VCSH",
        "LQD",
        "HYG",
        "JNK",
        "MUB",
        "VTEB",
        "FXNAX",
        "SWAGX",
        "BNDX",
        "IAGG",
        "GOVT",
        "SCHO",
        "SCHR",
    ),
    "European Equity": (
        "VGK",
        "IEUR",
        "EZU",
        "FEZ",
        "IEV",
        "HEDJ",
        "EWG",
        "EWQ",
        "EWP",
        "EWU",
        "EWL",
        "EWN",
        "EWI",
    ),
    "International Equity": (
        "VEA",
        "VXUS",
        "IXUS",
        "IEFA",
        "VSS",
        "VWO",
        "SPEM",
        "VT",
        "EFA",
        "SCHF",
        "SPDW",
        "IDEV",
        "IEMG",
        "EEM",
        "SCHE",
        "ACWI",
        "ACWX",
        "URTH",
        "VTIAX",
        "FSPSX",
        "SWISX",
        "VEU",
        "CWI",
    ),
    "REIT": (
        "VNQ",
        "VNQI",
        "SCHH",
        "IYR",
        "XLRE",
        "USRT",
        "REET",
        "RWR",
        "ICF",
        "VGSLX",
    ),
    "Cash": (
        "SPAXX",
        "SWVXX",
        "VMFXX",
        "VMMXX",
        "FDRXX",
        "SPRXX",
        "SNAXX",
        "TTTXX",
        "FZFXX",
    ),
}

TICKER_ASSET_CATEGORIES: dict[str, str] = {
    ticker: category
    for category, tickers in _CATEGORY_TICKERS.items()
    for ticker in tickers
}

_FUND_ASSET_CLASSES: frozenset[str] = frozenset(
    {
        "ETF",
        "ETFS",
        "ETN",
        "ETNS",
        "ETP",
        "ETPS",
        "FUND",
        "FUNDS",
        "MUTUAL_FUND",
        "MUTUAL FUND",
        "MUTUALFUND",
        "CEF",
        "CLOSED_END_FUND",
        "CLOSED END FUND",
        "CLOSED-END FUND",
        "COLLECTIVE_INVESTMENT",
        "COLLECTIVE INVESTMENT",
        "INDEX_FUND",
        "INDEX FUND",
        "INDEX",
        "UNIT_TRUST",
        "UNIT TRUST",
        "ETFS & CLOSED END FUNDS",
        "ETFS & CLOSED-END FUNDS",
    }
)

_FUND_INDICATOR_RE = re.compile(
    r"\b(?:ETF|ETFS|ETN|ETNS|ETP|ETPS|UCITS|MUTUAL\s+FUND|INDEX\s+FUND|EXCHANGE[\s-]+TRADED|"
    r"CLOSED[\s-]+END\s+FUND|UNIT\s+TRUST|INVESTMENT\s+TRUST|ISHARES|SPDR)\b",
    re.IGNORECASE,
)

_FUND_CONTEXT_RE = re.compile(
    r"\b(?:ETFS?|ETNS?|ETPS?|EXCHANGE[\s-]+TRADED|FUND|INDEX|IDX|TRUST|UCITS|VANGUARD|ISHARES|SPDR|INVESCO|SCHWAB|"
    r"FIDELITY|WISDOMTREE|DIMENSIONAL|AVANTIS|PROSHARES|DIREXION|PIMCO|VANECK|"
    r"FIRST\s+TRUST|GLOBAL\s+X|STATE\s+STREET|BLACKROCK|MSCI|FTSE|S\s*&\s*P|CRSP|"
    r"RUSSELL|MORNINGSTAR|PORTFOLIO|SHARES)\b",
    re.IGNORECASE,
)

# Each rule is `(pattern, category, requires_fund_context_for_stock)`.
# Broad keywords like `INTERNATIONAL` / `NASDAQ` / `GROWTH` / `EUROPE` require
# fund/ETF/index/trust context when `raw_asset_class` is `STK` or omitted so
# single-stock names like "INTERNATIONAL BUSINESS MACHINES" (IBM) or "NASDAQ INC"
# stay classified as `Single Stock`.
_DESCRIPTION_RULES: tuple[tuple[re.Pattern[str], str, bool], ...] = (
    (re.compile(r"\b(?:MONEY\s+MARKET|CASH\s+EQUIVALENT)\b", re.IGNORECASE), "Cash", False),
    (
        re.compile(
            r"\b(?:BONDS?|TREASUR(?:Y|IES)|FIXED\s+INCOME|T-BILL|TBILL|HIGH\s+YIELD)\b",
            re.IGNORECASE,
        ),
        "US Fixed Income",
        False,
    ),
    (re.compile(r"\bREITS?\b", re.IGNORECASE), "REIT", False),
    (re.compile(r"\bREAL\s+ESTATE\b", re.IGNORECASE), "REIT", True),
    (re.compile(r"\b(?:EUROZONE|EURO\s+STOXX)\b", re.IGNORECASE), "European Equity", False),
    (re.compile(r"\b(?:EUROPE|EUROPEAN)\b", re.IGNORECASE), "European Equity", True),
    (
        re.compile(
            r"\b(?:EX[\s-]?US|ALL[\s-]?(?:WO(?:RLD)?|WRLD)|EAFE)\b",
            re.IGNORECASE,
        ),
        "International Equity",
        False,
    ),
    (
        re.compile(
            r"\b(?:DEVELOPED|EMERGING|INTL|INTERNATIONAL|WORLD\s+EX|GLOBAL\s+EX)\b",
            re.IGNORECASE,
        ),
        "International Equity",
        True,
    ),
    (re.compile(r"\bNASDAQ\s*-?\s*100\b", re.IGNORECASE), "Growth", False),
    (re.compile(r"\b(?:GROWTH|NASDAQ)\b", re.IGNORECASE), "Growth", True),
    (
        re.compile(
            r"\bS\s*&\s*P\s*500\b|\bS&AMP;P\s*500\b|\b(?:TOTAL\s+(?:U\.?S\.?\s+)?STOCK\s+MARKET|RUSSELL\s+(?:1000|2000|3000))\b",
            re.IGNORECASE,
        ),
        "S&P 500",
        False,
    ),
)


def infer_asset_category(
    ticker: str | None,
    *,
    raw_asset_class: str | None = None,
    description: str | None = None,
    currency: str = "USD",
    existing_category: str | None = None,
) -> str:
    """Deterministically infer an allocation asset category for a brokerage holding.

    Resolution priority:
    1. Explicit non-generic `existing_category` (ignoring placeholders like `Uncategorized`,
       `Equity`, `ETF`, `STK`, `Stock`, `FUND`).
    2. Explicit options (`OPT`/`FOP`) or synthetic `CASH:` / `OPT:` ticker prefixes.
    3. Well-known ETF / index / bond / REIT / money-market ticker lookup.
    4. Security `description` keyword fallback (gating broad fund words on fund/ETF/index
       context for `STK`/unspecified classes so corporate names stay `Single Stock`).
    5. `raw_asset_class` fallback (`BOND`/`BILL`/`FIXED_INCOME` -> `US Fixed Income`,
       `CASH` -> `Cash`, `CRYPTO` -> `Crypto`), returning `Uncategorized` for unmapped
       funds/ETFs (by asset class or ETF/fund description indicator) and `European Equity`
       (EUR) or `Single Stock` (non-EUR) strictly for non-fund equities.
    """
    cleaned_existing = (existing_category or "").strip()
    if cleaned_existing and cleaned_existing.lower() not in GENERIC_ASSET_CATEGORIES:
        return cleaned_existing

    raw_cls = (raw_asset_class or "").strip().upper()
    existing_cls = cleaned_existing.upper()
    norm_ticker = normalize_ticker_for_yahoo(ticker) if ticker else ""

    if raw_cls in _OPTION_ASSET_CLASSES or norm_ticker.startswith("OPT:"):
        return "Options"
    if norm_ticker.startswith("CASH:"):
        return "Cash"

    if norm_ticker and norm_ticker in TICKER_ASSET_CATEGORIES:
        return TICKER_ASSET_CATEGORIES[norm_ticker]

    desc = (description or "").strip()
    has_fund_indicator = bool(desc and _FUND_INDICATOR_RE.search(desc))
    is_fund = (
        raw_cls in _FUND_ASSET_CLASSES
        or existing_cls in _FUND_ASSET_CLASSES
        or has_fund_indicator
    )
    if desc:
        has_fund_context = is_fund or bool(_FUND_CONTEXT_RE.search(desc))
        for pattern, category, needs_fund_context in _DESCRIPTION_RULES:
            if needs_fund_context and not has_fund_context:
                continue
            if pattern.search(desc):
                return category

    if raw_cls in _FIXED_INCOME_ASSET_CLASSES:
        return "US Fixed Income"
    if raw_cls in _CASH_ASSET_CLASSES:
        return "Cash"
    if raw_cls in _CRYPTO_ASSET_CLASSES:
        return "Crypto"

    if is_fund:
        return "Uncategorized"

    if raw_cls in _EQUITY_ASSET_CLASSES or (not raw_cls and bool(norm_ticker)):
        return "European Equity" if (currency or "USD").strip().upper() == "EUR" else "Single Stock"

    return "Uncategorized"
