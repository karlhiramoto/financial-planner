"""Deterministic per-broker and per-bank Accounts & Holdings Overview engine.

Reuses the exact classification rules (`db/enums.py`) and holding FX valuation
(`engines/net_worth._holding_value_usd`) so every broker, cash, and debt subtotal
reconciles to the exact cent with `compute_net_worth_summary`.
"""

from __future__ import annotations

import re
from datetime import datetime, UTC
from typing import Any, Literal

from ..connectors.market_data import normalize_ticker_for_yahoo
from ..db.enums import (
    CREDIT_CARD_TYPES,
    DEFAULT_TAX_BUCKET_BY_TYPE,
    STANDALONE_DEBT_TYPES,
    AccountGroup,
    classify_account_group,
    parse_account_type,
    parse_tax_bucket,
)
from ..db.repository import LedgerRepository
from ..util.currency import (
    SUPPORTED_DISPLAY_CURRENCIES,
    format_fx_pair,
    resolve_display_currency,
)
from ..util.numbers import round2 as _round2
from .net_worth import _holding_value_usd, infer_empty_institution_kind

VALID_GROUPS = frozenset({"all", "brokers", "retirement", "banks", "debt"})
VALID_CURRENCIES = SUPPORTED_DISPLAY_CURRENCIES  # kept for callers/tests importing the old name

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_IBAN_PREFIX_RE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{8,30}$")
_EBIH_PREFIX_RE = re.compile(r"^(ebih:[0-9a-f]{8,})(?::(.*))?$", re.IGNORECASE)
_PREFIX_HASH_RE = re.compile(r"^(?:ebih:|plaid:)[0-9a-f]{8,}(?::|$)", re.IGNORECASE)
_ID_HASH_TAIL_RE = re.compile(
    r"(?:^|_)(?:ih_[0-9a-f]{8}|bh_[0-9a-f]{12}|acct_(?=[0-9a-f]*[a-f])[0-9a-f]{8})(?:_[a-z]{3})?(?:_[0-9a-f]{8})?(?:_\d+)?$",
    re.IGNORECASE,
)
_MULTI_POCKET_HASH_TAIL_RE = re.compile(r"_[a-z]{3}_[0-9a-f]{8}(?:_\d+)?$", re.IGNORECASE)
_HEX_HASH_RE = re.compile(r"^(?=[0-9a-f]{12,}$)[0-9a-f]{2,}[a-f][0-9a-f]*$", re.IGNORECASE)
_MASKED_TAIL_RE = re.compile(r"(?:\.{3}|X{2,}|\*{2,}|\u2022{2,})(\d{3,4})(?=\D|$)", re.IGNORECASE)
_ID_DIGITS_TAIL_RE = re.compile(
    r"[_-](\d{3,4})(?:_[a-z]{3}(?:_[0-9a-f]{8}(?:_\d+)?)?)?$",
    re.IGNORECASE,
)
_CALENDAR_DATE_RE = re.compile(
    r"^(?:19|20)\d{2}[-/](?:0?[1-9]|1[0-2])[-/](?:0?[1-9]|[12]\d|3[01])$"
    r"|^(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])$"
)
_LONG_DIGIT_RUN_RE = re.compile(r"(?<!\d)\d+(?:[-\s]+\d+)+(?!\d)|(?<!\d)\d{5,}(?!\d)")


def _is_hash_like_external_id(ext: str) -> bool:
    if _IBAN_PREFIX_RE.match(ext):
        return False
    return bool(
        _PREFIX_HASH_RE.match(ext)
        or _ID_HASH_TAIL_RE.search(ext)
        or _MULTI_POCKET_HASH_TAIL_RE.search(ext)
        or _UUID_RE.match(ext)
        or _HEX_HASH_RE.match(ext)
    )


def _mask_external_id(raw: str | None) -> str | None:
    """Mask any >4-digit account number or IBAN run in `external_id` before emitting to LLM/UI."""
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None

    # Preserve Enable Banking `ebih:<hash24>[:<slug>]` hash prefix intact; only mask the trailing slug if needed.
    ebih_match = _EBIH_PREFIX_RE.match(cleaned)
    if ebih_match:
        prefix, tail = ebih_match.group(1), ebih_match.group(2)
        if tail is None:
            return prefix
        masked_tail = _mask_external_id(tail)
        return f"{prefix}:{masked_tail}" if masked_tail else prefix

    if _is_hash_like_external_id(cleaned):
        return cleaned

    def _repl(match: re.Match[str]) -> str:
        token = match.group(0)
        if _CALENDAR_DATE_RE.match(token):
            return token
        digits = re.sub(r"\D", "", token)
        return f"...{digits[-4:]}" if len(digits) > 4 else token

    return _LONG_DIGIT_RUN_RE.sub(_repl, cleaned)


def _extract_account_suffix(
    account_id: str,
    external_id: str | None,
    name: str | None = None,
) -> str | None:
    """Extract a safe masked `...last4` (or `...last3`) suffix from external_id, name, or id."""
    ext = str(external_id).strip() if external_id else ""
    ebih_match = _EBIH_PREFIX_RE.match(ext) if ext else None
    ebih_slug = (ebih_match.group(2) or "").strip() if ebih_match else ""
    ext_is_hash = _is_hash_like_external_id(ext) if ext else False

    # 1. Explicit masked tails in non-hash external_id or name take precedence over raw digit scraping
    if ext and not ext_is_hash:
        m_ext_mask = _MASKED_TAIL_RE.search(ext)
        if m_ext_mask:
            return f"...{m_ext_mask.group(1)}"

    if name:
        m_name = _MASKED_TAIL_RE.search(str(name))
        if m_name:
            return f"...{m_name.group(1)}"

    # 2. Raw digit extraction from non-hash external_id (e.g. IBANs, broker account codes)
    if ext and not ext_is_hash:
        digits = re.findall(r"\d", ext)
        if len(digits) >= 4:
            return f"...{''.join(digits[-4:])}"

    # 3. Trailing 3-4 digits on non-hash account_id (or Enable Banking slug tail), skipping UID-only hash slugs
    for candidate in (str(account_id).strip() if account_id else "", ebih_slug):
        if candidate and not _ID_HASH_TAIL_RE.search(candidate):
            m_tail = _ID_DIGITS_TAIL_RE.search(candidate)
            if m_tail:
                return f"...{m_tail.group(1)}"

    return None


def _normalize_label(text: str) -> str:
    return " ".join(str(text or "").strip().lower().split())


def _account_suffixes(accounts: list[dict[str, Any]]) -> dict[str, str | None]:
    return {
        str(acc["id"]): _extract_account_suffix(str(acc["id"]), acc.get("external_id"), acc.get("name"))
        for acc in accounts
    }


def _resolve_effective_names(
    accounts: list[dict[str, Any]],
    suffix_by_id: dict[str, str | None],
) -> dict[str, str]:
    """Resolve user-visible `effective_name` with automatic duplicate-name disambiguation per institution."""
    by_inst_norm: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for acc in accounts:
        raw_disp = str(acc.get("display_name") or "").strip()
        if raw_disp:
            continue
        key = (str(acc["institution_id"]), _normalize_label(str(acc["name"])))
        by_inst_norm.setdefault(key, []).append(acc)

    effective: dict[str, str] = {}
    for acc in accounts:
        aid = str(acc["id"])
        raw_disp = str(acc.get("display_name") or "").strip()
        raw_name = str(acc.get("name") or aid).strip() or aid
        if raw_disp:
            effective[aid] = raw_disp
            continue

        key = (str(acc["institution_id"]), _normalize_label(raw_name))
        peers = by_inst_norm.get(key, [])
        if len(peers) < 2:
            effective[aid] = raw_name
            continue

        suffix = suffix_by_id.get(aid)
        ccy = str(acc.get("currency") or "USD").upper()
        peer_suffixes = [suffix_by_id.get(str(p["id"])) for p in peers]
        peer_ccys = [str(p.get("currency") or "USD").upper() for p in peers]
        peer_pairs = [
            (suffix_by_id.get(str(p["id"])), str(p.get("currency") or "USD").upper())
            for p in peers
        ]

        if suffix and peer_suffixes.count(suffix) == 1 and suffix not in raw_name:
            effective[aid] = f"{raw_name} ({suffix})"
        elif peer_ccys.count(ccy) == 1:
            if suffix and suffix not in raw_name and peer_suffixes.count(suffix) > 1:
                effective[aid] = f"{raw_name} ({suffix} {ccy})"
            else:
                effective[aid] = f"{raw_name} ({ccy})"
        elif suffix and peer_pairs.count((suffix, ccy)) == 1:
            if suffix not in raw_name:
                effective[aid] = f"{raw_name} ({suffix} {ccy})"
            else:
                effective[aid] = f"{raw_name} ({ccy})"
        else:
            effective[aid] = f"{raw_name} ({aid})"

    return effective


def resolve_effective_account_names(accounts: list[dict[str, Any]]) -> dict[str, str]:
    """Return the `effective_name` per account ID, so other engines label accounts as the Accounts tab does."""
    return _resolve_effective_names(accounts, _account_suffixes(accounts))


def compute_accounts_overview(
    repo: LedgerRepository,
    *,
    currency: str = "USD",
    group: Literal["all", "brokers", "retirement", "banks", "debt"] = "all",
    institution_id: str | None = None,
    include_holdings: bool = True,
    include_zero_balance: bool = True,
    include_inactive: bool = False,
    holdings_limit_per_account: int | None = None,
) -> dict[str, Any]:
    """Compute per-broker, per-retirement (with holdings), and per-bank (cash & debt) overview reconciling with Net Worth."""
    display_ccy = resolve_display_currency(currency)

    clean_group = str(group or "all").strip().lower()
    if clean_group not in VALID_GROUPS:
        raise ValueError(f"Unsupported group '{clean_group}'. Expected one of {sorted(VALID_GROUPS)}.")

    filter_inst_id: str | None = None
    if institution_id is not None:
        if not isinstance(institution_id, str):
            raise ValueError("institution_id must be a string or null.")
        stripped = institution_id.strip()
        filter_inst_id = stripped if stripped else None

    if not isinstance(include_holdings, bool):
        raise ValueError("include_holdings must be a boolean.")
    if not isinstance(include_zero_balance, bool):
        raise ValueError("include_zero_balance must be a boolean.")
    if not isinstance(include_inactive, bool):
        raise ValueError("include_inactive must be a boolean.")
    if holdings_limit_per_account is not None:
        if (
            isinstance(holdings_limit_per_account, bool)
            or not isinstance(holdings_limit_per_account, int)
            or holdings_limit_per_account < 0
        ):
            raise ValueError("holdings_limit_per_account must be a non-negative integer.")

    fx_rates_usd, fx_as_of_by_ccy = repo.get_display_fx_rates()
    fx_rate, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")
    to_eur = (lambda usd: usd / fx_rate) if fx_rate > 0 else (lambda usd: usd)
    today_str = datetime.now(UTC).strftime("%Y-%m-%d")

    all_institutions = repo.list_institutions(enabled_only=False)
    inst_by_id = {str(inst["id"]): inst for inst in all_institutions}
    all_accounts = repo.list_accounts(active_only=not include_inactive)
    all_holdings = repo.list_latest_holdings(primary_only=False, include_inactive=include_inactive)
    override_map = repo.get_ticker_category_map()

    holdings_by_account_raw: dict[str, list[dict[str, Any]]] = {}
    for h in all_holdings:
        holdings_by_account_raw.setdefault(str(h["account_id"]), []).append(h)

    suffix_by_id = _account_suffixes(all_accounts)
    effective_name_by_id = _resolve_effective_names(all_accounts, suffix_by_id)

    # Pass 1: Evaluate every account's exact USD/EUR values, holdings, and global active net-worth totals
    evaluated_accounts: list[dict[str, Any]] = []
    global_brokers_usd = 0.0
    global_retirement_usd = 0.0
    global_banks_gross_cash_usd = 0.0

    for acc in all_accounts:
        aid = str(acc["id"])
        inst_id = str(acc["institution_id"])
        inst = inst_by_id.get(inst_id)
        inst_name = str(inst["name"]) if inst else inst_id
        country_group = str(inst.get("country_group") or "GLOBAL") if inst else "GLOBAL"

        raw_type = str(acc.get("account_type") or "").strip().lower()
        parsed_type = parse_account_type(raw_type, strict=False)
        parsed_bucket = parse_tax_bucket(
            acc.get("tax_bucket"),
            strict=False,
            default=DEFAULT_TAX_BUCKET_BY_TYPE[parsed_type],
        )
        acct_group = classify_account_group(parsed_type, tax_bucket=parsed_bucket)

        active = bool(acc["active"])
        include_nw = bool(acc["include_in_net_worth"])
        is_primary = bool(acc["is_dedup_primary"])
        if not active:
            excluded_reason: str | None = "inactive"
        elif not include_nw:
            excluded_reason = "excluded_by_user"
        elif not is_primary:
            excluded_reason = "shadow_duplicate"
        else:
            excluded_reason = None
        counts_in_nw = excluded_reason is None

        acct_fx_warnings: set[str] = set()
        acct_ccy = str(acc.get("currency") or "USD").upper()
        cash_local = float(acc.get("balance_local") or 0.0)
        cash_usd, cash_warn = repo.convert_to_usd(cash_local, acct_ccy)
        if cash_warn and counts_in_nw:
            acct_fx_warnings.add(cash_warn)
        cash_eur = to_eur(cash_usd)

        raw_h_list = [] if acct_group == AccountGroup.DEBT else holdings_by_account_raw.get(aid, [])
        holding_records: list[dict[str, Any]] = []
        holdings_usd_sum = 0.0
        holdings_as_of: str | None = None
        local_ccy_totals: dict[str, float] = {}

        for h in raw_h_list:
            h_ccy = str(h.get("currency") or acct_ccy or "USD").upper()
            h_warn_sink: set[str] = acct_fx_warnings if counts_in_nw else set()
            h_mv_usd = _holding_value_usd(repo, h, h_warn_sink)
            h_mv_eur = to_eur(h_mv_usd)
            h_mv_local = float(h.get("market_value_local") or 0.0)
            if h_mv_local == 0.0 and h_mv_usd != 0.0 and h_ccy == "USD":
                h_mv_local = h_mv_usd
            holdings_usd_sum += h_mv_usd

            cb_local = float(h.get("cost_basis_local") or 0.0)
            if cb_local > 0.0:
                cb_usd, _ = repo.convert_to_usd(cb_local, h_ccy)
                gain_usd: float | None = round(h_mv_usd - cb_usd, 2)
                gain_pct: float | None = (
                    round(((h_mv_usd - cb_usd) / cb_usd) * 100.0, 2) if cb_usd > 0.0 else None
                )
            else:
                cb_usd = 0.0
                gain_usd = None
                gain_pct = None

            as_of = str(h["as_of_date"]) if h.get("as_of_date") else None
            if as_of and (holdings_as_of is None or as_of > holdings_as_of):
                holdings_as_of = as_of

            local_ccy_totals[h_ccy] = local_ccy_totals.get(h_ccy, 0.0) + h_mv_local

            norm_ticker_str = str(h["normalized_ticker"])
            canon_ticker = normalize_ticker_for_yahoo(norm_ticker_str)
            holding_records.append(
                {
                    "_mv_usd_raw": h_mv_usd,
                    "ticker": str(h["ticker"]),
                    "normalized_ticker": norm_ticker_str,
                    "name": str(h.get("name") or h["ticker"]),
                    "asset_category": str(h.get("asset_category") or "Uncategorized"),
                    "category_locked": bool(canon_ticker and canon_ticker in override_map),
                    "currency": h_ccy,
                    "quantity": float(h.get("quantity") or 0.0),
                    "market_price_local": float(h.get("market_price_local") or 0.0),
                    "market_value_local": _round2(h_mv_local),
                    "market_value_usd": _round2(h_mv_usd),
                    "market_value_eur": _round2(h_mv_eur),
                    "cost_basis_local": _round2(cb_local),
                    "cost_basis_usd": _round2(cb_usd),
                    "unrealized_gain_usd": _round2(gain_usd) if gain_usd is not None else None,
                    "unrealized_gain_pct": _round2(gain_pct) if gain_pct is not None else None,
                    "account_weight_pct": 0.0,
                    "portfolio_weight_pct": 0.0,
                    "as_of_date": as_of,
                    "source": str(h["source"]) if h.get("source") else None,
                    "expense_ratio_bps": (
                        float(h["expense_ratio_bps"]) if h.get("expense_ratio_bps") is not None else None
                    ),
                    "dividend_yield_pct": (
                        float(h["dividend_yield_pct"]) if h.get("dividend_yield_pct") is not None else None
                    ),
                }
            )

        if acct_group == AccountGroup.DEBT:
            debt_mag_usd = abs(cash_usd)
            debt_mag_local = abs(cash_local)
            cash_local = -debt_mag_local if debt_mag_local > 0.0 else 0.0
            cash_usd = -debt_mag_usd if debt_mag_usd > 0.0 else 0.0
            cash_eur = to_eur(cash_usd)
            if abs(cash_eur) < 1e-9:
                cash_eur = 0.0
            total_usd = cash_usd
            local_ccy_totals[acct_ccy] = local_ccy_totals.get(acct_ccy, 0.0) + cash_local
        else:
            total_usd = holdings_usd_sum + cash_usd
            if abs(cash_local) > 1e-9 or not local_ccy_totals:
                local_ccy_totals[acct_ccy] = local_ccy_totals.get(acct_ccy, 0.0) + cash_local

        total_eur = to_eur(total_usd)
        if abs(total_eur) < 1e-9:
            total_eur = 0.0
        if abs(cash_local) < 1e-9:
            cash_local = 0.0
        if abs(cash_usd) < 1e-9:
            cash_usd = 0.0
        if abs(cash_eur) < 1e-9:
            cash_eur = 0.0

        if counts_in_nw:
            if acct_group == AccountGroup.BROKER:
                global_brokers_usd += total_usd
            elif acct_group == AccountGroup.RETIREMENT:
                global_retirement_usd += total_usd
            elif acct_group == AccountGroup.BANK:
                global_banks_gross_cash_usd += total_usd

        holding_records.sort(
            key=lambda item: (-float(item["_mv_usd_raw"]), str(item["normalized_ticker"]).upper())
        )
        acct_denom_usd = max(total_usd, holdings_usd_sum)
        for rec in holding_records:
            mv_raw = float(rec["_mv_usd_raw"])
            rec["account_weight_pct"] = (
                _round2((mv_raw / acct_denom_usd) * 100.0) if acct_denom_usd > 0.0 else 0.0
            )

        is_zero_balance = (
            abs(total_usd) < 0.005 and abs(cash_local) < 0.005 and len(holding_records) == 0
        )

        evaluated_accounts.append(
            {
                "_inst_id": inst_id,
                "_acct_group": acct_group,
                "_raw_type": raw_type,
                "_counts_in_nw": counts_in_nw,
                "_is_zero_balance": is_zero_balance,
                "_cash_usd_raw": cash_usd,
                "_holdings_usd_raw": holdings_usd_sum,
                "_total_usd_raw": total_usd,
                "_local_ccy_totals": local_ccy_totals,
                "_holding_records": holding_records,
                "_fx_warnings": acct_fx_warnings,
                "id": aid,
                "institution_id": inst_id,
                "institution_name": inst_name,
                "country_group": country_group,
                "external_id": _mask_external_id(acc.get("external_id")),
                "account_suffix": suffix_by_id.get(aid),
                "name": str(acc["name"]),
                "display_name": acc.get("display_name"),
                "effective_name": effective_name_by_id[aid],
                "account_type": parsed_type.value,
                "tax_bucket": parsed_bucket.value,
                "account_group": acct_group.value,
                "account_type_locked": bool(acc.get("account_type_locked", False)),
                "institution_locked": bool(acc.get("institution_locked", False)),
                "currency": acct_ccy,
                "cash_balance_local": _round2(cash_local),
                "cash_balance_usd": _round2(cash_usd),
                "cash_balance_eur": _round2(cash_eur),
                "holdings_value_usd": _round2(holdings_usd_sum),
                "holdings_value_eur": _round2(to_eur(holdings_usd_sum)),
                "holdings_count": len(holding_records),
                "holdings_truncated": False,
                "total_value_usd": _round2(total_usd),
                "total_value_eur": _round2(total_eur),
                "portfolio_share_pct": 0.0,
                "balance_as_of": acc.get("balance_as_of"),
                "holdings_as_of": holdings_as_of,
                "dedup_group": acc.get("dedup_group"),
                "is_dedup_primary": is_primary,
                "include_in_net_worth": include_nw,
                "active": active,
                "excluded_from_net_worth_reason": excluded_reason,
                "holdings": [],
            }
        )

    global_investable_usd = global_brokers_usd + global_retirement_usd

    # Pass 2: Populate portfolio weights/shares and apply scope filters (`institution_id`, `group`, `include_zero_balance`)
    def _matches_group(acct_grp: AccountGroup) -> bool:
        if clean_group == "all":
            return True
        if clean_group == "brokers":
            return acct_grp == AccountGroup.BROKER
        if clean_group == "retirement":
            return acct_grp == AccountGroup.RETIREMENT
        if clean_group == "banks":
            return acct_grp == AccountGroup.BANK
        return acct_grp == AccountGroup.DEBT

    scope_brokers_usd = 0.0
    scope_broker_holdings_usd = 0.0
    scope_broker_cash_usd = 0.0
    scope_retirement_usd = 0.0
    scope_retirement_holdings_usd = 0.0
    scope_retirement_cash_usd = 0.0
    scope_banks_gross_cash_usd = 0.0
    scope_cc_debt_usd = 0.0
    scope_standalone_debt_usd = 0.0

    scope_broker_accounts_count = 0
    scope_retirement_accounts_count = 0
    scope_bank_accounts_count = 0
    scope_debt_accounts_count = 0
    scope_holdings_count = 0
    scope_unique_tickers: set[str] = set()
    scope_broker_unique_tickers: set[str] = set()
    scope_retirement_unique_tickers: set[str] = set()
    scope_zero_balance_count = 0
    scope_dedup_excluded_count = 0
    fx_warnings: set[str] = set()
    if display_ccy != "USD" and fx_as_of_by_ccy.get(display_ccy) == "fallback":
        fx_warnings.add(
            f"No cached {display_ccy}/USD FX rates found; using fallback rate "
            f"({format_fx_pair(display_ccy, fx_rates_usd.get(display_ccy, 1.0))}) until GLOBAL market sync runs."
        )

    broker_accts_by_inst: dict[str, list[dict[str, Any]]] = {}
    retirement_accts_by_inst: dict[str, list[dict[str, Any]]] = {}
    bank_accts_by_inst: dict[str, list[dict[str, Any]]] = {}

    for ev in evaluated_accounts:
        if filter_inst_id and ev["_inst_id"] != filter_inst_id:
            continue
        acct_grp: AccountGroup = ev["_acct_group"]
        if not _matches_group(acct_grp):
            continue

        fx_warnings.update(ev["_fx_warnings"])

        counts_in_nw = bool(ev["_counts_in_nw"])
        if ev["_is_zero_balance"]:
            scope_zero_balance_count += 1
        if ev["excluded_from_net_worth_reason"] == "shadow_duplicate":
            scope_dedup_excluded_count += 1

        if counts_in_nw:
            if acct_grp == AccountGroup.BROKER:
                scope_brokers_usd += float(ev["_total_usd_raw"])
                scope_broker_holdings_usd += float(ev["_holdings_usd_raw"])
                scope_broker_cash_usd += float(ev["_cash_usd_raw"])
                ev["portfolio_share_pct"] = (
                    _round2((float(ev["_total_usd_raw"]) / global_brokers_usd) * 100.0)
                    if global_brokers_usd > 0.0
                    else 0.0
                )
            elif acct_grp == AccountGroup.RETIREMENT:
                scope_retirement_usd += float(ev["_total_usd_raw"])
                scope_retirement_holdings_usd += float(ev["_holdings_usd_raw"])
                scope_retirement_cash_usd += float(ev["_cash_usd_raw"])
                ev["portfolio_share_pct"] = (
                    _round2((float(ev["_total_usd_raw"]) / global_retirement_usd) * 100.0)
                    if global_retirement_usd > 0.0
                    else 0.0
                )
            elif acct_grp == AccountGroup.BANK:
                scope_banks_gross_cash_usd += float(ev["_total_usd_raw"])
                ev["portfolio_share_pct"] = (
                    _round2((float(ev["_total_usd_raw"]) / global_banks_gross_cash_usd) * 100.0)
                    if global_banks_gross_cash_usd > 0.0
                    else 0.0
                )
            else:
                debt_mag = abs(float(ev["_cash_usd_raw"]))
                if ev["_raw_type"] in CREDIT_CARD_TYPES or ev["account_type"] in CREDIT_CARD_TYPES:
                    scope_cc_debt_usd += debt_mag
                elif ev["_raw_type"] in STANDALONE_DEBT_TYPES or ev["account_type"] in STANDALONE_DEBT_TYPES:
                    scope_standalone_debt_usd += debt_mag

            for rec in ev["_holding_records"]:
                scope_holdings_count += 1
                tk_u = str(rec["normalized_ticker"]).upper()
                scope_unique_tickers.add(tk_u)
                if acct_grp == AccountGroup.BROKER:
                    scope_broker_unique_tickers.add(tk_u)
                elif acct_grp == AccountGroup.RETIREMENT:
                    scope_retirement_unique_tickers.add(tk_u)

        # Finalize holding list payload
        final_holdings: list[dict[str, Any]] = []
        if include_holdings:
            source_recs = ev["_holding_records"]
            if holdings_limit_per_account is not None:
                source_recs = source_recs[:holdings_limit_per_account]
            for rec in source_recs:
                mv_raw = float(rec["_mv_usd_raw"])
                port_wt = (
                    _round2((mv_raw / global_investable_usd) * 100.0)
                    if (counts_in_nw and global_investable_usd > 0.0)
                    else 0.0
                )
                clean_rec = {k: v for k, v in rec.items() if not k.startswith("_")}
                clean_rec["portfolio_weight_pct"] = port_wt
                final_holdings.append(clean_rec)

        ev["holdings"] = final_holdings
        ev["holdings_truncated"] = bool(include_holdings and len(final_holdings) < len(ev["_holding_records"]))

        if not include_zero_balance and ev["_is_zero_balance"]:
            continue

        if acct_grp == AccountGroup.BROKER:
            scope_broker_accounts_count += 1
            broker_accts_by_inst.setdefault(ev["_inst_id"], []).append(ev)
        elif acct_grp == AccountGroup.RETIREMENT:
            scope_retirement_accounts_count += 1
            retirement_accts_by_inst.setdefault(ev["_inst_id"], []).append(ev)
        elif acct_grp == AccountGroup.BANK:
            scope_bank_accounts_count += 1
            bank_accts_by_inst.setdefault(ev["_inst_id"], []).append(ev)
        else:
            scope_debt_accounts_count += 1
            bank_accts_by_inst.setdefault(ev["_inst_id"], []).append(ev)

    # Pass 3: Surface configured 0-account broker/retirement/bank institutions (excluding market_data & empty gdrive_folder)
    inst_ids_with_any_account = {str(acc["institution_id"]) for acc in all_accounts}
    empty_broker_inst_ids: list[str] = []
    empty_retirement_inst_ids: list[str] = []
    empty_bank_inst_ids: list[str] = []
    if include_zero_balance:
        for inst in all_institutions:
            iid = str(inst["id"])
            if filter_inst_id and iid != filter_inst_id:
                continue
            if not inst["enabled"]:
                continue
            if iid in inst_ids_with_any_account:
                continue
            empty_kind = infer_empty_institution_kind(inst)
            if empty_kind == "broker" and clean_group in {"all", "brokers"}:
                empty_broker_inst_ids.append(iid)
            elif empty_kind == "retirement" and clean_group in {"all", "retirement"}:
                empty_retirement_inst_ids.append(iid)
            elif empty_kind == "bank" and clean_group in {"all", "banks"}:
                empty_bank_inst_ids.append(iid)

    def _strip_internal(ev: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in ev.items() if not k.startswith("_")}

    def _build_investment_institution_groups(
        accts_by_inst: dict[str, list[dict[str, Any]]],
        empty_inst_ids: list[str],
        group_global_usd: float,
        share_field: str,
    ) -> list[dict[str, Any]]:
        groups: list[dict[str, Any]] = []
        inst_ids = list(accts_by_inst.keys()) + [iid for iid in empty_inst_ids if iid not in accts_by_inst]
        for iid in inst_ids:
            inst = inst_by_id.get(iid)
            accts = accts_by_inst.get(iid, [])
            accts.sort(
                key=lambda a: (
                    0 if a["excluded_from_net_worth_reason"] is None else 1,
                    -float(a["_total_usd_raw"]),
                    str(a["effective_name"]).lower(),
                )
            )
            inst_cash_usd = 0.0
            inst_holdings_usd = 0.0
            inst_holdings_count = 0
            ccy_map: dict[str, float] = {}
            for a in accts:
                if a["_counts_in_nw"]:
                    inst_holdings_count += int(a["holdings_count"])
                    inst_cash_usd += float(a["_cash_usd_raw"])
                    inst_holdings_usd += float(a["_holdings_usd_raw"])
                    for ccy_code, amt in a["_local_ccy_totals"].items():
                        ccy_map[ccy_code] = ccy_map.get(ccy_code, 0.0) + float(amt)
            inst_total_usd = inst_holdings_usd + inst_cash_usd
            groups.append(
                {
                    "institution_id": iid,
                    "name": str(inst["name"]) if inst else iid,
                    "connector_type": str(inst.get("connector_type") or "manual") if inst else "manual",
                    "country_group": str(inst.get("country_group") or "GLOBAL") if inst else "GLOBAL",
                    "last_synced_at": inst.get("last_synced_at") if inst else None,
                    "last_sync_status": inst.get("last_sync_status") if inst else None,
                    "is_fresh_24h": repo.is_institution_fresh(inst) if inst else False,
                    "accounts_count": len(accts),
                    "holdings_count": inst_holdings_count,
                    "cash_usd": _round2(inst_cash_usd),
                    "holdings_usd": _round2(inst_holdings_usd),
                    "total_usd": _round2(inst_total_usd),
                    "total_eur": _round2(to_eur(inst_total_usd)),
                    share_field: (
                        _round2((inst_total_usd / group_global_usd) * 100.0)
                        if group_global_usd > 0.0
                        else 0.0
                    ),
                    "currencies": {k: _round2(v) for k, v in sorted(ccy_map.items())},
                    "accounts": [_strip_internal(a) for a in accts],
                }
            )
        groups.sort(
            key=lambda g: (0 if g["accounts_count"] > 0 else 1, -float(g["total_usd"]), str(g["name"]).lower())
        )
        return groups

    broker_institutions = _build_investment_institution_groups(
        broker_accts_by_inst,
        empty_broker_inst_ids,
        global_brokers_usd,
        "share_of_brokers_pct",
    )
    retirement_institutions = _build_investment_institution_groups(
        retirement_accts_by_inst,
        empty_retirement_inst_ids,
        global_retirement_usd,
        "share_of_retirement_pct",
    )

    # Build BankInstitutionGroup list
    bank_institutions: list[dict[str, Any]] = []
    bank_inst_ids = list(bank_accts_by_inst.keys()) + [
        iid for iid in empty_bank_inst_ids if iid not in bank_accts_by_inst
    ]
    for iid in bank_inst_ids:
        inst = inst_by_id.get(iid)
        accts = bank_accts_by_inst.get(iid, [])
        accts.sort(
            key=lambda a: (
                0 if a["excluded_from_net_worth_reason"] is None else 1,
                0 if a["_acct_group"] == AccountGroup.BANK else 1,
                -abs(float(a["_total_usd_raw"])),
                str(a["effective_name"]).lower(),
            )
        )
        inst_gross_cash_usd = 0.0
        inst_debt_usd = 0.0
        ccy_map: dict[str, float] = {}
        for a in accts:
            if not a["_counts_in_nw"]:
                continue
            if a["_acct_group"] == AccountGroup.BANK:
                inst_gross_cash_usd += float(a["_total_usd_raw"])
            else:
                inst_debt_usd += abs(float(a["_cash_usd_raw"]))
            for ccy_code, amt in a["_local_ccy_totals"].items():
                ccy_map[ccy_code] = ccy_map.get(ccy_code, 0.0) + float(amt)
        inst_net_usd = inst_gross_cash_usd - inst_debt_usd
        bank_institutions.append(
            {
                "institution_id": iid,
                "name": str(inst["name"]) if inst else iid,
                "connector_type": str(inst.get("connector_type") or "manual") if inst else "manual",
                "country_group": str(inst.get("country_group") or "GLOBAL") if inst else "GLOBAL",
                "last_synced_at": inst.get("last_synced_at") if inst else None,
                "last_sync_status": inst.get("last_sync_status") if inst else None,
                "is_fresh_24h": repo.is_institution_fresh(inst) if inst else False,
                "accounts_count": len(accts),
                "gross_cash_usd": _round2(inst_gross_cash_usd),
                "debt_usd": _round2(inst_debt_usd),
                "net_usd": _round2(inst_net_usd),
                "net_eur": _round2(to_eur(inst_net_usd)),
                "share_of_cash_pct": (
                    _round2((inst_gross_cash_usd / global_banks_gross_cash_usd) * 100.0)
                    if global_banks_gross_cash_usd > 0.0
                    else 0.0
                ),
                "currencies": {k: _round2(v) for k, v in sorted(ccy_map.items())},
                "accounts": [_strip_internal(a) for a in accts],
            }
        )

    bank_institutions.sort(
        key=lambda g: (
            0 if g["accounts_count"] > 0 else 1,
            -float(g["gross_cash_usd"]),
            -abs(float(g["net_usd"])),
            str(g["name"]).lower(),
        )
    )

    available_institutions = [
        {
            "id": str(inst["id"]),
            "name": str(inst["name"]),
            "connector_type": str(inst["connector_type"]),
            "country_group": str(inst.get("country_group") or "GLOBAL"),
        }
        for inst in sorted(all_institutions, key=lambda i: str(i["name"]).lower())
        if str(inst["id"]) != "market_data_global" and str(inst.get("connector_type") or "") != "market_data"
    ]

    net_cash_usd = scope_banks_gross_cash_usd - scope_cc_debt_usd
    scope_investable_usd = scope_brokers_usd + scope_retirement_usd
    accounts_count = (
        scope_broker_accounts_count
        + scope_retirement_accounts_count
        + scope_bank_accounts_count
        + scope_debt_accounts_count
    )

    return {
        "as_of_date": today_str,
        "display_currency": display_ccy,
        "fx_usd_per_eur": round(fx_rate, 6),
        "fx_rates_usd": fx_rates_usd,
        "fx_as_of": fx_as_of if display_ccy == "USD" else fx_as_of_by_ccy.get(display_ccy, fx_as_of),
        "fx_warnings": sorted(fx_warnings),
        "totals": {
            "brokers_usd": _round2(scope_brokers_usd),
            "brokers_eur": _round2(to_eur(scope_brokers_usd)),
            "broker_holdings_usd": _round2(scope_broker_holdings_usd),
            "broker_cash_usd": _round2(scope_broker_cash_usd),
            "retirement_usd": _round2(scope_retirement_usd),
            "retirement_eur": _round2(to_eur(scope_retirement_usd)),
            "retirement_holdings_usd": _round2(scope_retirement_holdings_usd),
            "retirement_cash_usd": _round2(scope_retirement_cash_usd),
            "investable_usd": _round2(scope_investable_usd),
            "investable_eur": _round2(to_eur(scope_investable_usd)),
            "banks_gross_cash_usd": _round2(scope_banks_gross_cash_usd),
            "banks_gross_cash_eur": _round2(to_eur(scope_banks_gross_cash_usd)),
            "credit_card_debt_usd": _round2(scope_cc_debt_usd),
            "standalone_loan_debt_usd": _round2(scope_standalone_debt_usd),
            "net_cash_usd": _round2(net_cash_usd),
            "net_cash_eur": _round2(to_eur(net_cash_usd)),
            "accounts_count": accounts_count,
            "broker_accounts_count": scope_broker_accounts_count,
            "retirement_accounts_count": scope_retirement_accounts_count,
            "bank_accounts_count": scope_bank_accounts_count,
            "debt_accounts_count": scope_debt_accounts_count,
            "holdings_count": scope_holdings_count,
            "unique_tickers_count": len(scope_unique_tickers),
            "broker_unique_tickers_count": len(scope_broker_unique_tickers),
            "retirement_unique_tickers_count": len(scope_retirement_unique_tickers),
            "zero_balance_accounts_count": scope_zero_balance_count,
            "dedup_excluded_count": scope_dedup_excluded_count,
        },
        "broker_institutions": broker_institutions,
        "retirement_institutions": retirement_institutions,
        "bank_institutions": bank_institutions,
        "available_institutions": available_institutions,
        "available_categories": repo.list_available_investment_categories(),
        "needs_review_documents_count": repo.count_ingested_documents(status="needs_review"),
    }
