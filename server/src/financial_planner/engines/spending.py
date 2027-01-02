"""Deterministic Banking & Credit Card Spending, Categorization, Transfer Dedup & Recurring Engine.

Implements exact specifications from `design/04-financial-engines.md#5`:
- Priority-sorted regex categorization (`category_rules`) with invalid-regex protection + built-in fallbacks
  (strictly scoped to banking rows; never mutates brokerage buy/sell/dividend/interest or pending `tx_type`)
- Internal transfer & cross-currency FX conversion deduplication across owned accounts:
  - Same currency within ±3 days: `amount_a * amount_b < 0` and `abs(amount_a + amount_b) <= 0.01` (bank transfers & card payoffs)
  - Cross-currency FX within ±5 days: implied FX rate within ±3% of historical `fx_rates` on `booking_date`
  - Strictly 1-to-1 greedy matching (never pairs a transaction twice)
- Recurring charge detection (>= 3 occurrences, median spacing 27–33d monthly or 355–375d annual,
  max amount variance <= 15% from median), with full-history cadence resolution across short UI windows
- Multi-currency burn rate, savings rate, category/currency breakdowns, and monthly trends using
  historical nearest-date FX conversion (both USD and exact historical EUR summaries)
"""

from __future__ import annotations

import math
import re
import re._parser as _re_parser  # type: ignore[import-not-found]
import statistics
from datetime import date, timedelta
from typing import Any

from ..db.repository import LedgerRepository
from ..util.currency import (
    DEFAULT_FX_USD_PER_EUR,
    SUPPORTED_DISPLAY_CURRENCIES,
    format_fx_fallback_warning,
    resolve_display_currency,
)
from ..util.dates import parse_iso_date_lenient as _parse_row_date
from ..util.dates import parse_iso_date_strict as _parse_strict_iso_date
from ..util.dates import utc_today
from ..util.numbers import validate_int_range
from .accounts import resolve_effective_account_names
from ._fx import lookup_nearest_fx as _lookup_nearest_fx_shared

VALID_CURRENCIES = SUPPORTED_DISPLAY_CURRENCIES  # kept for callers/tests importing the old name
BROKERAGE_PROTECTED_TX_TYPES = {"buy", "sell", "dividend", "interest", "corporate_action"}
ALLOWED_RULE_TX_TYPES: frozenset[str] = frozenset(
    {
        "spend",
        "income",
        "transfer",
        "fx_conversion",
        "fee",
        "tax",
        "property_expense",
        "rent",
    }
)
EXCLUDED_LIVING_TX_TYPES = {
    "buy",
    "sell",
    "transfer",
    "fx_conversion",
    "deposit",
    "withdrawal",
    "dividend",
    "interest",
    "corporate_action",
}
TRANSFER_PAIR_ELIGIBLE_TYPES = {"spend", "income", "transfer", "fx_conversion", "deposit", "withdrawal"}
BANKING_ACCOUNT_TYPES = {"checking", "savings", "credit_card", "cash", "other"}
RENTAL_PROPERTY_ROLES = frozenset({"managed_rental", "self_managed_rental"})
TRANSFER_WINDOW_DAYS = 3
FX_TRANSFER_WINDOW_DAYS = 5
FX_TOLERANCE_REL = 0.03
RECURRING_VARIANCE_MAX = 0.15
MAX_GROUP_TX_IDS = 100

STANDARD_SPENDING_CATEGORIES: tuple[str, ...] = (
    "Groceries",
    "Dining",
    "Housing",
    "Utilities",
    "Transport",
    "Travel",
    "Shopping",
    "Subscriptions",
    "Healthcare",
    "Insurance",
    "Home Improvement",
    "Entertainment",
    "Fitness",
    "Personal Care",
    "Education",
    "Childcare",
    "Pets",
    "Gifts & Donations",
    "Taxes",
    "Fees",
    "Salary",
    "Rental Income",
    "Transfer",
    "FX Conversion",
    "Other",
)

ADVISORY_DISCLAIMER = (
    "Spending, cash-flow, and savings-rate metrics are deterministic estimates derived from local synced "
    "banking/card transactions and cached FX rates. Review uncategorized rows and internal transfer pairs "
    "before making budgeting or tax decisions."
)

# Ordered from most specific to broadest; only applied to non-locked `Uncategorized` banking rows
# when no user-defined `category_rules` pattern matches.
BUILTIN_FALLBACK_RULES: list[tuple[re.Pattern[str], str, str | None]] = [
    (
        re.compile(
            r"\b(?:supermarket|supermercado|grocery|groceries|mercadona|carrefour|whole\s*foods|"
            r"trader\s*joe'?s?|kroger|costco(?!\s+gas)|lidl|aldi|alcampo|eroski|consum|hipercor|caprabo|"
            r"bonpreu|ahorramas|supermercados\s+dia|dia\s+market|safeway|publix|wegmans|h-e-b|"
            r"sprouts\s+farmers|fruteria|frutería|carniceria|carnicería|pescaderia|pescadería)\b",
            re.IGNORECASE,
        ),
        "Groceries",
        None,
    ),
    (
        re.compile(
            r"\b(?:restaurant|restaurante|cafe|café|cafeteria|cafetería|coffee|starbucks|"
            r"uber[\s\*]*eats|doordash|grubhub|glovo|just\s*eat|deliveroo|bistro|bakery|"
            r"panaderia|panadería|pasteleria|pastelería|dining|pizzeria|pizzería|tapas|"
            r"cerveceria|cervecería|bar\s+restaurante|mcdonald'?s?|burger\s*king|chipotle|sweetgreen)\b",
            re.IGNORECASE,
        ),
        "Dining",
        None,
    ),
    (
        re.compile(
            r"(?:\b(?:cloud|hosting|netflix|spotify|icloud|apple\.com/bill|github|subscription|"
            r"saas|aws|gcp|openai|anthropic|chatgpt|hbo\s*max|max\.com|disney\s*plus|"
            r"youtube\s*premium|prime\s*video|audible|dropbox|1password|notion|figma|adobe|"
            r"microsoft\s*365|google\s*one|linkedin\s*premium)\b|\bdisney\+(?!\w))",
            re.IGNORECASE,
        ),
        "Subscriptions",
        None,
    ),
    (
        re.compile(
            r"\b(?:uber(?![\s\*]*eats)|lyft|cabify|bolt|taxi|metro(?!\s+by\s+t-?mobile|\s*pcs)|"
            r"emt|tmb|cercanias|cercanías|bicing|parking|aparcamiento|estacionamiento|peaje|autopista|"
            r"toll|ezpass|fastrak|repsol(?!\s+(?:luz|electricidad|energ[ií]a|gas|comercializadora))|"
            r"cepsa|galp|moeve|shell\s+(?:oil|service|station|gas|fuel)|chevron|exxon|valero|"
            r"arco\s+(?:ampm|am/pm|gas|fuel|station|#?\d)|costco\s+gas|mobil|texaco|"
            r"bp\s+(?:station|oil|gas|fuel|service|estacion|estación|spain|españa)|"
            r"gasolinera|estacion\s+de\s+servicio|estación\s+de\s+servicio|fuel|gas\s*station|gas\s+mart|"
            r"supercharger|ionity|iberdrola\s+recarga)\b",
            re.IGNORECASE,
        ),
        "Transport",
        None,
    ),
    (
        re.compile(
            r"\b(?:airline|airlines|iberia|vueling|ryanair|easyjet|delta\s+air(?:lines)?|"
            r"united\s+air(?:lines)?|american\s+airlines|lufthansa|airbnb|booking\.com|"
            r"expedia|hotel|renfe|ouigo|iryo|amtrak|train|flight|travel|"
            r"rent[\s-]+a[\s-]+car|car\s+rental|alquiler\s+(?:de\s+)?(?:coche|veh[ií]culo|auto)|"
            r"hertz|avis|enterprise|europcar|sixt|alamo)\b",
            re.IGNORECASE,
        ),
        "Travel",
        None,
    ),
    (
        re.compile(
            r"\b(?:electric|electricidad|water|agua|canal\s*isabel|agbar|emasa|"
            r"gas\s*natural|natural\s+gas|gas\s+(?:utility|company|bill|service)|atmos\s+energy|"
            r"socalgas|peoples\s+gas|naturgy|iberdrola(?!\s+recarga)|endesa|"
            r"repsol\s+(?:luz|electricidad|energ[ií]a|gas|comercializadora)|totalenergies|"
            r"holaluz|internet|fiber|fibra|telefonica|telefónica|movistar|vodafone|"
            r"orange\s+(?:espana|españa|spain|telecom|fibra|movil|móvil)|masmovil|másmóvil|"
            r"digi\s+spain|pepephone|o2\s+(?:fibra|movil|móvil|spain|telefonica)|comcast|xfinity|"
            r"verizon|at&t|t-mobile|metro\s+by\s+t-?mobile|metro\s*pcs|spectrum|pg&e|coned|"
            r"duke\s*energy|utility|utilities)\b",
            re.IGNORECASE,
        ),
        "Utilities",
        None,
    ),
    (
        re.compile(
            r"\b(?:pharmacy|farmacia|parafarmacia|cvs|walgreens|clinic|clinica|clínica|"
            r"hospital|dental|dentista|doctor|medical|medico|médico|healthcare|health(?!\s+club)|"
            r"sanitas|adeslas|asisa|dkv|quironsalud|quirónsalud|optica|óptica|fisioterapia|"
            r"labcorp|quest\s*diag)\b",
            re.IGNORECASE,
        ),
        "Healthcare",
        None,
    ),
    (
        re.compile(
            r"\b(?:insurance|seguro|seguros|mapfre|mutua\s*madrilena|mutua\s*madrileña|"
            r"allianz|axa|zurich|linea\s*directa|línea\s*directa|geico|progressive|"
            r"state\s*farm|allstate|lemonade|usaa\s+(?:ins|insurance|auto|property|home|life))\b",
            re.IGNORECASE,
        ),
        "Insurance",
        None,
    ),
    (
        re.compile(
            r"\b(?:mortgage|hipoteca|hoa|comunidad\s*de\s*propietarios|"
            r"rent(?!\s*(?:-\s*)?a\s*(?:-\s*)?car)|alquiler(?!\s+(?:de\s+)?(?:coche|veh[ií]culo|auto))|"
            r"property\s*tax|ibi|landlord)\b",
            re.IGNORECASE,
        ),
        "Housing",
        None,
    ),
    (
        re.compile(
            r"\b(?:leroy\s*merlin|bricomart|obramat|bricodepot|brico\s*depot|home\s*depot|"
            r"lowe'?s|ace\s*hardware|ferreteria|ferretería|bauhaus)\b",
            re.IGNORECASE,
        ),
        "Home Improvement",
        None,
    ),
    (
        re.compile(
            r"\b(?:gym|gimnasio|fitness|health\s+club|pilates|yoga|crossfit|peloton|basic-fit|vivagym|"
            r"mcfit|holmes\s*place|equinox|planet\s*fitness|decathlon)\b",
            re.IGNORECASE,
        ),
        "Fitness",
        None,
    ),
    (
        re.compile(
            r"\b(?:cinema|cine|cinesa|yelmo|kinepolis|ticketmaster|entradas\.com|"
            r"theater|theatre|teatro|concert|concierto|museum|museo|playstation|xbox|"
            r"nintendo|steampowered|steam\s*games|bowling)\b",
            re.IGNORECASE,
        ),
        "Entertainment",
        None,
    ),
    (
        re.compile(
            r"\b(?:barber|barberia|barbería|peluqueria|peluquería|salon|salón|"
            r"day\s+spa|wellness\s+spa|spa\s+resort|balneario|"
            r"sephora|druni|primor|douglas|estetica|estética)\b",
            re.IGNORECASE,
        ),
        "Personal Care",
        None,
    ),
    (
        re.compile(
            r"\b(?:tuition|university|universidad|colegio|school|escuela|academia|"
            r"coursera|udemy|duolingo|bookstore|libreria|librería|casa\s*del\s*libro|fnac)\b",
            re.IGNORECASE,
        ),
        "Education",
        None,
    ),
    (
        re.compile(
            r"\b(?:irs|us\s*treasury|agencia\s*tributaria|aeat|hacienda|tax\s*payment|"
            r"suma\s*gestion|suma\s*gestión)\b",
            re.IGNORECASE,
        ),
        "Taxes",
        None,
    ),
    (
        re.compile(
            r"\b(?:bank\s*fee|comision|comisión|maintenance\s*fee|wire\s*fee|atm\s*fee|"
            r"overdraft|annual\s*fee|foreign\s*transaction\s*fee)\b",
            re.IGNORECASE,
        ),
        "Fees",
        None,
    ),
    (
        re.compile(r"\b(?:payroll|salary|direct\s*deposit|nomina|nómina)\b", re.IGNORECASE),
        "Salary",
        "income",
    ),
    (
        re.compile(
            r"\b(?:amazon|amzn|target|walmart|ikea|el\s*corte\s*ingles|el\s*corte\s*inglés|"
            r"zara|mango|massimo\s*dutti|uniqlo|h&m|primark|pull&bear|bershka|stradivarius|"
            r"apple\s*store|mediamarkt|pccomponentes|best\s*buy|etsy|ebay)\b",
            re.IGNORECASE,
        ),
        "Shopping",
        None,
    ),
]

_REGEX_META_RE = re.compile(r"([\\.^$*+?{}\[\]|()])")
_TRIAGE_PREFIX_RE = re.compile(
    r"^(?:"
    r"compra\s+tarj\.?(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[\*\dxX]+)?|"
    r"pago\s+(?:con\s+)?tarjeta(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[\*\dxX]+)?|"
    r"pago\s+m[oó]vil(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[\*\dxX]+)?|"
    r"pos\s+(?:debit|purchase|withdrawal)(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[\*\dxX#]+)?|"
    r"(?:debit|credit)\s+card\s+purchase(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[\*\dxX#]+)?|"
    r"card\s+purchase(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[\*\dxX#]+)?|"
    r"ach\s+(?:debit|credit|withdrawal)(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[\*\dxX#]+)?|"
    r"recibo\s+|"
    r"(?:sq|tst|sp|pp|paypal)\s*\*\s*"
    r")[\s:\-\.]*",
    re.IGNORECASE,
)
_TRIAGE_STORE_NUM_RE = re.compile(r"#\s*\d+")
_TRIAGE_MASKED_DIGITS_RE = re.compile(r"\*{2,}\d+")
_TRIAGE_DATE_RE = re.compile(r"\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b")
_TRIAGE_LONG_NUM_RE = re.compile(r"\b\d{4,}\b")

_COMMON_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "this",
        "that",
        "your",
        "los",
        "las",
        "del",
        "una",
        "uno",
        "por",
        "para",
        "con",
        "sin",
        "san",
        "via",
        "de",
        "la",
        "el",
        "en",
        "al",
        "un",
        "of",
        "to",
        "in",
        "at",
        "by",
        "on",
        "or",
        "an",
        "my",
        "no",
        "si",
        "sl",
        "sa",
        "slu",
        "llc",
        "inc",
        "ltd",
        "co",
        "corp",
        "com",
        "es",
        "us",
        "eu",
        "pay",
        "pos",
        "ach",
        "atm",
        "chk",
        "ref",
        "inv",
        "card",
        "debit",
        "credit",
        "pago",
        "compra",
        "tarj",
        "tarjeta",
        "shop",
        "store",
    }
)

_MAX_REGEX_BOUNDED_REPEAT = 100
_MAX_REGEX_BACKTRACK_STATES = 5000
_UNBOUNDED_REPEAT_STATE_COST = 256
_MAX_BRANCH_UNBOUNDED_REPEATS = 1
_MAX_BRANCH_SEPARATOR_REPEATS = 6
_DISJOINT_DELIM_CHARS = frozenset("-_/")
_UNICODE_WHITESPACE_ORDS: frozenset[int] = frozenset(
    (
        0x09,
        0x0A,
        0x0B,
        0x0C,
        0x0D,
        0x1C,
        0x1D,
        0x1E,
        0x1F,
        0x20,
        0x85,
        0xA0,
        0x1680,
        0x2000,
        0x2001,
        0x2002,
        0x2003,
        0x2004,
        0x2005,
        0x2006,
        0x2007,
        0x2008,
        0x2009,
        0x200A,
        0x2028,
        0x2029,
        0x202F,
        0x205F,
        0x3000,
    )
)


def _char_in_sep_kind(ch: str, sep_kind: str) -> bool:
    if ch.isspace():
        return True
    return sep_kind == "delim" and ch in _DISJOINT_DELIM_CHARS


def _range_overlaps_sep_kind(lo: int, hi: int, sep_kind: str) -> bool:
    if chr(lo).isspace() or chr(hi).isspace():
        return True
    if any(lo <= cp <= hi for cp in _UNICODE_WHITESPACE_ORDS):
        return True
    if sep_kind == "delim" and any(lo <= ord(ch) <= hi for ch in _DISJOINT_DELIM_CHARS):
        return True
    return False


def _separator_repeat_kind(parsed: Any) -> str | None:
    """Return `'space'`, `'delim'`, or `None` if `parsed` matches only single separator characters."""
    items = list(parsed)
    if len(items) != 1:
        return None
    op, av = items[0]
    op_name = str(op)
    if op_name == "CATEGORY":
        return "space" if str(av) == "CATEGORY_SPACE" else None
    if op_name == "LITERAL":
        ch = chr(int(av))
        if ch.isspace():
            return "space"
        if ch in _DISJOINT_DELIM_CHARS:
            return "delim"
        return None
    if op_name == "IN":
        elems = list(av)
        if not elems or str(elems[0][0]) == "NEGATE":
            return None
        has_delim = False
        for e_op, e_av in elems:
            e_name = str(e_op)
            if e_name == "CATEGORY" and str(e_av) == "CATEGORY_SPACE":
                continue
            if e_name == "LITERAL":
                ch = chr(int(e_av))
                if ch.isspace():
                    continue
                if ch in _DISJOINT_DELIM_CHARS:
                    has_delim = True
                    continue
                return None
            if e_name == "RANGE":
                lo, hi = int(e_av[0]), int(e_av[1])
                if hi - lo > 32:
                    return None
                for cp in range(lo, hi + 1):
                    ch = chr(cp)
                    if ch.isspace():
                        continue
                    if ch in _DISJOINT_DELIM_CHARS:
                        has_delim = True
                        continue
                    return None
                continue
            return None
        return "delim" if has_delim else "space"
    return None


def _ast_consumes_non_sep(op_name: str, av: Any, sep_kind: str) -> bool:
    """Return True if an AST node is guaranteed to consume >= 1 char disjoint from `sep_kind`."""
    if op_name == "LITERAL":
        return not _char_in_sep_kind(chr(int(av)), sep_kind)
    if op_name == "CATEGORY":
        cat_name = str(av)
        if cat_name == "CATEGORY_DIGIT":
            return True
        if sep_kind == "space" and cat_name in {"CATEGORY_NOT_SPACE", "CATEGORY_WORD"}:
            return True
        return False
    if op_name == "IN":
        elems = list(av)
        if not elems or str(elems[0][0]) == "NEGATE":
            return False
        for e_op, e_av in elems:
            e_name = str(e_op)
            if e_name == "LITERAL":
                if _char_in_sep_kind(chr(int(e_av)), sep_kind):
                    return False
            elif e_name == "RANGE":
                if _range_overlaps_sep_kind(int(e_av[0]), int(e_av[1]), sep_kind):
                    return False
            elif e_name == "CATEGORY":
                cat_name = str(e_av)
                if cat_name == "CATEGORY_DIGIT":
                    continue
                if sep_kind == "space" and cat_name in {"CATEGORY_NOT_SPACE", "CATEGORY_WORD"}:
                    continue
                return False
            else:
                return False
        return True
    if op_name == "SUBPATTERN":
        return any(_ast_consumes_non_sep(str(o), a, sep_kind) for o, a in av[3])
    if op_name == "ATOMIC_GROUP":
        return any(_ast_consumes_non_sep(str(o), a, sep_kind) for o, a in av)
    if op_name == "BRANCH":
        return bool(av[1]) and all(
            any(_ast_consumes_non_sep(str(o), a, sep_kind) for o, a in b) for b in av[1]
        )
    if op_name in {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}:
        return int(av[0]) >= 1 and any(_ast_consumes_non_sep(str(o), a, sep_kind) for o, a in av[2])
    return False


def _ast_is_nullable(op_name: str, av: Any) -> bool:
    if op_name in {"AT", "ASSERT", "ASSERT_NOT"}:
        return True
    if op_name in {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}:
        return int(av[0]) == 0 or all(_ast_is_nullable(str(o), a) for o, a in av[2])
    if op_name == "SUBPATTERN":
        return all(_ast_is_nullable(str(o), a) for o, a in av[3])
    if op_name == "ATOMIC_GROUP":
        return all(_ast_is_nullable(str(o), a) for o, a in av)
    if op_name == "BRANCH":
        return any(all(_ast_is_nullable(str(o), a) for o, a in b) for b in av[1])
    return False


def _ast_edge_has_multi_var_repeat(parsed: Any, *, from_end: bool) -> bool:
    """Return True if the start (or end) of `parsed` can reach a multi/unbounded variable repeat across nullables."""
    items = list(parsed)
    if from_end:
        items.reverse()
    for op, av in items:
        op_name = str(op)
        if op_name in {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}:
            min_c, max_c, subpattern = av
            is_multi_var = max_c == _re_parser.MAXREPEAT or (int(max_c) > 1 and int(min_c) != int(max_c))
            if is_multi_var or _ast_edge_has_multi_var_repeat(subpattern, from_end=from_end):
                return True
            if not _ast_is_nullable(op_name, av):
                return False
        elif op_name == "SUBPATTERN":
            if _ast_edge_has_multi_var_repeat(av[3], from_end=from_end):
                return True
            if not _ast_is_nullable(op_name, av):
                return False
        elif op_name == "ATOMIC_GROUP":
            if _ast_edge_has_multi_var_repeat(av, from_end=from_end):
                return True
            if not _ast_is_nullable(op_name, av):
                return False
        elif op_name == "BRANCH":
            if any(_ast_edge_has_multi_var_repeat(b, from_end=from_end) for b in av[1]):
                return True
            if not _ast_is_nullable(op_name, av):
                return False
        elif not _ast_is_nullable(op_name, av):
            return False
    return False


def _assert_safe_regex_ast(
    parsed: Any,
    *,
    in_repeat: bool = False,
    in_assert: bool = False,
    budget: dict[str, int] | None = None,
    active_sep: frozenset[str] = frozenset(),
    sep_run: dict[str, int] | None = None,
) -> tuple[frozenset[str], dict[str, int]]:
    """Reject ReDoS-prone constructs using a multiplicative backtracking-state budget plus
    structural guards against nested quantifiers, alternation/lookarounds in repeats,
    adjacent multi-variable repeats, excessive unbounded repeats, cross-group separator chaining,
    separator-run bounded/branch multiplication, and backreferences."""
    active_budget = (
        budget
        if budget is not None
        else {"states": 1, "unbounded": 0, "sep": 0, "sep_charged": 0}
    )
    prev_multi_var = False
    cur_sep = active_sep
    cur_run = dict(sep_run) if sep_run is not None else {"space": 1, "delim": 1}
    cap_run = _MAX_REGEX_BACKTRACK_STATES + 1

    def _check_sep_run(active_kinds: frozenset[str], run_map: dict[str, int]) -> None:
        if any(run_map[k] > 1 for k in active_kinds):
            if active_budget["sep_charged"] == 0:
                active_budget["sep_charged"] = 1
                active_budget["states"] *= _UNBOUNDED_REPEAT_STATE_COST
            if (
                active_budget["states"] > _MAX_REGEX_BACKTRACK_STATES
                or any(run_map[k] * _UNBOUNDED_REPEAT_STATE_COST > _MAX_REGEX_BACKTRACK_STATES for k in active_kinds)
            ):
                raise ValueError(
                    "Pattern backtracking complexity exceeds safe limit; simplify quantifiers or alternations."
                )

    for op, av in parsed:
        op_name = str(op)
        if op_name in {"GROUPREF", "GROUPREF_EXISTS"}:
            raise ValueError("Backreferences (\\1..\\9) are not allowed in category rule patterns.")

        if op_name in {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}:
            min_c, max_c, subpattern = av
            is_unbounded = max_c == _re_parser.MAXREPEAT
            is_var = is_unbounded or int(min_c) != int(max_c)
            is_multi = is_unbounded or int(max_c) > 1
            is_multi_var = is_unbounded or (int(max_c) > 1 and int(min_c) != int(max_c))
            sep_kind = _separator_repeat_kind(subpattern) if is_unbounded else None
            if not is_unbounded and int(max_c) > _MAX_REGEX_BOUNDED_REPEAT:
                raise ValueError(
                    f"Repeat count {{{min_c},{max_c}}} exceeds maximum allowed ({_MAX_REGEX_BOUNDED_REPEAT})."
                )
            if in_repeat and (is_var or is_multi):
                raise ValueError(
                    "Nested quantifiers (e.g. (a+)+ or (a?)+) are not allowed in category rule patterns."
                )
            if prev_multi_var and (is_multi_var or _ast_edge_has_multi_var_repeat(subpattern, from_end=False)):
                raise ValueError(
                    "Adjacent variable-length quantifiers (e.g. .*.* or a+a+) are not allowed in category rule patterns."
                )
            if sep_kind is not None:
                if cur_sep:
                    raise ValueError(
                        "Adjacent separator quantifiers must be separated by non-separator characters."
                    )
                _check_sep_run(frozenset({sep_kind}), cur_run)
                active_budget["sep"] += 1
                if active_budget["sep"] > _MAX_BRANCH_SEPARATOR_REPEATS:
                    raise ValueError(
                        f"Pattern contains too many separator quantifiers per branch (max {_MAX_BRANCH_SEPARATOR_REPEATS})."
                    )
                _assert_safe_regex_ast(
                    subpattern,
                    in_repeat=True,
                    in_assert=in_assert,
                    budget=active_budget,
                    active_sep=frozenset(),
                    sep_run={"space": 1, "delim": 1},
                )
                cur_sep = frozenset({sep_kind})
            elif is_unbounded:
                if any(not _ast_consumes_non_sep(op_name, av, k) for k in cur_sep):
                    raise ValueError(
                        "Adjacent unbounded quantifiers must be separated by non-separator characters."
                    )
                active_budget["unbounded"] += 1
                if active_budget["unbounded"] > _MAX_BRANCH_UNBOUNDED_REPEATS:
                    raise ValueError(
                        f"Pattern contains too many unbounded quantifiers per branch (max {_MAX_BRANCH_UNBOUNDED_REPEATS})."
                    )
                active_budget["states"] *= _UNBOUNDED_REPEAT_STATE_COST
                if active_budget["states"] > _MAX_REGEX_BACKTRACK_STATES:
                    raise ValueError(
                        "Pattern backtracking complexity exceeds safe limit; simplify quantifiers or alternations."
                    )
                _assert_safe_regex_ast(
                    subpattern,
                    in_repeat=True,
                    in_assert=in_assert,
                    budget=active_budget,
                    active_sep=frozenset(),
                    sep_run={"space": 1, "delim": 1},
                )
                overlapping_kinds = frozenset(
                    k for k in ("space", "delim") if not _ast_consumes_non_sep(op_name, av, k)
                )
                for k in ("space", "delim"):
                    if k not in overlapping_kinds:
                        cur_run[k] = 1
                cur_sep = overlapping_kinds
            else:
                span = (int(max_c) - int(min_c) + 1) if is_var else 1
                if is_var:
                    active_budget["states"] *= span
                    if active_budget["states"] > _MAX_REGEX_BACKTRACK_STATES:
                        raise ValueError(
                            "Pattern backtracking complexity exceeds safe limit; simplify quantifiers or alternations."
                        )
                sub_sep, sub_run = _assert_safe_regex_ast(
                    subpattern,
                    in_repeat=in_repeat or is_multi,
                    in_assert=in_assert,
                    budget=active_budget,
                    active_sep=cur_sep,
                    sep_run=cur_run,
                )
                if int(min_c) == 0:
                    cur_sep = cur_sep | sub_sep
                    cur_run = {k: min(cap_run, max(cur_run[k], sub_run[k]) * span) for k in ("space", "delim")}
                else:
                    cur_sep = sub_sep
                    cur_run = {k: min(cap_run, sub_run[k] * span) for k in ("space", "delim")}
                if cur_sep:
                    _check_sep_run(cur_sep, cur_run)
            if is_multi_var or _ast_edge_has_multi_var_repeat(subpattern, from_end=True):
                prev_multi_var = True
            elif not _ast_is_nullable(op_name, av):
                prev_multi_var = False
        elif op_name in {"SUBPATTERN", "ATOMIC_GROUP"}:
            sub = av[3] if op_name == "SUBPATTERN" else av
            if prev_multi_var and _ast_edge_has_multi_var_repeat(sub, from_end=False):
                raise ValueError(
                    "Adjacent variable-length quantifiers are not allowed in category rule patterns."
                )
            cur_sep, cur_run = _assert_safe_regex_ast(
                sub,
                in_repeat=in_repeat,
                in_assert=in_assert,
                budget=active_budget,
                active_sep=cur_sep,
                sep_run=cur_run,
            )
            if _ast_edge_has_multi_var_repeat(sub, from_end=True):
                prev_multi_var = True
            elif not _ast_is_nullable(op_name, av):
                prev_multi_var = False
        elif op_name == "BRANCH":
            if in_repeat:
                raise ValueError(
                    "Alternation inside a repeated group (e.g. (a|b)+) is not allowed in category rule patterns."
                )
            if prev_multi_var and any(_ast_edge_has_multi_var_repeat(b, from_end=False) for b in av[1]):
                raise ValueError(
                    "Adjacent variable-length quantifiers are not allowed in category rule patterns."
                )
            branch_width = max(1, len(av[1]))
            entry_states = active_budget["states"] * branch_width
            if entry_states > _MAX_REGEX_BACKTRACK_STATES:
                raise ValueError(
                    "Pattern backtracking complexity exceeds safe limit; simplify sequential alternations."
                )
            entry_run = {k: min(cap_run, cur_run[k] * branch_width) for k in ("space", "delim")}
            max_states = entry_states
            max_unbounded = active_budget["unbounded"]
            max_sep = active_budget["sep"]
            max_sep_charged = active_budget["sep_charged"]
            exit_sep: set[str] = set()
            exit_run = {"space": 1, "delim": 1}
            for branch in av[1]:
                branch_budget = {
                    "states": entry_states,
                    "unbounded": active_budget["unbounded"],
                    "sep": active_budget["sep"],
                    "sep_charged": active_budget["sep_charged"],
                }
                branch_sep, branch_run = _assert_safe_regex_ast(
                    branch,
                    in_repeat=in_repeat,
                    in_assert=in_assert,
                    budget=branch_budget,
                    active_sep=cur_sep,
                    sep_run=entry_run,
                )
                exit_sep.update(branch_sep)
                for k in ("space", "delim"):
                    exit_run[k] = max(exit_run[k], branch_run[k])
                max_states = max(max_states, branch_budget["states"])
                max_unbounded = max(max_unbounded, branch_budget["unbounded"])
                max_sep = max(max_sep, branch_budget["sep"])
                max_sep_charged = max(max_sep_charged, branch_budget["sep_charged"])
            active_budget["states"] = max_states
            active_budget["unbounded"] = max_unbounded
            active_budget["sep"] = max_sep
            active_budget["sep_charged"] = max_sep_charged
            cur_sep = frozenset(exit_sep)
            cur_run = exit_run
            if cur_sep:
                _check_sep_run(cur_sep, cur_run)
            if any(_ast_edge_has_multi_var_repeat(b, from_end=True) for b in av[1]):
                prev_multi_var = True
            elif not _ast_is_nullable(op_name, av):
                prev_multi_var = False
        elif op_name in {"ASSERT", "ASSERT_NOT"}:
            if in_repeat:
                raise ValueError(
                    "Lookarounds inside a repeated group are not allowed in category rule patterns."
                )
            if in_assert:
                raise ValueError(
                    "Nested lookarounds are not allowed in category rule patterns."
                )
            if prev_multi_var and _ast_edge_has_multi_var_repeat(av[1], from_end=False):
                raise ValueError(
                    "Adjacent variable-length quantifiers across lookarounds are not allowed in category rule patterns."
                )
            _assert_safe_regex_ast(
                av[1],
                in_repeat=in_repeat,
                in_assert=True,
                budget=active_budget,
                active_sep=cur_sep,
                sep_run=cur_run,
            )
        else:
            for k in ("space", "delim"):
                if _ast_consumes_non_sep(op_name, av, k):
                    cur_run[k] = 1
            cur_sep = frozenset(k for k in cur_sep if not _ast_consumes_non_sep(op_name, av, k))
            if not _ast_is_nullable(op_name, av):
                prev_multi_var = False
    return cur_sep, cur_run


def compile_safe_category_regex(pattern: str) -> re.Pattern[str]:
    """Validate and compile a case-insensitive category regex while blocking ReDoS-prone syntax."""
    clean = str(pattern or "").strip()
    if not clean:
        raise ValueError("pattern cannot be empty.")
    if len(clean) > 200:
        raise ValueError("pattern must be <= 200 characters.")
    try:
        parsed = _re_parser.parse(clean, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern '{clean}': {exc}") from exc
    _assert_safe_regex_ast(parsed)
    try:
        return re.compile(clean, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern '{clean}': {exc}") from exc


def _normalize_merchant_key(raw: str | None) -> str:
    """Normalize merchant string for recurring charge grouping (lowercase, strip store/ref digits)."""
    if not raw:
        return ""
    s = str(raw).lower()
    s = re.sub(r"#\s*\d+", " ", s)
    s = re.sub(r"\b\d{3,}\b", " ", s)
    s = re.sub(r"[^a-z\s]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _escape_regex_readable(text: str) -> str:
    """Escape regex metacharacters while keeping literal spaces readable for human rule editing."""
    return _REGEX_META_RE.sub(r"\\\1", text)


def _normalize_triage_merchant(merchant: str | None, description: str | None) -> tuple[str, str, str]:
    """Return `(group_key, display_name, clean_phrase)` for grouping uncategorized merchants."""
    raw = str(merchant or description or "").strip()
    if not raw:
        return "__unknown__", "(No merchant / description)", ""

    cleaned = _TRIAGE_DATE_RE.sub(" ", raw).strip()
    for _ in range(3):
        stripped = _TRIAGE_PREFIX_RE.sub("", cleaned).strip()
        if not stripped or stripped == cleaned:
            break
        cleaned = stripped

    cleaned = _TRIAGE_STORE_NUM_RE.sub(" ", cleaned)
    cleaned = _TRIAGE_MASKED_DIGITS_RE.sub(" ", cleaned)
    cleaned = _TRIAGE_DATE_RE.sub(" ", cleaned)
    cleaned = _TRIAGE_LONG_NUM_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -*#/:,._")
    if not cleaned:
        cleaned = raw

    tokens = re.findall(r"[^\W\d_]+", cleaned.lower(), flags=re.UNICODE)
    group_key = " ".join(tokens) if tokens else cleaned.lower()
    display_name = cleaned if len(cleaned) <= 64 else f"{cleaned[:61].rstrip()}..."
    return group_key, display_name, cleaned


_FX_DIRECTION_WORDS: frozenset[str] = frozenset(
    {"to", "from", "fx", "convert", "conversion", "exchange", "cambio", "divisa"}
)
_FX_ISO_CODES: frozenset[str] = frozenset(
    {"usd", "eur", "gbp", "chf", "cad", "aud", "jpy", "mxn", "sek", "nok", "dkk", "pln"}
)


def _is_distinctive_token(word: str) -> bool:
    return len(word) >= 4 and word.lower() not in _COMMON_STOPWORDS


def _is_short_fx_phrase(words: list[str]) -> bool:
    """Return True for compact FX conversion labels like 'To EUR', 'From USD', or 'USD to EUR'."""
    if not (2 <= len(words) <= 4):
        return False
    lowered = [w.lower() for w in words]
    iso_hits = {w for w in lowered if w in _FX_ISO_CODES}
    if len(iso_hits) >= 2:
        return True
    return len(iso_hits) >= 1 and any(w in _FX_DIRECTION_WORDS for w in lowered)


def _wrap_word_boundary(escaped_token: str, raw_token: str) -> str:
    prefix = r"\b" if raw_token and raw_token[0].isalnum() else ""
    suffix = r"\b" if raw_token and raw_token[-1].isalnum() else ""
    return f"{prefix}{escaped_token}{suffix}"


def _build_group_suggested_pattern(items: list[dict[str, Any]], clean_phrase: str) -> str:
    """Build a safe, specific regex pattern verified to match every transaction in an uncategorized group.

    Never emits overly broad short/stopword patterns (e.g. 'LA', 'THE', 'DE'); returns '' when no
    safe high-precision pattern matches the group so the user can use 'Only These' or the Regex editor.
    """
    haystacks = [
        f"{it.get('merchant') or ''} {it.get('description') or ''}".strip()
        for it in items
    ]
    if not haystacks or not all(haystacks):
        return ""

    phrase = clean_phrase.strip()
    if len(phrase) > 60:
        words = phrase.split()
        phrase = " ".join(words[:4]) if len(words) > 4 else phrase[:60].strip()

    all_words = re.findall(r"[^\W\d_]+", phrase, flags=re.UNICODE)
    distinctive_words = [w for w in all_words if _is_distinctive_token(w)]
    candidates: list[str] = []
    if not distinctive_words:
        if _is_short_fx_phrase(all_words):
            escaped_words = [_escape_regex_readable(w) for w in all_words]
            # Bounded so arrow/dot labels ('USD -> EUR', 'USD.EUR') stay within the regex backtracking budget
            candidates.append(r"\b" + r"[\s\-_/>.→]{1,4}".join(escaped_words) + r"\b")
        else:
            # No safe distinctive token exists (e.g. 'LA 24H' or 'THE CO') — avoid broad auto-rule
            return ""
    elif phrase:
        escaped = _escape_regex_readable(phrase)
        if len(all_words) >= 2:
            candidates.append(escaped)
            candidates.append(r"[\s\-_/]+".join(_escape_regex_readable(w) for w in phrase.split()))
        elif len(all_words) == 1 and _is_distinctive_token(all_words[0]):
            candidates.append(_wrap_word_boundary(escaped, phrase))
            word_only = _wrap_word_boundary(_escape_regex_readable(all_words[0]), all_words[0])
            if word_only not in candidates:
                candidates.append(word_only)

    if len(distinctive_words) >= 2:
        bounded = r".{0,16}?".join(
            _wrap_word_boundary(_escape_regex_readable(w), w) for w in distinctive_words[:4]
        )
        if bounded not in candidates:
            candidates.append(bounded)
    elif len(distinctive_words) == 1 and len(distinctive_words[0]) >= 5:
        single_word = distinctive_words[0]
        single_pat = _wrap_word_boundary(_escape_regex_readable(single_word), single_word)
        if single_pat not in candidates:
            candidates.append(single_pat)

    for cand in candidates:
        if not cand or len(cand) > 200:
            continue
        try:
            compiled = compile_safe_category_regex(cand)
        except ValueError:
            continue
        if all(compiled.search(h) for h in haystacks):
            return cand
    return ""


def _primary_accounts_map(repo: LedgerRepository) -> dict[str, dict[str, Any]]:
    """Return active primary accounts plus non-superseded inactive primary accounts."""
    all_accounts = repo.list_accounts(active_only=False)
    active_dedup_groups = {
        str(a["dedup_group"])
        for a in all_accounts
        if a["active"] and a["is_dedup_primary"] and a.get("dedup_group")
    }
    return {
        a["id"]: a
        for a in all_accounts
        if a["is_dedup_primary"]
        and (a["active"] or not a.get("dedup_group") or str(a["dedup_group"]) not in active_dedup_groups)
    }


def _account_labels(repo: LedgerRepository, primary_accounts: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Return user-visible account names, unique among active accounts and inactive ones still in scope."""
    return resolve_effective_account_names(
        [a for a in repo.list_accounts(active_only=False) if a["active"] or a["id"] in primary_accounts]
    )


def _source_label(connection: str, account_label: str) -> str:
    """Return `Connection · Account`, or just the account when its name already starts with the connection."""
    if re.match(rf"{re.escape(connection)}(?!\w)", account_label, re.IGNORECASE):
        return account_label
    return f"{connection} · {account_label}"


def build_available_categories(
    repo: LedgerRepository,
    *,
    primary_accounts: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Return canonical spending categories followed by any custom primary-ledger/rule categories."""
    acct_map = primary_accounts if primary_accounts is not None else _primary_accounts_map(repo)
    existing = repo.list_distinct_transaction_categories(
        banking_account_types=BANKING_ACCOUNT_TYPES,
        account_ids=set(acct_map.keys()),
    )
    seen_lower = {c.lower() for c in STANDARD_SPENDING_CATEGORIES}
    extras = [c for c in existing if c.lower() not in seen_lower]
    return [*STANDARD_SPENDING_CATEGORIES, *extras]


def reset_rule_matched_transactions(
    repo: LedgerRepository,
    *,
    old_pattern: str,
    old_category: str,
    old_tx_type: str | None = None,
    old_property_id: str | None = None,
) -> int:
    """Reset non-locked primary banking transactions previously matched by an edited/deleted rule."""
    try:
        pat = compile_safe_category_regex(old_pattern)
    except ValueError:
        return 0

    norm_old_tx_type = (
        old_tx_type.strip().lower()
        if isinstance(old_tx_type, str) and old_tx_type.strip()
        else None
    )
    reset_count = 0
    with repo.immediate_transaction() as conn:
        primary_accounts = _primary_accounts_map(repo)
        banking_ids = {
            aid
            for aid, acc in primary_accounts.items()
            if str(acc.get("account_type") or "").lower() in BANKING_ACCOUNT_TYPES
        }
        if not banking_ids:
            return 0
        rows = conn.execute(
            """
            SELECT id, account_id, merchant, description, category, tx_type, property_id,
                   amount_local, is_internal_transfer
            FROM transactions
            WHERE category_locked = 0
              AND category = ?
            """,
            (old_category,),
        ).fetchall()
        for r in rows:
            if r["account_id"] not in banking_ids:
                continue
            cur_type = str(r["tx_type"] or "spend").strip().lower()
            if cur_type in BROKERAGE_PROTECTED_TX_TYPES:
                continue
            haystack = f"{r['merchant'] or ''} {r['description'] or ''}".strip()
            if not haystack or not pat.search(haystack):
                continue
            new_type = cur_type
            if (
                norm_old_tx_type
                and cur_type == norm_old_tx_type
                and cur_type not in {"pending", "spend", "income"}
                and not bool(r["is_internal_transfer"])
            ):
                new_type = "income" if float(r["amount_local"] or 0.0) > 0.0 else "spend"
            new_prop = None if (old_property_id and r["property_id"] == old_property_id) else r["property_id"]
            cur = conn.execute(
                """
                UPDATE transactions
                SET category = 'Uncategorized', tx_type = ?, property_id = ?
                WHERE id = ? AND category_locked = 0
                """,
                (new_type, new_prop, r["id"]),
            )
            if cur.rowcount > 0:
                reset_count += 1
    return reset_count


def preview_category_rule(
    repo: LedgerRepository,
    *,
    pattern: str,
    start_date: str | None = None,
    end_date: str | None = None,
    include_pending: bool = False,
    sample_limit: int = 5,
) -> dict[str, Any]:
    """Preview which primary banking transactions in a window match a regex pattern without mutating data."""
    clean_pattern = str(pattern or "").strip()
    start_dt = _parse_strict_iso_date("start_date", start_date)
    end_dt = _parse_strict_iso_date("end_date", end_date)
    if start_dt and end_dt and start_dt > end_dt:
        raise ValueError(f"start_date ({start_date}) cannot be after end_date ({end_date}).")
    sample_limit = validate_int_range("sample_limit", sample_limit, min_val=1, max_val=25)

    def _invalid(msg: str) -> dict[str, Any]:
        return {
            "valid": False,
            "error": msg,
            "pattern": clean_pattern,
            "match_count": 0,
            "uncategorized_match_count": 0,
            "already_categorized_match_count": 0,
            "locked_match_count": 0,
            "sample_matches": [],
        }

    if not clean_pattern:
        return _invalid("Enter a regex or merchant pattern to test.")
    try:
        compiled = compile_safe_category_regex(clean_pattern)
    except ValueError as exc:
        return _invalid(str(exc))

    primary_accounts = _primary_accounts_map(repo)
    account_labels = _account_labels(repo, primary_accounts)
    norm_start = start_dt.isoformat() if start_dt else None
    norm_end = end_dt.isoformat() if end_dt else None
    raw_txs = repo.list_transactions(start_date=norm_start, end_date=norm_end)

    unlocked_matches: list[dict[str, Any]] = []
    uncategorized_count = 0
    already_categorized_count = 0
    locked_count = 0

    for tx in raw_txs:
        acc = primary_accounts.get(tx["account_id"])
        if acc is None:
            continue
        acc_type = str(acc.get("account_type") or "").lower()
        cur_type = str(tx.get("tx_type") or "spend").strip().lower()
        if acc_type not in BANKING_ACCOUNT_TYPES or cur_type in BROKERAGE_PROTECTED_TX_TYPES:
            continue
        if cur_type == "pending" and not include_pending:
            continue
        haystack = f"{tx.get('merchant') or ''} {tx.get('description') or ''}".strip()
        if not haystack or not compiled.search(haystack):
            continue

        if int(tx.get("category_locked") or 0) == 1:
            locked_count += 1
            continue

        cat = str(tx.get("category") or "Uncategorized")
        is_uncat = cat.strip() == "" or cat.strip().lower() == "uncategorized"
        if is_uncat:
            uncategorized_count += 1
        else:
            already_categorized_count += 1

        unlocked_matches.append(
            {
                "id": int(tx["id"]),
                "booking_date": str(tx.get("booking_date") or "")[:10],
                "account_name": account_labels[str(acc["id"])],
                "merchant": str(tx.get("merchant") or ""),
                "description": str(tx.get("description") or ""),
                "category": cat.strip() or "Uncategorized",
                "tx_type": cur_type,
                "amount_local": round(float(tx.get("amount_local") or 0.0), 2),
                "currency": str(tx.get("currency") or acc.get("currency") or "USD").upper(),
                "_is_uncat": is_uncat,
            }
        )

    # Show uncategorized samples first (most recent within each bucket)
    uncat_samples = sorted(
        [m for m in unlocked_matches if m["_is_uncat"]],
        key=lambda m: (m["booking_date"], m["id"]),
        reverse=True,
    )
    cat_samples = sorted(
        [m for m in unlocked_matches if not m["_is_uncat"]],
        key=lambda m: (m["booking_date"], m["id"]),
        reverse=True,
    )
    samples = [
        {k: v for k, v in m.items() if k != "_is_uncat"}
        for m in (uncat_samples + cat_samples)[:sample_limit]
    ]

    return {
        "valid": True,
        "error": None,
        "pattern": clean_pattern,
        "match_count": len(unlocked_matches),
        "uncategorized_match_count": uncategorized_count,
        "already_categorized_match_count": already_categorized_count,
        "locked_match_count": locked_count,
        "sample_matches": samples,
    }


def _lookup_nearest_fx(
    fx_dates: list[str],
    fx_vals: list[float],
    target_date: str,
    fallback_fx: float,
) -> float:
    """Return EUR->USD rate on or most recently before `target_date` (delegates to `engines._fx`)."""
    return _lookup_nearest_fx_shared(fx_dates, fx_vals, target_date, fallback_fx, default_fallback=fallback_fx)


def _fx_rate_between(
    src_ccy: str,
    dst_ccy: str,
    booking_date: str,
    *,
    fx_dates: list[str],
    fx_vals: list[float],
    fallback_eur_usd: float,
    repo: LedgerRepository,
) -> float | None:
    """Return reference rate `src_ccy per 1 dst_ccy` on `booking_date`, or None if unavailable."""
    s, d = src_ccy.upper(), dst_ccy.upper()
    if s == d:
        return 1.0
    eur_usd = _lookup_nearest_fx(fx_dates, fx_vals, booking_date, fallback_eur_usd)
    if s == "USD" and d == "EUR":
        return eur_usd if eur_usd > 0 else None
    if s == "EUR" and d == "USD":
        return (1.0 / eur_usd) if eur_usd > 0 else None
    rate, as_of = repo.get_latest_fx_rate(d, s)
    if as_of in {"missing", "fallback"} or rate <= 0.0:
        return None
    return rate


def apply_categorization_and_dedup(
    repo: LedgerRepository,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, int]:
    """Run categorization rules, ±3d same-currency / ±5d cross-currency FX transfer pairing, and recurring detection."""
    start_dt = _parse_strict_iso_date("start_date", start_date)
    end_dt = _parse_strict_iso_date("end_date", end_date)
    if start_dt and end_dt and start_dt > end_dt:
        raise ValueError(f"start_date ({start_date}) cannot be after end_date ({end_date}).")

    # Pad query window by max transfer pairing window (±5d for cross-currency FX, ±3d same-currency)
    max_transfer_window = max(TRANSFER_WINDOW_DAYS, FX_TRANSFER_WINDOW_DAYS)
    query_start = (start_dt - timedelta(days=max_transfer_window)).isoformat() if start_dt else None
    query_end = (end_dt + timedelta(days=max_transfer_window)).isoformat() if end_dt else None

    categorized_count = 0
    transfers_paired_count = 0
    recurring_detected_count = 0

    with repo.immediate_transaction() as conn:
        primary_accounts = _primary_accounts_map(repo)
        fx_rows = repo.list_fx_rates("EUR", "USD")
        fx_dates = [str(r["as_of_date"]) for r in fx_rows]
        fx_vals = [float(r["rate"]) for r in fx_rows]
        latest_fx, _ = repo.get_latest_fx_rate("EUR", "USD")

        rule_rows = conn.execute(
            """
            SELECT id, pattern, category, tx_type, property_id, priority
            FROM category_rules
            WHERE enabled = 1
            ORDER BY priority ASC, id ASC
            """
        ).fetchall()

        compiled_rules: list[tuple[re.Pattern[str], str, str | None, str | None]] = []
        for r in rule_rows:
            try:
                compiled_rules.append(
                    (
                        compile_safe_category_regex(str(r["pattern"])),
                        str(r["category"]),
                        str(r["tx_type"]).strip().lower() if r["tx_type"] else None,
                        str(r["property_id"]) if r["property_id"] else None,
                    )
                )
            except ValueError:
                continue

        clauses: list[str] = []
        params: list[Any] = []
        if query_start:
            clauses.append("booking_date >= ?")
            params.append(query_start)
        if query_end:
            clauses.append("booking_date <= ?")
            params.append(query_end)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        all_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM transactions {where} ORDER BY booking_date ASC, id ASC",  # noqa: S608
                params,
            ).fetchall()
        ]
        txs = [t for t in all_rows if t["account_id"] in primary_accounts]

        # ── Pass 1: Banking-Safe Categorization ───────────────────────────
        for tx in txs:
            tx_dt = _parse_row_date(tx.get("booking_date"))
            if start_dt and tx_dt and tx_dt < start_dt:
                continue
            if end_dt and tx_dt and tx_dt > end_dt:
                continue

            acc = primary_accounts[tx["account_id"]]
            acc_type = str(acc.get("account_type") or "").lower()
            cur_type = str(tx.get("tx_type") or "spend").strip().lower()

            # Strictly protect brokerage accounts and investment tx types (preserves wash-sale ledger!)
            if acc_type not in BANKING_ACCOUNT_TYPES or cur_type in BROKERAGE_PROTECTED_TX_TYPES:
                continue

            # Preserve explicit one-off manual categorizations
            if int(tx.get("category_locked") or 0) == 1:
                continue

            haystack = f"{tx.get('merchant') or ''} {tx.get('description') or ''}".strip()
            if not haystack:
                continue

            cur_cat = str(tx.get("category") or "Uncategorized")
            cur_prop = tx.get("property_id")
            new_cat = cur_cat
            new_type = cur_type
            new_prop = cur_prop
            amt_local = float(tx.get("amount_local") or 0.0)

            is_paired_internal = bool(tx.get("is_internal_transfer"))
            matched_custom = False
            for pat, cat, rule_tx_type, rule_prop_id in compiled_rules:
                if pat.search(haystack):
                    new_cat = cat
                    # Never overwrite `pending` or paired internal-transfer `tx_type`, and respect cash-flow sign
                    if not is_paired_internal and cur_type != "pending":
                        if rule_tx_type and rule_tx_type in ALLOWED_RULE_TX_TYPES:
                            if rule_tx_type in {"spend", "fee", "tax", "property_expense"} and amt_local > 0.0:
                                pass
                            elif rule_tx_type in {"income", "rent"} and amt_local < 0.0:
                                pass
                            else:
                                new_type = rule_tx_type
                        elif rule_tx_type is None and cur_type not in {"spend", "income"}:
                            new_type = "income" if amt_local > 0.0 else "spend"
                    if rule_prop_id and new_type in {"property_expense", "rent"}:
                        new_prop = rule_prop_id
                    elif cur_prop is not None:
                        new_prop = None
                    matched_custom = True
                    break

            if not matched_custom and (not cur_cat.strip() or cur_cat.strip().lower() == "uncategorized"):
                for pat, cat, fb_tx_type in BUILTIN_FALLBACK_RULES:
                    if pat.search(haystack):
                        if fb_tx_type == "income" and amt_local <= 0.0:
                            continue
                        new_cat = cat
                        if fb_tx_type and cur_type != "pending" and not is_paired_internal:
                            new_type = fb_tx_type
                        break

            if new_cat != cur_cat or new_type != cur_type or new_prop != cur_prop:
                cur = conn.execute(
                    """
                    UPDATE transactions
                    SET category = ?, tx_type = ?, property_id = ?
                    WHERE id = ? AND category_locked = 0
                    """,
                    (new_cat, new_type, new_prop, tx["id"]),
                )
                if cur.rowcount > 0:
                    tx["category"] = new_cat
                    tx["tx_type"] = new_type
                    tx["property_id"] = new_prop
                    categorized_count += 1

        # ── Pass 2: 1-to-1 Internal Transfer & Cross-Currency FX Pairing ──
        used_ids: set[int] = set()
        for tx in txs:
            if tx.get("transfer_pair_tx_id") is not None:
                used_ids.add(int(tx["id"]))
                used_ids.add(int(tx["transfer_pair_tx_id"]))

        outflows: list[tuple[date, dict[str, Any]]] = []
        inflows: list[tuple[date, dict[str, Any]]] = []
        for tx in txs:
            tid = int(tx["id"])
            if tid in used_ids:
                continue
            if str(tx.get("tx_type") or "").lower() not in TRANSFER_PAIR_ELIGIBLE_TYPES:
                continue
            tx_dt = _parse_row_date(tx.get("booking_date"))
            if tx_dt is None:
                continue
            amt = float(tx.get("amount_local") or 0.0)
            if amt < -1e-6:
                outflows.append((tx_dt, tx))
            elif amt > 1e-6:
                inflows.append((tx_dt, tx))

        candidate_pairs: list[tuple[int, float, int, int, int, dict[str, Any], dict[str, Any]]] = []
        for out_dt, out_tx in outflows:
            out_id = int(out_tx["id"])
            out_amt = float(out_tx["amount_local"])
            out_ccy = str(out_tx.get("currency") or "USD").upper()
            for in_dt, in_tx in inflows:
                if out_tx["account_id"] == in_tx["account_id"]:
                    continue
                day_diff = abs((in_dt - out_dt).days)
                in_id = int(in_tx["id"])
                in_amt = float(in_tx["amount_local"])
                in_ccy = str(in_tx.get("currency") or "USD").upper()
                max_window = TRANSFER_WINDOW_DAYS if out_ccy == in_ccy else FX_TRANSFER_WINDOW_DAYS
                if day_diff > max_window:
                    continue

                if out_ccy == in_ccy:
                    diff_abs = abs(out_amt + in_amt)
                    if diff_abs <= 0.01:
                        candidate_pairs.append((0, diff_abs, day_diff, out_id, in_id, out_tx, in_tx))
                else:
                    ref_rate = _fx_rate_between(
                        out_ccy,
                        in_ccy,
                        out_dt.isoformat(),
                        fx_dates=fx_dates,
                        fx_vals=fx_vals,
                        fallback_eur_usd=latest_fx,
                        repo=repo,
                    )
                    if ref_rate is None or ref_rate <= 0.0:
                        continue
                    implied_rate = abs(out_amt) / abs(in_amt)
                    rel_err = abs(implied_rate - ref_rate) / ref_rate
                    if rel_err <= FX_TOLERANCE_REL:
                        # Rank the extended 4-5d window last so a closer rate never steals a nearby counterpart
                        tier = 1 if day_diff <= TRANSFER_WINDOW_DAYS else 2
                        candidate_pairs.append((tier, rel_err, day_diff, out_id, in_id, out_tx, in_tx))

        candidate_pairs.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))
        for _, _, _, out_id, in_id, out_tx, in_tx in candidate_pairs:
            if out_id in used_ids or in_id in used_ids:
                continue
            used_ids.add(out_id)
            used_ids.add(in_id)
            conn.execute(
                "UPDATE transactions SET is_internal_transfer = 1, transfer_pair_tx_id = ? WHERE id = ?",
                (in_id, out_id),
            )
            conn.execute(
                "UPDATE transactions SET is_internal_transfer = 1, transfer_pair_tx_id = ? WHERE id = ?",
                (out_id, in_id),
            )
            out_tx["is_internal_transfer"] = 1
            out_tx["transfer_pair_tx_id"] = in_id
            in_tx["is_internal_transfer"] = 1
            in_tx["transfer_pair_tx_id"] = out_id
            transfers_paired_count += 1

        # ── Pass 3: Recurring Outflow Detection (Full Primary History) ────
        conn.execute(
            """
            UPDATE transactions
            SET is_recurring = 0
            WHERE is_recurring = 1
              AND (is_internal_transfer = 1 OR tx_type != 'spend' OR amount_local >= 0)
            """
        )
        hist_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, account_id, booking_date, amount_local, currency, merchant, description,
                       tx_type, is_internal_transfer, is_recurring
                FROM transactions
                WHERE is_internal_transfer = 0
                  AND amount_local < 0
                  AND tx_type = 'spend'
                ORDER BY booking_date ASC, id ASC
                """
            ).fetchall()
            if r["account_id"] in primary_accounts
        ]
        groups: dict[tuple[str, str], list[tuple[date, dict[str, Any]]]] = {}
        for row in hist_rows:
            mkey = _normalize_merchant_key(row.get("merchant") or row.get("description"))
            tx_dt = _parse_row_date(row.get("booking_date"))
            if not mkey or tx_dt is None:
                continue
            ccy = str(row.get("currency") or "USD").upper()
            groups.setdefault((mkey, ccy), []).append((tx_dt, row))

        for _, items in groups.items():
            if len(items) < 3:
                continue
            items.sort(key=lambda x: (x[0], int(x[1]["id"])))
            gaps = [(items[i + 1][0] - items[i][0]).days for i in range(len(items) - 1)]
            if not gaps:
                continue
            med_gap = statistics.median(gaps)
            is_monthly = 27.0 <= med_gap <= 33.0
            is_annual = 355.0 <= med_gap <= 375.0
            if not (is_monthly or is_annual):
                continue

            amounts = [abs(float(it[1]["amount_local"])) for it in items]
            med_amt = statistics.median(amounts)
            if med_amt <= 0.0:
                continue
            if not all(abs(a - med_amt) / med_amt <= RECURRING_VARIANCE_MAX for a in amounts):
                continue

            for _, tx_row in items:
                if not int(tx_row.get("is_recurring") or 0):
                    conn.execute("UPDATE transactions SET is_recurring = 1 WHERE id = ?", (tx_row["id"],))
                recurring_detected_count += 1

    return {
        "categorized": categorized_count,
        "transfers_paired": transfers_paired_count,
        "recurring_detected": recurring_detected_count,
    }


def _resolve_full_history_recurring_cadence(
    repo: LedgerRepository,
    primary_accounts: dict[str, dict[str, Any]],
) -> dict[tuple[str, str], str]:
    """Compute exact `monthly` vs `annual` cadence per `(merchant_key, currency)` from full primary history.

    Prevents 1-occurrence annual charges inside short `30D`/`90D` windows from misclassifying as monthly.
    """
    with repo.connect() as conn:
        rows = conn.execute(
            """
            SELECT account_id, booking_date, currency, merchant, description
            FROM transactions
            WHERE is_internal_transfer = 0
              AND is_recurring = 1
              AND amount_local < 0
              AND tx_type = 'spend'
            ORDER BY booking_date ASC, id ASC
            """
        ).fetchall()

    dates_by_key: dict[tuple[str, str], list[date]] = {}
    for row in rows:
        acc = primary_accounts.get(row["account_id"])
        if acc is None:
            continue
        mkey = _normalize_merchant_key(row["merchant"] or row["description"])
        tx_dt = _parse_row_date(row["booking_date"])
        if not mkey or tx_dt is None:
            continue
        ccy = str(row["currency"] or acc.get("currency") or "USD").upper()
        dates_by_key.setdefault((mkey, ccy), []).append(tx_dt)

    cadence_map: dict[tuple[str, str], str] = {}
    for key, dlist in dates_by_key.items():
        if len(dlist) >= 2:
            dlist.sort()
            gaps = [(dlist[i + 1] - dlist[i]).days for i in range(len(dlist) - 1)]
            if gaps and statistics.median(gaps) >= 300.0:
                cadence_map[key] = "annual"
                continue
        cadence_map[key] = "monthly"
    return cadence_map


def _convert_tx_amounts(
    tx: dict[str, Any],
    *,
    fx_dates: list[str],
    fx_vals: list[float],
    latest_fx: float,
    repo: LedgerRepository,
    warnings: list[str],
    seen_warnings: set[str],
) -> tuple[float, float]:
    """Return `(amount_usd, amount_eur)` using nearest historical FX rate on `booking_date`."""
    ccy = str(tx.get("currency") or "USD").upper()
    amt_local = float(tx.get("amount_local") or 0.0)
    booking_date = str(tx.get("booking_date") or "")[:10]
    hist_fx = _lookup_nearest_fx(fx_dates, fx_vals, booking_date, latest_fx)
    safe_fx = hist_fx if hist_fx > 0.0 else (latest_fx if latest_fx > 0.0 else DEFAULT_FX_USD_PER_EUR)

    if ccy == "USD":
        return amt_local, amt_local / safe_fx
    if ccy == "EUR":
        return amt_local * safe_fx, amt_local

    amt_usd, warn = repo.convert_to_usd(amt_local, ccy)
    if warn and warn not in seen_warnings:
        seen_warnings.add(warn)
        warnings.append(warn)
    return amt_usd, amt_usd / safe_fx


def analyze_spending(
    repo: LedgerRepository,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    currency: str = "USD",
    include_pending: bool = False,
    run_pipeline: bool = True,
    transaction_limit: int = 25,
    category_filter: str | None = None,
    uncategorized_group_limit: int = 50,
) -> dict[str, Any]:
    """Analyze multi-currency banking & credit card spending, burn rate, savings rate, and recurring charges."""
    display_currency = resolve_display_currency(currency)

    start_dt = _parse_strict_iso_date("start_date", start_date)
    end_dt = _parse_strict_iso_date("end_date", end_date)
    if start_dt and end_dt and start_dt > end_dt:
        raise ValueError(f"start_date ({start_date}) cannot be after end_date ({end_date}).")

    if isinstance(transaction_limit, bool) or not isinstance(transaction_limit, int) or transaction_limit < 1:
        raise ValueError("transaction_limit must be an integer >= 1.")
    if (
        isinstance(uncategorized_group_limit, bool)
        or not isinstance(uncategorized_group_limit, int)
        or uncategorized_group_limit < 1
    ):
        raise ValueError("uncategorized_group_limit must be an integer >= 1.")

    clean_category_filter: str | None = None
    if category_filter is not None:
        if not isinstance(category_filter, str):
            raise ValueError("category_filter must be a string.")
        stripped_cat = category_filter.strip()
        if len(stripped_cat) > 80:
            raise ValueError("category_filter must be <= 80 characters.")
        if stripped_cat:
            clean_category_filter = stripped_cat

    norm_start = start_dt.isoformat() if start_dt else None
    norm_end = end_dt.isoformat() if end_dt else None
    if run_pipeline:
        apply_categorization_and_dedup(repo, start_date=norm_start, end_date=norm_end)

    fx_rates_usd, fx_as_of_by_ccy = repo.get_display_fx_rates()
    fx_rows = repo.list_fx_rates("EUR", "USD")
    fx_dates = [str(r["as_of_date"]) for r in fx_rows]
    fx_vals = [float(r["rate"]) for r in fx_rows]
    latest_fx, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")
    disp_fx_latest = fx_rates_usd.get(display_currency, 1.0)
    disp_fx_rows = repo.list_fx_rates_to_usd(display_currency) if display_currency not in {"USD", "EUR"} else []
    disp_fx_dates = [str(r["as_of_date"]) for r in disp_fx_rows]
    disp_fx_vals = [float(r["rate"]) for r in disp_fx_rows]

    primary_accounts = _primary_accounts_map(repo)
    account_labels = _account_labels(repo, primary_accounts)
    connection_names = {
        str(inst["id"]): str(inst["name"]).strip() or str(inst["id"]) for inst in repo.list_institutions()
    }
    properties_list = repo.list_properties_with_mortgages(active_only=False)
    rental_property_ids = {
        str(p["id"])
        for p in properties_list
        if str(p.get("property_role") or "").strip().lower() in RENTAL_PROPERTY_ROLES
    }
    full_cadence_map = _resolve_full_history_recurring_cadence(repo, primary_accounts)

    raw_txs = repo.list_transactions(start_date=norm_start, end_date=norm_end)
    scoped_txs = [tx for tx in raw_txs if tx["account_id"] in primary_accounts]

    warnings: list[str] = []
    seen_warnings: set[str] = set()
    if fx_as_of == "fallback":
        fallback_display = latest_fx if latest_fx > 0.0 else DEFAULT_FX_USD_PER_EUR
        msg = f"No cached EUR/USD FX rates found; using fallback rate ({fallback_display:.2f}) until GLOBAL market sync runs."
        warnings.append(msg)
        seen_warnings.add(msg)
    if display_currency not in {"USD", "EUR"} and fx_as_of_by_ccy.get(display_currency) == "fallback":
        disp_msg = format_fx_fallback_warning(display_currency, disp_fx_latest)
        if disp_msg not in seen_warnings:
            warnings.append(disp_msg)
            seen_warnings.add(disp_msg)

    total_spend_usd = 0.0
    total_spend_eur = 0.0
    total_spend_display = 0.0
    total_spend_tx_count = 0
    uncat_spend_usd = 0.0
    uncat_spend_eur = 0.0
    uncat_spend_display = 0.0
    uncat_refund_usd = 0.0
    uncat_refund_eur = 0.0
    uncat_refund_display = 0.0
    uncat_tx_count = 0
    uncat_living_spend_ids: set[int] = set()
    total_income_usd = 0.0
    total_income_eur = 0.0
    total_income_display = 0.0
    internal_transfers_excluded_count = 0
    internal_transfers_excluded_usd = 0.0
    counted_transfer_ids: set[int] = set()
    rental_cashflow_excluded_count = 0
    rental_expenses_excluded_usd = 0.0
    rental_expenses_excluded_eur = 0.0
    rental_expenses_excluded_display = 0.0
    rental_income_excluded_usd = 0.0
    rental_income_excluded_eur = 0.0
    rental_income_excluded_display = 0.0

    by_category_agg: dict[str, dict[str, Any]] = {}
    by_currency_agg: dict[str, dict[str, float]] = {}
    monthly_agg: dict[str, dict[str, float]] = {}
    recurring_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    uncat_groups_agg: dict[str, dict[str, Any]] = {}
    display_transactions: list[dict[str, Any]] = []
    effective_dates: list[date] = []

    for tx in scoped_txs:
        acc = primary_accounts[tx["account_id"]]
        acc_label = account_labels[str(acc["id"])]
        acc_type = str(acc.get("account_type") or "").lower()
        tx_type = str(tx.get("tx_type") or "spend").strip().lower()
        is_internal = bool(tx.get("is_internal_transfer"))
        is_recurring = bool(tx.get("is_recurring"))
        is_locked = bool(tx.get("category_locked"))

        if tx_type in BROKERAGE_PROTECTED_TX_TYPES:
            continue
        if tx_type == "pending" and not include_pending:
            continue

        amt_local = float(tx.get("amount_local") or 0.0)
        ccy = str(tx.get("currency") or acc.get("currency") or "USD").upper()
        amt_usd, amt_eur = _convert_tx_amounts(
            tx,
            fx_dates=fx_dates,
            fx_vals=fx_vals,
            latest_fx=latest_fx,
            repo=repo,
            warnings=warnings,
            seen_warnings=seen_warnings,
        )
        booking_date = str(tx.get("booking_date") or "")[:10]
        if display_currency == "USD":
            amt_disp = amt_usd
        elif display_currency == "EUR":
            amt_disp = amt_eur
        elif ccy == display_currency:
            amt_disp = amt_local
        else:
            hist_disp_fx = _lookup_nearest_fx(disp_fx_dates, disp_fx_vals, booking_date, disp_fx_latest)
            amt_disp = amt_usd / hist_disp_fx if hist_disp_fx > 0.0 else amt_usd
        b_dt = _parse_row_date(booking_date)

        if not (
            math.isfinite(amt_local)
            and math.isfinite(amt_usd)
            and math.isfinite(amt_eur)
            and math.isfinite(amt_disp)
        ):
            continue

        is_banking_acct = acc_type in BANKING_ACCOUNT_TYPES
        if not is_banking_acct and not is_internal:
            continue

        raw_cat = str(tx.get("category") or "").strip()
        effective_cat = raw_cat if raw_cat else "Uncategorized"
        merchant_str = str(tx.get("merchant") or "")
        desc_str = str(tx.get("description") or "")

        # Sign-agnostic: refunds and returned rent must not leak into personal dates, months, or totals either
        is_rental_excluded = (
            not is_internal
            and tx_type in {"property_expense", "rent"}
            and str(tx.get("property_id") or "").strip() in rental_property_ids
        )

        display_transactions.append(
            {
                "id": int(tx["id"]),
                "account_id": str(tx["account_id"]),
                "account_name": acc_label,
                "booking_date": booking_date,
                "merchant": merchant_str,
                "description": desc_str,
                "category": effective_cat,
                "category_locked": is_locked,
                "can_categorize": bool(is_banking_acct and tx_type not in BROKERAGE_PROTECTED_TX_TYPES),
                "tx_type": tx_type,
                "amount_local": round(amt_local, 2),
                "currency": ccy,
                "amount_usd": round(amt_usd, 2),
                "amount_eur": round(amt_eur, 2),
                "amount_display": round(amt_disp, 2),
                "is_internal_transfer": is_internal,
                "transfer_pair_tx_id": int(tx["transfer_pair_tx_id"]) if tx.get("transfer_pair_tx_id") is not None else None,
                "is_recurring": is_recurring,
                "property_id": tx.get("property_id"),
                "is_rental_excluded": is_rental_excluded,
            }
        )

        if is_internal:
            internal_transfers_excluded_count += 1
            pair_id = tx.get("transfer_pair_tx_id")
            tx_id = int(tx["id"])
            if pair_id is not None:
                if tx_id not in counted_transfer_ids and int(pair_id) not in counted_transfer_ids:
                    internal_transfers_excluded_usd += abs(amt_usd)
                    counted_transfer_ids.add(tx_id)
                    counted_transfer_ids.add(int(pair_id))
            elif amt_local < 0.0:
                internal_transfers_excluded_usd += abs(amt_usd)
            continue

        if tx_type in EXCLUDED_LIVING_TX_TYPES:
            continue

        if is_rental_excluded:
            rental_cashflow_excluded_count += 1
            # Gross totals, matching Real Estate `bank_reconciliation`
            if tx_type == "property_expense" and amt_local < 0.0:
                rental_expenses_excluded_usd += abs(amt_usd)
                rental_expenses_excluded_eur += abs(amt_eur)
                rental_expenses_excluded_display += abs(amt_disp)
            elif tx_type == "rent" and amt_local > 0.0:
                rental_income_excluded_usd += amt_usd
                rental_income_excluded_eur += amt_eur
                rental_income_excluded_display += amt_disp
            continue

        if b_dt is not None:
            effective_dates.append(b_dt)

        month_key = booking_date[:7]
        m_entry = monthly_agg.setdefault(
            month_key,
            {
                "spend_usd": 0.0,
                "income_usd": 0.0,
                "spend_eur": 0.0,
                "income_eur": 0.0,
                "spend_display": 0.0,
                "income_display": 0.0,
            },
        )

        is_spend = (tx_type in {"spend", "fee", "tax", "property_expense"} and amt_local < 0.0) or (
            tx_type == "pending" and include_pending and amt_local < 0.0
        )
        is_spend_refund = tx_type in {"spend", "fee", "tax", "property_expense"} and amt_local > 0.0
        is_income = (tx_type in {"income", "rent"} and amt_local > 0.0) or (
            tx_type == "pending" and include_pending and amt_local > 0.0
        )

        if is_spend:
            spend_usd = abs(amt_usd)
            spend_eur = abs(amt_eur)
            spend_disp = abs(amt_disp)
            total_spend_usd += spend_usd
            total_spend_eur += spend_eur
            total_spend_display += spend_disp
            total_spend_tx_count += 1
            m_entry["spend_usd"] += spend_usd
            m_entry["spend_eur"] += spend_eur
            m_entry["spend_display"] += spend_disp

            cat = effective_cat
            c_entry = by_category_agg.setdefault(cat, {"usd": 0.0, "eur": 0.0, "display": 0.0, "count": 0})
            c_entry["usd"] += spend_usd
            c_entry["eur"] += spend_eur
            c_entry["display"] += spend_disp
            c_entry["count"] += 1

            ccy_entry = by_currency_agg.setdefault(ccy, {"local": 0.0, "usd": 0.0})
            ccy_entry["local"] += abs(amt_local)
            ccy_entry["usd"] += spend_usd

            if cat.lower() == "uncategorized":
                uncat_spend_usd += spend_usd
                uncat_spend_eur += spend_eur
                uncat_spend_display += spend_disp
                uncat_tx_count += 1
                uncat_living_spend_ids.add(int(tx["id"]))
                g_key, g_display, g_clean = _normalize_triage_merchant(merchant_str, desc_str)
                g_entry = uncat_groups_agg.setdefault(
                    g_key,
                    {
                        "group_key": g_key,
                        "display_name": g_display,
                        "clean_phrase": g_clean,
                        "total_usd": 0.0,
                        "total_eur": 0.0,
                        "total_display": 0.0,
                        "items": [],
                        "currencies": set(),
                        "accounts": set(),
                        "connections": set(),
                        "sources": set(),
                    },
                )
                inst_id = str(acc["institution_id"])
                connection = connection_names.get(inst_id, inst_id)
                g_entry["total_usd"] += spend_usd
                g_entry["total_eur"] += spend_eur
                g_entry["total_display"] += spend_disp
                g_entry["currencies"].add(ccy)
                g_entry["accounts"].add(acc_label)
                g_entry["connections"].add(connection)
                g_entry["sources"].add(_source_label(connection, acc_label))
                g_entry["items"].append(
                    {
                        "id": int(tx["id"]),
                        "booking_date": booking_date,
                        "merchant": merchant_str,
                        "description": desc_str,
                    }
                )

            if is_recurring:
                mkey = _normalize_merchant_key(tx.get("merchant") or tx.get("description")) or f"tx_{tx['id']}"
                recurring_groups.setdefault((mkey, ccy), []).append(
                    {
                        "merchant": str(tx.get("merchant") or tx.get("description") or "Recurring Charge"),
                        "category": cat,
                        "booking_date": booking_date,
                        "date_obj": b_dt,
                        "amount_usd": spend_usd,
                    }
                )
        elif is_spend_refund:
            refund_usd = abs(amt_usd)
            refund_eur = abs(amt_eur)
            refund_disp = abs(amt_disp)
            total_spend_usd -= refund_usd
            total_spend_eur -= refund_eur
            total_spend_display -= refund_disp
            m_entry["spend_usd"] -= refund_usd
            m_entry["spend_eur"] -= refund_eur
            m_entry["spend_display"] -= refund_disp

            cat = effective_cat
            c_entry = by_category_agg.setdefault(cat, {"usd": 0.0, "eur": 0.0, "display": 0.0, "count": 0})
            c_entry["usd"] -= refund_usd
            c_entry["eur"] -= refund_eur
            c_entry["display"] -= refund_disp

            ccy_entry = by_currency_agg.setdefault(ccy, {"local": 0.0, "usd": 0.0})
            ccy_entry["local"] -= abs(amt_local)
            ccy_entry["usd"] -= refund_usd

            if cat.strip().lower() == "uncategorized":
                uncat_refund_usd += refund_usd
                uncat_refund_eur += refund_eur
                uncat_refund_display += refund_disp
        elif is_income:
            total_income_usd += amt_usd
            total_income_eur += amt_eur
            total_income_display += amt_disp
            m_entry["income_usd"] += amt_usd
            m_entry["income_eur"] += amt_eur
            m_entry["income_display"] += amt_disp

    # Resolve effective window guaranteeing start_date <= end_date even on empty one-sided ranges
    eff_start_dt = start_dt or (min(effective_dates) if effective_dates else (end_dt or date.today()))
    eff_end_dt = end_dt or (max(effective_dates) if effective_dates else eff_start_dt)
    days_spanned = max(1, (eff_end_dt - eff_start_dt).days + 1)
    months_by_days = max(1.0, days_spanned / 30.4375)
    if start_dt is None and end_dt is None and monthly_agg:
        months_covered = round(max(float(len(monthly_agg)), months_by_days, 1.0), 2)
    else:
        months_covered = round(months_by_days, 2)

    monthly_burn_usd = total_spend_usd / months_covered
    monthly_burn_eur = total_spend_eur / months_covered
    monthly_burn_display = total_spend_display / months_covered
    monthly_income_usd = total_income_usd / months_covered
    monthly_income_eur = total_income_eur / months_covered
    monthly_income_display = total_income_display / months_covered
    net_savings_usd = total_income_usd - total_spend_usd
    net_savings_eur = total_income_eur - total_spend_eur
    net_savings_display = total_income_display - total_spend_display
    savings_rate_pct = (
        ((total_income_usd - total_spend_usd) / total_income_usd * 100.0)
        if total_income_usd > 0.0
        else None
    )

    def _cz(val: float) -> float:
        if not math.isfinite(val):
            return 0.0
        r = round(val, 2)
        return 0.0 if r == 0.0 else r

    by_category = [
        {
            "category": cat,
            "total_usd": _cz(vals["usd"]),
            "total_eur": _cz(vals["eur"]),
            "total_display": _cz(vals["display"]),
            "monthly_avg_usd": _cz(vals["usd"] / months_covered),
            "monthly_avg_eur": _cz(vals["eur"] / months_covered),
            "monthly_avg_display": _cz(vals["display"] / months_covered),
            "share_pct": _cz((vals["usd"] / total_spend_usd * 100.0) if total_spend_usd > 0.0 else 0.0),
            "tx_count": int(vals["count"]),
        }
        for cat, vals in sorted(by_category_agg.items(), key=lambda kv: (-kv[1]["usd"], kv[0]))
    ]

    by_currency = [
        {
            "currency": ccy,
            "spend_local": _cz(vals["local"]),
            "spend_usd": _cz(vals["usd"]),
            "share_pct": _cz((vals["usd"] / total_spend_usd * 100.0) if total_spend_usd > 0.0 else 0.0),
        }
        for ccy, vals in sorted(by_currency_agg.items(), key=lambda kv: (-kv[1]["usd"], kv[0]))
    ]

    monthly_trend = [
        {
            "month": month_str,
            "spend_usd": _cz(vals["spend_usd"]),
            "income_usd": _cz(vals["income_usd"]),
            "net_usd": _cz(vals["income_usd"] - vals["spend_usd"]),
            "spend_eur": _cz(vals["spend_eur"]),
            "income_eur": _cz(vals["income_eur"]),
            "spend_display": _cz(vals["spend_display"]),
            "income_display": _cz(vals["income_display"]),
        }
        for month_str, vals in sorted(monthly_agg.items())
    ]

    recurring_charges: list[dict[str, Any]] = []
    for key, items in recurring_groups.items():
        items.sort(key=lambda x: x["booking_date"])
        cadence = full_cadence_map.get(key)
        if cadence is None:
            dates_list = [it["date_obj"] for it in items if it["date_obj"] is not None]
            cadence = "monthly"
            if len(dates_list) >= 2:
                gaps = [(dates_list[i + 1] - dates_list[i]).days for i in range(len(dates_list) - 1)]
                if gaps and statistics.median(gaps) >= 300.0:
                    cadence = "annual"
        avg_usd = sum(it["amount_usd"] for it in items) / len(items)
        annualized_usd = avg_usd * (12.0 if cadence == "monthly" else 1.0)
        latest = items[-1]
        recurring_charges.append(
            {
                "merchant": latest["merchant"],
                "category": latest["category"],
                "cadence": cadence,
                "avg_amount_usd": round(avg_usd, 2),
                "annualized_usd": round(annualized_usd, 2),
                "occurrences": len(items),
                "last_date": latest["booking_date"],
            }
        )
    recurring_charges.sort(key=lambda r: (-r["annualized_usd"], r["merchant"]))
    recurring_monthly_usd = sum(r["annualized_usd"] / 12.0 for r in recurring_charges)

    # Full-window Uncategorized Triage summary & ranked merchant groups (never truncated by transaction_limit)
    uncat_groups_all: list[dict[str, Any]] = []
    for g in uncat_groups_agg.values():
        g_items = sorted(g["items"], key=lambda it: (it["booking_date"], it["id"]), reverse=True)
        latest_item = g_items[0]
        all_tx_ids = [int(it["id"]) for it in g_items]
        suggested_pattern = _build_group_suggested_pattern(g_items, g["clean_phrase"])
        uncat_groups_all.append(
            {
                "group_key": g["group_key"],
                "display_name": g["display_name"],
                "sample_merchant": latest_item["merchant"],
                "sample_description": latest_item["description"],
                "suggested_pattern": suggested_pattern,
                "tx_count": len(g_items),
                "tx_ids": all_tx_ids[:MAX_GROUP_TX_IDS],
                "tx_ids_truncated": len(all_tx_ids) > MAX_GROUP_TX_IDS,
                "total_usd": round(g["total_usd"], 2),
                "total_eur": round(g["total_eur"], 2),
                "total_display": round(g["total_display"], 2),
                "share_of_uncategorized_pct": round(
                    (g["total_usd"] / uncat_spend_usd * 100.0) if uncat_spend_usd > 0.0 else 0.0,
                    2,
                ),
                "latest_date": latest_item["booking_date"],
                "currencies": sorted(g["currencies"]),
                "accounts": sorted(g["accounts"]),
                "connections": sorted(g["connections"]),
                "sources": sorted(g["sources"]),
            }
        )
    uncat_groups_all.sort(key=lambda grp: (-grp["total_usd"], -grp["tx_count"], grp["display_name"].lower()))
    uncategorized_groups = uncat_groups_all[:uncategorized_group_limit]
    uncat_net_usd = max(0.0, uncat_spend_usd - uncat_refund_usd)
    uncat_net_eur = max(0.0, uncat_spend_eur - uncat_refund_eur)
    uncat_net_display = max(0.0, uncat_spend_display - uncat_refund_display)
    uncat_share_pct = (
        min(100.0, max(0.0, uncat_net_usd / total_spend_usd * 100.0))
        if total_spend_usd > 0.0
        else 0.0
    )
    uncategorized_summary = {
        "total_usd": _cz(uncat_net_usd),
        "total_eur": _cz(uncat_net_eur),
        "total_display": _cz(uncat_net_display),
        "share_pct": _cz(uncat_share_pct),
        "tx_count": uncat_tx_count,
        "group_count": len(uncat_groups_all),
        "total_spend_tx_count": total_spend_tx_count,
        "categorized_tx_count": max(0, total_spend_tx_count - uncat_tx_count),
        "categorized_pct": round(max(0.0, min(100.0, 100.0 - uncat_share_pct)), 1),
    }

    display_transactions.sort(key=lambda t: (t["booking_date"], t["id"]), reverse=True)
    transactions_total_count = len(display_transactions)
    if clean_category_filter is not None:
        cat_filter_lower = clean_category_filter.lower()
        is_transfer_filter = cat_filter_lower in {"transfer", "fx conversion", "fx_conversion"}
        if is_transfer_filter:
            filtered_list = [
                t
                for t in display_transactions
                if t["category"].strip().lower() == cat_filter_lower
            ]
        elif cat_filter_lower == "uncategorized":
            # Strictly match exact living-spend outflows counted in uncategorized_summary.tx_count
            filtered_list = [
                t
                for t in display_transactions
                if int(t["id"]) in uncat_living_spend_ids
            ]
        else:
            # Allow both living-spend categories and custom manually-excluded transfer categories
            # (e.g. "Brokerage Funding" with tx_type="transfer", is_internal_transfer=0)
            filtered_list = [
                t
                for t in display_transactions
                if not t["is_internal_transfer"]
                and t["category"].strip().lower() == cat_filter_lower
            ]
    else:
        filtered_list = display_transactions
    transactions_filtered_count = len(filtered_list)
    capped_transactions = filtered_list[:transaction_limit]

    rule_rows = repo.list_category_rules(enabled_only=True)
    category_rules = [
        {
            "id": int(r["id"]),
            "pattern": str(r["pattern"]),
            "category": str(r["category"]),
            "tx_type": r["tx_type"],
            "property_id": r.get("property_id"),
            "priority": int(r["priority"]),
        }
        for r in rule_rows
    ]
    for r in rule_rows:
        pat_str = str(r["pattern"])
        try:
            compile_safe_category_regex(pat_str)
        except ValueError as exc:
            warn_msg = f"Category rule #{int(r['id'])} ('{pat_str}') was skipped: {exc}"
            if warn_msg not in seen_warnings:
                warnings.append(warn_msg)
                seen_warnings.add(warn_msg)
    available_categories = build_available_categories(repo, primary_accounts=primary_accounts)
    today_utc_str = utc_today().isoformat()

    def _is_property_sold(prop: dict[str, Any]) -> bool:
        if not prop.get("active"):
            return True
        disposed = str(prop.get("disposed_date") or "").strip()
        return bool(disposed and disposed <= today_utc_str)

    available_properties = [
        {
            "id": str(p["id"]),
            "name": str(p["name"]),
            "property_role": str(p["property_role"]),
        }
        for p in properties_list
        if not _is_property_sold(p)
    ]
    sold_properties = sorted(
        (
            {
                "id": str(p["id"]),
                "name": str(p["name"]),
                "property_role": str(p["property_role"]),
            }
            for p in properties_list
            if _is_property_sold(p)
        ),
        key=lambda p: (p["name"], p["id"]),
    )

    return {
        "start_date": eff_start_dt.isoformat(),
        "end_date": eff_end_dt.isoformat(),
        "months_covered": months_covered,
        "display_currency": display_currency,
        "fx_usd_per_eur": round(latest_fx, 6),
        "fx_rates_usd": fx_rates_usd,
        "fx_as_of": fx_as_of if display_currency == "USD" else fx_as_of_by_ccy.get(display_currency, fx_as_of),
        "include_pending": bool(include_pending),
        "active_category_filter": clean_category_filter,
        "summary": {
            "total_spend_usd": _cz(total_spend_usd),
            "total_spend_eur": _cz(total_spend_eur),
            "total_spend_display": _cz(total_spend_display),
            "total_income_usd": _cz(total_income_usd),
            "total_income_eur": _cz(total_income_eur),
            "total_income_display": _cz(total_income_display),
            "net_savings_usd": _cz(net_savings_usd),
            "net_savings_eur": _cz(net_savings_eur),
            "net_savings_display": _cz(net_savings_display),
            "monthly_burn_usd": _cz(monthly_burn_usd),
            "monthly_burn_eur": _cz(monthly_burn_eur),
            "monthly_burn_display": _cz(monthly_burn_display),
            "monthly_income_usd": _cz(monthly_income_usd),
            "monthly_income_eur": _cz(monthly_income_eur),
            "monthly_income_display": _cz(monthly_income_display),
            "savings_rate_pct": _cz(savings_rate_pct) if savings_rate_pct is not None else None,
            "internal_transfers_excluded_count": internal_transfers_excluded_count,
            "internal_transfers_excluded_usd": _cz(internal_transfers_excluded_usd),
            "rental_cashflow_excluded_count": rental_cashflow_excluded_count,
            "rental_expenses_excluded_usd": _cz(rental_expenses_excluded_usd),
            "rental_expenses_excluded_eur": _cz(rental_expenses_excluded_eur),
            "rental_expenses_excluded_display": _cz(rental_expenses_excluded_display),
            "rental_income_excluded_usd": _cz(rental_income_excluded_usd),
            "rental_income_excluded_eur": _cz(rental_income_excluded_eur),
            "rental_income_excluded_display": _cz(rental_income_excluded_display),
            "recurring_monthly_usd": _cz(recurring_monthly_usd),
        },
        "by_category": by_category,
        "by_currency": by_currency,
        "monthly_trend": monthly_trend,
        "recurring_charges": recurring_charges,
        "uncategorized_summary": uncategorized_summary,
        "uncategorized_groups": uncategorized_groups,
        "available_categories": available_categories,
        "available_properties": available_properties,
        "sold_properties": sold_properties,
        "transactions": capped_transactions,
        "transactions_total_count": transactions_total_count,
        "transactions_filtered_count": transactions_filtered_count,
        "category_rules": category_rules,
        "warnings": warnings,
        "advisory_disclaimer": ADVISORY_DISCLAIMER,
    }
