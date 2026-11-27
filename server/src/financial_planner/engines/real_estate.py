"""Deterministic Real Estate Analytics & Mortgage Amortization Engine.

Implements exact formulas specified in `design/04-financial-engines.md#6`:
- Strict separation of Primary Residence (`excluded_from_rental_noi: True`) vs. Rental Properties
  (`managed_rental` / `self_managed_rental`)
- Exact monthly mortgage amortization schedule (`r_m = APR/12`, `I_t = B_{t-1}*r_m`, `P_t = PI - I_t`)
  with 0% APR handling and negative-amortization guard
- Rental NOI, Net Cash Flow, Cap Rate, LTV, Cash-on-Equity (ROE), DSCR, and clickable PDF provenance
"""

from __future__ import annotations

import calendar
import math
from datetime import date
from typing import Any

from ..db.repository import LedgerRepository

VALID_CURRENCIES = {"USD", "EUR"}
ADVISORY_DISCLAIMER = (
    "Real estate valuations, NOI, Cap Rate, ROE, DSCR, and mortgage payoff schedules are deterministic "
    "planning estimates based on local statements, property valuations, and cached FX rates — not formal "
    "appraisals, tax, or investment advice."
)


def _add_months(d: date, months: int) -> date:
    month_idx = (d.year * 12 + (d.month - 1)) + months
    year = month_idx // 12
    month = (month_idx % 12) + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _validate_finite(name: str, value: Any, *, min_val: float | None = None, max_val: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite (got {value!r}).")
    if min_val is not None and num < min_val:
        raise ValueError(f"{name} must be >= {min_val} (got {num}).")
    if max_val is not None and num > max_val:
        raise ValueError(f"{name} must be <= {max_val} (got {num}).")
    return num


def _parse_date(raw: str | date | None) -> date:
    if raw is None:
        return date.today().replace(day=1)
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError as exc:
        raise ValueError(f"Invalid start_date '{raw}'. Expected YYYY-MM-DD.") from exc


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
    if isinstance(max_months, bool) or not isinstance(max_months, int) or max_months < 1 or max_months > 1200:
        raise ValueError("max_months must be an integer between 1 and 1200.")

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


def _convert_with_warn(
    repo: LedgerRepository,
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


def get_real_estate_summary(
    repo: LedgerRepository,
    *,
    property_id: str | None = None,
    currency: str = "USD",
) -> dict[str, Any]:
    """Compute primary residence vs. rental portfolio analytics, amortization payoff dates, and PDF provenance."""
    display_currency = str(currency or "USD").strip().upper()
    if display_currency not in VALID_CURRENCIES:
        raise ValueError(f"Unsupported currency '{display_currency}'. Expected one of {sorted(VALID_CURRENCIES)}.")

    fx_rate, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")
    warnings: list[str] = []
    seen_warnings: set[str] = set()
    if fx_as_of == "fallback":
        msg = "No cached EUR/USD FX rates found; using fallback rate (1.10) until GLOBAL market sync runs."
        warnings.append(msg)
        seen_warnings.add(msg)

    properties = repo.list_properties_with_mortgages()
    if property_id is not None:
        cleaned_pid = str(property_id).strip()
        properties = [p for p in properties if p["id"] == cleaned_pid]
        if not properties:
            warnings.append(f"Property '{cleaned_pid}' not found in active properties.")

    # Load all property_cashflows with ingested_documents provenance
    with repo.connect() as conn:
        cf_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT pc.*, d.filename AS doc_filename, d.source_url AS doc_source_url
                FROM property_cashflows pc
                LEFT JOIN ingested_documents d ON d.id = pc.source_document_id
                ORDER BY pc.month DESC, pc.id DESC
                """
            ).fetchall()
        ]
        bank_prop_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT t.property_id, t.booking_date, t.amount_local, t.currency, t.tx_type
                FROM transactions t
                JOIN accounts a ON a.id = t.account_id
                WHERE t.property_id IS NOT NULL
                  AND t.is_internal_transfer = 0
                  AND t.tx_type IN ('rent', 'property_expense')
                  AND a.active = 1
                  AND a.is_dedup_primary = 1
                ORDER BY t.booking_date DESC, t.id DESC
                """
            ).fetchall()
        ]

    cfs_by_prop: dict[str, list[dict[str, Any]]] = {}
    for row in cf_rows:
        cfs_by_prop.setdefault(str(row["property_id"]), []).append(row)

    bank_txs_by_prop: dict[str, list[dict[str, Any]]] = {}
    for row in bank_prop_rows:
        bank_txs_by_prop.setdefault(str(row["property_id"]), []).append(row)

    primary_residences: list[dict[str, Any]] = []
    rentals: list[dict[str, Any]] = []

    total_re_value_usd = 0.0
    total_mortgage_debt_usd = 0.0
    primary_equity_usd = 0.0
    rental_value_usd = 0.0
    rental_equity_usd = 0.0
    rental_annual_noi_usd = 0.0
    rental_annual_debt_service_usd = 0.0
    rental_annual_net_cashflow_usd = 0.0

    for prop in properties:
        pid = str(prop["id"])
        prop_ccy = str(prop.get("currency") or "USD").upper()
        est_val_local = float(prop.get("estimated_value") or 0.0)
        est_val_usd = _convert_with_warn(repo, est_val_local, prop_ccy, warnings, seen_warnings)

        # Build mortgage summaries with amortization schedules
        mortgages_out: list[dict[str, Any]] = []
        prop_debt_usd = 0.0
        prop_annual_pi_usd = 0.0
        for m in prop.get("mortgages") or []:
            m_ccy = str(m.get("currency") or prop_ccy).upper()
            m_bal_local = float(m.get("principal_balance") or 0.0)
            m_pi_local = float(m.get("monthly_pi") or 0.0)
            m_rate = float(m.get("interest_rate_pct") or 0.0)
            m_bal_usd = _convert_with_warn(repo, m_bal_local, m_ccy, warnings, seen_warnings)
            m_pi_usd = _convert_with_warn(repo, m_pi_local, m_ccy, warnings, seen_warnings)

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
                round(_convert_with_warn(repo, tot_int_local, m_ccy, warnings, seen_warnings), 2)
                if tot_int_local is not None
                else None
            )
            prop_debt_usd += m_bal_usd
            if m_bal_local > 0.01:
                prop_annual_pi_usd += 12.0 * m_pi_usd
            mortgages_out.append(
                {
                    "id": str(m["id"]),
                    "servicer": m.get("servicer"),
                    "currency": m_ccy,
                    "principal_balance_local": round(m_bal_local, 2),
                    "principal_balance_usd": round(m_bal_usd, 2),
                    "interest_rate_pct": round(m_rate, 4),
                    "monthly_pi_local": round(m_pi_local, 2),
                    "monthly_pi_usd": round(m_pi_usd, 2),
                    "maturity_date": m.get("maturity_date"),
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

        # ── Primary Residence (STRICTLY excluded from rental NOI / Cap Rate / ROE / DSCR) ──
        if role == "primary_residence":
            carrying_local = (
                float(prop.get("annual_property_tax") or 0.0)
                + float(prop.get("annual_insurance") or 0.0)
                + 12.0 * float(prop.get("monthly_hoa") or 0.0)
            )
            carrying_usd = _convert_with_warn(repo, carrying_local, prop_ccy, warnings, seen_warnings) + prop_annual_pi_usd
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
                    "mortgage_balance_usd": round(prop_debt_usd, 2),
                    "equity_usd": round(equity_usd, 2),
                    "ltv_pct": round(ltv_pct, 2),
                    "annual_carrying_cost_usd": round(carrying_usd, 2),
                    "mortgages": mortgages_out,
                    "excluded_from_rental_noi": True,
                }
            )
            continue

        # ── Rental Properties (`managed_rental` / `self_managed_rental`) ──
        prop_cfs = cfs_by_prop.get(pid, [])
        prop_bank_txs = bank_txs_by_prop.get(pid, [])
        recent_statements: list[dict[str, Any]] = []

        if prop_cfs:
            # Deduplicate to latest row per month, trailing up to 12 distinct months
            by_month: dict[str, dict[str, Any]] = {}
            for cf in prop_cfs:
                mo = str(cf["month"])
                if mo not in by_month:
                    by_month[mo] = cf
            trailing_months = sorted(by_month.keys(), reverse=True)[:12]
            months_observed = len(trailing_months)
            ann_factor = 12.0 / months_observed

            sum_gross_usd = 0.0
            sum_opex_usd = 0.0
            sum_capex_usd = 0.0
            sum_debt_usd = 0.0
            for mo in trailing_months:
                cf = by_month[mo]
                cf_ccy = str(cf.get("currency") or prop_ccy).upper()
                gross = float(cf.get("gross_rent") or 0.0)
                vac = float(cf.get("vacancy_loss") or 0.0)
                mgmt = float(cf.get("management_fee") or 0.0)
                repairs = float(cf.get("repairs_maintenance") or 0.0)
                capex_v = float(cf.get("capex") or 0.0)
                tax_ins = float(cf.get("taxes_insurance_hoa") or 0.0)
                util = float(cf.get("utilities_other") or 0.0)
                debt_v = float(cf.get("debt_service") or 0.0)
                opex = vac + mgmt + repairs + tax_ins + util
                noi_local = gross - opex
                net_local = noi_local - capex_v - debt_v

                gross_usd = _convert_with_warn(repo, gross, cf_ccy, warnings, seen_warnings)
                opex_usd = _convert_with_warn(repo, opex, cf_ccy, warnings, seen_warnings)
                capex_usd = _convert_with_warn(repo, capex_v, cf_ccy, warnings, seen_warnings)
                debt_usd = _convert_with_warn(repo, debt_v, cf_ccy, warnings, seen_warnings)

                sum_gross_usd += gross_usd
                sum_opex_usd += opex_usd
                sum_capex_usd += capex_usd
                sum_debt_usd += debt_usd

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
                        "gross_rent": round(gross_usd, 2),
                        "noi": round(gross_usd - opex_usd, 2),
                        "net_cashflow": round(gross_usd - opex_usd - capex_usd - debt_usd, 2),
                        "checksum_verified": chk_ok,
                        "source_document_id": cf.get("source_document_id"),
                        "filename": cf.get("doc_filename"),
                        "source_url": cf.get("doc_source_url"),
                    }
                )

            cashflow_basis = "observed_statements"
            ann_gross_usd = sum_gross_usd * ann_factor
            ann_opex_usd = sum_opex_usd * ann_factor
            ann_noi_usd = ann_gross_usd - ann_opex_usd
            ann_capex_usd = sum_capex_usd * ann_factor
            ann_debt_usd = (sum_debt_usd * ann_factor) if sum_debt_usd > 0.01 else prop_annual_pi_usd
            ann_net_usd = ann_noi_usd - ann_capex_usd - ann_debt_usd

        elif prop_bank_txs:
            months_seen = sorted({str(t["booking_date"])[:7] for t in prop_bank_txs}, reverse=True)[:12]
            month_set = set(months_seen)
            months_observed = max(1, len(months_seen))
            ann_factor = 12.0 / months_observed
            sum_rent_usd = 0.0
            sum_exp_usd = 0.0
            for t in prop_bank_txs:
                if str(t["booking_date"])[:7] not in month_set:
                    continue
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
                    sum_exp_usd += abs(amt_usd)

            cashflow_basis = "bank_transactions"
            ann_gross_usd = sum_rent_usd * ann_factor
            ann_opex_usd = sum_exp_usd * ann_factor
            ann_noi_usd = ann_gross_usd - ann_opex_usd
            ann_capex_usd = 0.0
            ann_debt_usd = prop_annual_pi_usd
            ann_net_usd = ann_noi_usd - ann_debt_usd

        else:
            cashflow_basis = "estimated_targets"
            months_observed = 0
            ann_gross_local = 12.0 * float(prop.get("monthly_rent_target") or 0.0)
            ann_opex_local = (
                float(prop.get("annual_property_tax") or 0.0)
                + float(prop.get("annual_insurance") or 0.0)
                + 12.0 * float(prop.get("monthly_hoa") or 0.0)
            )
            ann_gross_usd = _convert_with_warn(repo, ann_gross_local, prop_ccy, warnings, seen_warnings)
            ann_opex_usd = _convert_with_warn(repo, ann_opex_local, prop_ccy, warnings, seen_warnings)
            ann_noi_usd = ann_gross_usd - ann_opex_usd
            ann_capex_usd = 0.0
            ann_debt_usd = prop_annual_pi_usd
            ann_net_usd = ann_noi_usd - ann_debt_usd

        cap_rate_pct = (ann_noi_usd / est_val_usd * 100.0) if est_val_usd > 0.0 else None
        roe_pct = (ann_net_usd / equity_usd * 100.0) if equity_usd > 0.0 else None
        dscr = (ann_noi_usd / ann_debt_usd) if ann_debt_usd > 0.0 else None

        rental_value_usd += est_val_usd
        rental_equity_usd += equity_usd
        rental_annual_noi_usd += ann_noi_usd
        rental_annual_debt_service_usd += ann_debt_usd
        rental_annual_net_cashflow_usd += ann_net_usd

        rentals.append(
            {
                "id": pid,
                "name": str(prop["name"]),
                "property_role": role,
                "property_manager": prop.get("property_manager") or "self",
                "country": str(prop.get("country") or "US").upper(),
                "currency": prop_ccy,
                "estimated_value_local": round(est_val_local, 2),
                "estimated_value_usd": round(est_val_usd, 2),
                "mortgage_balance_usd": round(prop_debt_usd, 2),
                "equity_usd": round(equity_usd, 2),
                "ltv_pct": round(ltv_pct, 2),
                "cashflow_basis": cashflow_basis,
                "months_observed": months_observed,
                "annual_gross_rent_usd": round(ann_gross_usd, 2),
                "annual_operating_expenses_usd": round(ann_opex_usd, 2),
                "annual_noi_usd": round(ann_noi_usd, 2),
                "annual_capex_usd": round(ann_capex_usd, 2),
                "annual_debt_service_usd": round(ann_debt_usd, 2),
                "annual_net_cashflow_usd": round(ann_net_usd, 2),
                "cap_rate_pct": round(cap_rate_pct, 2) if cap_rate_pct is not None else None,
                "cash_on_equity_roe_pct": round(roe_pct, 2) if roe_pct is not None else None,
                "dscr": round(dscr, 2) if dscr is not None else None,
                "mortgages": mortgages_out,
                "recent_statements": recent_statements,
            }
        )

    portfolio_cap_rate_pct = (rental_annual_noi_usd / rental_value_usd * 100.0) if rental_value_usd > 0.0 else None
    portfolio_roe_pct = (rental_annual_net_cashflow_usd / rental_equity_usd * 100.0) if rental_equity_usd > 0.0 else None

    return {
        "display_currency": display_currency,
        "fx_usd_per_eur": round(fx_rate, 6),
        "fx_as_of": fx_as_of,
        "summary": {
            "total_real_estate_value_usd": round(total_re_value_usd, 2),
            "total_mortgage_debt_usd": round(total_mortgage_debt_usd, 2),
            "primary_residence_equity_usd": round(primary_equity_usd, 2),
            "rental_equity_usd": round(rental_equity_usd, 2),
            "rental_annual_noi_usd": round(rental_annual_noi_usd, 2),
            "rental_annual_debt_service_usd": round(rental_annual_debt_service_usd, 2),
            "rental_annual_net_cashflow_usd": round(rental_annual_net_cashflow_usd, 2),
            "portfolio_cap_rate_pct": round(portfolio_cap_rate_pct, 2) if portfolio_cap_rate_pct is not None else None,
            "portfolio_roe_pct": round(portfolio_roe_pct, 2) if portfolio_roe_pct is not None else None,
            "rental_count": len(rentals),
            "primary_residence_count": len(primary_residences),
        },
        "primary_residences": primary_residences,
        "rentals": rentals,
        "warnings": warnings,
        "advisory_disclaimer": ADVISORY_DISCLAIMER,
    }
