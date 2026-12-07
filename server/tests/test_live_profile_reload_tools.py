"""Live ``profile.yaml`` reload tests across model-facing and ``app_*`` tools.

Verifies:
- Reload-before-read ordering for every profile-reading model tool (including
  ``get_connections_status`` and ``sync_sources``) without swallowing errors.
- ``_lifecycle_lock`` -> ``_profile_lock`` lock ordering in ``sync_sources``.
- End-to-end reflection of external ``profile.yaml`` edits across tax, planning,
  connections, VPN pre-flight sync, ``app_delete_institution`` (H6 guard),
  ``app_update_account``, and Real Estate refresh tools.
- Demo-mode isolation from live ``profile.yaml`` edits and corrupt-YAML fallback.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

from financial_planner.connectors.base import HealthStatus, IpCountryChecker, SyncResult
from financial_planner.db.repository import LedgerRepository
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore

PROFILE_TOOLS: dict[str, dict[str, Any]] = {
    "analyze_tax_loss_harvesting": {},
    "simulate_tax_plan": {},
    "simulate_working_years_plan": {"monthly_surplus_usd": 1000.0, "horizon_years": 2},
    "simulate_retirement_drawdown": {"runs": 100},
    "get_connections_status": {},
    "sync_sources": {"institution_ids": ["does_not_exist"]},
}


def _mutate_profile_yaml(profile_path: Path, updates: dict[str, Any]) -> None:
    """Apply nested dictionary updates directly to ``profile.yaml`` on disk."""
    data = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    for key, val in updates.items():
        if isinstance(val, dict) and isinstance(data.get(key), dict):
            data[key] = {**data[key], **val}
        else:
            data[key] = val
    profile_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


class _StubIpCountryChecker(IpCountryChecker):
    def __init__(self, country: str | None) -> None:
        super().__init__(endpoint="https://stub.invalid")
        self.country = country

    async def detect_country(self) -> str | None:
        return self.country


class _StubSyncConnector:
    connector_type = "stub_sync"

    async def check_health(self, institution: dict[str, Any]) -> HealthStatus:
        return HealthStatus(institution_id=str(institution["id"]), ok=True, has_credentials=True)

    async def sync(
        self,
        institution: dict[str, Any],
        repo: LedgerRepository,
        force: bool = False,
    ) -> SyncResult:
        _ = (repo, force)
        return SyncResult(institution_id=str(institution["id"]), status="ok")


@pytest.mark.parametrize("tool", sorted(PROFILE_TOOLS))
async def test_profile_reading_tools_reload_before_reading_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    events: list[str] = []
    original_reload = runtime.reload_live_profile_if_changed
    original_profile_prop = type(runtime).profile

    def spy_reload() -> bool:
        events.append("reload")
        return original_reload()

    def spy_profile(self: Any) -> Any:
        if self is runtime:
            events.append("read_profile")
        assert original_profile_prop.fget is not None
        return original_profile_prop.fget(self)

    monkeypatch.setattr(runtime, "reload_live_profile_if_changed", spy_reload)
    monkeypatch.setattr(type(runtime), "profile", property(spy_profile))

    result = await mcp.call_tool(tool, PROFILE_TOOLS[tool])
    assert result.structured_content is not None
    assert "reload" in events, f"{tool} must call reload_live_profile_if_changed()"
    assert "read_profile" in events, f"{tool} should read runtime.profile"
    assert events.index("reload") < events.index("read_profile"), (
        f"{tool} must call reload_live_profile_if_changed() BEFORE reading runtime.profile; got {events}"
    )


async def test_sync_sources_reloads_profile_inside_lifecycle_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify ``sync_sources`` reloads inside ``_lifecycle_lock`` (preserving lock order)."""
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    events: list[str] = []
    lifecycle_held_during_reload: list[bool] = []
    original_reload = runtime.reload_live_profile_if_changed
    original_profile_prop = type(runtime).profile

    def probe_lock_held() -> bool:
        # From another thread, a non-blocking acquire on an RLock held by the caller returns False.
        acquired_by_other: list[bool] = []

        def _worker() -> None:
            got = runtime._lifecycle_lock.acquire(blocking=False)
            if got:
                runtime._lifecycle_lock.release()
            acquired_by_other.append(got)

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=2.0)
        assert acquired_by_other, "Lock probe thread did not complete"
        return not acquired_by_other[0]

    def spy_reload() -> bool:
        events.append("reload")
        lifecycle_held_during_reload.append(probe_lock_held())
        return original_reload()

    def spy_profile(self: Any) -> Any:
        if self is runtime:
            events.append("read_profile")
        assert original_profile_prop.fget is not None
        return original_profile_prop.fget(self)

    monkeypatch.setattr(runtime, "reload_live_profile_if_changed", spy_reload)
    monkeypatch.setattr(type(runtime), "profile", property(spy_profile))

    res = await mcp.call_tool("sync_sources", {"institution_ids": ["does_not_exist"]})
    assert res.structured_content is not None
    assert lifecycle_held_during_reload == [True], (
        "sync_sources must call reload_live_profile_if_changed() while holding _lifecycle_lock"
    )
    assert events.index("reload") < events.index("read_profile")


async def test_simulate_tax_plan_reflects_external_profile_edit(tmp_path: Path) -> None:
    mcp, _runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    first = await mcp.call_tool("simulate_tax_plan", {})
    before = first.structured_content["tax_residency_pack"]
    after = "ES" if before != "ES" else "US"

    _mutate_profile_yaml(tmp_path / "profile.yaml", {"tax_residency_pack": after})

    second = await mcp.call_tool("simulate_tax_plan", {})
    assert second.structured_content["tax_residency_pack"] == after


async def test_analyze_tax_loss_harvesting_reflects_external_profile_edit(tmp_path: Path) -> None:
    mcp, _runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    first = await mcp.call_tool("analyze_tax_loss_harvesting", {})
    before = first.structured_content["tax_residency_pack"]
    after = "US" if before != "US" else "ES"

    _mutate_profile_yaml(tmp_path / "profile.yaml", {"tax_residency_pack": after})

    second = await mcp.call_tool("analyze_tax_loss_harvesting", {})
    assert second.structured_content["tax_residency_pack"] == after


async def test_simulate_working_years_plan_reflects_external_profile_edit(tmp_path: Path) -> None:
    mcp, _runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    args = {"monthly_surplus_usd": 1000.0, "horizon_years": 2}
    first = await mcp.call_tool("simulate_working_years_plan", args)
    before_age = first.structured_content["trajectory"][0]["age"]
    before_spend = first.structured_content["summary"]["annual_spend_usd"]

    _mutate_profile_yaml(
        tmp_path / "profile.yaml",
        {
            "planning_assumptions": {
                "current_age": 50,
                "annual_spend_usd": 80000.0,
                "annual_spend_eur": 0.0,
            }
        },
    )

    second = await mcp.call_tool("simulate_working_years_plan", args)
    assert second.structured_content["trajectory"][0]["age"] == 50
    assert second.structured_content["trajectory"][0]["age"] != before_age
    assert second.structured_content["summary"]["annual_spend_usd"] == pytest.approx(80000.0)
    assert second.structured_content["summary"]["annual_spend_usd"] != pytest.approx(before_spend)


async def test_simulate_retirement_drawdown_reflects_external_profile_edit(tmp_path: Path) -> None:
    mcp, _runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    first = await mcp.call_tool("simulate_retirement_drawdown", {"runs": 100})
    assert first.structured_content["inputs"]["retirement_age"] == 55
    assert first.structured_content["inputs"]["life_expectancy"] == 92

    _mutate_profile_yaml(
        tmp_path / "profile.yaml",
        {
            "planning_assumptions": {
                "retirement_age": 62,
                "life_expectancy": 96,
                "annual_spend_usd": 60000.0,
                "annual_spend_eur": 15000.0,
            }
        },
    )

    second = await mcp.call_tool("simulate_retirement_drawdown", {"runs": 100})
    inputs = second.structured_content["inputs"]
    assert inputs["retirement_age"] == 62
    assert inputs["life_expectancy"] == 96
    assert inputs["annual_spend_usd"] == pytest.approx(60000.0)
    assert inputs["annual_spend_eur"] == pytest.approx(15000.0)


async def test_get_connections_status_reflects_external_profile_edit(tmp_path: Path) -> None:
    mcp, _runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    first = await mcp.call_tool("get_connections_status", {})
    assert first.structured_content["ip_preflight_enabled"] is True
    assert first.structured_content["country_groups"]["US"]["expected_ip_countries"] == ["US"]
    assert first.structured_content["gdrive_folders"] == []

    _mutate_profile_yaml(
        tmp_path / "profile.yaml",
        {
            "ip_preflight_enabled": False,
            "country_groups": {
                "US": {"label": "United States (Custom)", "expected_ip_countries": ["US", "CA"]},
            },
            "gdrive_folders": [
                {
                    "folder_id": "DEMO_SYNTH_FOLDER_01",
                    "label": "Synthetic Statements",
                    "recursive": True,
                    "parser_hint": "auto",
                    "enabled": True,
                }
            ],
        },
    )

    second = await mcp.call_tool("get_connections_status", {})
    assert second.structured_content["ip_preflight_enabled"] is False
    assert second.structured_content["country_groups"]["US"]["expected_ip_countries"] == ["US", "CA"]
    assert [f["folder_id"] for f in second.structured_content["gdrive_folders"]] == ["DEMO_SYNTH_FOLDER_01"]


async def test_sync_sources_reflects_external_profile_vpn_preflight_edits(tmp_path: Path) -> None:
    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=MemorySecretStore(),
        ip_checker=_StubIpCountryChecker("DE"),
        connector_overrides=[_StubSyncConnector()],
    )
    runtime.repo.upsert_institution(
        {
            "id": "us_stub_broker",
            "name": "Synthetic US Broker",
            "connector_type": "stub_sync",
            "country_group": "US",
            "require_vpn_match": True,
            "enabled": True,
        }
    )

    # 1. Default profile: ip_preflight_enabled=True, US expects ["US"], IP is "DE" -> blocked.
    first = await mcp.call_tool("sync_sources", {"institution_ids": ["us_stub_broker"], "force": True})
    assert first.structured_content["results"][0]["status"] == "vpn_mismatch"

    # 2. Externally allow "DE" in country_groups["US"] -> VPN pre-flight passes -> ok.
    _mutate_profile_yaml(
        tmp_path / "profile.yaml",
        {
            "country_groups": {
                "US": {"label": "United States", "expected_ip_countries": ["US", "DE"]},
            }
        },
    )
    second = await mcp.call_tool("sync_sources", {"institution_ids": ["us_stub_broker"], "force": True})
    assert second.structured_content["results"][0]["status"] == "ok"

    # 3. Revert US expected_ip_countries to ["US"] and externally disable ip_preflight_enabled -> ok.
    _mutate_profile_yaml(
        tmp_path / "profile.yaml",
        {
            "ip_preflight_enabled": False,
            "country_groups": {
                "US": {"label": "United States", "expected_ip_countries": ["US"]},
            },
        },
    )
    third = await mcp.call_tool("sync_sources", {"institution_ids": ["us_stub_broker"], "force": True})
    assert third.structured_content["results"][0]["status"] == "ok"

    # 4. Re-enable ip_preflight_enabled externally -> blocked again.
    _mutate_profile_yaml(tmp_path / "profile.yaml", {"ip_preflight_enabled": True})
    fourth = await mcp.call_tool("sync_sources", {"institution_ids": ["us_stub_broker"], "force": True})
    assert fourth.structured_content["results"][0]["status"] == "vpn_mismatch"


async def test_app_delete_institution_reloads_profile_for_gdrive_h6_guard(tmp_path: Path) -> None:
    secrets = MemorySecretStore()
    secrets.set_secret("gdrive_oauth", "token_json", '{"access_token":"synth-tok"}')
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=secrets)
    runtime.repo.upsert_institution(
        {
            "id": "gdrive_oauth",
            "name": "Legacy Drive Row",
            "connector_type": "manual",
            "country_group": "GLOBAL",
        }
    )
    assert runtime.profile.gdrive_folders == []

    # Externally link a Google Drive folder in profile.yaml after startup.
    _mutate_profile_yaml(
        tmp_path / "profile.yaml",
        {
            "gdrive_folders": [
                {
                    "folder_id": "DEMO_SYNTH_FOLDER_H6",
                    "label": "Synthetic Tax Folder",
                    "recursive": True,
                    "parser_hint": "tax_doc_pdf",
                    "enabled": True,
                }
            ]
        },
    )

    with pytest.raises(Exception, match="Cannot delete shared 'gdrive_oauth'"):
        await mcp.call_tool(
            "app_delete_institution",
            {"institution_id": "gdrive_oauth", "delete_credentials": True},
        )
    assert secrets.has_secret("gdrive_oauth", "token_json") is True
    assert runtime.repo.get_institution("gdrive_oauth") is not None


async def test_app_update_account_and_real_estate_refresh_reload_base_currency(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    runtime.repo.upsert_institution(
        {
            "id": "synth_bank",
            "name": "Synthetic Bank",
            "connector_type": "manual",
            "country_group": "US",
        }
    )
    runtime.repo.upsert_account(
        {
            "id": "acct_synth_cash",
            "institution_id": "synth_bank",
            "name": "Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 5000.0,
        }
    )

    # Externally flip base_currency USD -> EUR before app_update_account (with currency omitted).
    _mutate_profile_yaml(tmp_path / "profile.yaml", {"base_currency": "EUR"})
    upd = await mcp.call_tool(
        "app_update_account",
        {"account_id": "acct_synth_cash", "display_name": "Updated Checking"},
    )
    assert upd.structured_content["accounts_overview"]["display_currency"] == "EUR"
    assert upd.structured_content["net_worth"]["display_currency"] == "EUR"

    # Externally flip base_currency EUR -> USD -> EUR and exercise _real_estate_refresh_bundle via app_upsert_property.
    _mutate_profile_yaml(tmp_path / "profile.yaml", {"base_currency": "USD"})
    prop_usd = await mcp.call_tool(
        "app_upsert_property",
        {
            "payload": {
                "id": "synth_rental_1",
                "name": "Synthetic Rental A",
                "property_role": "managed_rental",
                "country": "US",
                "currency": "USD",
                "estimated_value": 250000.0,
            }
        },
    )
    assert prop_usd.structured_content["real_estate"]["display_currency"] == "USD"
    assert prop_usd.structured_content["net_worth"]["display_currency"] == "USD"

    _mutate_profile_yaml(tmp_path / "profile.yaml", {"base_currency": "EUR"})
    prop_eur = await mcp.call_tool(
        "app_upsert_property",
        {
            "payload": {
                "id": "synth_rental_1",
                "name": "Synthetic Rental A Updated",
            }
        },
    )
    assert prop_eur.structured_content["real_estate"]["display_currency"] == "EUR"
    assert prop_eur.structured_content["net_worth"]["display_currency"] == "EUR"


async def test_demo_mode_ignores_live_profile_yaml_edits(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=True, secret_store=MemorySecretStore())
    assert runtime.demo is True

    before_tax = (await mcp.call_tool("simulate_tax_plan", {})).structured_content["tax_residency_pack"]
    before_tlh = (await mcp.call_tool("analyze_tax_loss_harvesting", {})).structured_content["tax_residency_pack"]
    before_ret = (await mcp.call_tool("simulate_retirement_drawdown", {"runs": 100})).structured_content["inputs"][
        "retirement_age"
    ]
    before_conns = (await mcp.call_tool("get_connections_status", {})).structured_content
    before_preflight = before_conns["ip_preflight_enabled"]
    before_folders = [f["folder_id"] for f in before_conns["gdrive_folders"]]

    # Externally edit live profile.yaml on disk while running in demo mode.
    _mutate_profile_yaml(
        tmp_path / "profile.yaml",
        {
            "tax_residency_pack": "ES" if before_tax != "ES" else "US",
            "ip_preflight_enabled": not before_preflight,
            "planning_assumptions": {"retirement_age": 70},
            "gdrive_folders": [
                {
                    "folder_id": "DEMO_LIVE_ONLY_FOLDER",
                    "label": "Live Folder Should Not Leak",
                    "recursive": True,
                    "parser_hint": "auto",
                    "enabled": True,
                }
            ],
        },
    )

    assert (await mcp.call_tool("simulate_tax_plan", {})).structured_content["tax_residency_pack"] == before_tax
    assert (await mcp.call_tool("analyze_tax_loss_harvesting", {})).structured_content["tax_residency_pack"] == before_tlh
    assert (await mcp.call_tool("simulate_retirement_drawdown", {"runs": 100})).structured_content["inputs"][
        "retirement_age"
    ] == before_ret
    after_conns = (await mcp.call_tool("get_connections_status", {})).structured_content
    assert after_conns["ip_preflight_enabled"] is before_preflight
    assert [f["folder_id"] for f in after_conns["gdrive_folders"]] == before_folders


async def test_corrupt_profile_yaml_keeps_last_valid_profile_gracefully(tmp_path: Path) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    profile_path = tmp_path / "profile.yaml"

    # Establish a known valid external edit first.
    _mutate_profile_yaml(
        profile_path,
        {
            "tax_residency_pack": "ES",
            "ip_preflight_enabled": False,
            "planning_assumptions": {
                "retirement_age": 61,
                "annual_spend_usd": 72000.0,
                "annual_spend_eur": 0.0,
            },
        },
    )
    assert (await mcp.call_tool("simulate_tax_plan", {})).structured_content["tax_residency_pack"] == "ES"
    assert (await mcp.call_tool("get_connections_status", {})).structured_content["ip_preflight_enabled"] is False
    assert runtime.last_profile_reload_warning is None

    # Corrupt profile.yaml with invalid YAML syntax and then empty bytes: tools must not crash
    # and must keep the last valid profile intact.
    for bad_contents in (":::not: [valid yaml\n", ""):
        profile_path.write_text(bad_contents, encoding="utf-8")

        tax = await mcp.call_tool("simulate_tax_plan", {})
        tlh = await mcp.call_tool("analyze_tax_loss_harvesting", {})
        work = await mcp.call_tool("simulate_working_years_plan", {"monthly_surplus_usd": 1000.0, "horizon_years": 2})
        ret = await mcp.call_tool("simulate_retirement_drawdown", {"runs": 100})
        conns = await mcp.call_tool("get_connections_status", {})
        sync = await mcp.call_tool("sync_sources", {"institution_ids": ["does_not_exist"]})

        assert tax.structured_content["tax_residency_pack"] == "ES"
        assert tlh.structured_content["tax_residency_pack"] == "ES"
        assert work.structured_content["summary"]["annual_spend_usd"] == pytest.approx(72000.0)
        assert ret.structured_content["inputs"]["retirement_age"] == 61
        assert conns.structured_content["ip_preflight_enabled"] is False
        assert sync.structured_content["results"] == []
        assert runtime.last_profile_reload_warning is not None

    # Restoring valid YAML recovers cleanly and clears the reload warning.
    profile_path.write_text(
        yaml.safe_dump({"tax_residency_pack": "US", "ip_preflight_enabled": True}, sort_keys=False),
        encoding="utf-8",
    )
    recovered_tax = await mcp.call_tool("simulate_tax_plan", {})
    recovered_conns = await mcp.call_tool("get_connections_status", {})
    assert recovered_tax.structured_content["tax_residency_pack"] == "US"
    assert recovered_conns.structured_content["ip_preflight_enabled"] is True
    assert runtime.last_profile_reload_warning is None
