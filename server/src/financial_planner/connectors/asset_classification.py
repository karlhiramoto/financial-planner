"""Deterministic asset-category inference for brokerage holdings & statement imports.

Maps well-known ETFs, index funds, bond funds, REITs, money-market funds, and
description keywords into the canonical TMOAP-aligned investment categories:
`S&P 500`, `US Equity`, `Growth`, `Value`, `Small Cap`, `Tech`, `Energy`,
`European Equity`, `International Equity`, `US Fixed Income`, `REIT`,
`Multi-Asset`, `Cash`, `Single Stock`, `Options`, `Crypto`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .market_data import (
    GOOGLE_EXCHANGE_SUFFIX_MAP,
    GOOGLE_STRIP_PREFIXES,
    MIC_STRIP_SUFFIXES,
    MIC_SUFFIX_MAP,
    normalize_ticker_for_yahoo,
)

STANDARD_INVESTMENT_CATEGORIES: tuple[str, ...] = (
    "S&P 500",
    "US Equity",
    "Growth",
    "Value",
    "Small Cap",
    "Tech",
    "Energy",
    "European Equity",
    "International Equity",
    "US Fixed Income",
    "REIT",
    "Multi-Asset",
    "Cash",
    "Single Stock",
    "Options",
    "Crypto",
)

MAX_INVESTMENT_CATEGORY_LEN = 80
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_RESERVED_CATEGORY_KEYS: frozenset[str] = frozenset({"__custom__", "__auto__"})
_OPAQUE_TICKER_PREFIXES: tuple[str, ...] = ("PLAID_", "MANUAL:", "TR-")

_EUROPEAN_EQUITY_CURRENCIES: frozenset[str] = frozenset(
    {"EUR", "GBP", "GBX", "CHF", "SEK", "NOK", "DKK", "PLN", "CZK", "HUF", "RON", "ISK"}
)
_EUROPEAN_EXCHANGE_SUFFIXES: tuple[str, ...] = (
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
)
_OTHER_FOREIGN_EXCHANGE_SUFFIXES: tuple[str, ...] = (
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
_US_PREFERRED_RE = re.compile(r"\.PR(?:\.[A-Z]{1,2})?$")
_TOKYO_TICKER_RE = re.compile(r"^\d[A-Z0-9]*\.T$")


def canonicalize_investment_category(
    raw: str,
    *,
    known_categories: Iterable[str] = (),
) -> str:
    """Collapse whitespace and case-insensitively match `known_categories` then standards.

    Matches `casefold()` against `known_categories` first, then `STANDARD_INVESTMENT_CATEGORIES`.
    Custom labels without a case-insensitive match are preserved trimmed verbatim.
    """
    cleaned = re.sub(r"\s+", " ", str(raw)).strip()
    if not cleaned:
        return ""

    lookup: dict[str, str] = {}
    for cat in known_categories:
        if not isinstance(cat, str):
            continue
        norm_cat = re.sub(r"\s+", " ", cat).strip()
        if norm_cat:
            lookup.setdefault(norm_cat.casefold(), norm_cat)
    for std_cat in STANDARD_INVESTMENT_CATEGORIES:
        lookup.setdefault(std_cat.casefold(), std_cat)

    return lookup.get(cleaned.casefold(), cleaned)


def validate_investment_category_label(
    raw: object,
    *,
    allow_uncategorized: bool = False,
    known_categories: Iterable[str] = (),
) -> str:
    """Validate and canonicalize an investment category label.

    Rejects non-strings, blank/whitespace-only labels, strings > 80 characters,
    control characters (`[\\x00-\\x1f\\x7f-\\x9f]`), reserved sentinel keys
    (`__custom__`, `__auto__`), and `Uncategorized` when `allow_uncategorized=False`.
    """
    if not isinstance(raw, str):
        raise ValueError("Investment category must be a string.")
    if _CONTROL_CHAR_RE.search(raw):
        raise ValueError("Investment category cannot contain control characters.")
    cleaned = re.sub(r"\s+", " ", raw).strip()
    if not cleaned:
        raise ValueError("Investment category cannot be empty.")
    if len(cleaned) > MAX_INVESTMENT_CATEGORY_LEN:
        raise ValueError(f"Investment category must be <= {MAX_INVESTMENT_CATEGORY_LEN} characters.")

    cf = cleaned.casefold()
    if cf in _RESERVED_CATEGORY_KEYS:
        raise ValueError(f"Investment category '{cleaned}' is reserved.")
    if cf == "uncategorized":
        if not allow_uncategorized:
            raise ValueError(
                "Investment category cannot be 'Uncategorized'; choose a category or reset to automatic classification."
            )
        return "Uncategorized"

    return canonicalize_investment_category(cleaned, known_categories=known_categories)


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
        "common_stock",
        "common stock",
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
        "fixed income",
        "fixed_income",
        "bond",
        "bonds",
        "bill",
        "debt",
        "treasury",
        "cash",
        "cash and money market",
        "cash & money market",
        "cash and cash investments",
        "cash & cash investments",
        "money market",
        "money_market",
        "cash_equivalent",
        "cash equivalent",
        "currency",
        "opt",
        "fop",
        "option",
        "options",
        "derivative",
        "crypto",
        "cryptocurrency",
        "digital_asset",
        "digital asset",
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
    {"BOND", "BONDS", "BILL", "DEBT", "TREASURY", "FIXED_INCOME", "FIXED INCOME"}
)

_CASH_ASSET_CLASSES: frozenset[str] = frozenset(
    {
        "CASH",
        "CASH_EQUIVALENT",
        "CASH EQUIVALENT",
        "CASH AND MONEY MARKET",
        "CASH & MONEY MARKET",
        "CASH AND CASH INVESTMENTS",
        "CASH & CASH INVESTMENTS",
        "MONEY MARKET",
        "MONEY_MARKET",
        "CURRENCY",
    }
)

_OPTION_ASSET_CLASSES: frozenset[str] = frozenset(
    {"OPT", "FOP", "OPTION", "OPTIONS", "DERIVATIVE"}
)

_CRYPTO_ASSET_CLASSES: frozenset[str] = frozenset(
    {"CRYPTO", "CRYPTOCURRENCY", "DIGITAL_ASSET", "DIGITAL ASSET"}
)

# Public ETFs, index mutual funds, and money-market funds ONLY (zero individual stocks,
# so `BROAD_FUND_TICKERS = frozenset(TICKER_ASSET_CATEGORIES.keys())` preserves accurate
# single-stock concentration alerts).
_CATEGORY_TICKERS: dict[str, tuple[str, ...]] = {
    "S&P 500": (
        "VOO",
        "SPY",
        "IVV",
        "SPYM",
        "SPLG",
        "RSP",
        "XLG",
        "VFIAX",
        "FXAIX",
        "SWPPX",
        "PREIX",
        "PRUIX",
        "VFINX",
    ),
    "US Equity": (
        "VTI",
        "ITOT",
        "SCHB",
        "VTSAX",
        "FSKAX",
        "SWTSX",
        "SCHX",
        "SCHD",
        "VYM",
        "VIG",
        "DIA",
        "VO",
        "IJH",
        "MDY",
        "VXF",
        "DGRO",
        "NOBL",
        "OEF",
        "VV",
    ),
    "Growth": (
        "VUG",
        "SCHG",
        "IWF",
        "IVW",
        "MGK",
        "VOOG",
        "SPYG",
        "VONG",
        "SLYG",
        "IWO",
        "VBK",
        "RPG",
        "PRGFX",
        "PRGIX",
        "TRBCX",
        "GVIP",
        "VOT",
        "IWP",
        "IWY",
        "GARP",
    ),
    "Value": (
        "VBR",
        "VLUE",
        "VALUE",
        "VTV",
        "IWD",
        "IWN",
        "VOOV",
        "SPYV",
        "SCHV",
        "AVUV",
        "AVLV",
        "VONV",
        "RPV",
        "SLYV",
        "IJS",
        "VIOV",
        "DFSV",
    ),
    "Small Cap": (
        "VTWO",
        "IWM",
        "VB",
        "IJR",
        "SCHA",
        "SPSM",
        "VSMAX",
        "FSSNX",
        "SWSSX",
        "DFAS",
    ),
    "Tech": (
        "QQQ",
        "QQQM",
        "QQQJ",
        "VGT",
        "XLK",
        "SOXX",
        "SMH",
        "IGV",
        "FTEC",
        "IYW",
        "SOXQ",
        "WCLD",
        "CLOU",
        "BOTZ",
    ),
    "Energy": (
        "XLE",
        "VDE",
        "IXC",
        "XOP",
        "OIH",
        "IYE",
        "FENY",
        "AMLP",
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
        "VTMGX",
        "FSPSX",
        "SWISX",
        "VEU",
        "CWI",
        "PRLAX",
        "FPADX",
        "AVDV",
        "AVEM",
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
        "US_TREASURY",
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
        "VGSNX",
        "REM",
        "MORT",
    ),
    "Multi-Asset": (
        "AOA",
        "AOR",
        "AOM",
        "AOK",
        "VBIAX",
        "VWELX",
        "VWINX",
        "GDX",
        "GDXJ",
        "GLD",
        "IAU",
        "SLV",
        "PDBC",
        "GSG",
        "DJP",
        "NTSX",
        "RSSB",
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
        "SNSXX",
        "VUSXX",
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
# Broad keywords like `INTERNATIONAL` / `NASDAQ` / `GROWTH` / `VALUE` / `EUROPE` /
# `ENERGY` / `TECHNOLOGY` require fund/ETF/index/trust context when `raw_asset_class`
# is `STK` or omitted so corporate names like "INTERNATIONAL BUSINESS MACHINES" (IBM),
# "NASDAQ INC", "MARRIOTT INTERNATIONAL", "EQUITY RESIDENTIAL", "EUROPEAN WAX CENTER",
# or "DUKE ENERGY CORP" stay classified as `US Equity`.
# `Growth` and `Value` are ordered before `Small Cap` so "Small Cap Growth" -> `Growth`
# and "Small Cap Value" -> `Value`.
_DESCRIPTION_RULES: tuple[tuple[re.Pattern[str], str, bool], ...] = (
    (re.compile(r"\b(?:MONEY\s+(?:MARKET|FUND)|CASH\s+EQUIVALENT)\b", re.IGNORECASE), "Cash", False),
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
    (re.compile(r"\bNASDAQ\s*-?\s*100\b", re.IGNORECASE), "Tech", False),
    (
        re.compile(r"\b(?:TECHNOLOGY|SEMICONDUCTORS?|NASDAQ)\b", re.IGNORECASE),
        "Tech",
        True,
    ),
    (
        re.compile(r"\b(?:ENERGY|OIL\s*(?:&|AND)\s*GAS)\b", re.IGNORECASE),
        "Energy",
        True,
    ),
    (
        re.compile(
            r"\b(?:MULTI[\s-]?ASSET|BALANCED|GOLD|SILVER|COMMODIT(?:Y|IES))\b",
            re.IGNORECASE,
        ),
        "Multi-Asset",
        True,
    ),
    (re.compile(r"\bGROWTH\b", re.IGNORECASE), "Growth", True),
    (re.compile(r"\bVALUE\b", re.IGNORECASE), "Value", True),
    (
        re.compile(
            r"\b(?:RUSSELL\s+2000|S\s*&\s*P\s*(?:SMALLCAP\s+)?600|S&AMP;P\s*(?:SMALLCAP\s+)?600)\b",
            re.IGNORECASE,
        ),
        "Small Cap",
        False,
    ),
    (re.compile(r"\bSMALL[\s-]?CAP\b", re.IGNORECASE), "Small Cap", True),
    (
        re.compile(r"\bS\s*&\s*P\s*500\b|\bS&AMP;P\s*500\b", re.IGNORECASE),
        "S&P 500",
        False,
    ),
    (
        re.compile(
            r"\b(?:TOTAL\s+(?:U\.?S\.?\s+)?STOCK\s+MARKET|RUSSELL\s+(?:1000|3000))\b",
            re.IGNORECASE,
        ),
        "US Equity",
        False,
    ),
    (re.compile(r"\b(?:MID[\s-]?CAP|DIVIDEND)\b", re.IGNORECASE), "US Equity", True),
)


def extract_explicit_source_category(raw_category: str | None) -> str | None:
    """Return a cleaned explicit source category label, or None for blank/generic placeholders."""
    if not isinstance(raw_category, str):
        return None
    if _CONTROL_CHAR_RE.search(raw_category):
        return None
    cleaned = re.sub(r"\s+", " ", raw_category).strip()
    if not cleaned or len(cleaned) > MAX_INVESTMENT_CATEGORY_LEN:
        return None
    lowered = cleaned.casefold()
    if (
        lowered == "uncategorized"
        or lowered in GENERIC_ASSET_CATEGORIES
        or lowered in _RESERVED_CATEGORY_KEYS
    ):
        return None
    return cleaned


def extract_generic_raw_asset_class(raw_value: str | None) -> str | None:
    """Return a whitespace-collapsed generic asset-class label (excluding 'uncategorized'), or None."""
    if not isinstance(raw_value, str):
        return None
    if _CONTROL_CHAR_RE.search(raw_value):
        return None
    cleaned = re.sub(r"\s+", " ", raw_value).strip()
    if not cleaned:
        return None
    lowered = cleaned.casefold()
    if lowered == "uncategorized" or lowered not in GENERIC_ASSET_CATEGORIES:
        return None
    return cleaned


def _has_exchange_suffix(symbol: str, suffixes: tuple[str, ...]) -> bool:
    return bool(symbol) and any(symbol.endswith(sfx) and len(symbol) > len(sfx) for sfx in suffixes)


def _classify_colon_exchange(raw_upper: str) -> tuple[bool, bool, bool]:
    """Return `(is_explicit_us_exchange, has_non_us_exchange, is_explicit_prague_mic)`."""
    if ":" not in raw_upper:
        return (False, False, False)
    left, right = (part.strip() for part in raw_upper.split(":", 1))
    if not left or not right:
        return (False, False, False)
    if right in MIC_SUFFIX_MAP:
        return (False, True, right == "XPRA")
    if right in MIC_STRIP_SUFFIXES:
        return (True, False, False)
    if left in GOOGLE_STRIP_PREFIXES and not (left == "BATS" and right == "LON"):
        return (True, False, False)
    if left in MIC_SUFFIX_MAP:
        return (False, True, left == "XPRA")
    if left in MIC_STRIP_SUFFIXES:
        return (True, False, False)
    if right in (GOOGLE_STRIP_PREFIXES - {"BATS"}) or (right == "BATS" and left != "LON"):
        return (True, False, False)
    if left in GOOGLE_EXCHANGE_SUFFIX_MAP or right in GOOGLE_EXCHANGE_SUFFIX_MAP:
        return (False, True, False)
    return (False, True, False)


def _has_other_foreign_exchange_suffix(
    symbol: str,
    *,
    currency: str,
    has_non_us_prefix: bool = False,
) -> bool:
    if not symbol:
        return False
    for sfx in _OTHER_FOREIGN_EXCHANGE_SUFFIXES:
        if symbol.endswith(sfx) and len(symbol) > len(sfx):
            if sfx == ".T":
                stem = symbol.split(":", 1)[1].strip() if ":" in symbol else symbol
                if not _TOKYO_TICKER_RE.match(stem):
                    continue
            elif sfx == ".V" and currency == "USD" and not has_non_us_prefix:
                continue
            return True
    return False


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
       `Equity`, `ETF`, `STK`, `Stock`, `FUND`, `Fixed Income`, `Cash and Money Market`,
       `Cryptocurrency`, `Digital Asset`).
    2. Explicit options (`OPT`/`FOP`/`DERIVATIVE` or `OPT:` prefix), explicit cash
       (`CASH:` prefix or `CASH`/`CASH_EQUIVALENT`/`CURRENCY`/`Cash and Money Market`),
       or explicit crypto (`CRYPTO`/`CRYPTOCURRENCY`/`DIGITAL_ASSET`) — evaluated ahead of
       ticker and description rules so money-market or crypto descriptions cannot hijack them.
    3. Well-known ETF / index / bond / REIT / money-market ticker lookup.
    4. Security `description` keyword fallback (gating broad fund words on fund/ETF/index
       context for `STK`/unspecified classes so corporate names stay `US Equity`).
    5. `raw_asset_class` / generic `existing_category` fallback (`BOND`/`BILL`/`FIXED_INCOME`
       -> `US Fixed Income`), returning `Uncategorized` for unmapped funds/ETFs (by asset
       class or ETF/fund description indicator) and opaque synthetic prefixes
       (`PLAID_`, `MANUAL:`, `TR-`), and strictly for non-fund equities: European exchange
       suffixes or European currencies -> `European Equity`, other foreign exchange suffixes
       or non-USD currencies -> `International Equity`, and `USD` -> `US Equity`.
    """
    explicit_existing = extract_explicit_source_category(existing_category)
    if explicit_existing is not None:
        return explicit_existing

    cleaned_existing = (
        re.sub(r"\s+", " ", existing_category).strip()
        if isinstance(existing_category, str) and not _CONTROL_CHAR_RE.search(existing_category)
        else ""
    )
    raw_cls = (
        re.sub(r"\s+", " ", raw_asset_class).strip().upper()
        if isinstance(raw_asset_class, str) and not _CONTROL_CHAR_RE.search(raw_asset_class)
        else ""
    )
    existing_cls = cleaned_existing.upper()
    norm_ticker = normalize_ticker_for_yahoo(ticker) if ticker else ""

    if (
        raw_cls in _OPTION_ASSET_CLASSES
        or existing_cls in _OPTION_ASSET_CLASSES
        or norm_ticker.startswith("OPT:")
    ):
        return "Options"
    if (
        norm_ticker.startswith("CASH:")
        or raw_cls in _CASH_ASSET_CLASSES
        or existing_cls in _CASH_ASSET_CLASSES
    ):
        return "Cash"
    if raw_cls in _CRYPTO_ASSET_CLASSES or existing_cls in _CRYPTO_ASSET_CLASSES:
        return "Crypto"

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

    if raw_cls in _FIXED_INCOME_ASSET_CLASSES or existing_cls in _FIXED_INCOME_ASSET_CLASSES:
        return "US Fixed Income"

    if is_fund:
        return "Uncategorized"

    if (
        raw_cls in _EQUITY_ASSET_CLASSES
        or existing_cls in _EQUITY_ASSET_CLASSES
        or (
            not raw_cls
            and bool(norm_ticker)
            and not norm_ticker.startswith(_OPAQUE_TICKER_PREFIXES)
        )
    ):
        raw_upper = (ticker or "").strip().upper()
        ccy = (currency or "USD").strip().upper() or "USD"
        is_explicit_us_exchange, has_non_us_exchange, is_explicit_prague_mic = _classify_colon_exchange(
            raw_upper
        )
        is_us_preferred = bool(_US_PREFERRED_RE.search(raw_upper))

        if is_explicit_prague_mic:
            return "European Equity"
        if is_explicit_us_exchange:
            return "US Equity"

        if not is_us_preferred:
            for candidate in (norm_ticker, raw_upper):
                if _has_exchange_suffix(candidate, _EUROPEAN_EXCHANGE_SUFFIXES):
                    return "European Equity"
            for candidate in (norm_ticker, raw_upper):
                if _has_other_foreign_exchange_suffix(
                    candidate,
                    currency=ccy,
                    has_non_us_prefix=has_non_us_exchange,
                ):
                    return "International Equity"

        if ccy in _EUROPEAN_EQUITY_CURRENCIES:
            return "European Equity"
        if ccy == "USD":
            return "US Equity"
        return "International Equity"

    return "Uncategorized"
