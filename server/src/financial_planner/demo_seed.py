"""Deterministic anonymized demo household dataset for open-source users & tests.

Contains strictly fictional institutions, properties, balances, and transactions
with zero real personal financial data. Never mutates the user's live `profile.yaml`
or live `ledger.db`.
"""

from __future__ import annotations

import hashlib
from datetime import date, timedelta

from .db.repository import LedgerRepository, utc_now_iso
from .profile import AllocationTargetConfig, GDriveFolderConfig, UserProfile
from .util.dates import utc_today

DEMO_FX_USD_PER_EUR = 1.14
# Bump whenever the synthetic demo dataset gains new required fixtures (e.g. Phase 2+ 72m benchmarks + AGG,
# v3 explicit `source_category` on demo holdings,
# v4 real-estate portals/ledger fixtures,
# v5 split brokers_usd / retirement_usd on historical snapshots) so `activate_demo_mode(reset=False)` auto-refreshes older
# `demo_ledger.db` files seamlessly.
DEMO_SEED_VERSION = 5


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


def ensure_demo_profile_defaults(profile: UserProfile | None, *, synced_at: str | None = None) -> None:
    """Attach fictional demo Google Drive folder and 6-sleeve target defaults to an in-memory demo profile."""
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


def seed_demo_data(
    repo: LedgerRepository,
    profile: UserProfile | None = None,
    *,
    reference_date: date | None = None,
) -> dict[str, int]:
    """Populate a clean, deterministic demo ledger (USD + EUR household) atomically."""
    now_iso = utc_now_iso()
    with repo.immediate_transaction():
        counts = _seed_demo_data_locked(repo, profile, reference_date=reference_date, now_iso=now_iso)
    # Attach fictional Drive folder defaults strictly after SQLite commits (and only on in-memory demo profile)
    ensure_demo_profile_defaults(profile, synced_at=now_iso)
    return counts


def _seed_demo_data_locked(
    repo: LedgerRepository,
    profile: UserProfile | None = None,
    *,
    reference_date: date | None = None,
    now_iso: str,
) -> dict[str, int]:
    """Inner seeding implementation expected to run under `repo.immediate_transaction()`."""
    repo.clear_all_data()
    today = reference_date or utc_today()
    as_of_str = today.isoformat()

    # 1. FX Rates (23 quarterly historical dates + current date)
    q_dates = _quarter_dates_ending_before(today, count=23)
    fx_pattern = [
        1.17, 1.19, 1.16, 1.13, 1.11, 1.05, 0.98, 1.07,
        1.09, 1.09, 1.06, 1.10, 1.08, 1.07, 1.11, 1.04,
        1.08, 1.16, 1.17, 1.17, 1.15, 1.14, 1.14,
    ]
    fx_series = list(zip(q_dates, fx_pattern, strict=True))
    for dt_str, rate in fx_series:
        repo.upsert_fx_rate(dt_str, "EUR", "USD", rate, "demo")
    repo.upsert_fx_rate(as_of_str, "EUR", "USD", DEMO_FX_USD_PER_EUR, "demo")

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
    accounts = [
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
        ("demo_eu_pension", "AGGH", "Demo Euro Aggregate Bond Fund", "US Fixed Income", "EUR", 450, 48.0, 49.0, 10.0, 3.2, "EU", "Fixed Income"),
    ]
    for acc_id, ticker, name, cat, ccy, qty, cost, price, mer, dy, geo, sec in holdings:
        mv_local = qty * price
        mv_usd = mv_local if ccy == "USD" else mv_local * DEMO_FX_USD_PER_EUR
        mv_eur = mv_usd / DEMO_FX_USD_PER_EUR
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

    # 5. Tax Lots (6 open lots including unrealized losses on VNQ & BND + short-term ACME lot)
    demo_lots = [
        ("demo_ibkr_taxable", "VOO", (today - timedelta(days=1500)).isoformat(), 220, 88000.0),
        ("demo_ibkr_taxable", "VOO", (today - timedelta(days=800)).isoformat(), 200, 84200.0),
        ("demo_ibkr_taxable", "VNQ", (today - timedelta(days=900)).isoformat(), 620, 59520.0),  # Unrealized loss (-$4,960)
        ("demo_ibkr_taxable", "BND", (today - timedelta(days=1100)).isoformat(), 1100, 84150.0), # Unrealized loss (-$4,950)
        ("demo_schwab_equity", "ACME", (today - timedelta(days=1200)).isoformat(), 300, 39000.0),
        ("demo_schwab_equity", "ACME", (today - timedelta(days=100)).isoformat(), 250, 40750.0), # Short-term lot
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

    # 6. Fictional Real Estate Portals, Properties & Mortgages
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

    properties = [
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
        },
    ]
    for prop in properties:
        repo.upsert_property(prop)

    mortgages = [
        {"id": "demo_mtg_primary", "property_id": "demo_primary_home", "servicer": "Demo Euro Bank", "currency": "EUR", "principal_balance": 165000.0, "interest_rate_pct": 2.45, "monthly_pi": 920.0, "monthly_escrow": 0.0, "maturity_date": f"{today.year + 15}-06-01", "balance_as_of": as_of_str},
        {"id": "demo_mtg_us1", "property_id": "demo_us_rental_1", "servicer": "Demo Loan Servicer", "portal_id": "demo_mtg_servicer", "loan_suffix": "...4821", "currency": "USD", "principal_balance": 172000.0, "interest_rate_pct": 4.25, "monthly_pi": 1080.0, "monthly_escrow": 390.0, "escrow_balance": 2850.0, "maturity_date": f"{today.year + 23}-09-01", "balance_as_of": as_of_str},
        {"id": "demo_mtg_eu1", "property_id": "demo_eu_rental_1", "servicer": "Demo Euro Bank", "currency": "EUR", "principal_balance": 42000.0, "interest_rate_pct": 2.10, "monthly_pi": 540.0, "monthly_escrow": 0.0, "maturity_date": f"{today.year + 7}-11-01", "balance_as_of": as_of_str},
    ]
    for mtg in mortgages:
        repo.upsert_mortgage(mtg)

    prev_month = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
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
            "extracted_summary_json": {"property_id": "demo_us_rental_1", "month": prev_month, "gross_rent": 2150.0, "net_cashflow": 510.0},
        }
    )
    repo.upsert_property_cashflow(
        {
            "property_id": "demo_us_rental_1",
            "month": prev_month,
            "currency": "USD",
            "gross_rent": 2150.0,
            "management_fee": 172.0,
            "repairs_maintenance": 120.0,
            "taxes_insurance_hoa": 475.0,
            "debt_service": 1080.0,
            "owner_draw": 303.0,
            "beginning_reserve": 500.0,
            "ending_reserve": 500.0,
            "checksum_verified": True,
            "source": "appfolio_pdf",
            "source_document_id": doc_id,
        }
    )

    # 7. Sample Transactions (90 days USD + EUR + paired internal FX transfer + recent IRA BND DRIP)
    for m_offset in range(3):
        tx_date = (today - timedelta(days=30 * m_offset + 5)).isoformat()
        repo.upsert_transaction({"account_id": "demo_us_checking", "external_tx_id": f"demo_sal_{m_offset}", "booking_date": tx_date, "amount_local": 9500.0, "currency": "USD", "amount_usd": 9500.0, "amount_eur": round(9500.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Demo Employer Payroll", "category": "Salary", "tx_type": "income", "source": "demo"})
        repo.upsert_transaction({"account_id": "demo_eu_checking", "external_tx_id": f"demo_groc_{m_offset}", "booking_date": tx_date, "amount_local": -640.0, "currency": "EUR", "amount_usd": round(-640.0 * DEMO_FX_USD_PER_EUR, 2), "amount_eur": -640.0, "merchant": "Demo Supermarket", "category": "Groceries", "tx_type": "spend", "source": "demo"})
        repo.upsert_transaction({"account_id": "demo_us_card", "external_tx_id": f"demo_cloud_{m_offset}", "booking_date": tx_date, "amount_local": -49.0, "currency": "USD", "amount_usd": -49.0, "amount_eur": round(-49.0 / DEMO_FX_USD_PER_EUR, 2), "merchant": "Demo Cloud Hosting", "category": "Subscriptions", "tx_type": "spend", "is_recurring": True, "source": "demo"})

    repo.upsert_transaction(
        {
            "account_id": "demo_schwab_ira",
            "external_tx_id": "demo_ira_bnd_drip",
            "booking_date": (today - timedelta(days=10)).isoformat(),
            "amount_local": -145.0,
            "currency": "USD",
            "amount_usd": -145.0,
            "merchant": "BND Dividend Reinvestment",
            "description": "DRIP BUY BND",
            "category": "Investment",
            "tx_type": "buy",
            "source": "demo",
        }
    )

    fx_out_date = (today - timedelta(days=15)).isoformat()
    fx_in_date = (today - timedelta(days=14)).isoformat()
    repo.upsert_transaction({"account_id": "demo_us_checking", "external_tx_id": "demo_fx_out", "booking_date": fx_out_date, "amount_local": -2280.0, "currency": "USD", "amount_usd": -2280.0, "merchant": "FX Wire Out", "category": "Transfer", "tx_type": "fx_conversion", "is_internal_transfer": True, "source": "demo"})
    repo.upsert_transaction({"account_id": "demo_eu_checking", "external_tx_id": "demo_fx_in", "booking_date": fx_in_date, "amount_local": 2000.0, "currency": "EUR", "amount_usd": 2280.0, "amount_eur": 2000.0, "merchant": "FX Wire In", "category": "Transfer", "tx_type": "fx_conversion", "is_internal_transfer": True, "source": "demo"})

    # 8. Allocation Targets (explicit 6 demo sleeves matching the 14 demo holdings)
    targets = _demo_allocation_targets()
    repo.replace_allocation_targets([t.model_dump() for t in targets])

    # 9. Historical Net Worth Snapshots (23 quarterly points)
    base_brokers = 252000.0
    base_retirement = 168000.0
    base_cash = 52000.0
    base_primary = 180000.0
    base_rental = 135000.0
    for idx, (dt_str, fx_rate) in enumerate(fx_series):
        growth = 1.0 + 0.042 * idx + (0.03 if idx % 3 == 0 else -0.015)
        brokers = round(base_brokers * growth, 2)
        retirement = round(base_retirement * growth, 2)
        cash = round(base_cash + 1400.0 * idx, 2)
        primary = round(base_primary + 4800.0 * idx, 2)
        rental = round(base_rental + 6500.0 * idx, 2)
        debt = round(430000.0 - 1500.0 * idx, 2)
        total_usd = round(brokers + retirement + cash + primary + rental, 2)
        total_eur = round(total_usd / fx_rate, 2)
        repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt_str,
                "fx_usd_per_eur": fx_rate,
                "brokers_usd": brokers,
                "retirement_usd": retirement,
                "cash_usd": cash,
                "primary_residence_net_usd": primary,
                "rental_real_estate_net_usd": rental,
                "total_debt_usd": debt,
                "total_usd": total_usd,
                "total_eur": total_eur,
                "source": "demo",
            }
        )

    # 10. Monthly Benchmark Series (72 months / 6 years covering all 23 quarterly snapshots)
    # Compound sequentially month-by-month so realistic volatilities (~10-20% ann.) emerge!
    bench_prices = {"^GSPC": 3300.0, "^NDX": 10200.0, "VT": 76.0, "VGK": 51.0, "AGG": 92.0}
    bench_monthly_drift = {"^GSPC": 0.0085, "^NDX": 0.0110, "VT": 0.0072, "VGK": 0.0058, "AGG": 0.0022}
    bench_monthly_vol = {"^GSPC": 0.032, "^NDX": 0.044, "VT": 0.028, "VGK": 0.030, "AGG": 0.011}
    cycle_pattern = [0.7, 0.9, -0.8, 0.4, -1.1, 0.8, 0.6, -0.5, 0.3, -0.9, 1.0, 0.5]
    start_year = today.year - 6
    start_month = today.month
    for m in range(72):
        yr = start_year + (start_month - 1 + m) // 12
        mo = (start_month - 1 + m) % 12 + 1
        d_str = f"{yr:04d}-{mo:02d}-01"
        shock = cycle_pattern[m % len(cycle_pattern)]
        for sym in bench_prices:
            monthly_ret = bench_monthly_drift[sym] + shock * bench_monthly_vol[sym]
            bench_prices[sym] = round(bench_prices[sym] * (1.0 + monthly_ret), 2)
            repo.upsert_benchmark_price(sym, d_str, bench_prices[sym], "USD", "demo")

    repo.set_user_version(DEMO_SEED_VERSION)

    return {
        "institutions": len(institutions),
        "accounts": len(accounts),
        "holdings": len(holdings),
        "tax_lots": len(demo_lots),
        "properties": len(properties),
        "snapshots": len(fx_series),
    }
