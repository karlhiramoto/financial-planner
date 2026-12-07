"""Model-facing tools that read the live profile must pick up external ``profile.yaml`` edits.

``analyze_tax_loss_harvesting``, ``simulate_tax_plan``, ``simulate_working_years_plan``,
``simulate_retirement_drawdown`` and ``sync_sources`` (whose orchestrator consumes the profile's
country groups) previously read ``runtime.profile`` without ``reload_live_profile_if_changed()``.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import pytest

from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore

PROFILE_TOOLS: dict[str, dict[str, Any]] = {
    "analyze_tax_loss_harvesting": {},
    "simulate_tax_plan": {},
    "simulate_working_years_plan": {"monthly_surplus_usd": 1000.0, "horizon_years": 2},
    "simulate_retirement_drawdown": {"runs": 100},
    "sync_sources": {"institution_ids": ["does_not_exist"]},
}


@pytest.mark.parametrize("tool", sorted(PROFILE_TOOLS))
async def test_profile_reading_tools_reload_live_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    calls: list[int] = []
    original = runtime.reload_live_profile_if_changed

    def spy() -> bool:
        calls.append(1)
        return original()

    monkeypatch.setattr(runtime, "reload_live_profile_if_changed", spy)
    # Only the reload ordering matters here; argument/sync errors after it are irrelevant.
    with contextlib.suppress(Exception):
        await mcp.call_tool(tool, PROFILE_TOOLS[tool])
    assert calls, f"{tool} must call reload_live_profile_if_changed() before reading runtime.profile"


async def test_simulate_tax_plan_reflects_external_profile_edit(tmp_path: Path) -> None:
    mcp, _runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    first = await mcp.call_tool("simulate_tax_plan", {})
    before = first.structured_content["tax_residency_pack"]
    after = "ES" if before != "ES" else "US"

    profile_path = tmp_path / "profile.yaml"
    text = profile_path.read_text(encoding="utf-8")
    assert f"tax_residency_pack: {before}" in text
    profile_path.write_text(text.replace(f"tax_residency_pack: {before}", f"tax_residency_pack: {after}", 1), encoding="utf-8")

    second = await mcp.call_tool("simulate_tax_plan", {})
    assert second.structured_content["tax_residency_pack"] == after
