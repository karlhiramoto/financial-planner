"""Offline tests for Phase 5: AppFolio/Propertyware PDF parsers, Real Estate, Accumulation, and Drawdown.

All tests run strictly offline using anonymized synthetic fixtures and deterministic seeds.
Covers Golden Vector #5 (`design/06`), Primary Residence exclusion, mortgage amortization &
negative-amortization guard, Working-Years Accumulation, and Seeded Monte Carlo Drawdown
with rental mortgage payoff step-ups, IRS age-73 RMDs, strategies, FX stress, and historical stress.
"""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import pytest

from financial_planner.connectors.statement_parsers import appfolio_pdf, mortgage_tax_pdf
from financial_planner.connectors.statement_parsers.appfolio_pdf import (
    parse_appfolio_owner_pdf,
    parse_appfolio_owner_text,
)
from financial_planner.connectors.statement_parsers.propertyware_pdf import (
    parse_propertyware_owner_pdf,
    parse_propertyware_owner_text,
)
from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import DEMO_FX_USD_PER_EUR, seed_demo_data
from financial_planner.engines.accumulation import simulate_working_years_plan
from financial_planner.engines.drawdown import simulate_retirement_drawdown
from financial_planner.engines.real_estate import (
    compute_amortization_schedule,
    get_real_estate_summary,
)
from financial_planner.profile import UserProfile


def _build_minimal_pdf(lines: list[str]) -> bytes:
    """Create a valid single-page PDF 1.4 document with Helvetica text readable by pdfplumber."""
    stream_lines = ["BT", "/F1 11 Tf", "50 760 Td", "15 TL"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx == 0:
            stream_lines.append(f"({escaped}) Tj")
        else:
            stream_lines.append(f"T* ({escaped}) Tj")
    stream_lines.append("ET")
    stream_bytes = "\n".join(stream_lines).encode("latin-1")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        ),
    ]

    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


# ── Golden Vector #5: AppFolio & Propertyware PDF Parsers ──────────────────


def test_golden_vector_5_appfolio_and_propertyware_checksum_and_pdf_upsert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = LedgerRepository(tmp_path / "re_pdf.db")
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")
    repo.upsert_property(
        {
            "id": "demo_us_rental_1",
            "name": "Demo Sunbelt Single-Family Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 285000.0,
            "property_manager": "appfolio",
        }
    )

    # 1. Golden Vector #5 balanced AppFolio PDF (500 + 2000 - 200 - 150 - 1650 = 500 -> checksum_verified=True)
    appfolio_path = tmp_path / "2026-05_AppFolio_Owner_Statement.pdf"
    appfolio_path.write_bytes(
        _build_minimal_pdf(
            [
                "AppFolio Property Manager - Owner Statement",
                "Statement Period: 2026-05",
                "Property: Demo Sunbelt Single-Family Rental Acct # 99887766",
                "Beginning Reserve: $500.00",
                "Gross Rent: $2,000.00",
                "Management Fee: $200.00",
                "Repairs & Maintenance: $150.00",
                "Owner Draw: $1,650.00",
                "Ending Reserve: $500.00",
            ]
        )
    )
    doc_id = repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "DEMO_APPFOLIO_202605",
            "source_url": "https://drive.google.com/file/d/DEMO_APPFOLIO_202605/view",
            "filename": appfolio_path.name,
            "mime_type": "application/pdf",
            "file_hash_sha256": "1" * 64,
            "status": "parsed",
        }
    )
    with repo.connect() as conn:
        parsed_ok = parse_appfolio_owner_pdf(appfolio_path, repo, document_id=doc_id, conn=conn)
    assert parsed_ok is not None
    assert parsed_ok[0] == "appfolio_pdf"
    summary_ok = parsed_ok[1]
    assert summary_ok["month"] == "2026-05"
    assert summary_ok["property_name"] == "Demo Sunbelt Single-Family Rental"
    assert "99887766" not in str(summary_ok)
    assert summary_ok["gross_rent"] == pytest.approx(2000.0)
    assert summary_ok["management_fee"] == pytest.approx(200.0)
    assert summary_ok["repairs_maintenance"] == pytest.approx(150.0)
    assert summary_ok["owner_draw"] == pytest.approx(1650.0)
    assert summary_ok["checksum_verified"] is True
    assert summary_ok["checksum_discrepancy"] == pytest.approx(0.0)
    assert summary_ok["warnings"] == []
    assert summary_ok["persisted_to_cashflows"] is True
    assert summary_ok["property_id"] == "demo_us_rental_1"

    # 2. Golden Vector #5 mismatch ($10 off -> checksum_verified=False + warning!)
    mismatch_text = """
    AppFolio Owner Statement
    Period: May 2026
    Property: Demo Sunbelt Single-Family Rental
    Beginning Reserve: $500.00
    Gross Rent: $2,000.00
    Management Fee: $200.00
    Repairs & Maintenance: $150.00
    Owner Draw: $1,650.00
    Ending Reserve: $490.00
    """
    parsed_bad = parse_appfolio_owner_text(mismatch_text, filename="2026-05_bad.pdf")
    assert parsed_bad is not None
    assert parsed_bad[1]["checksum_verified"] is False
    assert parsed_bad[1]["checksum_discrepancy"] == pytest.approx(10.0)
    assert any("mismatch" in w.lower() for w in parsed_bad[1]["warnings"])

    # 3. Propertyware Owner Statement Detail real PDF via pdfplumber
    pw_path = tmp_path / "2026-04_Propertyware_Statement.pdf"
    pw_path.write_bytes(
        _build_minimal_pdf(
            [
                "Propertyware Owner Statement Detail",
                "Statement Period: 04/01/2026 - 04/30/2026",
                "Portfolio: Demo Sunbelt Single-Family Rental",
                "Beginning Cash Balance: $500.00",
                "Rental Income: $2,150.00",
                "Property Management Fee: $172.00",
                "Repairs & Maintenance: $120.00",
                "Taxes, Insurance, HOA: $475.00",
                "Debt Service: $1,080.00",
                "Owner Distribution: $303.00",
                "Ending Cash Balance: $500.00",
            ]
        )
    )
    doc_id_pw = repo.record_ingested_document(
        {
            "source_type": "gdrive",
            "external_id": "DEMO_PW_202604",
            "source_url": "https://drive.google.com/file/d/DEMO_PW_202604/view",
            "filename": pw_path.name,
            "mime_type": "application/pdf",
            "file_hash_sha256": "2" * 64,
            "status": "parsed",
        }
    )
    with repo.connect() as conn:
        parsed_pw = parse_propertyware_owner_pdf(pw_path, repo, document_id=doc_id_pw, conn=conn)
    assert parsed_pw is not None
    assert parsed_pw[0] == "propertyware_pdf"
    assert parsed_pw[1]["month"] == "2026-04"
    assert parsed_pw[1]["checksum_verified"] is True
    assert parsed_pw[1]["persisted_to_cashflows"] is True

    # AppFolio skips Propertyware (incl. Portfolio Balance Summary) and never matches 'Current:' as 'Rent' (B1, S1)
    pw_summary_text = "Owner Statement\nPortfolio Balance Summary\nPeriod: 2026-04\nGross Rent: $2,000.00"
    assert parse_appfolio_owner_text(pw_summary_text) is None
    assert parse_propertyware_owner_text(pw_summary_text) is not None
    assert parse_propertyware_owner_text("Random unrelated memo without markers") is None

    current_rent_text = (
        "AppFolio Owner Statement\nPeriod: 2026-05\n"
        "Current: $0.00\nGross Rent: $2,000.00\nOwner Draw: $2,000.00\n"
    )
    parsed_cr = parse_appfolio_owner_text(current_rent_text)
    assert parsed_cr is not None
    assert parsed_cr[1]["gross_rent"] == pytest.approx(2000.0)

    # S2: Primary residence excluded from rental auto-matching + short substring blocked + warning on unmatched property
    repo.upsert_property(
        {
            "id": "prim_home",
            "name": "Coastal Home Residence",
            "property_role": "primary_residence",
            "country": "US",
            "currency": "USD",
            "estimated_value": 500000.0,
        }
    )
    unmatched_pdf = tmp_path / "2026-05_Unmatched.pdf"
    unmatched_pdf.write_bytes(
        _build_minimal_pdf(
            [
                "AppFolio Owner Statement",
                "Statement Period: 2026-05",
                "Property: Coastal Home Residence",
                "Gross Rent: $1,500.00",
                "Owner Draw: $1,500.00",
            ]
        )
    )
    with repo.connect() as conn:
        res_unm = parse_appfolio_owner_pdf(unmatched_pdf, repo, document_id=doc_id, conn=conn)
    assert res_unm is not None
    assert res_unm[1]["property_id"] is None
    assert res_unm[1]["persisted_to_cashflows"] is False
    assert any("unmatched rental property" in w.lower() for w in res_unm[1]["warnings"])

    # 4. Corrupt and oversized PDFs return None cleanly
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.4\ncorrupt\x00bytes")
    with repo.connect() as conn:
        assert parse_appfolio_owner_pdf(corrupt, repo, document_id=doc_id, conn=conn) is None
        monkeypatch.setattr(appfolio_pdf, "MAX_PDF_BYTES", 50)
        assert parse_appfolio_owner_pdf(appfolio_path, repo, document_id=doc_id, conn=conn) is None
        monkeypatch.setattr(mortgage_tax_pdf, "MAX_PDF_BYTES", 50)


# ── Real Estate Amortization & Primary Residence Separation Tests ──────────


def test_mortgage_amortization_exact_zero_apr_and_negative_amort_guard() -> None:
    # Standard 6% APR, $100,000 balance, $1,000/mo P&I -> ~139 months exact
    res = compute_amortization_schedule(100000.0, 6.0, 1000.0, start_date="2026-01-01")
    assert res["amortizing"] is True
    assert res["months_remaining"] == 139
    assert res["projected_payoff_date"] == "2037-08-01"
    assert res["schedule"][0]["interest"] == pytest.approx(500.0)
    assert res["schedule"][0]["principal"] == pytest.approx(500.0)
    assert res["schedule"][-1]["ending_balance"] == pytest.approx(0.0)

    # 0% APR -> exact 10 months for $10,000 at $1,000/mo
    zero = compute_amortization_schedule(10000.0, 0.0, 1000.0, start_date="2026-01-01")
    assert zero["amortizing"] is True
    assert zero["months_remaining"] == 10
    assert zero["total_interest_remaining"] == pytest.approx(0.0)

    # Negative amortization guard: $100,000 at 6% APR has $500/mo interest; $450/mo P&I never amortizes!
    neg = compute_amortization_schedule(100000.0, 6.0, 450.0, start_date="2026-01-01")
    assert neg["amortizing"] is False
    assert neg["projected_payoff_date"] is None
    assert neg["months_remaining"] is None
    assert "negative amortization" in (neg["warning"] or "").lower()


def test_real_estate_summary_excludes_primary_residence_from_rental_noi(tmp_path: Path) -> None:
    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "re_summary.db")
    seed_demo_data(repo, UserProfile(), reference_date=ref_date)

    res = get_real_estate_summary(repo, currency="USD")
    assert res["fx_usd_per_eur"] == pytest.approx(DEMO_FX_USD_PER_EUR)
    assert res["summary"]["primary_residence_count"] == 1
    assert res["summary"]["rental_count"] == 2

    # Primary residence MUST be strictly separated and excluded from rental NOI
    primary = res["primary_residences"][0]
    assert primary["id"] == "demo_primary_home"
    assert primary["excluded_from_rental_noi"] is True
    assert primary["equity_usd"] == pytest.approx((420000.0 - 165000.0) * DEMO_FX_USD_PER_EUR, abs=0.1)
    assert primary["mortgages"][0]["projected_payoff_date"] is not None

    # Rental properties: managed (observed_statements + Drive PDF provenance) vs self-managed (estimated_targets)
    rentals_by_id = {r["id"]: r for r in res["rentals"]}
    us_rental = rentals_by_id["demo_us_rental_1"]
    assert us_rental["cashflow_basis"] == "observed_statements"
    assert us_rental["months_observed"] == 1
    # Demo AppFolio month: rent 2150 - mgmt 172 - repairs 120 - tax/ins/hoa 475 = 1383/mo -> 16596/yr NOI
    assert us_rental["annual_noi_usd"] == pytest.approx(1383.0 * 12.0)
    assert us_rental["annual_debt_service_usd"] == pytest.approx(1080.0 * 12.0)
    assert us_rental["annual_net_cashflow_usd"] == pytest.approx((1383.0 - 1080.0) * 12.0)
    assert us_rental["cap_rate_pct"] == pytest.approx(16596.0 / 285000.0 * 100.0, abs=0.05)
    assert us_rental["dscr"] == pytest.approx(1383.0 / 1080.0, abs=0.02)
    assert us_rental["recent_statements"][0]["checksum_verified"] is True
    assert us_rental["recent_statements"][0]["source_url"] == "https://drive.google.com/file/d/DEMO_DRIVE_FILE_001/view"

    eu_rental = rentals_by_id["demo_eu_rental_1"]
    assert eu_rental["cashflow_basis"] == "estimated_targets"
    # Summary rental NOI equals strictly sum of rental NOIs (never includes primary residence!)
    assert res["summary"]["rental_annual_noi_usd"] == pytest.approx(
        us_rental["annual_noi_usd"] + eu_rental["annual_noi_usd"], abs=0.05
    )

    with pytest.raises(ValueError, match="Unsupported currency"):
        get_real_estate_summary(repo, currency="GBP")


# ── Working-Years Accumulation Tests ───────────────────────────────────────


def test_working_years_accumulation_waterfall_mortgage_vs_invest_and_rsu_diversification(tmp_path: Path) -> None:
    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "accum.db")
    profile = UserProfile()
    seed_demo_data(repo, profile, reference_date=ref_date)

    plan = simulate_working_years_plan(
        repo,
        profile,
        monthly_surplus_usd=4500.0,
        horizon_years=10,
        extra_mortgage_usd=500.0,
        emergency_fund_months=6,
        swr_pct=4.0,
        target_single_stock_pct=10.0,
    )

    # Waterfall allocates exact 100% of monthly surplus
    wf_sum = sum(step["monthly_usd"] for step in plan["waterfall"])
    assert wf_sum == pytest.approx(4500.0)
    wf_by_step = {s["step"]: s for s in plan["waterfall"]}
    assert wf_by_step["extra_mortgage_paydown"]["monthly_usd"] == pytest.approx(500.0)

    # Mortgage vs. invest picks highest-APR mortgage (demo_mtg_us1 at 4.25% APR)
    mvi = plan["mortgage_vs_invest"]
    assert mvi["target_mortgage_id"] == "demo_mtg_us1"
    assert mvi["mortgage_apr_pct"] == pytest.approx(4.25)
    assert mvi["interest_saved_usd"] > 0.0
    assert mvi["months_shaved"] > 0
    assert mvi["projected_invest_value_usd"] > 500.0 * 120

    # Concentrated single stock ACME (~$118k > 10% of portfolio) produces multi-year read-only tranches
    div_tickers = {d["ticker"]: d for d in plan["diversification_schedule"]}
    assert "ACME" in div_tickers
    acme = div_tickers["ACME"]
    assert acme["current_weight_pct"] > 10.0
    assert len(acme["annual_tranches"]) >= 2
    assert sum(t["sell_usd"] for t in acme["annual_tranches"]) == pytest.approx(acme["excess_value_usd"], abs=1.0)
    assert all(t["est_ltcg_tax_usd"] >= 0.0 for t in acme["annual_tranches"])

    # FI & Coast-FI trajectory
    assert len(plan["trajectory"]) == 11  # years 0..10
    assert plan["trajectory"][-1]["projected_portfolio_usd"] > plan["trajectory"][0]["projected_portfolio_usd"]
    assert plan["summary"]["fi_target_usd"] > 0.0
    assert plan["summary"]["coast_fi_target_usd"] < plan["summary"]["fi_target_usd"]

    # Validation guards
    with pytest.raises(ValueError, match="monthly_surplus_usd"):
        simulate_working_years_plan(repo, profile, monthly_surplus_usd=-100.0)
    with pytest.raises(ValueError, match="horizon_years"):
        simulate_working_years_plan(repo, profile, monthly_surplus_usd=1000.0, horizon_years=0)
    with pytest.raises(ValueError, match="extra_mortgage_usd"):
        simulate_working_years_plan(repo, profile, monthly_surplus_usd=1000.0, extra_mortgage_usd=math.nan)


# ── Seeded Monte Carlo Retirement Drawdown Tests ───────────────────────────


def test_retirement_drawdown_reproducibility_mortgage_payoff_stepup_rmd_strategies_and_stress(tmp_path: Path) -> None:
    ref_date = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "drawdown.db")
    profile = UserProfile()
    seed_demo_data(repo, profile, reference_date=ref_date)

    # 1. Seeded reproducibility (seed=42 produces bit-for-bit identical results!)
    sim1 = simulate_retirement_drawdown(
        repo,
        profile,
        retirement_age=50,
        life_expectancy=90,
        annual_spend_usd=45000.0,
        annual_spend_eur=36000.0,
        strategy="guardrails",
        runs=500,
        seed=42,
    )
    sim2 = simulate_retirement_drawdown(
        repo,
        profile,
        retirement_age=50,
        life_expectancy=90,
        annual_spend_usd=45000.0,
        annual_spend_eur=36000.0,
        strategy="guardrails",
        runs=500,
        seed=42,
    )
    assert sim1 == sim2
    assert 0.0 <= sim1["summary"]["success_probability_pct"] <= 100.0
    assert len(sim1["trajectories"]) == 41  # ages 50..90
    assert len(sim1["cashflow_bridge"]) == 41

    # 2. Rental mortgage payoff step-up verified directly in `cashflow_bridge`!
    rental_events = [e for e in sim1["summary"]["mortgage_payoff_events"] if e["property_role"] != "primary_residence"]
    assert len(rental_events) >= 1
    # Check an event occurring strictly inside retirement window (e.g. demo_us_rental_1 pays off ~2049)
    bridge_by_year = {row["year"]: row for row in sim1["cashflow_bridge"]}
    in_ret_rental_events = [e for e in rental_events if (e["payoff_year"] - 1) in bridge_by_year and e["payoff_year"] in bridge_by_year]
    assert len(in_ret_rental_events) >= 1
    ev = in_ret_rental_events[0]
    before_net = bridge_by_year[ev["payoff_year"] - 1]["rental_net_usd"]
    after_net = bridge_by_year[ev["payoff_year"]]["rental_net_usd"]
    assert after_net - before_net == pytest.approx(ev["annual_cashflow_stepup_usd"], abs=1.0)
    assert bridge_by_year[ev["payoff_year"]]["mortgage_payoff_note"] is not None

    # 3. IRS Uniform Lifetime Table RMD activates strictly at age 73
    bridge_by_age = {row["age"]: row for row in sim1["cashflow_bridge"]}
    assert bridge_by_age[72]["rmd_usd"] == 0.0
    assert bridge_by_age[73]["rmd_usd"] > 0.0

    # 4. All 3 withdrawal strategies (`fixed_real`, `guardrails`, `vpw`) work cleanly
    sim_fixed = simulate_retirement_drawdown(
        repo, profile, retirement_age=50, life_expectancy=90,
        annual_spend_usd=45000.0, annual_spend_eur=36000.0, strategy="fixed_real", runs=300, seed=42,
    )
    sim_vpw = simulate_retirement_drawdown(
        repo, profile, retirement_age=50, life_expectancy=90,
        annual_spend_usd=45000.0, annual_spend_eur=36000.0, strategy="vpw", runs=300, seed=42,
    )
    assert sim_fixed["inputs"]["strategy"] == "fixed_real"
    assert sim_vpw["inputs"]["strategy"] == "vpw"
    # VPW dynamically adapts spending to portfolio balance -> never hits 0% survival
    assert sim_vpw["summary"]["success_probability_pct"] >= sim_fixed["summary"]["success_probability_pct"]

    # 5. FX stress test scales EUR spending & EUR pensions accurately
    sim_fx_up = simulate_retirement_drawdown(
        repo, profile, retirement_age=50, life_expectancy=90,
        annual_spend_usd=45000.0, annual_spend_eur=36000.0, strategy="fixed_real", runs=300, seed=42, fx_stress_pct=15.0,
    )
    assert sim_fx_up["summary"]["fx_usd_per_eur_stressed"] == pytest.approx(DEMO_FX_USD_PER_EUR * 1.15, abs=1e-4)
    assert sim_fx_up["inputs"]["total_annual_spend_usd"] > sim_fixed["inputs"]["total_annual_spend_usd"]

    # 6. Historical sequence stress tests include all 4 canonical scenarios
    stress_years = {s["start_year"] for s in sim1["historical_stress"]}
    assert stress_years == {1966, 2000, 2008, 2022}

    # 7. Strict input validation guards
    with pytest.raises(ValueError, match="life_expectancy"):
        simulate_retirement_drawdown(repo, profile, retirement_age=65, life_expectancy=65)
    with pytest.raises(ValueError, match="runs"):
        simulate_retirement_drawdown(repo, profile, retirement_age=55, life_expectancy=90, runs=50)
    with pytest.raises(ValueError, match="fx_stress_pct"):
        simulate_retirement_drawdown(repo, profile, retirement_age=55, life_expectancy=90, fx_stress_pct=75.0)
    with pytest.raises(ValueError, match="Unsupported strategy"):
        simulate_retirement_drawdown(repo, profile, retirement_age=55, life_expectancy=90, strategy="invalid")  # type: ignore[arg-type]

    # S5 regression: omitting annual_spend_eur / life_expectancy uses profile.planning_assumptions defaults
    sim_defaults = simulate_retirement_drawdown(repo, profile, runs=100, seed=42)
    assert sim_defaults["inputs"]["annual_spend_eur"] == pytest.approx(profile.planning_assumptions.annual_spend_eur)
    assert sim_defaults["inputs"]["life_expectancy"] == profile.planning_assumptions.life_expectancy


def test_b4_b5_paid_off_non_amortizing_mortgages_and_matched_horizon_mortgage_vs_invest(tmp_path: Path) -> None:
    """Regressions for B4 (paid-off & non-amortizing mortgages), Nit 7 (role norm), and B5 (matched-horizon MvI)."""
    repo = LedgerRepository(tmp_path / "b4b5.db")
    profile = UserProfile()
    repo.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")

    # Mixed-case primary residence (Nit 7) + rental with paid-off mortgage + rental with non-amortizing mortgage (B4)
    repo.upsert_property({"id": "p_home", "name": "Home", "property_role": " Primary_Residence ", "country": "US", "currency": "USD", "estimated_value": 400000.0})
    repo.upsert_property({"id": "r_paidoff", "name": "PaidOff Rental", "property_role": "managed_rental", "country": "US", "currency": "USD", "estimated_value": 250000.0, "monthly_rent_target": 2000.0})
    repo.upsert_property({"id": "r_negamort", "name": "NegAmort Rental", "property_role": "managed_rental", "country": "US", "currency": "USD", "estimated_value": 250000.0, "monthly_rent_target": 2000.0})

    repo.upsert_mortgage({"id": "m_zero", "property_id": "r_paidoff", "currency": "USD", "principal_balance": 0.0, "interest_rate_pct": 4.5, "monthly_pi": 1200.0, "maturity_date": "2040-01-01"})
    repo.upsert_mortgage({"id": "m_neg", "property_id": "r_negamort", "currency": "USD", "principal_balance": 200000.0, "interest_rate_pct": 6.0, "monthly_pi": 500.0, "maturity_date": "2040-01-01"})

    re_res = get_real_estate_summary(repo, currency="USD")
    assert re_res["summary"]["primary_residence_count"] == 1
    rentals = {r["id"]: r for r in re_res["rentals"]}
    # Paid-off mortgage must NOT charge phantom 12 * $1,200 debt service!
    assert rentals["r_paidoff"]["annual_debt_service_usd"] == pytest.approx(0.0)

    # Drawdown must skip both paid-off (principal=0) and non-amortizing (amortizing=False) mortgages!
    dd = simulate_retirement_drawdown(repo, profile, retirement_age=50, life_expectancy=85, annual_spend_usd=30000.0, annual_spend_eur=0.0, runs=100, seed=42)
    assert dd["summary"]["mortgage_payoff_events"] == []

    # B5 Case 1: Low-APR 20y mortgage (2.5% APR) over short horizon (3y) -> MUST favor investing (net_invest_advantage_usd > 0)!
    repo_low = LedgerRepository(tmp_path / "low_apr.db")
    repo_low.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")
    repo_low.upsert_property({"id": "p1", "name": "Low APR Home", "property_role": "primary_residence", "country": "US", "currency": "USD", "estimated_value": 400000.0})
    repo_low.upsert_mortgage({"id": "m_low", "property_id": "p1", "currency": "USD", "principal_balance": 200000.0, "interest_rate_pct": 2.5, "monthly_pi": 1060.0})
    plan_low = simulate_working_years_plan(repo_low, profile, monthly_surplus_usd=3000.0, horizon_years=3, extra_mortgage_usd=500.0)
    assert plan_low["mortgage_vs_invest"]["net_invest_advantage_usd"] > 0.0

    # B5 Case 2: High-APR short-remaining mortgage (8.5% APR) over long horizon (20y) -> MUST favor paydown (net_invest_advantage_usd < 0)!
    repo_hi = LedgerRepository(tmp_path / "hi_apr.db")
    repo_hi.upsert_fx_rate("2026-06-15", "EUR", "USD", 1.14, "test")
    repo_hi.upsert_property({"id": "p2", "name": "High APR Home", "property_role": "primary_residence", "country": "US", "currency": "USD", "estimated_value": 400000.0})
    repo_hi.upsert_mortgage({"id": "m_hi", "property_id": "p2", "currency": "USD", "principal_balance": 35000.0, "interest_rate_pct": 8.5, "monthly_pi": 1105.0})
    plan_hi = simulate_working_years_plan(repo_hi, profile, monthly_surplus_usd=3000.0, horizon_years=20, extra_mortgage_usd=500.0)
    assert plan_hi["mortgage_vs_invest"]["net_invest_advantage_usd"] < 0.0
