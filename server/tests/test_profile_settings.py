"""Tests for PlanningAssumptions.birth_date, dynamic age derivation, and extended app_save_profile_settings."""

from __future__ import annotations

from datetime import date, datetime, UTC
from pathlib import Path

import pytest
from pydantic import ValidationError

from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.engines.accumulation import simulate_working_years_plan
from financial_planner.engines.drawdown import simulate_retirement_drawdown
from financial_planner.engines.tax_planner import simulate_tax_plan
from financial_planner.main import create_server
from financial_planner.profile import PlanningAssumptions, UserProfile
from financial_planner.secrets import MemorySecretStore


def test_birth_date_validation_and_effective_current_age() -> None:
    """birth_date validates ISO dates, handles leap days and before/after birthday, and rejects invalid inputs."""
    pa = PlanningAssumptions(birth_date="1988-05-14", current_age=42)
    assert pa.birth_date == "1988-05-14"
    assert pa.effective_current_age(as_of=date(2026, 5, 13)) == 37
    assert pa.effective_current_age(as_of=date(2026, 5, 14)) == 38

    # Leap-day birthday
    leap = PlanningAssumptions(birth_date="1988-02-29")
    assert leap.effective_current_age(as_of=date(2026, 2, 28)) == 37
    assert leap.effective_current_age(as_of=date(2026, 3, 1)) == 38

    # Blank normalizes to None and falls back to current_age
    blank = PlanningAssumptions(birth_date="   ", current_age=47)
    assert blank.birth_date is None
    assert blank.effective_current_age() == 47

    # Unquoted YAML date object is accepted; datetime is rejected
    from_date_obj = PlanningAssumptions(birth_date=date(1985, 7, 4))  # type: ignore[arg-type]
    assert from_date_obj.birth_date == "1985-07-04"
    with pytest.raises(ValidationError):
        PlanningAssumptions(birth_date=datetime(1985, 7, 4, tzinfo=UTC))  # type: ignore[arg-type]

    # Invalid format, future date, and under-18 rejected
    with pytest.raises(ValidationError):
        PlanningAssumptions(birth_date="05/14/1988")
    with pytest.raises(ValidationError):
        PlanningAssumptions(birth_date="2099-01-01")
    with pytest.raises(ValidationError):
        PlanningAssumptions(birth_date=f"{date.today().year - 10}-01-01")


def test_engines_use_effective_current_age_from_birth_date(tmp_path: Path) -> None:
    """Accumulation, Drawdown, and Tax Planner all derive age from birth_date and handle birthday rollover."""
    repo = LedgerRepository(tmp_path / "ledger.db")
    seed_demo_data(repo)

    dob = f"{date.today().year - 39}-01-01"
    profile = UserProfile(
        planning_assumptions=PlanningAssumptions(
            birth_date=dob,
            current_age=50,  # stale manual value should be overridden by birth_date
            retirement_age=58,
            life_expectancy=92,
        )
    )
    expected_age = profile.planning_assumptions.effective_current_age()
    assert expected_age == 39

    acc = simulate_working_years_plan(repo, profile, monthly_surplus_usd=3000.0, horizon_years=5)
    assert acc["inputs"]["current_age"] == expected_age
    assert acc["inputs"]["birth_date"] == dob
    assert acc["trajectory"][0]["age"] == expected_age

    dd = simulate_retirement_drawdown(repo, profile, runs=200, seed=42)
    assert dd["inputs"]["current_age"] == expected_age
    assert dd["inputs"]["birth_date"] == dob

    tax = simulate_tax_plan(repo, profile)
    assert tax["roth_conversion_plan"]["current_age"] == expected_age
    assert tax["roth_conversion_plan"]["years_until_rmd"] == 73 - expected_age

    # Birthday rollover past saved retirement_age clamps gracefully when retirement_age is omitted
    rolled_profile = UserProfile(
        planning_assumptions=PlanningAssumptions(
            birth_date=f"{date.today().year - 60}-01-01",
            current_age=54,
            retirement_age=55,
            life_expectancy=92,
        )
    )
    dd_rolled = simulate_retirement_drawdown(repo, rolled_profile, runs=200, seed=42)
    assert dd_rolled["inputs"]["current_age"] == 60
    assert dd_rolled["inputs"]["retirement_age"] == 60
    assert any("below effective current_age" in w for w in dd_rolled["warnings"])

    # Explicit retirement_age < current_age still raises ValueError
    with pytest.raises(ValueError, match="must be >= current_age"):
        simulate_retirement_drawdown(repo, rolled_profile, retirement_age=55, runs=200, seed=42)


@pytest.mark.asyncio
async def test_app_save_profile_settings_all_sections_and_validation(tmp_path: Path) -> None:
    """app_save_profile_settings validates and persists general, planning_assumptions, swap_pairs, and country_groups."""
    mcp, _runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())

    # 0. open_financial_dashboard includes profile in structured_content
    dash = await mcp.call_tool("open_financial_dashboard", {"tab": "planning"})
    assert "profile" in dash.structured_content
    assert dash.structured_content["profile"]["planning_assumptions"]["current_age"] == 42

    # 1. general section (including default_sync_cadence_hours)
    gen_res = await mcp.call_tool(
        "app_save_profile_settings",
        {
            "section": "general",
            "payload": {
                "base_currency": "eur",
                "secondary_currency": "usd",
                "tax_residency_pack": "ES",
                "ip_preflight_enabled": False,
                "default_sync_cadence_hours": 12,
            },
        },
    )
    gen_profile = gen_res.structured_content["profile"]
    assert gen_profile["base_currency"] == "EUR"
    assert gen_profile["secondary_currency"] == "USD"
    assert gen_profile["tax_residency_pack"] == "ES"
    assert gen_profile["ip_preflight_enabled"] is False
    assert gen_profile["default_sync_cadence_hours"] == 12

    with pytest.raises(Exception, match="default_sync_cadence_hours"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "general", "payload": {"default_sync_cadence_hours": 0}},
        )

    # 2. planning_assumptions with birth_date syncs current_age and rejects invalid horizons
    dob = f"{date.today().year - 36}-01-01"
    pa_res = await mcp.call_tool(
        "app_save_profile_settings",
        {
            "section": "planning_assumptions",
            "payload": {
                "birth_date": dob,
                "current_age": 42,
                "retirement_age": 52,
                "life_expectancy": 95,
                "expected_equity_return_real": 0.06,
                "social_security_age": 70,
                "social_security_annual_usd": 32000.0,
            },
        },
    )
    pa_out = pa_res.structured_content["profile"]["planning_assumptions"]
    assert pa_out["birth_date"] == dob
    assert pa_out["current_age"] == 36
    assert pa_out["retirement_age"] == 52
    assert pa_out["social_security_age"] == 70

    with pytest.raises(Exception, match="retirement_age"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "planning_assumptions", "payload": {"retirement_age": 30}},
        )

    with pytest.raises(Exception, match="life_expectancy"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "planning_assumptions", "payload": {"life_expectancy": 52}},
        )

    with pytest.raises(Exception, match="finite number"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "planning_assumptions", "payload": {"inflation_rate": float("nan")}},
        )

    # 3. swap_pairs section
    sp_res = await mcp.call_tool(
        "app_save_profile_settings",
        {
            "section": "swap_pairs",
            "payload": {"pairs": {"voo": ["rsp", "xlg", "RSP"], "qqq": ["vgt"]}},
        },
    )
    assert sp_res.structured_content["profile"]["swap_pairs"] == {
        "VOO": ["RSP", "XLG"],
        "QQQ": ["VGT"],
    }

    with pytest.raises(Exception, match="cannot list itself"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "swap_pairs", "payload": {"pairs": {"VOO": ["VOO"]}}},
        )

    # 4. country_groups section
    cg_res = await mcp.call_tool(
        "app_save_profile_settings",
        {
            "section": "country_groups",
            "payload": {
                "groups": {
                    "us": {"label": "United States", "expected_ip_countries": ["us"]},
                    "de": {"label": "Germany", "expected_ip_countries": ["de", "DE"]},
                    "GLOBAL": {"label": "Global", "expected_ip_countries": []},
                }
            },
        },
    )
    cg_out = cg_res.structured_content["profile"]["country_groups"]
    assert cg_out["DE"] == {"label": "Germany", "expected_ip_countries": ["DE"]}
    assert cg_out["GLOBAL"]["expected_ip_countries"] == []

    with pytest.raises(Exception, match="GLOBAL"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {
                "section": "country_groups",
                "payload": {"groups": {"US": {"label": "US", "expected_ip_countries": ["US"]}}},
            },
        )

    with pytest.raises(Exception, match="Invalid ISO country code"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {
                "section": "country_groups",
                "payload": {
                    "groups": {
                        "US": {"label": "US", "expected_ip_countries": ["USA"]},
                        "GLOBAL": {"label": "Global", "expected_ip_countries": []},
                    }
                },
            },
        )

    # 5. Adversarial & boundary rejections
    with pytest.raises(ValidationError):
        PlanningAssumptions(annual_spend="inf")  # type: ignore[arg-type]

    with pytest.raises(Exception, match="finite|Input"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "planning_assumptions", "payload": {"annual_spend": "Infinity"}},
        )

    with pytest.raises(Exception, match="cannot be a boolean"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "planning_assumptions", "payload": {"current_age": True}},
        )

    with pytest.raises(Exception, match="Unsupported planning_assumptions field"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "planning_assumptions", "payload": {"retirment_age": 60}},
        )

    with pytest.raises(Exception, match="must be between 18 and 100"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {
                "section": "planning_assumptions",
                "payload": {"birth_date": f"{date.today().year - 105}-01-01"},
            },
        )

    with pytest.raises(Exception, match="default_sync_cadence_hours"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "general", "payload": {"default_sync_cadence_hours": None}},
        )

    with pytest.raises(Exception, match="base_currency"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "general", "payload": {"base_currency": "CAD"}},
        )

    with pytest.raises(Exception, match="ip_preflight_enabled"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "general", "payload": {"ip_preflight_enabled": "yes"}},
        )

    with pytest.raises(Exception, match="Unsupported general profile field"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "general", "payload": {"unknown_key": 1}},
        )

    with pytest.raises(Exception, match="GLOBAL"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {
                "section": "country_groups",
                "payload": {
                    "groups": {
                        "GLOBAL": {"label": "Global", "expected_ip_countries": ["US"]},
                    }
                },
            },
        )

    with pytest.raises(Exception, match="without commas"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "swap_pairs", "payload": {"pairs": {"VOO": ["RSP,XLG"]}}},
        )

    # 6. simulate_retirement_drawdown MCP tool honors birthday-rollover clamping when retirement_age is omitted
    rolled_dob = f"{date.today().year - 61}-01-01"
    await mcp.call_tool(
        "app_save_profile_settings",
        {
            "section": "planning_assumptions",
            "payload": {"birth_date": rolled_dob, "retirement_age": 61, "life_expectancy": 92},
        },
    )
    # Simulate an older saved retirement_age < rolled effective_current_age on disk
    _runtime.profile.planning_assumptions.retirement_age = 55
    dd_mcp = await mcp.call_tool("simulate_retirement_drawdown", {"runs": 200, "seed": 42})
    assert dd_mcp.structured_content["inputs"]["current_age"] == 61
    assert dd_mcp.structured_content["inputs"]["retirement_age"] == 61
    assert any("below effective current_age" in w for w in dd_mcp.structured_content["warnings"])

    # 7. default_sync_cadence_hours propagates to default institutions & new institutions without clobbering custom ones
    _runtime.repo.upsert_institution(
        {
            "id": "custom_cadence_bank",
            "name": "Custom Cadence Bank",
            "connector_type": "manual",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "sync_cadence_hours": 6,
        }
    )
    # market_data_global is currently on 12 (updated from 24 in step 1)
    assert _runtime.repo.get_institution("market_data_global")["sync_cadence_hours"] == 12
    await mcp.call_tool(
        "app_save_profile_settings",
        {"section": "general", "payload": {"default_sync_cadence_hours": 168}},
    )
    assert _runtime.repo.get_institution("market_data_global")["sync_cadence_hours"] == 168
    assert _runtime.repo.get_institution("custom_cadence_bank")["sync_cadence_hours"] == 6

    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "id": "new_default_cadence_inst",
                "name": "New Default Inst",
                "connector_type": "manual",
                "country_group": "GLOBAL",
            }
        },
    )
    assert _runtime.repo.get_institution("new_default_cadence_inst")["sync_cadence_hours"] == 168

    # 8. country_groups rejects removing or renaming a group still referenced by an institution
    await mcp.call_tool(
        "app_save_profile_settings",
        {
            "section": "country_groups",
            "payload": {
                "groups": {
                    "EU_VPN": {"label": "EU VPN", "expected_ip_countries": ["DE", "NL"]},
                    "GLOBAL": {"label": "Global", "expected_ip_countries": []},
                }
            },
        },
    )
    _runtime.repo.upsert_institution(
        {
            "id": "eu_vpn_bank",
            "name": "EU VPN Bank",
            "connector_type": "manual",
            "country_group": "EU_VPN",
            "require_vpn_match": True,
            "sync_cadence_hours": 168,
        }
    )
    with pytest.raises(Exception, match="still referenced by configured sources.*EU_VPN.*EU VPN Bank"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {
                "section": "country_groups",
                "payload": {
                    "groups": {
                        "GLOBAL": {"label": "Global", "expected_ip_countries": []},
                    }
                },
            },
        )


@pytest.mark.asyncio
async def test_rental_and_tax_planning_assumptions_validation_persistence_and_legacy_fallback(tmp_path: Path) -> None:
    """New rental projection & retirement tax assumptions validate bounds, reject bool/NaN, fallback cleanly, and persist."""
    from financial_planner.profile import load_profile

    # 1. Defaults match documented long-run assumptions
    defaults = PlanningAssumptions()
    assert defaults.rental_vacancy_rate == pytest.approx(0.05)
    assert defaults.rental_maintenance_pct == pytest.approx(0.08)
    assert defaults.rental_capex_pct == pytest.approx(0.05)
    assert defaults.rental_management_fee_pct == pytest.approx(0.0)
    assert defaults.rental_real_growth_rate == pytest.approx(0.0)
    assert defaults.effective_income_tax_rate == pytest.approx(0.22)
    assert defaults.capital_gains_tax_rate == pytest.approx(0.15)

    # 2. Legacy profile.yaml omitting all 7 fields loads cleanly with defaults
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    (legacy_dir / "profile.yaml").write_text(
        "base_currency: USD\nplanning_assumptions:\n  current_age: 45\n  retirement_age: 58\n  life_expectancy: 90\n",
        encoding="utf-8",
    )
    loaded_legacy = load_profile(legacy_dir)
    assert loaded_legacy.planning_assumptions.rental_vacancy_rate == pytest.approx(0.05)
    assert loaded_legacy.planning_assumptions.rental_maintenance_pct == pytest.approx(0.08)
    assert loaded_legacy.planning_assumptions.rental_capex_pct == pytest.approx(0.05)
    assert loaded_legacy.planning_assumptions.rental_management_fee_pct == pytest.approx(0.0)
    assert loaded_legacy.planning_assumptions.rental_real_growth_rate == pytest.approx(0.0)
    assert loaded_legacy.planning_assumptions.effective_income_tax_rate == pytest.approx(0.22)
    assert loaded_legacy.planning_assumptions.capital_gains_tax_rate == pytest.approx(0.15)

    # 3. Valid boundary values accepted in Pydantic
    bounds_min = PlanningAssumptions(
        rental_vacancy_rate=0.0,
        rental_maintenance_pct=0.0,
        rental_capex_pct=0.0,
        rental_management_fee_pct=0.0,
        rental_real_growth_rate=-0.05,
        effective_income_tax_rate=0.0,
        capital_gains_tax_rate=0.0,
    )
    assert bounds_min.rental_real_growth_rate == pytest.approx(-0.05)
    bounds_max = PlanningAssumptions(
        rental_vacancy_rate=0.50,
        rental_maintenance_pct=0.50,
        rental_capex_pct=0.50,
        rental_management_fee_pct=0.30,
        rental_real_growth_rate=0.10,
        effective_income_tax_rate=0.60,
        capital_gains_tax_rate=0.50,
    )
    assert bounds_max.effective_income_tax_rate == pytest.approx(0.60)

    # 4. Out-of-bounds, boolean, and non-finite inputs rejected
    bad_cases: list[dict[str, object]] = [
        {"rental_vacancy_rate": -0.01},
        {"rental_vacancy_rate": 0.51},
        {"rental_maintenance_pct": -0.01},
        {"rental_maintenance_pct": 0.51},
        {"rental_capex_pct": -0.01},
        {"rental_capex_pct": 0.51},
        {"rental_management_fee_pct": -0.01},
        {"rental_management_fee_pct": 0.31},
        {"rental_real_growth_rate": -0.06},
        {"rental_real_growth_rate": 0.11},
        {"effective_income_tax_rate": -0.01},
        {"effective_income_tax_rate": 0.61},
        {"capital_gains_tax_rate": -0.01},
        {"capital_gains_tax_rate": 0.51},
        {"rental_vacancy_rate": True},
        {"rental_maintenance_pct": False},
        {"effective_income_tax_rate": True},
        {"capital_gains_tax_rate": float("nan")},
        {"rental_capex_pct": float("inf")},
    ]
    for bad in bad_cases:
        with pytest.raises(ValidationError):
            PlanningAssumptions(**bad)  # type: ignore[arg-type]

    # 5. End-to-end save via app_save_profile_settings persists to profile.yaml and flows into drawdown
    live_dir = tmp_path / "live_rt"
    mcp, runtime = create_server(data_dir=live_dir, demo=False, secret_store=MemorySecretStore())
    seed_demo_data(runtime.live_repo)

    save_res = await mcp.call_tool(
        "app_save_profile_settings",
        {
            "section": "planning_assumptions",
            "payload": {
                "rental_vacancy_rate": 0.08,
                "rental_maintenance_pct": 0.12,
                "rental_capex_pct": 0.06,
                "rental_management_fee_pct": 0.09,
                "rental_real_growth_rate": 0.015,
                "effective_income_tax_rate": 0.25,
                "capital_gains_tax_rate": 0.18,
            },
        },
    )
    saved_pa = save_res.structured_content["profile"]["planning_assumptions"]
    assert saved_pa["rental_vacancy_rate"] == pytest.approx(0.08)
    assert saved_pa["rental_maintenance_pct"] == pytest.approx(0.12)
    assert saved_pa["rental_capex_pct"] == pytest.approx(0.06)
    assert saved_pa["rental_management_fee_pct"] == pytest.approx(0.09)
    assert saved_pa["rental_real_growth_rate"] == pytest.approx(0.015)
    assert saved_pa["effective_income_tax_rate"] == pytest.approx(0.25)
    assert saved_pa["capital_gains_tax_rate"] == pytest.approx(0.18)

    # Reject bad value through MCP tool
    with pytest.raises(Exception, match="rental_vacancy_rate|less than or equal|finite|boolean"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "planning_assumptions", "payload": {"rental_vacancy_rate": 0.75}},
        )
    with pytest.raises(Exception, match="cannot be a boolean"):
        await mcp.call_tool(
            "app_save_profile_settings",
            {"section": "planning_assumptions", "payload": {"capital_gains_tax_rate": True}},
        )

    # Reload from disk and verify drawdown inputs echo exact active percentages
    reloaded = load_profile(live_dir)
    assert reloaded.planning_assumptions.rental_maintenance_pct == pytest.approx(0.12)
    dd_res = await mcp.call_tool("simulate_retirement_drawdown", {"runs": 100, "seed": 42})
    dd_inputs = dd_res.structured_content["inputs"]
    assert dd_inputs["rental_vacancy_rate_pct"] == pytest.approx(8.0)
    assert dd_inputs["rental_maintenance_pct"] == pytest.approx(12.0)
    assert dd_inputs["rental_capex_pct"] == pytest.approx(6.0)
    assert dd_inputs["rental_management_fee_pct"] == pytest.approx(9.0)
    assert dd_inputs["rental_real_growth_rate_pct"] == pytest.approx(1.5)
    assert dd_inputs["effective_income_tax_rate_pct"] == pytest.approx(25.0)
    assert dd_inputs["capital_gains_tax_rate_pct"] == pytest.approx(18.0)
