"""Deterministic anonymized demo household dataset for open-source users & tests.

Contains strictly fictional institutions, properties, balances, and transactions
with zero real personal financial data. Never mutates the user's live `profile.yaml`
or live `ledger.db`.
"""

from __future__ import annotations

import hashlib
from datetime import date, timedelta
from typing import Any

from .db.repository import LedgerRepository, utc_now_iso
from .engines.real_estate import reconstruct_mortgage_balance_history
from .profile import AllocationTargetConfig, GDriveFolderConfig, UserProfile
from .util.dates import utc_today

DEMO_FX_USD_PER_EUR = 1.14
DEMO_FX_USD_PER_GBP = 1.28
DEMO_FX_USD_PER_CHF = 1.13
DEMO_FX_USD_PER_JPY = round(1.0 / 150.0, 8)
# Bump whenever the synthetic demo dataset gains new required fixtures (e.g. Phase 2+ 72m benchmarks + AGG,
# v3 explicit `source_category` on demo holdings,
# v4 real-estate portals/ledger fixtures,
# v5 split brokers_usd / retirement_usd on historical snapshots,
# v6 anchored net-worth history + account_balance_history + property_valuations, correlated multi-factor
# benchmarks through current month, full taxable tax-lot coverage + YTD realized/dividend/interest/tax fixtures,
# richer spending/category-rules, consistent real-estate cashflows/ledger entries, and sync_runs,
# v7 multi-currency FX history & spot rates for GBP, CHF, and JPY alongside EUR,
# v8 parsed 1099-DIV/1098 tax forms in ingested_documents, rental-linked bank reconciliation transactions for
# demo_us_rental_1, a pending credit-card transaction, and 6-month Spending history,
# v9 37-month synthetic monthly `security_prices` for the 10 demo holdings tickers anchored to exact current
# holding prices to power Current-Mix Holdings Risk & per-holding Beta/Vol in Analyst,
# v10 cap demo property `acquired_date` and mortgage `origination_date` years at <= 2019 so
# `rebuild_net_worth_history(start_date="2020-01-01")` stays smooth in 2027+ with zero debt sawtooth) so
# `activate_demo_mode(reset=False)` auto-refreshes older `demo_ledger.db` files seamlessly.
DEMO_SEED_VERSION = 10


def _demo_allocation_targets() -> list[AllocationTargetConfig]:
    """Explicit 6-sleeve allocation targets matching the 14 seeded demo holdings."""
    return [
        AllocationTargetConfig(category="S&P 500", target_pct=30.0, drift_band_abs_pct=2.0, preferred_ticker="VOO"),
        AllocationTargetConfig(category="US Fixed Income", target_pct=15.0, drift_band_abs_pct=2.0, preferred_ticker="BND"),
        AllocationTargetConfig(category="International Equity", target_pct=20.0, drift_band_abs_pct=2.0, preferred_ticker="VEA"),
        AllocationTargetConfig(category="European Equity", target_pct=15.0, drift_band_abs_pct=2.0, preferred_ticker="VGK"),
        AllocationTargetConfig(category="Growth", target_pct=10.0, drift_band_abs_pct=2.0, preferred_ticker="SCHG"),
        AllocationTargetConfig(category="REIT", target_pct=10.0, drift_band_abs_pct=1.5, preferred_ticker="VNQ"),
    ]


def ensure_demo_profile_defaults(
    profile: UserProfile | None,
    *,
    synced_at: str | None = None,
    existing_targets: list[dict[str, Any]] | None = None,
) -> None:
    """Attach fictional demo Google Drive folder and target defaults to an in-memory demo profile.

    When `existing_targets` (from an already-seeded `demo_ledger.db`) is non-empty, hydrate
    `profile.allocation_targets` from it so user customizations in Demo Mode survive restarts.
    """
    if profile is None:
        return
    if not profile.gdrive_folders:
        profile.gdrive_folders.append(
            GDriveFolderConfig(
                folder_id="DEMO_FOLDER_RENTALS",
                label="Demo Rental Owner Statements",
                recursive=True,
                parser_hint="appfolio_pdf",
                last_synced_at=synced_at or utc_now_iso(),
            )
        )
    if existing_targets:
        profile.allocation_targets = [
            AllocationTargetConfig(
                category=str(t["category"]),
                target_pct=float(t["target_pct"]),
                drift_band_abs_pct=float(t.get("drift_band_abs_pct", 2.0)),
                drift_band_rel_pct=float(t.get("drift_band_rel_pct", 20.0)),
                preferred_ticker=t.get("preferred_ticker"),
            )
            for t in existing_targets
        ]
    else:
        profile.allocation_targets = _demo_allocation_targets()


def is_demo_seed_current(repo: LedgerRepository) -> bool:
    """Return True when `demo_ledger.db` is at or newer than `DEMO_SEED_VERSION` and contains seeded accounts."""
    return repo.get_user_version() >= DEMO_SEED_VERSION and bool(repo.list_accounts(active_only=False))


def _quarter_dates_ending_before(ref: date, count: int = 23) -> list[str]:
    """Generate `count` quarter-end dates strictly preceding `ref`."""
    q_ends = [(3, 31), (6, 30), (9, 30), (12, 31)]
    year = ref.year
    out: list[date] = []
    while len(out) < count:
        for mo, day in reversed(q_ends):
            cand = date(year, mo, day)
            if cand < ref:
                out.append(cand)
                if len(out) == count:
                    break
        year -= 1
    out.reverse()
    return [d.isoformat() for d in out]


def _previous_months(ref: date, count: int = 3) -> list[str]:
    """Return `count` consecutive YYYY-MM strings strictly preceding `ref`'s month, newest first."""
    cursor = ref.replace(day=1)
    out: list[str] = []
    for _ in range(count):
        cursor = (cursor - timedelta(days=1)).replace(day=1)
        out.append(cursor.strftime("%Y-%m"))
    return out


def seed_demo_data(
    repo: LedgerRepository,
    profile: UserProfile | None = None,
    *,
    reference_date: date | None = None,
) -> dict[str, int]:
    """Populate a clean, deterministic demo ledger (USD + EUR household) atomically."""
    now_iso = utc_now_iso()
    with repo.immediate_transaction():
        counts = _seed_demo_data_locked(repo, reference_date=reference_date, now_iso=now_iso)
    # Attach fictional Drive folder defaults strictly after SQLite commits (and only on in-memory demo profile)
    ensure_demo_profile_defaults(profile, synced_at=now_iso)
    return counts


def _seed_demo_data_locked(
    repo: LedgerRepository,
    *,
    reference_date: date | None = None,
    now_iso: str,
) -> dict[str, int]:
    """Inner seeding implementation expected to run under `repo.immediate_transaction()`."""
    repo.clear_all_data()
    today = reference_date or utc_today()
    as_of_str = today.isoformat()

    # 1. FX Rates (23 quarterly historical dates + current date for EUR, GBP, CHF, JPY)
    q_dates = _quarter_dates_ending_before(today, count=23)
    fx_pattern = [
        1.17, 1.19, 1.16, 1.13, 1.11, 1.05, 0.98, 1.07,
        1.09, 1.09, 1.06, 1.10, 1.08, 1.07, 1.11, 1.04,
        1.08, 1.16, 1.17, 1.17, 1.15, 1.14, 1.14,
    ]
    gbp_pattern = [
        1.30, 1.36, 1.38, 1.35, 1.31, 1.22, 1.12, 1.21,
        1.23, 1.27, 1.22, 1.27, 1.26, 1.26, 1.34, 1.25,
        1.29, 1.33, 1.32, 1.31, 1.29, 1.28, 1.28,
    ]
    chf_pattern = [
        1.09, 1.10, 1.08, 1.08, 1.07, 1.04, 1.01, 1.08,
        1.09, 1.12, 1.09, 1.18, 1.11, 1.11, 1.18, 1.10,
        1.13, 1.15, 1.15, 1.14, 1.14, 1.13, 1.13,
    ]
    jpy_per_usd_pattern = [
        106.0, 104.0, 110.0, 111.0, 115.0, 122.0, 136.0, 144.0,
        133.0, 144.0, 149.0, 141.0, 151.0, 160.0, 144.0, 157.0,
        150.0, 146.0, 148.0, 151.0, 152.0, 150.0, 150.0,
    ]
    fx_series = list(zip(q_dates, fx_pattern, strict=True))
    for dt_str, rate, gbp_r, chf_r, jpy_inv in zip(
        q_dates, fx_pattern, gbp_pattern, chf_pattern, jpy_per_usd_pattern, strict=True
    ):
        repo.upsert_fx_rate(dt_str, "EUR", "USD", rate, "demo")
        repo.upsert_fx_rate(dt_str, "GBP", "USD", gbp_r, "demo")
        repo.upsert_fx_rate(dt_str, "CHF", "USD", chf_r, "demo")
        repo.upsert_fx_rate(dt_str, "JPY", "USD", round(1.0 / jpy_inv, 8), "demo")
    repo.upsert_fx_rate(as_of_str, "EUR", "USD", DEMO_FX_USD_PER_EUR, "demo")
    repo.upsert_fx_rate(as_of_str, "GBP", "USD", DEMO_FX_USD_PER_GBP, "demo")
    repo.upsert_fx_rate(as_of_str, "CHF", "USD", DEMO_FX_USD_PER_CHF, "demo")
    repo.upsert_fx_rate(as_of_str, "JPY", "USD", DEMO_FX_USD_PER_JPY, "demo")

    # 2. Fictional Institutions across US, ES, GLOBAL
    consent_exp = (today + timedelta(days=145)).isoformat() + "T00:00:00Z"
    institutions = [
        {
            "id": "demo_ibkr",
            "name": "Demo Global Broker (IBKR Flex/MCP)",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "require_vpn_match": True,
            "last_synced_at": now_iso,
            "last_sync_status": "ok",
            "portal_url": "https://portal.interactivebrokers.example",
        },
        {
            "id": "demo_schwab",
            "name": "Demo US Brokerage (Schwab API/MCP)",
            "connector_type": "schwab_api",
            "country_group": "US",
            "require_vpn_match": True,
            "last_synced_at": now_iso,
            "last_sync_status": "ok",
            "portal_url": "https://client.schwab.example",
        },
        {
            "id": "demo_robinhood",
            "name": "Demo Retail Broker (Robinhood MCP)",
            "connector_type": "robinhood_mcp",
            "country_group": "US",
            "require_vpn_match": True,
            "last_synced_at": now_iso,
            "last_sync_status": "ok",
            "portal_url": "https://robinhood.example",
        },
        {
            "id": "demo_us_bank",
            "name": "Demo US Bank & Credit Card (SimpleFIN)",
            "connector_type": "simplefin",
            "country_group": "US",
            "require_vpn_match": True,
            "last_synced_at": now_iso,
            "last_sync_status": "ok",
        },
        {
            "id": "demo_eu_bank",
            "name": "Demo Euro Bank & Pension (Enable Banking PSD2)",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "require_vpn_match": True,
            "last_synced_at": now_iso,
            "last_sync_status": "ok",
            "consent_expires_at": consent_exp,
        },
        {
            "id": "demo_gdrive_docs",
            "name": "Demo Linked Google Drive Statements",
            "connector_type": "gdrive_folder",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "last_synced_at": now_iso,
            "last_sync_status": "ok",
        },
    ]
    for inst in institutions:
        repo.upsert_institution(inst)

    # 3. Fictional Accounts (11 accounts including an intentional dedup_group shadow pair)
    accounts: list[dict[str, Any]] = [
        {"id": "demo_ibkr_taxable", "institution_id": "demo_ibkr", "name": "Demo Taxable Brokerage", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 4200.0, "balance_as_of": as_of_str},
        {"id": "demo_ibkr_roth", "institution_id": "demo_ibkr", "name": "Demo Roth IRA", "account_type": "roth_ira", "tax_bucket": "tax_free", "currency": "USD", "balance_local": 1500.0, "balance_as_of": as_of_str},
        {"id": "demo_schwab_ira", "institution_id": "demo_schwab", "name": "Demo Traditional IRA", "account_type": "traditional_ira", "tax_bucket": "tax_deferred", "currency": "USD", "balance_local": 2100.0, "balance_as_of": as_of_str},
        {"id": "demo_schwab_equity", "institution_id": "demo_schwab", "name": "Demo Equity Comp Account", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 800.0, "balance_as_of": as_of_str},
        {"id": "demo_rh_taxable", "institution_id": "demo_robinhood", "name": "Demo Retail Taxable", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 600.0, "balance_as_of": as_of_str},
        {"id": "demo_eu_pension", "institution_id": "demo_eu_bank", "name": "Demo EU Pension Fund", "account_type": "eu_pension", "tax_bucket": "eu_pension", "currency": "EUR", "balance_local": 0.0, "balance_as_of": as_of_str},
        {"id": "demo_us_checking", "institution_id": "demo_us_bank", "name": "Demo US Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "USD", "balance_local": 28500.0, "balance_as_of": as_of_str},
        {"id": "demo_us_card", "institution_id": "demo_us_bank", "name": "Demo US Travel Card", "account_type": "credit_card", "tax_bucket": "debt", "currency": "USD", "balance_local": -2400.0, "balance_as_of": as_of_str},
        {"id": "demo_eu_checking", "institution_id": "demo_eu_bank", "name": "Demo Euro Checking", "account_type": "checking", "tax_bucket": "cash", "currency": "EUR", "balance_local": 24000.0, "balance_as_of": as_of_str},
        {"id": "demo_note_primary", "institution_id": "demo_us_bank", "name": "Demo Fixed Yield Note (Primary)", "account_type": "private_note", "tax_bucket": "cash", "currency": "USD", "balance_local": 30000.0, "balance_as_of": as_of_str, "dedup_group": "demo_fixed_note", "is_dedup_primary": True},
        {"id": "demo_note_shadow", "institution_id": "demo_gdrive_docs", "name": "Demo Fixed Yield Note (Sheet Copy)", "account_type": "private_note", "tax_bucket": "cash", "currency": "USD", "balance_local": 30000.0, "balance_as_of": as_of_str, "dedup_group": "demo_fixed_note", "is_dedup_primary": False},
    ]
    for acc in accounts:
        repo.upsert_account(acc)

    # 4. Holdings (14 holdings across 6 target categories + 1 concentrated demo stock)
    holdings = [
        ("demo_ibkr_taxable", "VOO", "Vanguard S&P 500 ETF", "S&P 500", "USD", 420, 410.0, 560.0, 3.0, 1.3, "US", "Broad"),
        ("demo_ibkr_taxable", "VEA", "Vanguard FTSE Developed Markets", "International Equity", "USD", 1800, 49.0, 54.0, 5.0, 3.1, "INTL", "Broad"),
        ("demo_ibkr_taxable", "VGK", "Vanguard FTSE Europe ETF", "European Equity", "USD", 1250, 62.0, 74.0, 9.0, 3.3, "EU", "Broad"),
        ("demo_ibkr_taxable", "VNQ", "Vanguard Real Estate ETF", "REIT", "USD", 620, 96.0, 88.0, 12.0, 4.1, "US", "Real Estate"),
        ("demo_ibkr_taxable", "BND", "Vanguard Total Bond Market ETF", "US Fixed Income", "USD", 1100, 76.5, 72.0, 3.0, 4.3, "US", "Fixed Income"),
        ("demo_ibkr_roth", "VOO", "Vanguard S&P 500 ETF", "S&P 500", "USD", 140, 350.0, 560.0, 3.0, 1.3, "US", "Broad"),
        ("demo_ibkr_roth", "SCHG", "Schwab US Large-Cap Growth ETF", "Growth", "USD", 2400, 19.5, 29.0, 4.0, 0.5, "US", "Technology"),
        ("demo_schwab_ira", "BND", "Vanguard Total Bond Market ETF", "US Fixed Income", "USD", 1250, 73.0, 72.0, 3.0, 4.3, "US", "Fixed Income"),
        ("demo_schwab_ira", "VEA", "Vanguard FTSE Developed Markets", "International Equity", "USD", 1200, 46.0, 54.0, 5.0, 3.1, "INTL", "Broad"),
        ("demo_schwab_ira", "VNQ", "Vanguard Real Estate ETF", "REIT", "USD", 420, 84.0, 88.0, 12.0, 4.1, "US", "Real Estate"),
        ("demo_schwab_equity", "ACME", "Acme Tech Corp (Demo Stock)", "Growth", "USD", 550, 145.0, 215.0, 0.0, 0.4, "US", "Technology"),
        ("demo_rh_taxable", "QQQ", "Invesco QQQ Trust", "Growth", "USD", 95, 390.0, 520.0, 20.0, 0.6, "US", "Technology"),
        ("demo_eu_pension", "IEUR", "Demo Euro Equity Index Fund", "European Equity", "EUR", 980, 51.0, 64.0, 15.0, 2.5, "EU", "Broad"),
        ("demo_eu_pension", "AGGH", "Demo Global Aggregate Bond Fund (EUR-Hedged)", "US Fixed Income", "EUR", 450, 48.0, 49.0, 10.0, 3.2, "EU", "Fixed Income"),
    ]
    holdings_local_by_acct: dict[str, float] = {}
    for acc_id, ticker, name, cat, ccy, qty, cost, price, mer, dy, geo, sec in holdings:
        mv_local = qty * price
        mv_usd = mv_local if ccy == "USD" else mv_local * DEMO_FX_USD_PER_EUR
        mv_eur = mv_usd / DEMO_FX_USD_PER_EUR
        holdings_local_by_acct[acc_id] = holdings_local_by_acct.get(acc_id, 0.0) + mv_local
        repo.upsert_holding(
            {
                "account_id": acc_id,
                "as_of_date": as_of_str,
                "ticker": ticker,
                "normalized_ticker": ticker,
                "name": name,
                "asset_category": cat,
                "source_category": cat,
                "currency": ccy,
                "quantity": qty,
                "cost_basis_local": qty * cost,
                "market_price_local": price,
                "market_value_local": mv_local,
                "market_value_usd": round(mv_usd, 2),
                "market_value_eur": round(mv_eur, 2),
                "expense_ratio_bps": mer,
                "dividend_yield_pct": dy,
                "geography": geo,
                "sector": sec,
                "source": "demo",
            }
        )

    # 5. Tax Lots (9 open lots covering 100% of taxable holdings, incl. unrealized losses on VNQ & BND + short-term ACME,
    #    plus 1 closed YTD long-term lot for realized-gain visibility)
    demo_lots = [
        ("demo_ibkr_taxable", "VOO", (today - timedelta(days=1500)).isoformat(), 220, 88000.0),
        ("demo_ibkr_taxable", "VOO", (today - timedelta(days=800)).isoformat(), 200, 84200.0),
        ("demo_ibkr_taxable", "VEA", (today - timedelta(days=1050)).isoformat(), 1800, 88200.0),
        ("demo_ibkr_taxable", "VGK", (today - timedelta(days=980)).isoformat(), 1250, 77500.0),
        ("demo_ibkr_taxable", "VNQ", (today - timedelta(days=900)).isoformat(), 620, 59520.0),   # Unrealized loss (-$4,960)
        ("demo_ibkr_taxable", "BND", (today - timedelta(days=1100)).isoformat(), 1100, 84150.0),  # Unrealized loss (-$4,950)
        ("demo_schwab_equity", "ACME", (today - timedelta(days=1200)).isoformat(), 300, 39000.0),
        ("demo_schwab_equity", "ACME", (today - timedelta(days=100)).isoformat(), 250, 40750.0),  # Short-term lot
        ("demo_rh_taxable", "QQQ", (today - timedelta(days=740)).isoformat(), 95, 37050.0),
    ]
    for acc_id, ticker, acq, qty, basis in demo_lots:
        repo.insert_tax_lot(
            {
                "account_id": acc_id,
                "normalized_ticker": ticker,
                "acquired_date": acq,
                "quantity": qty,
                "cost_basis_local": basis,
                "currency": "USD",
                "fx_rate_at_acquisition": 1.0,
                "cost_basis_usd": basis,
                "source": "demo",
            }
        )

    jan_1 = date(today.year, 1, 1)
    ytd_event_date = (jan_1 + timedelta(days=min(40, (today - jan_1).days))).isoformat()
    repo.insert_tax_lot(
        {
            "account_id": "demo_ibkr_taxable",
            "normalized_ticker": "VOO",
            "acquired_date": (today - timedelta(days=1350)).isoformat(),
            "quantity": 15,
            "cost_basis_local": 5700.0,
            "currency": "USD",
            "fx_rate_at_acquisition": 1.0,
            "cost_basis_usd": 5700.0,
            "is_open": False,
            "disposed_date": ytd_event_date,
            "proceeds_usd": 8150.0,  # +$2,450 YTD long-term realized gain
            "source": "demo",
        }
    )

    # 6. Fictional Real Estate Portals, Properties, Mortgages, Statements & Ledger Entries
    property_portals = [
        {
            "id": "demo_pm_appfolio",
            "name": "Demo Sunbelt Property Manager (AppFolio)",
            "portal_kind": "property_manager",
            "platform": "appfolio",
            "portal_url": "https://demo-pm.appfolio.example/oportal/users/log_in",
            "country_group": "US",
            "require_vpn_match": True,
            "parser_hint": "appfolio_pdf",
            "last_synced_at": now_iso,
            "last_sync_status": "ok",
        },
        {
            "id": "demo_mtg_servicer",
            "name": "Demo Loan Servicer Portal",
            "portal_kind": "mortgage_servicer",
            "platform": "mortgage_servicer",
            "portal_url": "https://loans.demo-servicer.example/login",
            "country_group": "US",
            "require_vpn_match": True,
            "parser_hint": "mortgage_pdf",
            "last_synced_at": now_iso,
            "last_sync_status": "ok",
        },
        {
            "id": "demo_hoa_portal",
            "name": "Demo Sunbelt HOA Portal",
            "portal_kind": "hoa",
            "platform": "hoa_portal",
            "portal_url": "https://hoa.demo-community.example/login",
            "country_group": "US",
            "require_vpn_match": True,
            "parser_hint": "hoa_statement",
            "last_synced_at": now_iso,
            "last_sync_status": "ok",
        },
    ]
    for portal in property_portals:
        repo.upsert_property_portal(portal)

    # Cap origination/acquisition years at <= 2019 so `rebuild_net_worth_history(start_date="2020-01-01")`
    # has full pre-2020 coverage with zero debt sawtooth in 2027+. Derive maturity years from the capped
    # origination years so implied loan terms stay constant (23y / 30y / 16y; horizon ends 2033-11-01 for
    # `demo_mtg_eu1`, 2041-06-01 for `demo_mtg_primary`, and 2049-09-01 for `demo_mtg_us1`).
    primary_orig_yr = min(today.year - 8, 2018)
    us1_orig_yr = min(today.year - 7, 2019)
    eu1_orig_yr = min(today.year - 9, 2017)
    properties: list[dict[str, Any]] = [
        {
            "id": "demo_primary_home",
            "name": "Demo Primary Residence (Coast)",
            "property_role": "primary_residence",
            "country": "ES",
            "currency": "EUR",
            "estimated_value": 420000.0,
            "valuation_as_of": as_of_str,
            "property_manager": "self",
            "hoa_billing_frequency": "monthly",
            "hoa_paid_by": "owner_direct",
            "tax_insurance_paid_by": "owner_direct",
            "monthly_rent_target": 0.0,
            "annual_property_tax": 1200.0,
            "annual_insurance": 650.0,
            "monthly_hoa": 180.0,
            "acquired_date": f"{primary_orig_yr}-06-15",
            "purchase_price_local": 335000.0,
        },
        {
            "id": "demo_us_rental_1",
            "name": "Demo Sunbelt Single-Family Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 285000.0,
            "valuation_as_of": as_of_str,
            "property_manager": "appfolio",
            "pm_portal_id": "demo_pm_appfolio",
            "hoa_portal_id": "demo_hoa_portal",
            "hoa_name": "Demo Sunbelt HOA",
            "hoa_billing_frequency": "monthly",
            "hoa_paid_by": "property_manager",
            "tax_insurance_paid_by": "property_manager",
            "statement_match_aliases": ["Demo Sunbelt Rental", "100 Sunbelt Way"],
            "monthly_rent_target": 2150.0,
            "annual_property_tax": 3200.0,
            "annual_insurance": 1450.0,
            "monthly_hoa": 85.0,
            "acquired_date": f"{us1_orig_yr}-09-01",
            "purchase_price_local": 230000.0,
        },
        {
            "id": "demo_eu_rental_1",
            "name": "Demo City Apartment Rental",
            "property_role": "self_managed_rental",
            "country": "ES",
            "currency": "EUR",
            "estimated_value": 195000.0,
            "valuation_as_of": as_of_str,
            "property_manager": "self",
            "hoa_billing_frequency": "monthly",
            "hoa_paid_by": "owner_direct",
            "tax_insurance_paid_by": "owner_direct",
            "monthly_rent_target": 1150.0,
            "annual_property_tax": 550.0,
            "annual_insurance": 320.0,
            "monthly_hoa": 95.0,
            "acquired_date": f"{eu1_orig_yr}-11-01",
            "purchase_price_local": 152000.0,
        },
    ]
    for prop in properties:
        repo.upsert_property(prop)

    # Note: `demo_us_rental_1` pays tax/insurance/HOA via property manager, so `demo_mtg_us1` has no mortgage escrow.
    mortgages: list[dict[str, Any]] = [
        {
            "id": "demo_mtg_primary",
            "property_id": "demo_primary_home",
            "servicer": "Demo Euro Bank",
            "currency": "EUR",
            "principal_balance": 165000.0,
            "interest_rate_pct": 2.45,
            "monthly_pi": 920.0,
            "monthly_escrow": 0.0,
            "escrow_includes_tax": False,
            "escrow_includes_insurance": False,
            "origination_date": f"{primary_orig_yr}-06-15",
            "original_principal": 235000.0,
            "maturity_date": f"{primary_orig_yr + 23}-06-01",
            "balance_as_of": as_of_str,
        },
        {
            "id": "demo_mtg_us1",
            "property_id": "demo_us_rental_1",
            "servicer": "Demo Loan Servicer",
            "portal_id": "demo_mtg_servicer",
            "loan_suffix": "...4821",
            "currency": "USD",
            "principal_balance": 172000.0,
            "interest_rate_pct": 4.25,
            "monthly_pi": 1080.0,
            "monthly_escrow": 0.0,
            "escrow_balance": None,
            "escrow_includes_tax": False,
            "escrow_includes_insurance": False,
            "origination_date": f"{us1_orig_yr}-09-01",
            "original_principal": 205000.0,
            "maturity_date": f"{us1_orig_yr + 30}-09-01",
            "balance_as_of": as_of_str,
        },
        {
            "id": "demo_mtg_eu1",
            "property_id": "demo_eu_rental_1",
            "servicer": "Demo Euro Bank",
            "currency": "EUR",
            "principal_balance": 42000.0,
            "interest_rate_pct": 2.10,
            "monthly_pi": 540.0,
            "monthly_escrow": 0.0,
            "escrow_includes_tax": False,
            "escrow_includes_insurance": False,
            "origination_date": f"{eu1_orig_yr}-11-01",
            "original_principal": 92000.0,
            "maturity_date": f"{eu1_orig_yr + 16}-11-01",
            "balance_as_of": as_of_str,
        },
    ]
    for mtg in mortgages:
        repo.upsert_mortgage(mtg)

    prev_months = _previous_months(today, count=3)  # [newest, -1m, -2m]
    prev_month = prev_months[0]
    sample_doc_hash = hashlib.sha256(f"demo-appfolio-statement-{prev_month}".encode("utf-8")).hexdigest()
    doc_id = repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "DEMO_DRIVE_FILE_001",
            "source_url": "https://drive.google.com/file/d/DEMO_DRIVE_FILE_001/view",
            "folder_id": "DEMO_FOLDER_RENTALS",
            "filename": f"{prev_month}_Demo_Sunbelt_Owner_Statement.pdf",
            "mime_type": "application/pdf",
            "file_hash_sha256": sample_doc_hash,
            "modified_time": now_iso,
            "parser_used": "appfolio_pdf",
            "status": "parsed",
            "extracted_summary_json": {
                "property_id": "demo_us_rental_1",
                "month": prev_month,
                "gross_rent": 2150.0,
                "net_cashflow": 1383.0,
            },
        }
    )
    # 2 parsed synthetic tax forms (1099-DIV & 1098) so Tax & TLH `ingested_tax_forms` and Connections are populated
    prior_tax_year = today.year - 1
    tax_1099_hash = hashlib.sha256(f"demo-tax-1099-div-{prior_tax_year}".encode("utf-8")).hexdigest()
    repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "DEMO_DRIVE_TAX_1099",
            "source_url": "https://drive.google.com/file/d/DEMO_DRIVE_TAX_1099/view",
            "folder_id": "DEMO_FOLDER_RENTALS",
            "filename": f"{prior_tax_year}_Demo_Global_Broker_1099-DIV.pdf",
            "mime_type": "application/pdf",
            "file_hash_sha256": tax_1099_hash,
            "modified_time": now_iso,
            "parser_used": "tax_doc_pdf",
            "status": "parsed",
            "extracted_summary_json": {
                "record_type": "tax_document_summary",
                "form_type": "1099-DIV",
                "tax_year": prior_tax_year,
                "institution": "Demo Global Broker",
                "totals": {
                    "ordinary_dividends_usd": 4280.0,
                    "qualified_dividends_usd": 3650.0,
                    "foreign_tax_paid_usd": 215.0,
                },
            },
        }
    )
    tax_1098_hash = hashlib.sha256(f"demo-tax-1098-{prior_tax_year}".encode("utf-8")).hexdigest()
    repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "DEMO_DRIVE_TAX_1098",
            "source_url": "https://drive.google.com/file/d/DEMO_DRIVE_TAX_1098/view",
            "folder_id": "DEMO_FOLDER_RENTALS",
            "filename": f"{prior_tax_year}_Demo_Loan_Servicer_1098.pdf",
            "mime_type": "application/pdf",
            "file_hash_sha256": tax_1098_hash,
            "modified_time": now_iso,
            "parser_used": "tax_doc_pdf",
            "status": "parsed",
            "extracted_summary_json": {
                "record_type": "tax_document_summary",
                "form_type": "1098",
                "tax_year": prior_tax_year,
                "institution": "Demo Loan Servicer",
                "totals": {
                    "mortgage_interest_paid_usd": 7420.0,
                    "property_taxes_paid_usd": 3200.0,
                },
            },
        }
    )

    # 3 months of AppFolio owner statements averaging exactly $1,383/mo NOI ($16,596/yr).
    # Owner pays the $1,080/mo mortgage directly from demo_us_checking (single payer), so
    # PM statement debt_service is 0.0 and owner_draw equals monthly NOI.
    monthly_repairs = [120.0, 85.0, 155.0]
    for idx_m, ym in enumerate(prev_months):
        rep = monthly_repairs[idx_m]
        draw = round(2150.0 - 172.0 - rep - 475.0, 2)
        repo.upsert_property_cashflow(
            {
                "property_id": "demo_us_rental_1",
                "month": ym,
                "currency": "USD",
                "gross_rent": 2150.0,
                "management_fee": 172.0,
                "repairs_maintenance": rep,
                "taxes_insurance_hoa": 475.0,
                "debt_service": 0.0,
                "owner_draw": draw,
                "beginning_reserve": 500.0,
                "ending_reserve": 500.0,
                "checksum_verified": True,
                "source": "appfolio_pdf",
                "source_document_id": doc_id if idx_m == 0 else None,
            }
        )
        # Matching bank owner-draw inflow and mortgage outflow tagged to demo_us_rental_1 so
        # Spending's rental-cashflow exclusion and Real Estate's bank_reconciliation both reconcile cleanly.
        repo.upsert_transaction(
            {
                "account_id": "demo_us_checking",
                "external_tx_id": f"demo_rent_draw_{ym}",
                "booking_date": f"{ym}-15",
                "amount_local": draw,
                "currency": "USD",
                "amount_usd": draw,
                "amount_eur": round(draw / DEMO_FX_USD_PER_EUR, 2),
                "merchant": "Demo Sunbelt Property Manager Draw",
                "category": "Rental Income",
                "tx_type": "rent",
                "property_id": "demo_us_rental_1",
                "source": "demo",
            }
        )
        repo.upsert_transaction(
            {
                "account_id": "demo_us_checking",
                "external_tx_id": f"demo_rent_mtg_{ym}",
                "booking_date": f"{ym}-01",
                "amount_local": -1080.0,
                "currency": "USD",
                "amount_usd": -1080.0,
                "amount_eur": round(-1080.0 / DEMO_FX_USD_PER_EUR, 2),
                "merchant": "Demo Loan Servicer Mortgage",
                "category": "Rental Expense",
                "tx_type": "property_expense",
                "property_id": "demo_us_rental_1",
                "source": "demo",
            }
        )

    # 3 months of mortgage_payment ledger entries for demo_us_rental_1 (HOA/tax/ins are paid by PM on the AppFolio statement)
    running_bal = 172000.0
    for ym in prev_months:
        interest_amt = round(running_bal * (0.0425 / 12.0), 2)
        principal_amt = round(1080.0 - interest_amt, 2)
        repo.upsert_property_ledger_entry(
            {
                "property_id": "demo_us_rental_1",
                "mortgage_id": "demo_mtg_us1",
                "entry_date": f"{ym}-01",
                "period_month": ym,
                "entry_type": "mortgage_payment",
                "currency": "USD",
                "amount_total": 1080.0,
                "principal_amount": principal_amt,
                "interest_amount": interest_amt,
                "escrow_amount": 0.0,
                "ending_balance": round(running_bal, 2),
                "payee": "Demo Loan Servicer",
                "description": f"Monthly P&I payment ({ym})",
                "external_ref": f"demo_mtg_us1_{ym}",
                "source": "demo",
            }
        )
        running_bal = round(running_bal + principal_amt, 2)

    # 7. Sample Transactions (6 months USD + EUR spending, recurring bills, uncategorized triage item,
    #    1 pending card authorization, paired internal FX transfer, YTD dividend/interest/tax, and recent IRA BND DRIP)
    for m_offset in range(6):
        tx_date = (today - timedelta(days=30 * m_offset + 5)).isoformat()
        util_date = (today - timedelta(days=30 * m_offset + 8)).isoformat()
        dining_date = (today - timedelta(days=30 * m_offset + 12)).isoformat()
        health_date = (today - timedelta(days=30 * m_offset + 3)).isoformat()
        repo.upsert_transaction({"account_id": "demo_us_checking", "external_tx_id": f"demo_sal_{m_offset}", "booking_date": tx_date, "amount_local": 9500.0, "currency": "USD", "amount_usd": 9500.0, "amount_eur": round(9500.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Demo Employer Payroll", "category": "Salary", "tx_type": "income", "source": "demo"})
        repo.upsert_transaction({"account_id": "demo_eu_checking", "external_tx_id": f"demo_groc_{m_offset}", "booking_date": tx_date, "amount_local": -640.0, "currency": "EUR", "amount_usd": round(-640.0 * DEMO_FX_USD_PER_EUR, 2), "amount_eur": -640.0, "merchant": "Demo Supermarket", "category": "Groceries", "tx_type": "spend", "source": "demo"})
        repo.upsert_transaction({"account_id": "demo_eu_checking", "external_tx_id": f"demo_dine_{m_offset}", "booking_date": dining_date, "amount_local": -340.0, "currency": "EUR", "amount_usd": round(-340.0 * DEMO_FX_USD_PER_EUR, 2), "amount_eur": -340.0, "merchant": "Demo Bistro & Cafe", "category": "Dining", "tx_type": "spend", "source": "demo"})
        repo.upsert_transaction({"account_id": "demo_eu_checking", "external_tx_id": f"demo_util_{m_offset}", "booking_date": util_date, "amount_local": -185.0, "currency": "EUR", "amount_usd": round(-185.0 * DEMO_FX_USD_PER_EUR, 2), "amount_eur": -185.0, "merchant": "Demo City Utilities", "category": "Utilities", "tx_type": "spend", "is_recurring": True, "source": "demo"})
        repo.upsert_transaction({"account_id": "demo_eu_checking", "external_tx_id": f"demo_trans_{m_offset}", "booking_date": dining_date, "amount_local": -150.0, "currency": "EUR", "amount_usd": round(-150.0 * DEMO_FX_USD_PER_EUR, 2), "amount_eur": -150.0, "merchant": "Demo Regional Rail & Fuel", "category": "Transport", "tx_type": "spend", "source": "demo"})
        repo.upsert_transaction({"account_id": "demo_us_card", "external_tx_id": f"demo_cloud_{m_offset}", "booking_date": tx_date, "amount_local": -49.0, "currency": "USD", "amount_usd": -49.0, "amount_eur": round(-49.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Demo Cloud Hosting", "category": "Subscriptions", "tx_type": "spend", "is_recurring": True, "source": "demo"})
        repo.upsert_transaction({"account_id": "demo_us_card", "external_tx_id": f"demo_health_{m_offset}", "booking_date": health_date, "amount_local": -380.0, "currency": "USD", "amount_usd": -380.0, "amount_eur": round(-380.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Demo Health Plan", "category": "Healthcare", "tx_type": "spend", "is_recurring": True, "source": "demo"})
        repo.upsert_transaction({"account_id": "demo_us_card", "external_tx_id": f"demo_shop_{m_offset}", "booking_date": util_date, "amount_local": -310.0, "currency": "USD", "amount_usd": -310.0, "amount_eur": round(-310.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Demo Home & Gear", "category": "Shopping", "tx_type": "spend", "source": "demo"})

    # One-off recent travel, uncategorized triage item, and pending card authorization
    repo.upsert_transaction({"account_id": "demo_us_card", "external_tx_id": "demo_travel_0", "booking_date": (today - timedelta(days=18)).isoformat(), "amount_local": -480.0, "currency": "USD", "amount_usd": -480.0, "amount_eur": round(-480.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Demo Regional Airways", "category": "Travel", "tx_type": "spend", "source": "demo"})
    repo.upsert_transaction({"account_id": "demo_eu_checking", "external_tx_id": "demo_uncat_0", "booking_date": (today - timedelta(days=7)).isoformat(), "amount_local": -45.0, "currency": "EUR", "amount_usd": round(-45.0 * DEMO_FX_USD_PER_EUR, 2), "amount_eur": -45.0, "merchant": "Demo Neighborhood Co-op", "description": "COMPRA TARJ. DEMO NEIGHBORHOOD CO-OP", "category": "Uncategorized", "tx_type": "spend", "source": "demo"})
    repo.upsert_transaction({"account_id": "demo_us_card", "external_tx_id": "demo_pending_0", "booking_date": (today - timedelta(days=1)).isoformat(), "amount_local": -62.5, "currency": "USD", "amount_usd": -62.5, "amount_eur": round(-62.5 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Demo Coffee Roasters", "category": "Dining", "tx_type": "pending", "source": "demo"})

    # YTD investment dividend, bank interest, and foreign withholding tax
    repo.upsert_transaction({"account_id": "demo_ibkr_taxable", "external_tx_id": "demo_ytd_div_0", "booking_date": ytd_event_date, "amount_local": 620.0, "currency": "USD", "amount_usd": 620.0, "amount_eur": round(620.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "VOO Quarterly Dividend", "category": "Dividends", "tx_type": "dividend", "normalized_ticker": "VOO", "source": "demo"})
    repo.upsert_transaction({"account_id": "demo_us_checking", "external_tx_id": "demo_ytd_int_0", "booking_date": ytd_event_date, "amount_local": 95.0, "currency": "USD", "amount_usd": 95.0, "amount_eur": round(95.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Demo US Bank Interest", "category": "Interest", "tx_type": "interest", "source": "demo"})
    repo.upsert_transaction({"account_id": "demo_ibkr_taxable", "external_tx_id": "demo_ytd_tax_0", "booking_date": ytd_event_date, "amount_local": -45.0, "currency": "USD", "amount_usd": -45.0, "amount_eur": round(-45.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Foreign Dividend Tax Withheld", "category": "Taxes", "tx_type": "tax", "normalized_ticker": "VGK", "source": "demo"})

    # Recent IRA BND DRIP (triggers cross-account wash-sale warning on taxable BND loss lot)
    repo.upsert_transaction(
        {
            "account_id": "demo_schwab_ira",
            "external_tx_id": "demo_ira_bnd_drip",
            "booking_date": (today - timedelta(days=10)).isoformat(),
            "amount_local": -145.0,
            "currency": "USD",
            "amount_usd": -145.0,
            "amount_eur": round(-145.0 / DEMO_FX_USD_PER_EUR, 2),
            "merchant": "BND Dividend Reinvestment",
            "description": "DRIP BUY BND",
            "category": "Investment",
            "tx_type": "buy",
            "normalized_ticker": "BND",
            "quantity": 2.0,
            "source": "demo",
        }
    )

    fx_out_date = (today - timedelta(days=15)).isoformat()
    fx_in_date = (today - timedelta(days=14)).isoformat()
    repo.upsert_transaction({"account_id": "demo_us_checking", "external_tx_id": "demo_fx_out", "booking_date": fx_out_date, "amount_local": -2280.0, "currency": "USD", "amount_usd": -2280.0, "amount_eur": -2000.0, "merchant": "FX Wire Out", "category": "Transfer", "tx_type": "fx_conversion", "is_internal_transfer": True, "source": "demo"})
    repo.upsert_transaction({"account_id": "demo_eu_checking", "external_tx_id": "demo_fx_in", "booking_date": fx_in_date, "amount_local": 2000.0, "currency": "EUR", "amount_usd": 2280.0, "amount_eur": 2000.0, "merchant": "FX Wire In", "category": "Transfer", "tx_type": "fx_conversion", "is_internal_transfer": True, "source": "demo"})
    with repo.connect() as conn:
        fx_rows = conn.execute(
            "SELECT id, external_tx_id FROM transactions WHERE external_tx_id IN ('demo_fx_out', 'demo_fx_in')"
        ).fetchall()
        fx_ids = {str(r["external_tx_id"]): int(r["id"]) for r in fx_rows}
        if "demo_fx_out" in fx_ids and "demo_fx_in" in fx_ids:
            conn.execute("UPDATE transactions SET transfer_pair_tx_id = ? WHERE id = ?", (fx_ids["demo_fx_in"], fx_ids["demo_fx_out"]))
            conn.execute("UPDATE transactions SET transfer_pair_tx_id = ? WHERE id = ?", (fx_ids["demo_fx_out"], fx_ids["demo_fx_in"]))

    # Sample category rules (keeping Demo Supermarket without a rule so UI rule-creation workflows work cleanly)
    repo.upsert_category_rule("Demo Cloud Hosting", "Subscriptions", tx_type="spend", priority=50)
    repo.upsert_category_rule("Demo City Utilities", "Utilities", tx_type="spend", priority=50)

    # 8. Allocation Targets (explicit 6 demo sleeves matching the 14 demo holdings)
    targets = _demo_allocation_targets()
    repo.replace_allocation_targets([t.model_dump() for t in targets])

    # 9. Historical Net Worth Snapshots, Account Balance History & Property Valuations (23 quarterly points)
    # Anchored backwards from exact current seeded balances so Q23 -> today has no artificial cliff,
    # while including a realistic ~14% mid-period market drawdown so Analyst volatility/Sharpe/Sortino/MDD are meaningful.
    # Mortgage balances use `reconstruct_mortgage_balance_history` (the exact same reverse-amortization engine
    # used by `rebuild_net_worth_history`) so seeded quarters and reconstructed months agree with zero sawtooth.
    eq_factors = [
        0.540, 0.578, 0.612, 0.654, 0.690, 0.642, 0.596, 0.625,
        0.668, 0.702, 0.684, 0.736, 0.778, 0.805, 0.842, 0.818,
        0.858, 0.892, 0.918, 0.902, 0.935, 0.958, 0.976,
    ]
    n_q = len(fx_series)  # 23
    primary_accounts = [a for a in accounts if a.get("is_dedup_primary", True)]
    broker_acct_types = {"taxable", "brokerage"}
    retirement_acct_types = {"roth_ira", "traditional_ira", "401k", "eu_pension", "hsa"}
    mtg_by_prop = {str(m["property_id"]): m for m in mortgages}
    q_months = [dt_str[:7] for dt_str, _ in fx_series]
    all_ledger_entries = repo.list_property_ledger_entries()
    mtg_hist_by_prop: dict[str, dict[str, float]] = {}
    for prop in properties:
        pid = str(prop["id"])
        mtg_row = mtg_by_prop.get(pid)
        if mtg_row is None:
            continue
        mid = str(mtg_row["id"])
        m_les = [
            e
            for e in all_ledger_entries
            if str(e.get("property_id") or "") == pid
            and (str(e.get("mortgage_id") or "") == mid or not str(e.get("mortgage_id") or ""))
        ]
        acq_raw = str(prop.get("acquired_date") or "").strip()[:7] or None
        m_hist, _, _ = reconstruct_mortgage_balance_history(
            mtg_row,
            m_les,
            months=q_months,
            property_start_month=acq_raw,
            is_sole_mortgage=True,
        )
        mtg_hist_by_prop[pid] = m_hist

    # Seed quarterly checkpoints from 2019-12-31 up to (strictly before) Q0 for FX, account_balance_history,
    # and property_valuations so every consecutive gap is <= ~92 days (< MAX_INTERPOLATION_GAP_DAYS = 400)
    # and `rebuild_net_worth_history(start_date="2020-01-01")` has 100% account + property coverage from
    # its very first month (2020-01-31) regardless of what year `today` is.
    pre_q_dates: list[str] = []
    if q_dates[0] > "2019-12-31":
        q0_dt = date.fromisoformat(q_dates[0])
        yr_cursor = 2019
        while yr_cursor <= q0_dt.year:
            for mo, day in ((3, 31), (6, 30), (9, 30), (12, 31)):
                cand = date(yr_cursor, mo, day)
                if cand >= date(2019, 12, 31) and cand < q0_dt:
                    pre_q_dates.append(cand.isoformat())
            yr_cursor += 1
    if pre_q_dates:
        n_pre = len(pre_q_dates)
        for p_idx, pre_dt in enumerate(pre_q_dates):
            # Smoothly ramp from pre-2020 baseline up to Q0's starting factors (eq=0.54, cash=0.70, re=0.81, fx=1.17)
            frac = p_idx / float(n_pre)
            pre_fx = round(1.12 + (fx_pattern[0] - 1.12) * frac, 4)
            pre_gbp = round(1.27 + (gbp_pattern[0] - 1.27) * frac, 4)
            pre_chf = round(1.04 + (chf_pattern[0] - 1.04) * frac, 4)
            pre_jpy_inv = 109.0 + (jpy_per_usd_pattern[0] - 109.0) * frac
            pre_eq_f = 0.46 + (eq_factors[0] - 0.46) * frac
            pre_cash_f = 0.64 + (0.70 - 0.64) * frac
            pre_re_f = 0.77 + (0.81 - 0.77) * frac
            repo.upsert_fx_rate(pre_dt, "EUR", "USD", pre_fx, "demo")
            repo.upsert_fx_rate(pre_dt, "GBP", "USD", pre_gbp, "demo")
            repo.upsert_fx_rate(pre_dt, "CHF", "USD", pre_chf, "demo")
            repo.upsert_fx_rate(pre_dt, "JPY", "USD", round(1.0 / pre_jpy_inv, 8), "demo")
            for acc in primary_accounts:
                acc_id = str(acc["id"])
                acc_type = str(acc["account_type"])
                ccy = str(acc["currency"])
                cur_cash = float(acc["balance_local"])
                cur_hold = holdings_local_by_acct.get(acc_id, 0.0)
                if acc_type in broker_acct_types or acc_type in retirement_acct_types:
                    h_local = round(cur_hold * pre_eq_f, 2)
                    c_local = round(cur_cash * pre_cash_f, 2)
                elif acc_type == "credit_card":
                    h_local = 0.0
                    c_local = round(cur_cash * 0.90, 2)
                else:
                    h_local = 0.0
                    c_local = round(cur_cash * pre_cash_f, 2)
                repo.upsert_account_balance_history(
                    {
                        "account_id": acc_id,
                        "as_of_date": pre_dt,
                        "currency": ccy,
                        "cash_balance_local": c_local,
                        "holdings_value_local": h_local,
                        "total_value_local": round(c_local + h_local, 2),
                        "source": "demo",
                    }
                )
            for prop in properties:
                repo.upsert_property_valuation(
                    {
                        "property_id": str(prop["id"]),
                        "as_of_date": pre_dt,
                        "value_local": round(float(prop["estimated_value"]) * pre_re_f, 2),
                        "currency": str(prop["currency"]),
                        "source": "demo",
                    }
                )

    for idx, (dt_str, fx_rate) in enumerate(fx_series):
        t = idx / float(n_q)  # 0.0 .. ~0.957 (1.0 = today)
        eq_f = eq_factors[idx]
        cash_f = 0.70 + 0.285 * t
        re_val_f = 0.81 + 0.18 * t

        brokers_usd = 0.0
        retirement_usd = 0.0
        cash_usd = 0.0
        card_debt_usd = 0.0

        for acc in primary_accounts:
            acc_id = str(acc["id"])
            acc_type = str(acc["account_type"])
            ccy = str(acc["currency"])
            cur_cash = float(acc["balance_local"])
            cur_hold = holdings_local_by_acct.get(acc_id, 0.0)
            to_usd = 1.0 if ccy == "USD" else fx_rate

            if acc_type in broker_acct_types:
                h_local = round(cur_hold * eq_f, 2)
                c_local = round(cur_cash * cash_f, 2)
                brokers_usd += (h_local + c_local) * to_usd
            elif acc_type in retirement_acct_types:
                h_local = round(cur_hold * eq_f, 2)
                c_local = round(cur_cash * cash_f, 2)
                retirement_usd += (h_local + c_local) * to_usd
            elif acc_type == "credit_card":
                h_local = 0.0
                c_local = round(cur_cash * (0.90 + 0.10 * ((idx % 3) / 2.0)), 2)
                cash_usd += c_local * to_usd
                card_debt_usd += abs(c_local) * to_usd
            else:
                h_local = 0.0
                c_local = round(cur_cash * cash_f, 2)
                cash_usd += c_local * to_usd

            repo.upsert_account_balance_history(
                {
                    "account_id": acc_id,
                    "as_of_date": dt_str,
                    "currency": ccy,
                    "cash_balance_local": c_local,
                    "holdings_value_local": h_local,
                    "total_value_local": round(c_local + h_local, 2),
                    "source": "demo",
                }
            )

        primary_net_usd = 0.0
        rental_net_usd = 0.0
        mtg_debt_usd = 0.0
        ym = dt_str[:7]
        for prop in properties:
            pid = str(prop["id"])
            p_ccy = str(prop["currency"])
            p_to_usd = 1.0 if p_ccy == "USD" else fx_rate
            val_local = round(float(prop["estimated_value"]) * re_val_f, 2)
            repo.upsert_property_valuation(
                {
                    "property_id": pid,
                    "as_of_date": dt_str,
                    "value_local": val_local,
                    "currency": p_ccy,
                    "source": "demo",
                }
            )
            mtg_row = mtg_by_prop.get(pid)
            if mtg_row is not None:
                bal_local = round(
                    float(mtg_hist_by_prop.get(pid, {}).get(ym, mtg_row["principal_balance"])),
                    2,
                )
            else:
                bal_local = 0.0
            mtg_debt_usd += bal_local * p_to_usd
            net_usd = (val_local - bal_local) * p_to_usd
            if prop["property_role"] == "primary_residence":
                primary_net_usd += net_usd
            else:
                rental_net_usd += net_usd

        brokers_usd = round(brokers_usd, 2)
        retirement_usd = round(retirement_usd, 2)
        cash_usd = round(cash_usd, 2)
        primary_net_usd = round(primary_net_usd, 2)
        rental_net_usd = round(rental_net_usd, 2)
        debt_usd = round(card_debt_usd + mtg_debt_usd, 2)
        total_usd = round(brokers_usd + retirement_usd + cash_usd + primary_net_usd + rental_net_usd, 2)
        total_eur = round(total_usd / fx_rate, 2)
        repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_str,
                "fx_usd_per_eur": fx_rate,
                "brokers_usd": brokers_usd,
                "retirement_usd": retirement_usd,
                "cash_usd": cash_usd,
                "primary_residence_net_usd": primary_net_usd,
                "rental_real_estate_net_usd": rental_net_usd,
                "total_debt_usd": debt_usd,
                "total_usd": total_usd,
                "total_eur": total_eur,
                "source": "demo",
            }
        )

    # 10. Monthly Benchmark Series (73 months / 6 years covering all 23 quarterly snapshots through current month)
    # Uses a shared macro market factor + per-benchmark idiosyncratic component so equity indices correlate
    # realistically (~0.80-0.93) while bonds (AGG) maintain low/diversifying correlation, and aligns with the
    # portfolio's mid-period drawdown.
    bench_prices = {"^GSPC": 3300.0, "^NDX": 10200.0, "VT": 76.0, "VGK": 51.0, "AGG": 95.0}
    bench_monthly_drift = {"^GSPC": 0.0018, "^NDX": 0.0032, "VT": 0.0012, "VGK": 0.0008, "AGG": 0.0018}
    bench_beta_macro = {"^GSPC": 1.00, "^NDX": 1.32, "VT": 0.88, "VGK": 0.82, "AGG": -0.10}
    bench_idio_scale = {"^GSPC": 0.006, "^NDX": 0.016, "VT": 0.009, "VGK": 0.015, "AGG": 0.012}
    # 73-month macro shock series (includes a mid-period bear drawdown around months 15..23 and smaller dips)
    macro_base = [
        0.022, 0.018, 0.015, 0.024, 0.012, -0.008, 0.026, 0.019, 0.011, 0.020, 0.014, 0.018,
        0.016, 0.010, 0.008, -0.032, -0.026, -0.035, -0.028, -0.022, -0.018, 0.012, 0.020, 0.015,
        0.024, 0.018, 0.022, 0.014, 0.019, -0.012, -0.018, 0.006, 0.026, 0.022, 0.019, 0.025,
        0.018, 0.014, 0.021, 0.011, 0.016, 0.008, 0.019, 0.015, 0.012, -0.015, -0.012, 0.008,
        0.022, 0.018, 0.014, 0.019, 0.012, 0.016, 0.011, 0.014, 0.009, -0.014, -0.008, 0.012,
        0.018, 0.015, 0.011, 0.016, 0.010, 0.014, 0.012, 0.009, 0.015, 0.011, 0.013, 0.010,
        0.012,
    ]
    idio_patterns = {
        "^GSPC": [0.3, -0.2, 0.4, -0.3, 0.2, -0.1, 0.5, -0.4, 0.1, -0.2, 0.3, -0.3],
        "^NDX": [0.8, 0.5, -0.7, 0.6, -0.9, 0.4, -0.5, 0.9, -0.6, 0.7, -0.4, 0.3],
        "VT": [-0.3, 0.4, 0.2, -0.5, 0.3, 0.6, -0.4, 0.2, 0.5, -0.3, -0.2, 0.4],
        "VGK": [-0.6, 0.8, 0.5, -0.7, 0.9, 0.3, -0.8, -0.4, 0.7, -0.5, 0.6, -0.2],
        "AGG": [0.5, -0.6, 0.4, 0.7, -0.5, -0.8, 0.6, 0.3, -0.7, 0.8, -0.4, 0.2],
    }
    start_year = today.year - 6
    start_month = today.month
    for m in range(73):
        yr = start_year + (start_month - 1 + m) // 12
        mo = (start_month - 1 + m) % 12 + 1
        d_str = as_of_str if m == 72 else f"{yr:04d}-{mo:02d}-01"
        macro_ret = macro_base[m]
        for sym in bench_prices:
            idio = idio_patterns[sym][m % 12] * bench_idio_scale[sym]
            monthly_ret = bench_monthly_drift[sym] + bench_beta_macro[sym] * macro_ret + idio
            bench_prices[sym] = round(bench_prices[sym] * (1.0 + monthly_ret), 2)
            repo.upsert_benchmark_price(sym, d_str, bench_prices[sym], "USD", "demo")

    # 10b. Synthetic 37-Month Security Prices for Demo Holdings (anchored backwards from exact current prices)
    # Powers Current-Mix Holdings Risk & per-holding trailing Beta/Volatility/R² without altering current valuations.
    demo_sec_specs: dict[str, tuple[float, str, float, float, float, list[float]]] = {
        "VOO": (560.0, "USD", 0.0018, 1.00, 0.005, [0.2, -0.1, 0.3, -0.2, 0.2, -0.1, 0.4, -0.3, 0.1, -0.2, 0.2, -0.2]),
        "VEA": (54.0, "USD", 0.0010, 0.86, 0.011, [-0.4, 0.5, 0.2, -0.5, 0.4, 0.6, -0.3, 0.2, 0.4, -0.4, -0.2, 0.3]),
        "VGK": (74.0, "USD", 0.0009, 0.84, 0.014, [-0.6, 0.8, 0.4, -0.7, 0.8, 0.3, -0.7, -0.3, 0.6, -0.5, 0.5, -0.2]),
        "VNQ": (88.0, "USD", 0.0005, 0.72, 0.020, [0.7, -0.8, 0.5, 0.3, -0.9, 0.6, -0.4, 0.8, -0.7, 0.4, -0.5, 0.6]),
        "BND": (72.0, "USD", 0.0016, -0.08, 0.011, [0.4, -0.5, 0.3, 0.6, -0.4, -0.7, 0.5, 0.3, -0.6, 0.7, -0.3, 0.2]),
        "SCHG": (29.0, "USD", 0.0028, 1.24, 0.014, [0.7, 0.4, -0.6, 0.5, -0.7, 0.3, -0.4, 0.8, -0.5, 0.6, -0.3, 0.2]),
        "ACME": (215.0, "USD", 0.0035, 1.52, 0.032, [0.9, -0.6, 0.8, -0.9, 0.7, 0.5, -0.8, 0.9, -0.7, 0.6, -0.5, 0.4]),
        "QQQ": (520.0, "USD", 0.0031, 1.30, 0.015, [0.8, 0.5, -0.7, 0.6, -0.8, 0.4, -0.5, 0.9, -0.6, 0.7, -0.4, 0.3]),
        "IEUR": (64.0, "EUR", 0.0010, 0.82, 0.013, [-0.5, 0.7, 0.4, -0.6, 0.7, 0.2, -0.6, -0.4, 0.5, -0.4, 0.5, -0.1]),
        "AGGH": (49.0, "EUR", 0.0014, -0.05, 0.009, [0.3, -0.4, 0.2, 0.5, -0.3, -0.6, 0.4, 0.2, -0.5, 0.6, -0.2, 0.1]),
    }
    sec_dates: list[str] = []
    for m in range(36, 73):
        yr = start_year + (start_month - 1 + m) // 12
        mo = (start_month - 1 + m) % 12 + 1
        sec_dates.append(as_of_str if m == 72 else f"{yr:04d}-{mo:02d}-01")

    sec_price_rows: list[tuple[str, str, float, float | None, str, str]] = []
    for sym, (end_px, ccy, drift, beta_m, idio_s, pattern) in demo_sec_specs.items():
        path: list[float] = [0.0] * len(sec_dates)
        path[-1] = end_px
        for idx in range(len(sec_dates) - 2, -1, -1):
            m = 36 + idx + 1
            monthly_ret = drift + beta_m * macro_base[m] + pattern[m % 12] * idio_s
            path[idx] = round(path[idx + 1] / (1.0 + monthly_ret), 4)
        for dt_s, px_val in zip(sec_dates, path, strict=True):
            sec_price_rows.append((sym, dt_s, px_val, px_val, ccy, "demo"))
    repo.upsert_security_prices_bulk(sec_price_rows)

    # 11. Sample Sync Run record so Connections operational history is non-empty
    repo.record_sync_run(
        started_at=now_iso,
        finished_at=now_iso,
        scope_type="country",
        scope_value="GLOBAL",
        detected_ip_country="US",
        status="ok",
        summary={
            "institutions_synced": len(institutions),
            "accounts_updated": len(accounts),
            "holdings_updated": len(holdings),
            "source": "demo_seed",
        },
    )

    repo.set_user_version(DEMO_SEED_VERSION)

    return {
        "institutions": len(institutions),
        "accounts": len(accounts),
        "holdings": len(holdings),
        "tax_lots": len(demo_lots) + 1,
        "properties": len(properties),
        "snapshots": len(fx_series),
    }
