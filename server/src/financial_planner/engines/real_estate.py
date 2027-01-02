"""Deterministic Real Estate Analytics, Multi-Year Rollups & Mortgage Amortization Engine.

Implements exact formulas specified in `design/04-financial-engines.md#6`:
- Strict separation of Primary Residence (`excluded_from_rental_noi: True`) vs. Rental Properties
  (`managed_rental` / `self_managed_rental`)
- Exact monthly mortgage amortization schedule (`r_m = APR/12`, `I_t = B_{t-1}*r_m`, `P_t = PI - I_t`)
  with 0% APR handling and negative-amortization guard
- Non-double-counting OpEx composition across PM Owner Statements (`property_cashflows`),
  observed Mortgage/HOA/Direct ledger payments (`property_ledger_entries`), mortgage escrow,
  and configured recurring estimates
- Multi-year period filtering (`TTM`, `YTD`, `YYYY`, `ALL`), year-by-year Schedule E–friendly
  `annual_history` rollups, and tagged bank-transaction reconciliation cross-checks
"""

from __future__ import annotations

import re
from datetime import date
from functools import partial
from typing import Any

from ..db.repository import LedgerRepository
from ..profile import PlanningAssumptions
from ..util.currency import (
    DEFAULT_FX_USD_PER_EUR,
    SUPPORTED_DISPLAY_CURRENCIES,
    format_fx_fallback_warning,
    resolve_display_currency,
)
from ..util.dates import add_months as _add_months
from ..util.dates import month_shift as _month_shift
from ..util.numbers import validate_finite as _validate_finite
from ..util.numbers import validate_int_range

VALID_CURRENCIES = SUPPORTED_DISPLAY_CURRENCIES  # kept for callers/tests importing the old name
YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")
HOA_MIN_MONTHS_BY_FREQ = {
    "monthly": 1,
    "quarterly": 3,
    "semi_annual": 6,
    "annual": 12,
    "none": 12,
}
ADVISORY_DISCLAIMER = (
    "Real estate valuations, NOI, Cap Rate, ROE, DSCR, mortgage payoff schedules, and annual "
    "summaries are deterministic planning estimates based on local statements, property valuations, "
    "and cached FX rates — not formal appraisals, tax, or investment advice."
)


def _parse_date(raw: str | date | None) -> date:
    if raw is None:
        return date.today().replace(day=1)
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError as exc:
        raise ValueError(f"Invalid start_date '{raw}'. Expected YYYY-MM-DD.") from exc


def _normalize_period(raw: str | None) -> str:
    if raw is None or not str(raw).strip():
        return "TTM"
    cleaned = str(raw).strip().upper()
    if cleaned in {"TTM", "YTD", "ALL"}:
        return cleaned
    if YEAR_RE.match(cleaned):
        return cleaned
    raise ValueError(f"Unsupported period '{raw}'. Expected 'TTM', 'YTD', 'ALL', or a 4-digit year (e.g. '2025').")


def compute_amortization_schedule(
    principal_balance: float,
    interest_rate_pct: float,
    monthly_pi: float,
    *,
    start_date: str | date | None = None,
    max_months: int = 480,
) -> dict[str, Any]:
    """Compute exact monthly mortgage amortization schedule, payoff date, and remaining interest."""
    principal = _validate_finite("principal_balance", principal_balance, min_val=0.0)
    apr_pct = _validate_finite("interest_rate_pct", interest_rate_pct, min_val=0.0, max_val=50.0)
    pi = _validate_finite("monthly_pi", monthly_pi, min_val=0.0)
    max_months = validate_int_range("max_months", max_months, min_val=1, max_val=1200)

    start_dt = _parse_date(start_date)

    if principal <= 0.01:
        return {
            "principal_balance": 0.0,
            "interest_rate_pct": round(apr_pct, 4),
            "monthly_pi": round(pi, 2),
            "amortizing": True,
            "months_remaining": 0,
            "projected_payoff_date": start_dt.isoformat(),
            "total_interest_remaining": 0.0,
            "warning": None,
            "schedule": [],
        }

    if pi <= 0.0:
        return {
            "principal_balance": round(principal, 2),
            "interest_rate_pct": round(apr_pct, 4),
            "monthly_pi": 0.0,
            "amortizing": False,
            "months_remaining": None,
            "projected_payoff_date": None,
            "total_interest_remaining": None,
            "warning": "Monthly P&I payment is 0; mortgage cannot amortize.",
            "schedule": [],
        }

    r_m = (apr_pct / 100.0) / 12.0
    first_interest = principal * r_m
    if r_m > 0.0 and pi <= first_interest + 1e-9:
        return {
            "principal_balance": round(principal, 2),
            "interest_rate_pct": round(apr_pct, 4),
            "monthly_pi": round(pi, 2),
            "amortizing": False,
            "months_remaining": None,
            "projected_payoff_date": None,
            "total_interest_remaining": None,
            "warning": (
                f"Negative amortization: monthly P&I ({pi:.2f}) does not exceed first-month interest "
                f"({first_interest:.2f})."
            ),
            "schedule": [],
        }

    balance = principal
    total_interest = 0.0
    schedule: list[dict[str, Any]] = []
    paid_off = False
    payoff_date: str | None = None
    months_remaining: int | None = None

    for m in range(1, max_months + 1):
        interest = balance * r_m
        principal_paid = min(balance, pi - interest)
        payment = principal_paid + interest
        balance = max(0.0, balance - principal_paid)
        total_interest += interest
        m_date = _add_months(start_dt, m)
        schedule.append(
            {
                "month": m_date.strftime("%Y-%m"),
                "payment": round(payment, 2),
                "principal": round(principal_paid, 2),
                "interest": round(interest, 2),
                "ending_balance": round(balance, 2),
            }
        )
        if balance <= 0.01:
            paid_off = True
            months_remaining = m
            payoff_date = m_date.isoformat()
            break

    warning = (
        None
        if paid_off
        else f"Mortgage did not pay off within {max_months} months (remaining balance {balance:.2f})."
    )
    return {
        "principal_balance": round(principal, 2),
        "interest_rate_pct": round(apr_pct, 4),
        "monthly_pi": round(pi, 2),
        "amortizing": paid_off,
        "months_remaining": months_remaining,
        "projected_payoff_date": payoff_date,
        "total_interest_remaining": round(total_interest, 2) if paid_off else None,
        "warning": warning,
        "schedule": schedule,
    }


def _month_diff(later_ym: str, earlier_ym: str) -> int:
    """Return signed month difference `(later_ym - earlier_ym)` for `YYYY-MM` strings."""
    y1, m1 = int(later_ym[:4]), int(later_ym[5:7])
    y0, m0 = int(earlier_ym[:4]), int(earlier_ym[5:7])
    return (y1 - y0) * 12 + (m1 - m0)


def infer_mortgage_start_month(
    mortgage: dict[str, Any],
    *,
    property_start_month: str | None = None,
    earliest_ledger_month: str | None = None,
) -> tuple[str | None, str]:
    """Resolve `(start_month, basis)` for a mortgage's historical balance reconstruction.

    Precedence:
    1. Explicit `mortgages.origination_date`
    2. `maturity_date - 30y` when `maturity_date` is set and within ±24 months of earliest observed property/ledger activity
    3. Earliest observed ledger / property start month
    """
    raw_orig = str(mortgage.get("origination_date") or "").strip()[:7]
    if len(raw_orig) == 7 and raw_orig[4] == "-":
        return raw_orig, "explicit_origination_date"

    obs_anchor = min(
        [m for m in (property_start_month, earliest_ledger_month) if m and len(m) >= 7],
        default=None,
    )
    raw_mat = str(mortgage.get("maturity_date") or "").strip()[:10]
    if len(raw_mat) == 10:
        try:
            mat_dt = date.fromisoformat(raw_mat)
            inferred_dt = _add_months(mat_dt, -360)
            inferred_ym = inferred_dt.strftime("%Y-%m")
            if obs_anchor is not None and abs(_month_diff(inferred_ym, obs_anchor)) <= 24:
                return inferred_ym, "maturity_minus_30y"
        except ValueError:
            pass

    if obs_anchor is not None:
        return obs_anchor, "observed_activity"
    bal_as_of = str(mortgage.get("balance_as_of") or "").strip()[:7]
    if len(bal_as_of) == 7 and bal_as_of[4] == "-":
        return bal_as_of, "balance_as_of"
    return None, "unknown"


def reconstruct_mortgage_balance_history(
    mortgage: dict[str, Any],
    ledger_entries: list[dict[str, Any]],
    *,
    months: list[str],
    property_start_month: str | None = None,
    is_sole_mortgage: bool = True,
) -> tuple[dict[str, float], str | None, str]:
    """Reconstruct monthly ending principal balances for a mortgage across `months` (`YYYY-MM`).

    Uses observed `property_ledger_entries.ending_balance` (`entry_type == 'mortgage_payment'`)
    where available, and exact reverse amortization `B_{t-1} = (B_t + PI) / (1 + r_m)`
    backward to the resolved loan start month (capped at `original_principal` if set, and `0.0`
    strictly before loan start). Returns `(balance_by_month, start_month, start_basis)`.
    """
    if not months:
        return {}, None, "unknown"

    dedup_entries = _dedup_mortgage_ledger_entries(
        [e for e in ledger_entries if str(e.get("entry_type") or "").lower() == "mortgage_payment"],
        sole_mortgage_id=(str(mortgage.get("id") or "") if is_sole_mortgage else None),
    )
    observed_by_month: dict[str, float] = {}
    for entry in dedup_entries:
        ym = str(entry.get("period_month") or entry.get("entry_date") or "")[:7]
        end_bal = entry.get("ending_balance")
        if len(ym) == 7 and end_bal is not None:
            try:
                val = float(end_bal)
                if val >= 0.0:
                    observed_by_month[ym] = val
            except (TypeError, ValueError):
                continue

    earliest_ledger = min(observed_by_month.keys()) if observed_by_month else None
    start_month, start_basis = infer_mortgage_start_month(
        mortgage,
        property_start_month=property_start_month,
        earliest_ledger_month=earliest_ledger,
    )
    # A statement showing a balance proves the loan existed, whatever the inferred or refinanced start says
    earliest_owed = min((m for m, bal in observed_by_month.items() if bal > 0.01), default=None)
    if start_month and earliest_owed and earliest_owed < start_month:
        start_month, start_basis = earliest_owed, "observed_activity"

    apr_pct = max(0.0, float(mortgage.get("interest_rate_pct") or 0.0))
    pi = max(0.0, float(mortgage.get("monthly_pi") or 0.0))
    r_m = (apr_pct / 100.0) / 12.0
    raw_orig_prin = mortgage.get("original_principal")
    orig_cap = float(raw_orig_prin) if (raw_orig_prin is not None and float(raw_orig_prin) > 0.0) else None

    # Include current mortgage balance anchor (if paid off with no earlier non-zero observed anchors,
    # avoid stepping backward from 0.0 into phantom balances after unknown payoff date)
    curr_bal = max(0.0, float(mortgage.get("principal_balance") or 0.0))
    if curr_bal <= 0.01 and not any(v > 0.01 for v in observed_by_month.values()):
        return {m: 0.0 for m in months}, start_month, start_basis
    bal_as_of_ym = str(mortgage.get("balance_as_of") or "").strip()[:7]
    anchors = dict(observed_by_month)
    if len(bal_as_of_ym) == 7 and bal_as_of_ym not in anchors:
        anchors[bal_as_of_ym] = curr_bal
    elif not anchors and months:
        anchors[months[-1]] = curr_bal

    if not anchors:
        return {m: 0.0 for m in months}, start_month, start_basis

    sorted_anchor_months = sorted(anchors.keys())

    def _step_backward(bal: float, steps: int) -> float:
        b = bal
        for _ in range(steps):
            if pi <= 0.0:
                break
            b = (b + pi) / (1.0 + r_m) if r_m > 0.0 else (b + pi)
            if orig_cap is not None and b > orig_cap:
                b = orig_cap
                break
        return max(0.0, b)

    def _step_forward(bal: float, steps: int) -> float:
        b = bal
        for _ in range(steps):
            if b <= 0.01 or pi <= 0.0:
                break
            interest = b * r_m
            prin = min(b, max(0.0, pi - interest))
            b = max(0.0, b - prin)
        return max(0.0, b)

    out: dict[str, float] = {}
    for ym in months:
        if start_month and ym < start_month:
            out[ym] = 0.0
            continue
        if ym in anchors:
            out[ym] = round(anchors[ym], 2)
            continue
        # Find nearest strictly positive future anchor > ym (prefer stepping backward from a positive balance;
        # never step backward from a 0.0 payoff anchor because 0.0 is an absorbing boundary).
        later = [a for a in sorted_anchor_months if a > ym and anchors[a] > 0.01]
        if later:
            ref_ym = later[0]
            steps = _month_diff(ref_ym, ym)
            out[ym] = round(_step_backward(anchors[ref_ym], steps), 2)
        else:
            # Step forward from the latest known anchor < ym (stays 0.0 after a 0.0 payoff anchor)
            earlier = [a for a in sorted_anchor_months if a < ym]
            if earlier:
                ref_ym = earlier[-1]
                steps = _month_diff(ym, ref_ym)
                out[ym] = round(_step_forward(anchors[ref_ym], steps), 2)
            else:
                out[ym] = 0.0

    return out, start_month, start_basis


def _convert_with_warn(
    repo: Any,
    amount_local: float,
    currency: str,
    warnings: list[str],
    seen_warnings: set[str],
) -> float:
    val, warn = repo.convert_to_usd(amount_local, currency)
    if warn and warn not in seen_warnings:
        seen_warnings.add(warn)
        warnings.append(warn)
    return val


def interpolate_geometric_value(anchors: list[tuple[str, float]], target_date: str) -> float:
    """Interpolate property valuation smoothly via constant-CAGR between positive anchors.

    Holds earliest anchor flat before the first anchor and latest anchor flat after the last.
    """
    if not anchors:
        return 0.0
    if target_date <= anchors[0][0]:
        return anchors[0][1]
    if target_date >= anchors[-1][0]:
        return anchors[-1][1]
    for i in range(1, len(anchors)):
        d0, v0 = anchors[i - 1]
        d1, v1 = anchors[i]
        if d0 <= target_date <= d1:
            if d0 == d1:
                return v1
            t_dt = date.fromisoformat(target_date)
            d0_dt = date.fromisoformat(d0)
            d1_dt = date.fromisoformat(d1)
            span = (d1_dt - d0_dt).days
            if span <= 0:
                return v1
            frac = (t_dt - d0_dt).days / float(span)
            if v0 > 0.0 and v1 > 0.0:
                return v0 * ((v1 / v0) ** frac)
            return v0 + (v1 - v0) * frac
    return anchors[-1][1]


def _historical_value_and_equity_usd(
    repo: Any,
    prop: dict[str, Any],
    *,
    years: list[int],
    valuations: list[dict[str, Any]],
    ledger_entries: list[dict[str, Any]],
    first_observed_month: str | None,
    today: date,
    warnings: list[str],
    seen_warnings: set[str],
) -> dict[int, tuple[float, float]]:
    """Return `{year: (value_usd, equity_usd)}` at 31 December for past `years` with a known value.

    Uses the same valuation anchors and mortgage reconstruction as historical Net Worth, but converts
    at the latest FX rate because `annual_history` cash flows do too (so FX cancels out of the rates).
    Years ending before the first valuation anchor are omitted.
    """
    prop_ccy = str(prop.get("currency") or "USD").upper()

    def _usd(amount: float, currency: Any) -> float:
        return _convert_with_warn(repo, amount, str(currency or prop_ccy).upper(), warnings, seen_warnings)

    acquired = str(prop.get("acquired_date") or "").strip()[:10] or None
    anchors: dict[str, float] = {}
    if acquired and float(prop.get("purchase_price_local") or 0.0) > 0.0:
        anchors[acquired] = _usd(float(prop["purchase_price_local"]), prop_ccy)
    for pv in valuations:
        anchors[str(pv["as_of_date"])[:10]] = _usd(float(pv["value_local"]), pv.get("currency"))
    if float(prop.get("estimated_value") or 0.0) > 0.0:
        valued_on = str(prop.get("valuation_as_of") or today.isoformat())[:10]
        anchors[valued_on] = _usd(float(prop["estimated_value"]), prop_ccy)
    sorted_anchors = sorted(anchors.items())
    known_years = [yr for yr in years if yr < today.year and sorted_anchors and sorted_anchors[0][0] <= f"{yr:04d}-12-31"]
    if not known_years:
        return {}

    # The trailing current month anchors a balance that has no `balance_as_of` date
    months = [*(f"{yr:04d}-12" for yr in sorted(known_years)), today.strftime("%Y-%m")]
    mortgages = list(prop.get("mortgages") or [])
    is_sole = len(mortgages) == 1
    debt_by_month = dict.fromkeys(months, 0.0)
    for m in mortgages:
        balances, _, _ = reconstruct_mortgage_balance_history(
            m,
            [
                e
                for e in ledger_entries
                if str(e.get("mortgage_id") or "") == str(m["id"]) or (is_sole and not e.get("mortgage_id"))
            ],
            months=months,
            property_start_month=acquired[:7] if acquired else first_observed_month,
            is_sole_mortgage=is_sole,
        )
        for ym in months:
            debt_by_month[ym] += _usd(balances.get(ym, 0.0), m.get("currency"))

    out: dict[int, tuple[float, float]] = {}
    for yr in known_years:
        value_usd = interpolate_geometric_value(sorted_anchors, f"{yr:04d}-12-31")
        out[yr] = (value_usd, value_usd - debt_by_month[f"{yr:04d}-12"])
    return out


def _filter_months_for_period(months: list[str], period: str, today: date) -> list[str]:
    ordered = sorted(set(months), reverse=True)
    if not ordered:
        return []
    if period == "ALL":
        return ordered
    if period == "YTD":
        prefix = f"{today.year:04d}-"
        return [m for m in ordered if m.startswith(prefix)]
    if YEAR_RE.match(period):
        prefix = f"{period}-"
        return [m for m in ordered if m.startswith(prefix)]
    # TTM: strict trailing 12-calendar-month window anchored at the latest observed month
    max_mo = ordered[0]
    min_mo = _month_shift(max_mo, -11)
    return [m for m in ordered if min_mo <= m <= max_mo]


def _ledger_in_window(
    entries: list[dict[str, Any]],
    *,
    period: str,
    today: date,
    anchor_months: list[str] | None = None,
) -> list[dict[str, Any]]:
    if not entries:
        return []
    if period == "ALL":
        return list(entries)
    if period == "YTD":
        prefix = f"{today.year:04d}-"
        return [e for e in entries if str(e.get("period_month") or "").startswith(prefix)]
    if YEAR_RE.match(period):
        prefix = f"{period}-"
        return [e for e in entries if str(e.get("period_month") or "").startswith(prefix)]
    # TTM window: strictly 12 calendar months anchored on latest statement/ledger month
    if anchor_months:
        max_mo = max(anchor_months)
        min_mo = _month_shift(max_mo, -11)
        return [e for e in entries if min_mo <= str(e.get("period_month") or "") <= max_mo]
    all_mos = sorted({str(e.get("period_month") or "") for e in entries if e.get("period_month")}, reverse=True)
    if not all_mos:
        return []
    max_mo = all_mos[0]
    min_mo = _month_shift(max_mo, -11)
    return [e for e in entries if min_mo <= str(e.get("period_month") or "") <= max_mo]


def _bank_txs_in_window(
    txs: list[dict[str, Any]],
    *,
    period: str,
    today: date,
    anchor_months: list[str] | None = None,
) -> list[dict[str, Any]]:
    if not txs:
        return []
    if period == "ALL":
        return list(txs)
    if period == "YTD":
        prefix = f"{today.year:04d}-"
        return [t for t in txs if str(t.get("booking_date") or "").startswith(prefix)]
    if YEAR_RE.match(period):
        prefix = f"{period}-"
        return [t for t in txs if str(t.get("booking_date") or "").startswith(prefix)]
    if anchor_months:
        max_mo = max(anchor_months)
        min_mo = _month_shift(max_mo, -11)
        return [t for t in txs if min_mo <= str(t.get("booking_date") or "")[:7] <= max_mo]
    all_mos = sorted({str(t.get("booking_date") or "")[:7] for t in txs if t.get("booking_date")}, reverse=True)
    if not all_mos:
        return []
    max_mo = all_mos[0]
    min_mo = _month_shift(max_mo, -11)
    return [t for t in txs if min_mo <= str(t.get("booking_date") or "")[:7] <= max_mo]


_MTG_SOURCE_PRIORITY = {
    "mortgage_csv": 4,
    "manual": 3,
    "browser_download_verified": 3,
    "gdrive_verified": 3,
    "local_import_verified": 3,
    "mortgage_pdf": 2,
}


def _calendar_month_span(months: set[str]) -> int:
    """Return inclusive calendar-month span between earliest and latest valid `YYYY-MM` strings."""
    ordinals: list[int] = []
    for mo in months:
        s = str(mo or "").strip()
        if len(s) >= 7 and s[:4].isdigit() and s[4] == "-" and s[5:7].isdigit():
            m_val = int(s[5:7])
            if 1 <= m_val <= 12:
                ordinals.append(int(s[:4]) * 12 + (m_val - 1))
    if not ordinals:
        return 0
    return (max(ordinals) - min(ordinals)) + 1


def _dedup_mortgage_ledger_entries(
    entries: list[dict[str, Any]],
    *,
    sole_mortgage_id: str | None = None,
) -> list[dict[str, Any]]:
    """Deduplicate cross-source overlapping `mortgage_payment` rows (e.g., CSV + PDF) per `(mortgage_id, period_month)`.

    Preserves multiple entries from the *same* source within a month (e.g., regular payment + extra principal curtailment).
    When `sole_mortgage_id` is supplied (single-mortgage property), empty `mortgage_id` entries group with it.
    """
    if not entries:
        return []
    mtg_groups: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {}
    for e in entries:
        if str(e.get("entry_type") or "").strip().lower() == "mortgage_payment":
            raw_mid = str(e.get("mortgage_id") or "").strip()
            eff_mid = raw_mid or (sole_mortgage_id or "")
            key = (eff_mid, str(e.get("period_month") or ""))
            src = str(e.get("source") or "manual").strip().lower()
            mtg_groups.setdefault(key, {}).setdefault(src, []).append(e)

    winning_source_by_key: dict[tuple[str, str], str] = {}
    for key, by_src in mtg_groups.items():
        if len(by_src) <= 1:
            winning_source_by_key[key] = next(iter(by_src))
            continue

        def _src_score(
            src_name: str, by_src: dict[str, list[dict[str, Any]]] = by_src
        ) -> tuple[int, int, int]:
            rows = by_src[src_name]
            has_split = int(
                any(
                    (float(r.get("principal_amount") or 0.0) + float(r.get("interest_amount") or 0.0)) > 0.01
                    for r in rows
                )
            )
            prio = _MTG_SOURCE_PRIORITY.get(src_name, 1)
            return (prio, has_split, len(rows))

        winning_source_by_key[key] = max(by_src.keys(), key=_src_score)

    # Winning-source amounts per key: a losing `manual` row is only a duplicate when it matches one of them
    unabsorbed_win_amounts: dict[tuple[str, str], list[float]] = {}
    for e in entries:
        if str(e.get("entry_type") or "").strip().lower() == "mortgage_payment":
            eff_mid = str(e.get("mortgage_id") or "").strip() or (sole_mortgage_id or "")
            key = (eff_mid, str(e.get("period_month") or ""))
            if winning_source_by_key.get(key) == str(e.get("source") or "manual").strip().lower():
                unabsorbed_win_amounts.setdefault(key, []).append(float(e.get("amount_total") or 0.0))

    out: list[dict[str, Any]] = []
    for e in entries:
        if str(e.get("entry_type") or "").strip().lower() == "mortgage_payment":
            raw_mid = str(e.get("mortgage_id") or "").strip()
            eff_mid = raw_mid or (sole_mortgage_id or "")
            key = (eff_mid, str(e.get("period_month") or ""))
            src = str(e.get("source") or "manual").strip().lower()
            if winning_source_by_key.get(key) != src:
                if src != "manual":
                    continue
                # Keep manual entries (e.g. extra principal curtailments) that duplicate no winning-source payment
                amt = float(e.get("amount_total") or 0.0)
                win_amts = unabsorbed_win_amounts.get(key, [])
                match_idx = next((i for i, w in enumerate(win_amts) if abs(w - amt) <= 0.05), None)
                if match_idx is not None:
                    win_amts.pop(match_idx)
                    continue
        out.append(e)
    return out


_HOA_SOURCE_PRIORITY = {"hoa_csv": 3, "hoa_pdf": 1}


def _dedup_hoa_ledger_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop cross-source duplicate HOA rows (same `period_month` and amount), e.g. a billing PDF + the ledger CSV.

    The highest-priority source in each `(period_month, amount)` group wins; every other source loses at most as many
    rows as the winner has, so genuinely separate same-amount payments from one source are preserved.
    """
    groups: dict[tuple[str, float], list[int]] = {}
    for idx, e in enumerate(entries):
        if str(e.get("entry_type") or "").strip().lower() in {"hoa_dues", "hoa_assessment"}:
            key = (str(e.get("period_month") or ""), round(abs(float(e.get("amount_total") or 0.0)), 2))
            groups.setdefault(key, []).append(idx)

    def _src(i: int) -> str:
        return str(entries[i].get("source") or "manual").strip().lower()

    drop: set[int] = set()
    for idxs in groups.values():
        by_src: dict[str, list[int]] = {}
        for i in idxs:
            by_src.setdefault(_src(i), []).append(i)
        if len(by_src) < 2:
            continue
        top_src = max(by_src, key=lambda name: (_HOA_SOURCE_PRIORITY.get(name, 2), len(by_src[name])))
        n_keep = len(by_src[top_src])
        for name, rows in by_src.items():
            if name != top_src:
                drop.update(rows[:n_keep])
    return [e for i, e in enumerate(entries) if i not in drop]


def _apportion_observed_pi(
    ann_debt_usd: float,
    raw_interest_usd: float,
    raw_principal_usd: float,
    est_first_year_interest_usd: float,
    est_first_year_principal_usd: float,
) -> tuple[float, float]:
    """Return `(interest_usd, principal_usd)` for observed mortgage P&I, apportioning any unsplit remainder."""
    raw_split = raw_interest_usd + raw_principal_usd
    remainder = max(0.0, ann_debt_usd - raw_split)
    if remainder <= 0.01:
        if raw_split > 0.01:
            return (raw_interest_usd, raw_principal_usd)
        return (0.0, 0.0)
    est_total = est_first_year_interest_usd + est_first_year_principal_usd
    if est_total > 0.01:
        interest_share = est_first_year_interest_usd / est_total
        return (
            raw_interest_usd + remainder * interest_share,
            raw_principal_usd + remainder * (1.0 - interest_share),
        )
    if raw_split > 0.01:
        interest_share = raw_interest_usd / raw_split
        return (
            raw_interest_usd + remainder * interest_share,
            raw_principal_usd + remainder * (1.0 - interest_share),
        )
    return (raw_interest_usd, raw_principal_usd)


def _compose_rental_metrics(
    repo: Any,
    prop: dict[str, Any],
    *,
    cf_rows_by_month: dict[str, dict[str, Any]],
    ledger_entries: list[dict[str, Any]],
    bank_txs: list[dict[str, Any]],
    prop_annual_pi_usd: float,
    prop_annual_escrow_usd: float,
    est_first_year_interest_usd: float,
    est_first_year_principal_usd: float,
    escrow_covers_tax: bool = True,
    escrow_covers_insurance: bool = True,
    sole_mortgage_id: str | None = None,
    annualize: bool,
    warnings: list[str],
    seen_warnings: set[str],
    emit_warnings: bool = True,
) -> dict[str, Any]:
    """Compose non-double-counting NOI, OpEx, CapEx, Debt Service, and Net Cash Flow for a window."""
    prop_ccy = str(prop.get("currency") or "USD").upper()
    tax_ins_mode = str(prop.get("tax_insurance_paid_by") or "auto").strip().lower()
    hoa_mode = str(prop.get("hoa_paid_by") or "auto").strip().lower()
    hoa_freq = str(prop.get("hoa_billing_frequency") or "monthly").strip().lower()
    hoa_min_mo = HOA_MIN_MONTHS_BY_FREQ.get(hoa_freq, 1)

    config_ann_tax_usd = _convert_with_warn(
        repo,
        float(prop.get("annual_property_tax") or 0.0),
        prop_ccy,
        warnings,
        seen_warnings,
    )
    config_ann_ins_usd = _convert_with_warn(
        repo,
        float(prop.get("annual_insurance") or 0.0),
        prop_ccy,
        warnings,
        seen_warnings,
    )
    config_ann_tax_ins_usd = config_ann_tax_usd + config_ann_ins_usd
    config_ann_hoa_usd = _convert_with_warn(
        repo,
        12.0 * float(prop.get("monthly_hoa") or 0.0),
        prop_ccy,
        warnings,
        seen_warnings,
    )

    deduped_ledger = _dedup_hoa_ledger_entries(
        _dedup_mortgage_ledger_entries(ledger_entries, sole_mortgage_id=sole_mortgage_id)
    )

    # Aggregate observed external ledger entries in USD
    led_mtg_pi = 0.0
    led_mtg_interest = 0.0
    led_mtg_principal = 0.0
    led_mtg_escrow = 0.0
    led_mtg_fees = 0.0
    led_mtg_months: set[str] = set()
    led_hoa_dues = 0.0
    led_hoa_months: set[str] = set()
    led_hoa_assessment = 0.0
    led_direct_tax = 0.0
    led_direct_ins = 0.0
    led_direct_repairs = 0.0
    led_direct_capex = 0.0
    led_direct_util_other = 0.0
    led_rent_credit = 0.0
    observed_ledger_months: set[str] = set()
    ledger_outflow_sigs: list[tuple[str, float]] = []

    for entry in deduped_ledger:
        e_ccy = str(entry.get("currency") or prop_ccy).upper()
        etype = str(entry.get("entry_type") or "").strip().lower()
        amt_tot = _convert_with_warn(repo, abs(float(entry.get("amount_total") or 0.0)), e_ccy, warnings, seen_warnings)
        pm = str(entry.get("period_month") or "")
        if pm:
            observed_ledger_months.add(pm)
        if etype != "rent_credit" and amt_tot > 0.01:
            ledger_outflow_sigs.append((pm, amt_tot))

        if etype == "mortgage_payment":
            p_usd = _convert_with_warn(repo, max(0.0, float(entry.get("principal_amount") or 0.0)), e_ccy, warnings, seen_warnings)
            i_usd = _convert_with_warn(repo, max(0.0, float(entry.get("interest_amount") or 0.0)), e_ccy, warnings, seen_warnings)
            esc_usd = _convert_with_warn(repo, max(0.0, float(entry.get("escrow_amount") or 0.0)), e_ccy, warnings, seen_warnings)
            fee_usd = _convert_with_warn(repo, max(0.0, float(entry.get("fee_amount") or 0.0)), e_ccy, warnings, seen_warnings)
            pi_usd = (p_usd + i_usd) if (p_usd + i_usd) > 0.01 else max(0.0, amt_tot - esc_usd - fee_usd)
            led_mtg_pi += pi_usd
            led_mtg_principal += p_usd
            led_mtg_interest += i_usd
            led_mtg_escrow += esc_usd
            led_mtg_fees += fee_usd
            if pm:
                led_mtg_months.add(pm)
        elif etype == "hoa_dues":
            led_hoa_dues += amt_tot
            if amt_tot > 0.01 and pm:
                led_hoa_months.add(pm)
        elif etype == "hoa_assessment":
            led_hoa_assessment += amt_tot
        elif etype == "property_tax":
            led_direct_tax += amt_tot
        elif etype == "insurance":
            led_direct_ins += amt_tot
        elif etype == "repair":
            led_direct_repairs += amt_tot
        elif etype == "capex":
            led_direct_capex += amt_tot
        elif etype in {"utility", "other_expense"}:
            led_direct_util_other += amt_tot
        elif etype == "rent_credit":
            led_rent_credit += amt_tot

    led_direct_tax_ins = led_direct_tax + led_direct_ins
    hoa_cycles = len(led_hoa_months) or (1 if led_hoa_dues > 0.01 else 0)
    window_months = (
        set(cf_rows_by_month.keys())
        | observed_ledger_months
        | {str(t.get("booking_date") or "")[:7] for t in bank_txs if t.get("booking_date")}
    )
    calendar_span_months = _calendar_month_span(window_months)

    def _uncovered_escrow_tax_ins(scale: float) -> float:
        extra = 0.0
        if not escrow_covers_tax and led_direct_tax <= 0.01 and config_ann_tax_usd > 0.01:
            extra += config_ann_tax_usd * scale
        if not escrow_covers_insurance and led_direct_ins <= 0.01 and config_ann_ins_usd > 0.01:
            extra += config_ann_ins_usd * scale
        return extra

    repairs_itemized = True
    if cf_rows_by_month:
        months_observed = len(cf_rows_by_month)
        ann_factor = (12.0 / months_observed) if annualize else 1.0
        lump_denom = max(months_observed, len(observed_ledger_months), calendar_span_months, 12)
        lump_factor = (12.0 / lump_denom) if annualize else 1.0
        hoa_denom = max(months_observed, hoa_cycles * hoa_min_mo) if hoa_cycles > 0 else max(months_observed, hoa_min_mo)
        hoa_factor = (12.0 / hoa_denom) if annualize else 1.0
        period_scale = 1.0 if annualize else (months_observed / 12.0)

        sum_gross = 0.0
        sum_vac = 0.0
        sum_mgmt = 0.0
        sum_repairs = 0.0
        sum_pm_tax_ins_hoa = 0.0
        sum_util = 0.0
        sum_capex = 0.0
        sum_pm_debt = 0.0
        sum_owner_draw = 0.0

        for cf in cf_rows_by_month.values():
            cf_ccy = str(cf.get("currency") or prop_ccy).upper()
            sum_gross += _convert_with_warn(repo, float(cf.get("gross_rent") or 0.0), cf_ccy, warnings, seen_warnings)
            sum_vac += _convert_with_warn(repo, float(cf.get("vacancy_loss") or 0.0), cf_ccy, warnings, seen_warnings)
            sum_mgmt += _convert_with_warn(repo, float(cf.get("management_fee") or 0.0), cf_ccy, warnings, seen_warnings)
            sum_repairs += _convert_with_warn(repo, float(cf.get("repairs_maintenance") or 0.0), cf_ccy, warnings, seen_warnings)
            sum_pm_tax_ins_hoa += _convert_with_warn(repo, float(cf.get("taxes_insurance_hoa") or 0.0), cf_ccy, warnings, seen_warnings)
            sum_util += _convert_with_warn(repo, float(cf.get("utilities_other") or 0.0), cf_ccy, warnings, seen_warnings)
            sum_capex += _convert_with_warn(repo, float(cf.get("capex") or 0.0), cf_ccy, warnings, seen_warnings)
            sum_pm_debt += _convert_with_warn(repo, float(cf.get("debt_service") or 0.0), cf_ccy, warnings, seen_warnings)
            sum_owner_draw += _convert_with_warn(repo, float(cf.get("owner_draw") or 0.0), cf_ccy, warnings, seen_warnings)

        # ── 1. Taxes & Insurance composition (zero double-counting) ──
        mtg_factor = (12.0 / max(1, len(led_mtg_months))) if annualize else 1.0
        if tax_ins_mode == "property_manager":
            ann_tax_ins_usd = sum_pm_tax_ins_hoa * ann_factor + led_direct_tax_ins * lump_factor
            tax_ins_basis = "pm_statement"
        elif tax_ins_mode == "escrow":
            if led_mtg_escrow > 0.01:
                esc_part = led_mtg_escrow * mtg_factor + _uncovered_escrow_tax_ins(period_scale) + led_direct_tax_ins * lump_factor
                tax_ins_basis = "observed_escrow"
            elif prop_annual_escrow_usd > 0.01:
                esc_part = prop_annual_escrow_usd * period_scale + _uncovered_escrow_tax_ins(period_scale) + led_direct_tax_ins * lump_factor
                tax_ins_basis = "configured_escrow"
            elif led_direct_tax > 0.01 or led_direct_ins > 0.01:
                tax_part = led_direct_tax * lump_factor if led_direct_tax > 0.01 else config_ann_tax_usd * period_scale
                ins_part = led_direct_ins * lump_factor if led_direct_ins > 0.01 else config_ann_ins_usd * period_scale
                esc_part = tax_part + ins_part
                tax_ins_basis = "observed_ledger"
            else:
                esc_part = config_ann_tax_ins_usd * period_scale
                tax_ins_basis = "configured_estimate"
            extra_pm = sum_pm_tax_ins_hoa * ann_factor if hoa_mode == "property_manager" else 0.0
            if emit_warnings and sum_pm_tax_ins_hoa > 0.01 and hoa_mode != "property_manager":
                w = (
                    f"{prop['name']}: PM statement reported Taxes/Ins/HOA ({sum_pm_tax_ins_hoa:.2f} USD) "
                    "while tax_insurance_paid_by='escrow'; excluded PM line to avoid double-counting "
                    "(switch to 'mixed' or hoa_paid_by='property_manager' if both apply)."
                )
                if w not in seen_warnings:
                    seen_warnings.add(w)
                    warnings.append(w)
            ann_tax_ins_usd = esc_part + extra_pm
        elif tax_ins_mode == "owner_direct":
            if led_direct_tax > 0.01 or led_direct_ins > 0.01:
                tax_part = led_direct_tax * lump_factor if led_direct_tax > 0.01 else config_ann_tax_usd * period_scale
                ins_part = led_direct_ins * lump_factor if led_direct_ins > 0.01 else config_ann_ins_usd * period_scale
                ann_tax_ins_usd = tax_part + ins_part
                tax_ins_basis = "observed_ledger"
            else:
                ann_tax_ins_usd = config_ann_tax_ins_usd * period_scale
                tax_ins_basis = "configured_estimate"
            if hoa_mode == "property_manager":
                ann_tax_ins_usd += sum_pm_tax_ins_hoa * ann_factor
            elif emit_warnings and sum_pm_tax_ins_hoa > 0.01:
                w = (
                    f"{prop['name']}: PM statement reported Taxes/Ins/HOA ({sum_pm_tax_ins_hoa:.2f} USD) "
                    "while tax_insurance_paid_by='owner_direct'; excluded PM line to avoid double-counting "
                    "(switch to 'mixed' or hoa_paid_by='property_manager' if both apply)."
                )
                if w not in seen_warnings:
                    seen_warnings.add(w)
                    warnings.append(w)
        elif tax_ins_mode == "mixed":
            esc_part = (
                led_mtg_escrow * mtg_factor
                if led_mtg_escrow > 0.01
                else prop_annual_escrow_usd * period_scale
            )
            ann_tax_ins_usd = sum_pm_tax_ins_hoa * ann_factor + esc_part + led_direct_tax_ins * lump_factor
            tax_ins_basis = "mixed"
        else:  # "auto" (strictly backward-compatible default!)
            if sum_pm_tax_ins_hoa > 0.01 and led_mtg_escrow <= 0.01 and led_direct_tax_ins <= 0.01:
                ann_tax_ins_usd = sum_pm_tax_ins_hoa * ann_factor
                tax_ins_basis = "pm_statement"
            elif led_mtg_escrow > 0.01:
                esc_part = led_mtg_escrow * mtg_factor + _uncovered_escrow_tax_ins(period_scale)
                ann_tax_ins_usd = sum_pm_tax_ins_hoa * ann_factor + esc_part + led_direct_tax_ins * lump_factor
                tax_ins_basis = "observed_escrow"
            elif led_direct_tax_ins > 0.01:
                if sum_pm_tax_ins_hoa <= 0.01 and prop_annual_escrow_usd > 0.01:
                    ann_tax_ins_usd = (
                        prop_annual_escrow_usd * period_scale
                        + _uncovered_escrow_tax_ins(period_scale)
                        + led_direct_tax_ins * lump_factor
                    )
                    tax_ins_basis = "configured_escrow"
                elif sum_pm_tax_ins_hoa <= 0.01:
                    tax_part = led_direct_tax * lump_factor if led_direct_tax > 0.01 else config_ann_tax_usd * period_scale
                    ins_part = led_direct_ins * lump_factor if led_direct_ins > 0.01 else config_ann_ins_usd * period_scale
                    ann_tax_ins_usd = tax_part + ins_part
                    tax_ins_basis = "observed_ledger"
                else:
                    ann_tax_ins_usd = sum_pm_tax_ins_hoa * ann_factor + led_direct_tax_ins * lump_factor
                    tax_ins_basis = "observed_ledger"
            elif prop_annual_escrow_usd > 0.01:
                ann_tax_ins_usd = prop_annual_escrow_usd * period_scale + _uncovered_escrow_tax_ins(period_scale)
                tax_ins_basis = "configured_escrow"
            elif config_ann_tax_ins_usd > 0.01:
                ann_tax_ins_usd = config_ann_tax_ins_usd * period_scale
                tax_ins_basis = "configured_estimate"
            else:
                ann_tax_ins_usd = 0.0
                tax_ins_basis = "none"

        # ── 2. HOA composition (zero double-counting) ──
        has_observed_hoa = (led_hoa_dues + led_hoa_assessment) > 0.01
        observed_hoa_usd = led_hoa_dues * hoa_factor + led_hoa_assessment * lump_factor
        if hoa_mode == "none" or hoa_freq == "none":
            ann_hoa_usd = observed_hoa_usd if has_observed_hoa else 0.0
            hoa_basis = "observed_ledger" if has_observed_hoa else "none"
        elif hoa_mode in {"property_manager", "escrow"}:
            ann_hoa_usd = observed_hoa_usd if has_observed_hoa else 0.0
            hoa_basis = "observed_ledger" if has_observed_hoa else hoa_mode
        elif hoa_mode == "owner_direct":
            if has_observed_hoa:
                ann_hoa_usd = observed_hoa_usd
                hoa_basis = "observed_ledger"
            elif config_ann_hoa_usd > 0.01:
                ann_hoa_usd = config_ann_hoa_usd * period_scale
                hoa_basis = "configured_estimate"
            else:
                ann_hoa_usd = 0.0
                hoa_basis = "none"
        else:  # "auto"
            if has_observed_hoa:
                ann_hoa_usd = observed_hoa_usd
                hoa_basis = "observed_ledger"
            elif sum_pm_tax_ins_hoa > 0.01:
                ann_hoa_usd = 0.0
                hoa_basis = "pm_statement"
            elif config_ann_hoa_usd > 0.01:
                ann_hoa_usd = config_ann_hoa_usd * period_scale
                hoa_basis = "configured_estimate"
            else:
                ann_hoa_usd = 0.0
                hoa_basis = "none"

        # ── 3. Debt Service (P&I only; Escrow lives in OpEx above) ──
        if led_mtg_pi > 0.01:
            ann_debt_usd = led_mtg_pi * mtg_factor
            ann_interest_usd, ann_principal_usd = _apportion_observed_pi(
                ann_debt_usd,
                led_mtg_interest * mtg_factor,
                led_mtg_principal * mtg_factor,
                est_first_year_interest_usd,
                est_first_year_principal_usd,
            )
            debt_basis = "observed_ledger"
        elif sum_pm_debt > 0.01:
            ann_debt_usd = sum_pm_debt * ann_factor
            ann_interest_usd, ann_principal_usd = _apportion_observed_pi(
                ann_debt_usd,
                0.0,
                0.0,
                est_first_year_interest_usd,
                est_first_year_principal_usd,
            )
            debt_basis = "pm_statement"
        elif prop_annual_pi_usd > 0.01:
            ann_debt_usd = prop_annual_pi_usd * period_scale
            ann_interest_usd = est_first_year_interest_usd * period_scale
            ann_principal_usd = est_first_year_principal_usd * period_scale
            debt_basis = "mortgage_schedule"
        else:
            ann_debt_usd = 0.0
            ann_interest_usd = 0.0
            ann_principal_usd = 0.0
            debt_basis = "free_and_clear"

        ann_gross_usd = sum_gross * ann_factor + led_rent_credit * lump_factor
        ann_vac_usd = sum_vac * ann_factor
        ann_mgmt_usd = sum_mgmt * ann_factor
        ann_repairs_usd = sum_repairs * ann_factor + led_direct_repairs * lump_factor
        ann_util_usd = sum_util * ann_factor + (led_direct_util_other + led_mtg_fees) * lump_factor
        ann_opex_usd = ann_vac_usd + ann_mgmt_usd + ann_repairs_usd + ann_tax_ins_usd + ann_hoa_usd + ann_util_usd
        ann_noi_usd = ann_gross_usd - ann_opex_usd
        ann_capex_usd = sum_capex * ann_factor + led_direct_capex * lump_factor
        ann_net_usd = ann_noi_usd - ann_capex_usd - ann_debt_usd
        ann_owner_draw_usd = sum_owner_draw * ann_factor
        cashflow_basis = "observed_statements"

    elif bank_txs:
        months_seen = sorted({str(t["booking_date"])[:7] for t in bank_txs if t.get("booking_date")})
        months_observed = max(1, len(months_seen))
        ann_factor = (12.0 / months_observed) if annualize else 1.0
        lump_denom = max(months_observed, len(observed_ledger_months), calendar_span_months, 12)
        lump_factor = (12.0 / lump_denom) if annualize else 1.0
        hoa_denom = max(months_observed, hoa_cycles * hoa_min_mo) if hoa_cycles > 0 else max(months_observed, hoa_min_mo)
        hoa_factor = (12.0 / hoa_denom) if annualize else 1.0
        mtg_factor = (12.0 / max(1, len(led_mtg_months))) if annualize else 1.0
        period_scale = 1.0 if annualize else (months_observed / 12.0)

        # Deduplicate bank property_expense debits that exactly match an observed ledger outflow in the same month
        remaining_ledger_sigs = list(ledger_outflow_sigs)
        sum_rent_usd = 0.0
        sum_exp_usd = 0.0
        for t in bank_txs:
            amt_usd = _convert_with_warn(
                repo,
                float(t.get("amount_local") or 0.0),
                str(t.get("currency") or prop_ccy),
                warnings,
                seen_warnings,
            )
            if str(t["tx_type"]) == "rent" and amt_usd > 0.0:
                sum_rent_usd += amt_usd
            elif str(t["tx_type"]) == "property_expense" and amt_usd < 0.0:
                abs_amt = abs(amt_usd)
                tx_mo = str(t.get("booking_date") or "")[:7]
                matched_idx: int | None = None
                for idx_sig, (sig_mo, sig_amt) in enumerate(remaining_ledger_sigs):
                    if sig_mo == tx_mo and abs(sig_amt - abs_amt) <= 0.05:
                        matched_idx = idx_sig
                        break
                if matched_idx is not None:
                    remaining_ledger_sigs.pop(matched_idx)
                else:
                    sum_exp_usd += abs_amt

        cashflow_basis = "bank_transactions"
        # Unmatched bank expenses land in Utilities/Other, so without a `repair` entry repairs are unknown, not $0
        repairs_itemized = led_direct_repairs > 0.01 or sum_exp_usd <= 0.01
        ann_gross_usd = sum_rent_usd * ann_factor + led_rent_credit * lump_factor
        ann_vac_usd = 0.0
        ann_mgmt_usd = 0.0
        ann_repairs_usd = led_direct_repairs * lump_factor
        if led_mtg_escrow > 0.01:
            ann_tax_ins_usd = led_mtg_escrow * mtg_factor + led_direct_tax_ins * lump_factor
            tax_ins_basis = "observed_escrow"
        elif led_direct_tax_ins > 0.01:
            ann_tax_ins_usd = led_direct_tax_ins * lump_factor
            tax_ins_basis = "observed_ledger"
        else:
            ann_tax_ins_usd = 0.0
            tax_ins_basis = "bank_transactions"

        if (led_hoa_dues + led_hoa_assessment) > 0.01:
            ann_hoa_usd = led_hoa_dues * hoa_factor + led_hoa_assessment * lump_factor
            hoa_basis = "observed_ledger"
        else:
            ann_hoa_usd = 0.0
            hoa_basis = "bank_transactions"

        ann_util_usd = sum_exp_usd * ann_factor + (led_direct_util_other + led_mtg_fees) * lump_factor
        ann_opex_usd = ann_repairs_usd + ann_tax_ins_usd + ann_hoa_usd + ann_util_usd
        ann_noi_usd = ann_gross_usd - ann_opex_usd
        ann_capex_usd = led_direct_capex * lump_factor
        if led_mtg_pi > 0.01:
            ann_debt_usd = led_mtg_pi * mtg_factor
            ann_interest_usd, ann_principal_usd = _apportion_observed_pi(
                ann_debt_usd,
                led_mtg_interest * mtg_factor,
                led_mtg_principal * mtg_factor,
                est_first_year_interest_usd,
                est_first_year_principal_usd,
            )
            debt_basis = "observed_ledger"
        elif prop_annual_pi_usd > 0.01:
            ann_debt_usd = prop_annual_pi_usd * period_scale
            ann_interest_usd = est_first_year_interest_usd * period_scale
            ann_principal_usd = est_first_year_principal_usd * period_scale
            debt_basis = "mortgage_schedule"
        else:
            ann_debt_usd = 0.0
            ann_interest_usd = 0.0
            ann_principal_usd = 0.0
            debt_basis = "free_and_clear"
        ann_net_usd = ann_noi_usd - ann_capex_usd - ann_debt_usd
        ann_owner_draw_usd = 0.0

    elif not annualize:
        # Calendar-year actuals (`annual_history`) with ledger entries only — NEVER fabricate target rent or config estimates!
        cashflow_basis = "observed_ledger"
        months_observed = len(observed_ledger_months)
        ann_gross_usd = led_rent_credit
        ann_vac_usd = 0.0
        ann_mgmt_usd = 0.0
        ann_repairs_usd = led_direct_repairs
        ann_util_usd = led_direct_util_other + led_mtg_fees
        ann_tax_ins_usd = led_mtg_escrow + led_direct_tax_ins
        tax_ins_basis = "observed_escrow" if led_mtg_escrow > 0.01 else ("observed_ledger" if led_direct_tax_ins > 0.01 else "none")
        ann_hoa_usd = led_hoa_dues + led_hoa_assessment
        hoa_basis = "observed_ledger" if ann_hoa_usd > 0.01 else "none"
        ann_opex_usd = ann_repairs_usd + ann_tax_ins_usd + ann_hoa_usd + ann_util_usd
        ann_noi_usd = ann_gross_usd - ann_opex_usd
        ann_capex_usd = led_direct_capex
        if led_mtg_pi > 0.01:
            ann_debt_usd = led_mtg_pi
            ann_interest_usd, ann_principal_usd = _apportion_observed_pi(
                ann_debt_usd,
                led_mtg_interest,
                led_mtg_principal,
                est_first_year_interest_usd,
                est_first_year_principal_usd,
            )
            debt_basis = "observed_ledger"
        else:
            ann_debt_usd = 0.0
            ann_interest_usd = 0.0
            ann_principal_usd = 0.0
            debt_basis = "free_and_clear"
        ann_net_usd = ann_noi_usd - ann_capex_usd - ann_debt_usd
        ann_owner_draw_usd = 0.0

    else:
        # Estimated targets fallback (annualized KPI view incorporating observed ledger HOA/escrow/mortgage scaled cleanly)
        cashflow_basis = "estimated_targets"
        led_span_months = len(observed_ledger_months)
        months_observed = led_span_months
        lump_factor = 12.0 / max(led_span_months, calendar_span_months, 12)
        hoa_denom = max(led_span_months, hoa_cycles * hoa_min_mo, 1)
        hoa_factor = 12.0 / hoa_denom
        mtg_factor = (12.0 / max(1, len(led_mtg_months))) if led_mtg_months else 1.0

        ann_gross_usd = _convert_with_warn(
            repo,
            12.0 * float(prop.get("monthly_rent_target") or 0.0),
            prop_ccy,
            warnings,
            seen_warnings,
        )
        ann_vac_usd = 0.0
        ann_mgmt_usd = 0.0
        ann_repairs_usd = led_direct_repairs * lump_factor
        ann_util_usd = (led_direct_util_other + led_mtg_fees) * lump_factor

        if led_mtg_escrow > 0.01:
            ann_tax_ins_usd = led_mtg_escrow * mtg_factor + led_direct_tax_ins * lump_factor + _uncovered_escrow_tax_ins(1.0)
            tax_ins_basis = "observed_escrow"
        elif tax_ins_mode in {"escrow", "auto", "mixed"} and prop_annual_escrow_usd > 0.01:
            ann_tax_ins_usd = prop_annual_escrow_usd + led_direct_tax_ins * lump_factor + _uncovered_escrow_tax_ins(1.0)
            tax_ins_basis = "configured_escrow"
        elif led_direct_tax > 0.01 or led_direct_ins > 0.01:
            tax_part = led_direct_tax * lump_factor if led_direct_tax > 0.01 else config_ann_tax_usd
            ins_part = led_direct_ins * lump_factor if led_direct_ins > 0.01 else config_ann_ins_usd
            ann_tax_ins_usd = tax_part + ins_part
            tax_ins_basis = "observed_ledger"
        else:
            ann_tax_ins_usd = config_ann_tax_ins_usd
            tax_ins_basis = "configured_estimate" if config_ann_tax_ins_usd > 0.01 else "none"

        if (led_hoa_dues + led_hoa_assessment) > 0.01:
            ann_hoa_usd = led_hoa_dues * hoa_factor + led_hoa_assessment * lump_factor
            hoa_basis = "observed_ledger"
        elif hoa_mode in {"none", "escrow"} or hoa_freq == "none":
            ann_hoa_usd = 0.0
            hoa_basis = hoa_mode if hoa_mode != "auto" else "none"
        else:
            ann_hoa_usd = config_ann_hoa_usd
            hoa_basis = "configured_estimate" if config_ann_hoa_usd > 0.01 else "none"

        ann_opex_usd = ann_repairs_usd + ann_tax_ins_usd + ann_hoa_usd + ann_util_usd
        ann_noi_usd = ann_gross_usd - ann_opex_usd
        ann_capex_usd = led_direct_capex * lump_factor
        if led_mtg_pi > 0.01:
            ann_debt_usd = led_mtg_pi * mtg_factor
            ann_interest_usd, ann_principal_usd = _apportion_observed_pi(
                ann_debt_usd,
                led_mtg_interest * mtg_factor,
                led_mtg_principal * mtg_factor,
                est_first_year_interest_usd,
                est_first_year_principal_usd,
            )
            debt_basis = "observed_ledger"
        elif prop_annual_pi_usd > 0.01:
            ann_debt_usd = prop_annual_pi_usd
            ann_interest_usd = est_first_year_interest_usd
            ann_principal_usd = est_first_year_principal_usd
            debt_basis = "mortgage_schedule"
        else:
            ann_debt_usd = 0.0
            ann_interest_usd = 0.0
            ann_principal_usd = 0.0
            debt_basis = "free_and_clear"
        ann_net_usd = ann_noi_usd - ann_capex_usd - ann_debt_usd
        ann_owner_draw_usd = 0.0

    return {
        "cashflow_basis": cashflow_basis,
        "months_observed": months_observed,
        "gross_rent_usd": ann_gross_usd,
        "vacancy_loss_usd": ann_vac_usd,
        "management_fee_usd": ann_mgmt_usd,
        "repairs_usd": ann_repairs_usd,
        "repairs_itemized": repairs_itemized,
        "taxes_insurance_usd": ann_tax_ins_usd,
        "hoa_usd": ann_hoa_usd,
        "utilities_other_usd": ann_util_usd,
        "operating_expenses_usd": ann_opex_usd,
        "noi_usd": ann_noi_usd,
        "capex_usd": ann_capex_usd,
        "debt_service_usd": ann_debt_usd,
        "mortgage_interest_usd": ann_interest_usd,
        "mortgage_principal_usd": ann_principal_usd,
        "net_cashflow_usd": ann_net_usd,
        "owner_draw_usd": ann_owner_draw_usd,
        "tax_insurance_basis": tax_ins_basis,
        "hoa_basis": hoa_basis,
        "debt_service_basis": debt_basis,
    }


def get_real_estate_summary(
    repo: LedgerRepository,
    *,
    property_id: str | None = None,
    currency: str = "USD",
    period: str = "TTM",
) -> dict[str, Any]:
    """Compute primary residence vs. rental portfolio analytics, multi-year rollups, amortization, and provenance."""
    display_currency = resolve_display_currency(currency)
    active_period = _normalize_period(period)
    today = date.today()

    fx_conv = repo.make_fx_converter()
    fx_rates_usd, fx_as_of_by_ccy = fx_conv.get_display_fx_rates()
    # Keep header EUR/USD lookup on `repo` so existing monkeypatch contracts (`test_util_engine_adoption.py`) hold.
    fx_rate, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")
    warnings: list[str] = []
    seen_warnings: set[str] = set()
    if fx_as_of == "fallback":
        fallback_display = fx_rate if fx_rate > 0.0 else DEFAULT_FX_USD_PER_EUR
        msg = f"No cached EUR/USD FX rates found; using fallback rate ({fallback_display:.2f}) until GLOBAL market sync runs."
        warnings.append(msg)
        seen_warnings.add(msg)
        seen_warnings.add(format_fx_fallback_warning("EUR", fallback_display))
    if display_currency not in {"USD", "EUR"} and fx_as_of_by_ccy.get(display_currency) == "fallback":
        disp_msg = format_fx_fallback_warning(display_currency, fx_rates_usd.get(display_currency, 1.0))
        if disp_msg not in seen_warnings:
            warnings.append(disp_msg)
            seen_warnings.add(disp_msg)

    all_properties = repo.list_properties_with_mortgages()
    all_portals = repo.list_property_portals(active_only=True)
    portal_by_id = {str(pt["id"]): pt for pt in all_portals}

    properties = all_properties
    if property_id is not None:
        cleaned_pid = str(property_id).strip()
        properties = [p for p in all_properties if p["id"] == cleaned_pid]
        if not properties:
            warnings.append(f"Property '{cleaned_pid}' not found in active properties.")

    with repo.connect() as conn:
        cf_rows = repo.list_property_cashflows_with_documents(conn=conn)
        ledger_rows = repo.list_property_ledger_entries(conn=conn)
        bank_prop_rows = repo.list_property_bank_transactions(conn=conn)
        valuation_rows = repo.list_property_valuations(conn=conn)

    cfs_by_prop: dict[str, list[dict[str, Any]]] = {}
    all_years_set: set[int] = set()
    for row in cf_rows:
        cfs_by_prop.setdefault(str(row["property_id"]), []).append(row)

    ledger_by_prop: dict[str, list[dict[str, Any]]] = {}
    for row in ledger_rows:
        ledger_by_prop.setdefault(str(row["property_id"]), []).append(row)

    bank_txs_by_prop: dict[str, list[dict[str, Any]]] = {}
    for row in bank_prop_rows:
        bank_txs_by_prop.setdefault(str(row["property_id"]), []).append(row)

    valuations_by_prop: dict[str, list[dict[str, Any]]] = {}
    for row in valuation_rows:
        valuations_by_prop.setdefault(str(row["property_id"]), []).append(row)

    # Build enriched portal list showing 1-to-many linked properties and mortgages
    portal_linked_props: dict[str, list[dict[str, str]]] = {pid: [] for pid in portal_by_id}
    portal_linked_mtgs: dict[str, list[str]] = {pid: [] for pid in portal_by_id}
    for p in all_properties:
        p_ref = {"id": str(p["id"]), "name": str(p["name"])}
        for fk_col in ("pm_portal_id", "hoa_portal_id"):
            fk = p.get(fk_col)
            if fk and str(fk) in portal_linked_props:
                if not any(x["id"] == p_ref["id"] for x in portal_linked_props[str(fk)]):
                    portal_linked_props[str(fk)].append(p_ref)
        for m in p.get("mortgages") or []:
            mfk = m.get("portal_id")
            if mfk and str(mfk) in portal_linked_mtgs:
                portal_linked_mtgs[str(mfk)].append(str(m["id"]))
                if not any(x["id"] == p_ref["id"] for x in portal_linked_props[str(mfk)]):
                    portal_linked_props[str(mfk)].append(p_ref)

    portals_out: list[dict[str, Any]] = []
    for pt in all_portals:
        ptid = str(pt["id"])
        linked_p = portal_linked_props.get(ptid, [])
        portals_out.append(
            {
                "id": ptid,
                "name": str(pt["name"]),
                "portal_kind": str(pt["portal_kind"]),
                "platform": pt.get("platform"),
                "portal_url": str(pt["portal_url"]),
                "country_group": str(pt.get("country_group") or "US"),
                "require_vpn_match": bool(pt.get("require_vpn_match", True)),
                "parser_hint": str(pt.get("parser_hint") or "auto"),
                "last_synced_at": pt.get("last_synced_at"),
                "last_sync_status": pt.get("last_sync_status"),
                "notes": pt.get("notes"),
                "linked_property_ids": [x["id"] for x in linked_p],
                "linked_property_names": [x["name"] for x in linked_p],
                "linked_mortgage_ids": portal_linked_mtgs.get(ptid, []),
            }
        )

    primary_residences: list[dict[str, Any]] = []
    rentals: list[dict[str, Any]] = []
    portfolio_annual_agg: dict[int, dict[str, Any]] = {}

    total_re_value_usd = 0.0
    total_mortgage_debt_usd = 0.0
    primary_equity_usd = 0.0
    rental_value_usd = 0.0
    rental_equity_usd = 0.0
    rental_annual_noi_usd = 0.0
    rental_annual_debt_service_usd = 0.0
    rental_annual_net_cashflow_usd = 0.0
    rental_annual_principal_usd = 0.0

    for prop in properties:
        pid = str(prop["id"])
        prop_ccy = str(prop.get("currency") or "USD").upper()
        est_val_local = float(prop.get("estimated_value") or 0.0)
        est_val_usd = _convert_with_warn(fx_conv, est_val_local, prop_ccy, warnings, seen_warnings)

        # Build mortgage summaries with amortization schedules
        mortgages_out: list[dict[str, Any]] = []
        prop_debt_usd = 0.0
        prop_annual_pi_usd = 0.0
        prop_annual_escrow_usd = 0.0
        est_fy_interest_usd = 0.0
        est_fy_principal_usd = 0.0

        for m in prop.get("mortgages") or []:
            m_ccy = str(m.get("currency") or prop_ccy).upper()
            m_bal_local = float(m.get("principal_balance") or 0.0)
            m_pi_local = float(m.get("monthly_pi") or 0.0)
            m_esc_local = float(m.get("monthly_escrow") or 0.0)
            m_rate = float(m.get("interest_rate_pct") or 0.0)
            m_bal_usd = _convert_with_warn(fx_conv, m_bal_local, m_ccy, warnings, seen_warnings)
            m_pi_usd = _convert_with_warn(fx_conv, m_pi_local, m_ccy, warnings, seen_warnings)
            m_esc_usd = _convert_with_warn(fx_conv, m_esc_local, m_ccy, warnings, seen_warnings)
            m_esc_bal_local = m.get("escrow_balance")
            m_esc_bal_usd = (
                round(_convert_with_warn(fx_conv, float(m_esc_bal_local), m_ccy, warnings, seen_warnings), 2)
                if m_esc_bal_local is not None
                else None
            )

            amort = compute_amortization_schedule(
                m_bal_local,
                m_rate,
                m_pi_local,
                start_date=m.get("balance_as_of"),
            )
            if amort["warning"]:
                w = f"{prop['name']} mortgage '{m['id']}': {amort['warning']}"
                if w not in seen_warnings:
                    seen_warnings.add(w)
                    warnings.append(w)

            tot_int_local = amort["total_interest_remaining"]
            tot_int_usd = (
                round(_convert_with_warn(fx_conv, tot_int_local, m_ccy, warnings, seen_warnings), 2)
                if tot_int_local is not None
                else None
            )
            prop_debt_usd += m_bal_usd
            if m_bal_local > 0.01:
                prop_annual_pi_usd += 12.0 * m_pi_usd
                prop_annual_escrow_usd += 12.0 * m_esc_usd
                first_12 = amort["schedule"][:12]
                if first_12:
                    est_fy_interest_usd += _convert_with_warn(
                        fx_conv,
                        sum(float(s["interest"]) for s in first_12),
                        m_ccy,
                        warnings,
                        seen_warnings,
                    )
                    est_fy_principal_usd += _convert_with_warn(
                        fx_conv,
                        sum(float(s["principal"]) for s in first_12),
                        m_ccy,
                        warnings,
                        seen_warnings,
                    )

            m_portal = portal_by_id.get(str(m.get("portal_id") or ""))
            mortgages_out.append(
                {
                    "id": str(m["id"]),
                    "servicer": m.get("servicer"),
                    "portal_id": m.get("portal_id"),
                    "portal_name": m_portal["name"] if m_portal else None,
                    "portal_url": m_portal["portal_url"] if m_portal else None,
                    "loan_suffix": m.get("loan_suffix"),
                    "currency": m_ccy,
                    "principal_balance_local": round(m_bal_local, 2),
                    "principal_balance_usd": round(m_bal_usd, 2),
                    "interest_rate_pct": round(m_rate, 4),
                    "monthly_pi_local": round(m_pi_local, 2),
                    "monthly_pi_usd": round(m_pi_usd, 2),
                    "monthly_escrow_local": round(m_esc_local, 2),
                    "monthly_escrow_usd": round(m_esc_usd, 2),
                    "escrow_balance_local": round(float(m_esc_bal_local), 2) if m_esc_bal_local is not None else None,
                    "escrow_balance_usd": m_esc_bal_usd,
                    "escrow_includes_tax": bool(m.get("escrow_includes_tax", True)),
                    "escrow_includes_insurance": bool(m.get("escrow_includes_insurance", True)),
                    "maturity_date": m.get("maturity_date"),
                    "origination_date": m.get("origination_date"),
                    "original_principal": (
                        round(float(m["original_principal"]), 2)
                        if m.get("original_principal") is not None
                        else None
                    ),
                    "balance_as_of": m.get("balance_as_of"),
                    "projected_payoff_date": amort["projected_payoff_date"],
                    "months_remaining": amort["months_remaining"],
                    "total_interest_remaining_usd": tot_int_usd,
                    "amortizing": bool(amort["amortizing"]),
                }
            )

        equity_usd = est_val_usd - prop_debt_usd
        ltv_pct = (prop_debt_usd / est_val_usd * 100.0) if est_val_usd > 0.0 else 0.0
        total_re_value_usd += est_val_usd
        total_mortgage_debt_usd += prop_debt_usd

        role = str(prop.get("property_role") or "managed_rental").strip().lower()
        pm_portal = portal_by_id.get(str(prop.get("pm_portal_id") or ""))
        hoa_portal = portal_by_id.get(str(prop.get("hoa_portal_id") or ""))

        active_mtgs = [m for m in (prop.get("mortgages") or []) if float(m.get("principal_balance") or 0.0) > 0.01]
        escrowed_mtgs = [m for m in active_mtgs if float(m.get("monthly_escrow") or 0.0) > 0.01]
        escrow_flag_pool = escrowed_mtgs or active_mtgs
        escrow_covers_tax = (
            any(bool(m.get("escrow_includes_tax", True)) for m in escrow_flag_pool) if escrow_flag_pool else True
        )
        escrow_covers_insurance = (
            any(bool(m.get("escrow_includes_insurance", True)) for m in escrow_flag_pool) if escrow_flag_pool else True
        )

        # ── Primary Residence (STRICTLY excluded from rental NOI / Cap Rate / ROE / DSCR) ──
        if role == "primary_residence":
            p_tax_local = float(prop.get("annual_property_tax") or 0.0)
            p_ins_local = float(prop.get("annual_insurance") or 0.0)
            p_hoa_mode = str(prop.get("hoa_paid_by") or "auto").strip().lower()
            p_hoa_freq = str(prop.get("hoa_billing_frequency") or "monthly").strip().lower()
            p_hoa_local = (
                0.0
                if (p_hoa_mode in {"none", "escrow"} or p_hoa_freq == "none")
                else 12.0 * float(prop.get("monthly_hoa") or 0.0)
            )
            p_mode = str(prop.get("tax_insurance_paid_by") or "auto").strip().lower()
            if p_mode in {"escrow", "auto"} and prop_annual_escrow_usd > 0.01:
                uncovered_local = (0.0 if escrow_covers_tax else p_tax_local) + (
                    0.0 if escrow_covers_insurance else p_ins_local
                )
                carrying_usd = (
                    _convert_with_warn(fx_conv, p_hoa_local + uncovered_local, prop_ccy, warnings, seen_warnings)
                    + prop_annual_escrow_usd
                    + prop_annual_pi_usd
                )
            else:
                carrying_local = p_tax_local + p_ins_local + p_hoa_local
                carrying_usd = _convert_with_warn(fx_conv, carrying_local, prop_ccy, warnings, seen_warnings) + prop_annual_pi_usd
            primary_equity_usd += equity_usd
            primary_residences.append(
                {
                    "id": pid,
                    "name": str(prop["name"]),
                    "property_role": "primary_residence",
                    "country": str(prop.get("country") or "US").upper(),
                    "currency": prop_ccy,
                    "estimated_value_local": round(est_val_local, 2),
                    "estimated_value_usd": round(est_val_usd, 2),
                    "valuation_as_of": prop.get("valuation_as_of"),
                    "acquired_date": prop.get("acquired_date"),
                    "purchase_price_local": (
                        round(float(prop["purchase_price_local"]), 2)
                        if prop.get("purchase_price_local") is not None
                        else None
                    ),
                    "disposed_date": prop.get("disposed_date"),
                    "mortgage_balance_usd": round(prop_debt_usd, 2),
                    "equity_usd": round(equity_usd, 2),
                    "ltv_pct": round(ltv_pct, 2),
                    "annual_property_tax": round(float(prop.get("annual_property_tax") or 0.0), 2),
                    "annual_insurance": round(float(prop.get("annual_insurance") or 0.0), 2),
                    "monthly_hoa": round(float(prop.get("monthly_hoa") or 0.0), 2),
                    "hoa_portal_id": prop.get("hoa_portal_id"),
                    "hoa_portal_url": hoa_portal["portal_url"] if hoa_portal else None,
                    "hoa_name": prop.get("hoa_name"),
                    "hoa_billing_frequency": str(prop.get("hoa_billing_frequency") or "monthly"),
                    "hoa_paid_by": str(prop.get("hoa_paid_by") or "auto"),
                    "tax_insurance_paid_by": str(prop.get("tax_insurance_paid_by") or "auto"),
                    "statement_match_aliases": list(prop.get("statement_match_aliases") or []),
                    "annual_carrying_cost_usd": round(carrying_usd, 2),
                    "mortgages": mortgages_out,
                    "excluded_from_rental_noi": True,
                }
            )
            continue

        # ── Rental Properties (`managed_rental` / `self_managed_rental`) ──
        prop_cfs_all = cfs_by_prop.get(pid, [])
        prop_ledger_all = ledger_by_prop.get(pid, [])
        prop_bank_all = bank_txs_by_prop.get(pid, [])

        # Deduplicate PM cashflows to latest row per YYYY-MM
        cf_all_by_month: dict[str, dict[str, Any]] = {}
        for cf in prop_cfs_all:
            mo = str(cf["month"])
            if mo not in cf_all_by_month:
                cf_all_by_month[mo] = cf

        all_prop_months = sorted(
            {
                *cf_all_by_month.keys(),
                *(str(e.get("period_month") or "") for e in prop_ledger_all if e.get("period_month")),
                *(str(t.get("booking_date") or "")[:7] for t in prop_bank_all if t.get("booking_date")),
            },
            reverse=True,
        )
        ttm_anchor = all_prop_months if (active_period == "TTM" and all_prop_months) else None
        if ttm_anchor:
            ttm_max = ttm_anchor[0]
            ttm_min = _month_shift(ttm_max, -11)
            selected_cf_months = sorted(
                (mo for mo in cf_all_by_month if ttm_min <= mo <= ttm_max),
                reverse=True,
            )
        else:
            selected_cf_months = _filter_months_for_period(list(cf_all_by_month.keys()), active_period, today)
        selected_cf_by_month = {mo: cf_all_by_month[mo] for mo in selected_cf_months}
        selected_ledger = _ledger_in_window(
            prop_ledger_all,
            period=active_period,
            today=today,
            anchor_months=ttm_anchor,
        )
        selected_bank = _bank_txs_in_window(
            prop_bank_all,
            period=active_period,
            today=today,
            anchor_months=ttm_anchor,
        )

        # Build recent_statements list (capped at 24 most recent rows in selected period for payload compactness)
        recent_statements: list[dict[str, Any]] = []
        for mo in selected_cf_months[:24]:
            cf = selected_cf_by_month[mo]
            cf_ccy = str(cf.get("currency") or prop_ccy).upper()
            gross_u = _convert_with_warn(fx_conv, float(cf.get("gross_rent") or 0.0), cf_ccy, warnings, seen_warnings)
            vac_u = _convert_with_warn(fx_conv, float(cf.get("vacancy_loss") or 0.0), cf_ccy, warnings, seen_warnings)
            mgmt_u = _convert_with_warn(fx_conv, float(cf.get("management_fee") or 0.0), cf_ccy, warnings, seen_warnings)
            rep_u = _convert_with_warn(fx_conv, float(cf.get("repairs_maintenance") or 0.0), cf_ccy, warnings, seen_warnings)
            tih_u = _convert_with_warn(fx_conv, float(cf.get("taxes_insurance_hoa") or 0.0), cf_ccy, warnings, seen_warnings)
            util_u = _convert_with_warn(fx_conv, float(cf.get("utilities_other") or 0.0), cf_ccy, warnings, seen_warnings)
            capex_u = _convert_with_warn(fx_conv, float(cf.get("capex") or 0.0), cf_ccy, warnings, seen_warnings)
            debt_u = _convert_with_warn(fx_conv, float(cf.get("debt_service") or 0.0), cf_ccy, warnings, seen_warnings)
            draw_u = _convert_with_warn(fx_conv, float(cf.get("owner_draw") or 0.0), cf_ccy, warnings, seen_warnings)
            opex_u = vac_u + mgmt_u + rep_u + tih_u + util_u
            chk_ok = bool(cf.get("checksum_verified"))
            if not chk_ok:
                w = f"{prop['name']} ({mo}): owner statement reserve checksum not verified."
                if w not in seen_warnings:
                    seen_warnings.add(w)
                    warnings.append(w)
            recent_statements.append(
                {
                    "month": mo,
                    "source": str(cf.get("source") or "manual"),
                    "gross_rent": round(gross_u, 2),
                    "repairs": round(rep_u, 2),
                    "noi": round(gross_u - opex_u, 2),
                    "net_cashflow": round(gross_u - opex_u - capex_u - debt_u, 2),
                    "owner_draw": round(draw_u, 2),
                    "checksum_verified": chk_ok,
                    "source_document_id": cf.get("source_document_id"),
                    "filename": cf.get("doc_filename"),
                    "source_url": cf.get("doc_source_url"),
                }
            )

        sole_mtg_id = str(active_mtgs[0]["id"]) if len(active_mtgs) == 1 else None
        metrics = _compose_rental_metrics(
            fx_conv,
            prop,
            cf_rows_by_month=selected_cf_by_month,
            ledger_entries=selected_ledger,
            bank_txs=selected_bank,
            prop_annual_pi_usd=prop_annual_pi_usd,
            prop_annual_escrow_usd=prop_annual_escrow_usd,
            est_first_year_interest_usd=est_fy_interest_usd,
            est_first_year_principal_usd=est_fy_principal_usd,
            escrow_covers_tax=escrow_covers_tax,
            escrow_covers_insurance=escrow_covers_insurance,
            sole_mortgage_id=sole_mtg_id,
            annualize=True,
            warnings=warnings,
            seen_warnings=seen_warnings,
            emit_warnings=True,
        )

        # Multi-Year Annual Rollups (exact calendar-year actuals, never extrapolated)
        prop_years = sorted(
            {
                *(int(mo[:4]) for mo in cf_all_by_month if len(mo) >= 4 and mo[:4].isdigit()),
                *(
                    int(str(e["period_month"])[:4])
                    for e in prop_ledger_all
                    if len(str(e.get("period_month") or "")) >= 4 and str(e["period_month"])[:4].isdigit()
                ),
                *(
                    int(str(t["booking_date"])[:4])
                    for t in prop_bank_all
                    if len(str(t.get("booking_date") or "")) >= 4 and str(t["booking_date"])[:4].isdigit()
                ),
            },
            reverse=True,
        )
        all_years_set.update(prop_years)
        historical_value_equity = _historical_value_and_equity_usd(
            fx_conv,
            prop,
            years=prop_years,
            valuations=valuations_by_prop.get(pid, []),
            ledger_entries=prop_ledger_all,
            first_observed_month=all_prop_months[-1] if all_prop_months else None,
            today=today,
            warnings=warnings,
            seen_warnings=seen_warnings,
        )
        annual_history: list[dict[str, Any]] = []
        for yr in prop_years:
            yr_str = f"{yr:04d}-"
            yr_cfs = {mo: cf for mo, cf in cf_all_by_month.items() if mo.startswith(yr_str)}
            yr_led = [e for e in prop_ledger_all if str(e.get("period_month") or "").startswith(yr_str)]
            yr_bank = [t for t in prop_bank_all if str(t.get("booking_date") or "").startswith(yr_str)]
            if not yr_cfs and not yr_led and not yr_bank:
                continue
            compose_year = partial(
                _compose_rental_metrics,
                fx_conv,
                prop,
                cf_rows_by_month=yr_cfs,
                ledger_entries=yr_led,
                bank_txs=yr_bank,
                prop_annual_pi_usd=prop_annual_pi_usd,
                prop_annual_escrow_usd=prop_annual_escrow_usd,
                est_first_year_interest_usd=est_fy_interest_usd,
                est_first_year_principal_usd=est_fy_principal_usd,
                escrow_covers_tax=escrow_covers_tax,
                escrow_covers_insurance=escrow_covers_insurance,
                sole_mortgage_id=sole_mtg_id,
                warnings=warnings,
                seen_warnings=seen_warnings,
                emit_warnings=False,
            )
            yr_m = compose_year(annualize=False)
            # Dollar columns stay exact actuals; only the two rates are annualized for a partial year. A partial
            # ledger-only year has no observed income to annualize (that path would fall back to target rent).
            rate_m: dict[str, Any] | None = yr_m
            if yr_m["months_observed"] < 12:
                rate_m = None if yr_m["cashflow_basis"] == "observed_ledger" else compose_year(annualize=True)
            yr_value_usd, yr_equity_usd = historical_value_equity.get(yr, (est_val_usd, equity_usd))
            yr_cap = (rate_m["noi_usd"] / yr_value_usd * 100.0) if rate_m and yr_value_usd > 0.0 else None
            yr_roe = (rate_m["net_cashflow_usd"] / yr_equity_usd * 100.0) if rate_m and yr_equity_usd > 0.0 else None
            annual_history.append(
                {
                    "year": yr,
                    "months_observed": int(yr_m["months_observed"]),
                    "gross_rent_usd": round(yr_m["gross_rent_usd"], 2),
                    "management_fee_usd": round(yr_m["management_fee_usd"], 2),
                    "repairs_usd": round(yr_m["repairs_usd"], 2) if yr_m["repairs_itemized"] else None,
                    "taxes_insurance_usd": round(yr_m["taxes_insurance_usd"], 2),
                    "hoa_usd": round(yr_m["hoa_usd"], 2),
                    "utilities_other_usd": round(yr_m["utilities_other_usd"], 2),
                    "operating_expenses_usd": round(yr_m["operating_expenses_usd"], 2),
                    "noi_usd": round(yr_m["noi_usd"], 2),
                    "capex_usd": round(yr_m["capex_usd"], 2),
                    "debt_service_usd": round(yr_m["debt_service_usd"], 2),
                    "mortgage_interest_usd": round(yr_m["mortgage_interest_usd"], 2),
                    "mortgage_principal_usd": round(yr_m["mortgage_principal_usd"], 2),
                    "owner_draw_usd": round(yr_m["owner_draw_usd"], 2),
                    "net_cashflow_usd": round(yr_m["net_cashflow_usd"], 2),
                    "cap_rate_pct": round(yr_cap, 2) if yr_cap is not None else None,
                    "roe_pct": round(yr_roe, 2) if yr_roe is not None else None,
                    "rates_use_current_value": yr < today.year and yr not in historical_value_equity,
                }
            )
            p_yr = portfolio_annual_agg.setdefault(
                yr,
                {
                    "year": yr,
                    "gross_rent_usd": 0.0,
                    "operating_expenses_usd": 0.0,
                    "noi_usd": 0.0,
                    "capex_usd": 0.0,
                    "debt_service_usd": 0.0,
                    "mortgage_interest_usd": 0.0,
                    "mortgage_principal_usd": 0.0,
                    "net_cashflow_usd": 0.0,
                },
            )
            p_yr["gross_rent_usd"] += yr_m["gross_rent_usd"]
            p_yr["operating_expenses_usd"] += yr_m["operating_expenses_usd"]
            p_yr["noi_usd"] += yr_m["noi_usd"]
            p_yr["capex_usd"] += yr_m["capex_usd"]
            p_yr["debt_service_usd"] += yr_m["debt_service_usd"]
            p_yr["mortgage_interest_usd"] += yr_m["mortgage_interest_usd"]
            p_yr["mortgage_principal_usd"] += yr_m["mortgage_principal_usd"]
            p_yr["net_cashflow_usd"] += yr_m["net_cashflow_usd"]

        # Recent ledger entries (capped at 40 in selected period for UI & 1 MiB safety)
        recent_ledger_entries = [
            {
                "id": int(e["id"]),
                "mortgage_id": e.get("mortgage_id"),
                "entry_date": str(e["entry_date"]),
                "period_month": str(e["period_month"]),
                "entry_type": str(e["entry_type"]),
                "currency": str(e.get("currency") or prop_ccy).upper(),
                "amount_total": round(float(e.get("amount_total") or 0.0), 2),
                "amount_usd": round(
                    _convert_with_warn(
                        fx_conv,
                        float(e.get("amount_total") or 0.0),
                        str(e.get("currency") or prop_ccy),
                        warnings,
                        seen_warnings,
                    ),
                    2,
                ),
                "principal_amount": round(float(e.get("principal_amount") or 0.0), 2),
                "interest_amount": round(float(e.get("interest_amount") or 0.0), 2),
                "escrow_amount": round(float(e.get("escrow_amount") or 0.0), 2),
                "fee_amount": round(float(e.get("fee_amount") or 0.0), 2),
                "ending_balance": round(float(e["ending_balance"]), 2) if e.get("ending_balance") is not None else None,
                "payee": e.get("payee"),
                "description": e.get("description"),
                "source": str(e.get("source") or "manual"),
                "source_document_id": e.get("source_document_id"),
                "filename": e.get("doc_filename"),
                "source_url": e.get("doc_source_url"),
            }
            for e in selected_ledger[:40]
        ]

        # Bank-transaction reconciliation cross-check (never double-counts into NOI!)
        bank_reconciliation: dict[str, Any] | None = None
        if selected_bank and (selected_cf_by_month or selected_ledger):
            deduped_selected_ledger = _dedup_hoa_ledger_entries(
                _dedup_mortgage_ledger_entries(selected_ledger, sole_mortgage_id=sole_mtg_id)
            )
            bank_inflow_usd = 0.0
            bank_outflow_usd = 0.0
            for t in selected_bank:
                amt_u = _convert_with_warn(
                    fx_conv,
                    float(t.get("amount_local") or 0.0),
                    str(t.get("currency") or prop_ccy),
                    warnings,
                    seen_warnings,
                )
                if str(t["tx_type"]) == "rent" and amt_u > 0.0:
                    bank_inflow_usd += amt_u
                elif str(t["tx_type"]) == "property_expense" and amt_u < 0.0:
                    bank_outflow_usd += abs(amt_u)

            pm_draws_period_usd = sum(
                _convert_with_warn(
                    fx_conv,
                    float(cf.get("owner_draw") or 0.0),
                    str(cf.get("currency") or prop_ccy),
                    warnings,
                    seen_warnings,
                )
                for cf in selected_cf_by_month.values()
            )
            ledger_outflows_period_usd = sum(
                _convert_with_warn(
                    fx_conv,
                    abs(float(e.get("amount_total") or 0.0)),
                    str(e.get("currency") or prop_ccy),
                    warnings,
                    seen_warnings,
                )
                for e in deduped_selected_ledger
                if str(e.get("entry_type") or "") != "rent_credit"
            )
            draw_comparable = bool(selected_cf_by_month) and bank_inflow_usd > 0.01
            outflow_comparable = ledger_outflows_period_usd > 0.01 and bank_outflow_usd > 0.01
            if draw_comparable or outflow_comparable:
                draw_variance = round(bank_inflow_usd - pm_draws_period_usd, 2) if draw_comparable else None
                outflow_variance = round(bank_outflow_usd - ledger_outflows_period_usd, 2) if outflow_comparable else None
                bank_reconciliation = {
                    "tagged_tx_count": len(selected_bank),
                    "bank_rent_inflows_usd": round(bank_inflow_usd, 2),
                    "pm_owner_draws_usd": round(pm_draws_period_usd, 2),
                    "draw_variance_usd": draw_variance,
                    "bank_expense_outflows_usd": round(bank_outflow_usd, 2),
                    "ledger_outflows_usd": round(ledger_outflows_period_usd, 2),
                    "outflow_variance_usd": outflow_variance,
                    "reconciled": (
                        (abs(draw_variance) <= 5.0 if draw_variance is not None else True)
                        and (abs(outflow_variance) <= 5.0 if outflow_variance is not None else True)
                    ),
                }

        ann_gross_usd = metrics["gross_rent_usd"]
        ann_opex_usd = metrics["operating_expenses_usd"]
        ann_noi_usd = metrics["noi_usd"]
        ann_capex_usd = metrics["capex_usd"]
        ann_debt_usd = metrics["debt_service_usd"]
        ann_net_usd = metrics["net_cashflow_usd"]
        ann_principal_usd = metrics["mortgage_principal_usd"]

        cap_rate_pct = (ann_noi_usd / est_val_usd * 100.0) if est_val_usd > 0.0 else None
        roe_pct = (ann_net_usd / equity_usd * 100.0) if equity_usd > 0.0 else None
        total_return_roe_pct = ((ann_net_usd + ann_principal_usd) / equity_usd * 100.0) if equity_usd > 0.0 else None
        dscr = (ann_noi_usd / ann_debt_usd) if ann_debt_usd > 0.0 else None

        rental_value_usd += est_val_usd
        rental_equity_usd += equity_usd
        rental_annual_noi_usd += ann_noi_usd
        rental_annual_debt_service_usd += ann_debt_usd
        rental_annual_net_cashflow_usd += ann_net_usd
        rental_annual_principal_usd += ann_principal_usd

        rentals.append(
            {
                "id": pid,
                "name": str(prop["name"]),
                "property_role": role,
                "property_manager": prop.get("property_manager") or "self",
                "pm_portal_id": prop.get("pm_portal_id"),
                "pm_portal_name": pm_portal["name"] if pm_portal else None,
                "pm_portal_url": pm_portal["portal_url"] if pm_portal else None,
                "hoa_portal_id": prop.get("hoa_portal_id"),
                "hoa_portal_name": hoa_portal["name"] if hoa_portal else None,
                "hoa_portal_url": hoa_portal["portal_url"] if hoa_portal else None,
                "hoa_name": prop.get("hoa_name"),
                "hoa_billing_frequency": str(prop.get("hoa_billing_frequency") or "monthly"),
                "hoa_paid_by": str(prop.get("hoa_paid_by") or "auto"),
                "tax_insurance_paid_by": str(prop.get("tax_insurance_paid_by") or "auto"),
                "statement_match_aliases": list(prop.get("statement_match_aliases") or []),
                "monthly_rent_target": round(float(prop.get("monthly_rent_target") or 0.0), 2),
                "annual_property_tax": round(float(prop.get("annual_property_tax") or 0.0), 2),
                "annual_insurance": round(float(prop.get("annual_insurance") or 0.0), 2),
                "monthly_hoa": round(float(prop.get("monthly_hoa") or 0.0), 2),
                "valuation_as_of": prop.get("valuation_as_of"),
                "acquired_date": prop.get("acquired_date"),
                "purchase_price_local": (
                    round(float(prop["purchase_price_local"]), 2)
                    if prop.get("purchase_price_local") is not None
                    else None
                ),
                "disposed_date": prop.get("disposed_date"),
                "country": str(prop.get("country") or "US").upper(),
                "currency": prop_ccy,
                "estimated_value_local": round(est_val_local, 2),
                "estimated_value_usd": round(est_val_usd, 2),
                "mortgage_balance_usd": round(prop_debt_usd, 2),
                "equity_usd": round(equity_usd, 2),
                "ltv_pct": round(ltv_pct, 2),
                "cashflow_basis": metrics["cashflow_basis"],
                "months_observed": int(metrics["months_observed"]),
                "annual_gross_rent_usd": round(ann_gross_usd, 2),
                "annual_operating_expenses_usd": round(ann_opex_usd, 2),
                "annual_noi_usd": round(ann_noi_usd, 2),
                "annual_capex_usd": round(ann_capex_usd, 2),
                "annual_debt_service_usd": round(ann_debt_usd, 2),
                "annual_net_cashflow_usd": round(ann_net_usd, 2),
                "annual_mortgage_interest_usd": round(metrics["mortgage_interest_usd"], 2),
                "annual_mortgage_principal_usd": round(ann_principal_usd, 2),
                "cap_rate_pct": round(cap_rate_pct, 2) if cap_rate_pct is not None else None,
                "cash_on_equity_roe_pct": round(roe_pct, 2) if roe_pct is not None else None,
                "total_return_roe_pct": round(total_return_roe_pct, 2) if total_return_roe_pct is not None else None,
                "dscr": round(dscr, 2) if dscr is not None else None,
                "expense_breakdown": {
                    "vacancy_loss_usd": round(metrics["vacancy_loss_usd"], 2),
                    "management_fee_usd": round(metrics["management_fee_usd"], 2),
                    "repairs_usd": round(metrics["repairs_usd"], 2),
                    "taxes_insurance_usd": round(metrics["taxes_insurance_usd"], 2),
                    "hoa_usd": round(metrics["hoa_usd"], 2),
                    "utilities_other_usd": round(metrics["utilities_other_usd"], 2),
                    "capex_usd": round(ann_capex_usd, 2),
                    "debt_service_pi_usd": round(ann_debt_usd, 2),
                },
                "cost_sources": {
                    "tax_insurance_basis": metrics["tax_insurance_basis"],
                    "hoa_basis": metrics["hoa_basis"],
                    "debt_service_basis": metrics["debt_service_basis"],
                },
                "mortgages": mortgages_out,
                "recent_statements": recent_statements,
                "recent_ledger_entries": recent_ledger_entries,
                "ledger_entries_total_count": len(selected_ledger),
                "annual_history": annual_history,
                "bank_reconciliation": bank_reconciliation,
            }
        )

    portfolio_cap_rate_pct = (rental_annual_noi_usd / rental_value_usd * 100.0) if rental_value_usd > 0.0 else None
    portfolio_roe_pct = (rental_annual_net_cashflow_usd / rental_equity_usd * 100.0) if rental_equity_usd > 0.0 else None
    portfolio_total_return_roe_pct = (
        ((rental_annual_net_cashflow_usd + rental_annual_principal_usd) / rental_equity_usd * 100.0)
        if rental_equity_usd > 0.0
        else None
    )

    portfolio_annual_history = [
        {
            "year": yr,
            "gross_rent_usd": round(agg["gross_rent_usd"], 2),
            "operating_expenses_usd": round(agg["operating_expenses_usd"], 2),
            "noi_usd": round(agg["noi_usd"], 2),
            "capex_usd": round(agg["capex_usd"], 2),
            "debt_service_usd": round(agg["debt_service_usd"], 2),
            "mortgage_interest_usd": round(agg["mortgage_interest_usd"], 2),
            "mortgage_principal_usd": round(agg["mortgage_principal_usd"], 2),
            "net_cashflow_usd": round(agg["net_cashflow_usd"], 2),
        }
        for yr, agg in sorted(portfolio_annual_agg.items())
    ]

    return {
        "display_currency": display_currency,
        "period": active_period,
        "available_years": sorted(all_years_set, reverse=True),
        "fx_usd_per_eur": round(fx_rate, 6),
        "fx_rates_usd": fx_rates_usd,
        "fx_as_of": fx_as_of if display_currency == "USD" else fx_as_of_by_ccy.get(display_currency, fx_as_of),
        "summary": {
            "total_real_estate_value_usd": round(total_re_value_usd, 2),
            "total_mortgage_debt_usd": round(total_mortgage_debt_usd, 2),
            "primary_residence_equity_usd": round(primary_equity_usd, 2),
            "rental_equity_usd": round(rental_equity_usd, 2),
            "rental_annual_noi_usd": round(rental_annual_noi_usd, 2),
            "rental_annual_debt_service_usd": round(rental_annual_debt_service_usd, 2),
            "rental_annual_net_cashflow_usd": round(rental_annual_net_cashflow_usd, 2),
            "rental_annual_principal_paydown_usd": round(rental_annual_principal_usd, 2),
            "portfolio_cap_rate_pct": round(portfolio_cap_rate_pct, 2) if portfolio_cap_rate_pct is not None else None,
            "portfolio_roe_pct": round(portfolio_roe_pct, 2) if portfolio_roe_pct is not None else None,
            "portfolio_total_return_roe_pct": (
                round(portfolio_total_return_roe_pct, 2) if portfolio_total_return_roe_pct is not None else None
            ),
            "rental_count": len(rentals),
            "primary_residence_count": len(primary_residences),
            "portals_count": len(portals_out),
        },
        "portals": portals_out,
        "primary_residences": primary_residences,
        "rentals": rentals,
        "sold_properties": repo.list_sold_properties(include_disposed_date=True),
        "portfolio_annual_history": portfolio_annual_history,
        "warnings": warnings,
        "advisory_disclaimer": ADVISORY_DISCLAIMER,
    }


def _clean_zero_re(val: float) -> float:
    r = round(float(val), 2)
    return 0.0 if abs(r) < 1e-12 else r


def project_stabilized_rental_cashflows(
    re_data: dict[str, Any],
    pa: PlanningAssumptions,
    *,
    years: list[int],
    base_year: int,
    fx_scale: float = 1.0,
) -> tuple[list[float], list[dict[str, Any]], dict[int, str]]:
    """Project stabilized annual net rental cash flow across `years` using planning assumptions.

    Replaces TTM observed vacancy, repairs, and CapEx with the configured long-run percentages of gross
    rent (zero double-counting), preserves structural OpEx (taxes/insurance, HOA, utilities) and observed
    PM management fee rate (using `rental_management_fee_pct` fallback only when no PM fee is observed),
    applies `rental_real_growth_rate`, and drops active mortgage P&I in each mortgage's exact payoff year.
    Primary residences are strictly excluded from rental cash flow while still emitting payoff events/notes.
    """
    vacancy_rate = float(pa.rental_vacancy_rate)
    maint_pct = float(pa.rental_maintenance_pct)
    capex_pct = float(pa.rental_capex_pct)
    mgmt_fallback_pct = float(pa.rental_management_fee_pct)
    real_growth = float(pa.rental_real_growth_rate)

    rental_net_by_year = [0.0 for _ in years]
    mortgage_payoff_events: list[dict[str, Any]] = []
    payoff_notes_by_year: dict[int, str] = {}

    for prop in re_data.get("rentals") or []:
        p_ccy = str(prop.get("currency") or "USD").upper()
        ccy_factor = fx_scale if p_ccy != "USD" else 1.0
        raw_gross_rent = max(0.0, float(prop.get("annual_gross_rent_usd") or 0.0))
        gross_rent_base = raw_gross_rent * ccy_factor
        eb = prop.get("expense_breakdown")
        has_breakdown = isinstance(eb, dict) and bool(eb)

        if has_breakdown:
            raw_obs_vac = max(0.0, float(eb.get("vacancy_loss_usd") or 0.0))
            raw_obs_mgmt = max(0.0, float(eb.get("management_fee_usd") or 0.0))
            obs_tax_ins = max(0.0, float(eb.get("taxes_insurance_usd") or 0.0)) * ccy_factor
            obs_hoa = max(0.0, float(eb.get("hoa_usd") or 0.0)) * ccy_factor
            obs_util = max(0.0, float(eb.get("utilities_other_usd") or 0.0)) * ccy_factor
            raw_debt_pi = eb.get("debt_service_pi_usd")
            if raw_debt_pi is None:
                raw_debt_pi = prop.get("annual_debt_service_usd") or 0.0
            obs_debt_pi = max(0.0, float(raw_debt_pi)) * ccy_factor
            structural_opex = obs_tax_ins + obs_hoa + obs_util
            # Compute observed PM fee rate from unscaled USD values so it is invariant to FX stress
            if raw_obs_mgmt > 0.01 and raw_gross_rent > 0.01:
                raw_obs_egi = max(1.0, raw_gross_rent - raw_obs_vac)
                eff_mgmt_rate = min(0.50, raw_obs_mgmt / raw_obs_egi)
            else:
                eff_mgmt_rate = mgmt_fallback_pct
        else:
            obs_debt_pi = 0.0
            base_net_fallback = float(prop.get("annual_net_cashflow_usd") or 0.0) * ccy_factor
            structural_opex = 0.0
            eff_mgmt_rate = mgmt_fallback_pct

        mortgages_list = prop.get("mortgages") or []
        has_active_mortgage = False
        active_scheduled_debt_pi = 0.0
        prop_stepups: list[tuple[int, float]] = []
        for m in mortgages_list:
            if float(m.get("principal_balance_usd") or 0.0) <= 0.01 or m.get("months_remaining") == 0:
                continue
            has_active_mortgage = True
            m_ccy = str(m.get("currency") or p_ccy).upper()
            m_factor = fx_scale if m_ccy != "USD" else 1.0
            stepup_usd = 12.0 * max(0.0, float(m.get("monthly_pi_usd") or 0.0)) * m_factor
            active_scheduled_debt_pi += stepup_usd
            if m.get("amortizing") is False:
                continue
            payoff_str = m.get("projected_payoff_date") or m.get("maturity_date")
            if not payoff_str:
                continue
            try:
                payoff_yr = int(str(payoff_str)[:4])
            except ValueError:
                continue
            if stepup_usd <= 0.0:
                continue
            mortgage_payoff_events.append(
                {
                    "property_name": str(prop["name"]),
                    "property_role": str(prop["property_role"]),
                    "payoff_year": payoff_yr,
                    "annual_cashflow_stepup_usd": _clean_zero_re(stepup_usd),
                }
            )
            prop_stepups.append((payoff_yr, stepup_usd))
            note = f"{prop['name']} mortgage paid off (+${stepup_usd:,.0f}/yr rental cash flow)"
            payoff_notes_by_year[payoff_yr] = (
                f"{payoff_notes_by_year[payoff_yr]}; {note}" if payoff_yr in payoff_notes_by_year else note
            )

        if mortgages_list:
            if not has_active_mortgage:
                base_debt_pi = 0.0
            elif active_scheduled_debt_pi > 0.01:
                base_debt_pi = active_scheduled_debt_pi
            else:
                base_debt_pi = obs_debt_pi
        else:
            base_debt_pi = obs_debt_pi

        for idx, yr in enumerate(years):
            paid_off = sum(amt for p_yr, amt in prop_stepups if p_yr <= yr)
            if has_breakdown:
                delta_yr = max(0, yr - base_year)
                rent_growth = (1.0 + real_growth) ** delta_yr
                proj_gross = gross_rent_base * rent_growth
                proj_vac = proj_gross * vacancy_rate
                proj_egi = proj_gross - proj_vac
                proj_mgmt = proj_egi * eff_mgmt_rate
                proj_maint = proj_gross * maint_pct
                proj_capex = proj_gross * capex_pct
                proj_debt = max(0.0, base_debt_pi - paid_off)
                prop_net_y = proj_egi - proj_mgmt - proj_maint - proj_capex - structural_opex - proj_debt
            else:
                prop_net_y = base_net_fallback + paid_off
            rental_net_by_year[idx] += prop_net_y

    for prop in re_data.get("primary_residences") or []:
        p_ccy = str(prop.get("currency") or "USD").upper()
        for m in prop.get("mortgages") or []:
            if float(m.get("principal_balance_usd") or 0.0) <= 0.01:
                continue
            if m.get("months_remaining") == 0 or m.get("amortizing") is False:
                continue
            payoff_str = m.get("projected_payoff_date") or m.get("maturity_date")
            if not payoff_str:
                continue
            try:
                payoff_yr = int(str(payoff_str)[:4])
            except ValueError:
                continue
            m_ccy = str(m.get("currency") or p_ccy).upper()
            m_factor = fx_scale if m_ccy != "USD" else 1.0
            stepup_usd = 12.0 * float(m.get("monthly_pi_usd") or 0.0) * m_factor
            if stepup_usd <= 0.0:
                continue
            mortgage_payoff_events.append(
                {
                    "property_name": str(prop["name"]),
                    "property_role": "primary_residence",
                    "payoff_year": payoff_yr,
                    "annual_cashflow_stepup_usd": _clean_zero_re(stepup_usd),
                }
            )
            note = f"{prop['name']} primary mortgage paid off (-${stepup_usd:,.0f}/yr housing debt service)"
            payoff_notes_by_year[payoff_yr] = (
                f"{payoff_notes_by_year[payoff_yr]}; {note}" if payoff_yr in payoff_notes_by_year else note
            )

    mortgage_payoff_events.sort(key=lambda e: (e["payoff_year"], e["property_name"]))
    return rental_net_by_year, mortgage_payoff_events, payoff_notes_by_year
