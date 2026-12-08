"""`AppRuntime.sync_lease()` / `SyncLease.run_if_current` contract.

The lease backs `sync_sources`, `import_sheets_bootstrap`, `ingest_documents` and
`record_parsed_statement`: while held it blocks mode switches and restores
(`assert_no_active_sync`), it always releases (error, cancellation, failed setup), it pins the
mode, non-zero restore epoch, repository and orchestrator taken at entry, and late writes run
under `_lifecycle_lock` only while held and the mode's epoch is unchanged.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from financial_planner.main import create_server
from financial_planner.runtime import AppRuntime, SyncLease
from financial_planner.secrets import MemorySecretStore


@pytest.fixture
def runtime(tmp_path: Path) -> AppRuntime:
    return AppRuntime(data_dir=tmp_path / "rt", demo=False, secret_store=MemorySecretStore())


def _sync_is_active(rt: AppRuntime) -> bool:
    try:
        rt.assert_no_active_sync("probe")
    except RuntimeError as exc:
        assert "in progress" in str(exc)
        return True
    return False


def _lock_free_from_other_thread(rt: AppRuntime) -> bool:
    got: list[bool] = []

    def _probe() -> None:
        ok = rt._lifecycle_lock.acquire(blocking=False)
        got.append(ok)
        if ok:
            rt._lifecycle_lock.release()

    t = threading.Thread(target=_probe)
    t.start()
    t.join()
    return got == [True]


def test_lease_blocks_lifecycle_ops_and_releases_on_exit(runtime: AppRuntime) -> None:
    assert not _sync_is_active(runtime)
    with runtime.sync_lease() as lease:
        assert isinstance(lease, SyncLease)
        assert _sync_is_active(runtime)
    assert not _sync_is_active(runtime)
    assert runtime._active_sync_count == 0


def test_lease_releases_when_body_raises(runtime: AppRuntime) -> None:
    with pytest.raises(ValueError, match="boom"), runtime.sync_lease():
        raise ValueError("boom")
    assert not _sync_is_active(runtime)
    assert runtime._active_sync_count == 0


async def test_lease_releases_when_task_is_cancelled(runtime: AppRuntime) -> None:
    entered = asyncio.Event()

    async def _held() -> None:
        with runtime.sync_lease():
            entered.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(_held())
    await entered.wait()
    assert _sync_is_active(runtime)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _sync_is_active(runtime)
    assert runtime._active_sync_count == 0


def test_overlapping_leases_stack(runtime: AppRuntime) -> None:
    with runtime.sync_lease() as outer:
        with runtime.sync_lease() as inner:
            assert outer.orchestrator is not inner.orchestrator
            assert runtime._active_sync_count == 2
        assert runtime._active_sync_count == 1
        assert _sync_is_active(runtime)
    assert runtime._active_sync_count == 0


def test_lease_pins_mode_repo_and_orchestrator(runtime: AppRuntime) -> None:
    with runtime.sync_lease() as lease:
        assert lease.runtime is runtime
        assert lease.demo is False
        assert lease.repo is runtime.repo
        # `AppRuntime.orchestrator` builds a fresh orchestrator per access; the lease pins one bound to its repo/mode.
        assert lease.orchestrator is not runtime.orchestrator
        assert lease.orchestrator.repo is lease.repo
        assert lease.orchestrator.is_demo is False
        assert lease.start_epoch == runtime._restore_epoch[False]
        with pytest.raises(FrozenInstanceError):
            lease.demo = True  # type: ignore[misc]


@pytest.mark.parametrize("demo", [pytest.param(False, id="live"), pytest.param(True, id="demo")])
def test_lease_pins_active_mode_and_nonzero_epoch(tmp_path: Path, demo: bool) -> None:
    rt = AppRuntime(data_dir=tmp_path / "rt", demo=demo, secret_store=MemorySecretStore())
    rt._restore_epoch[demo] = 5
    rt._restore_epoch[not demo] = 9
    with rt.sync_lease() as lease:
        assert lease.demo is demo
        assert lease.start_epoch == 5
        assert lease.repo is (rt._demo_repo if demo else rt.live_repo)
        assert lease.orchestrator.is_demo is demo
        rt._restore_epoch[not demo] += 1
        assert lease.run_if_current(lambda: "ran") == "ran"
        rt._restore_epoch[demo] += 1
        assert lease.run_if_current(lambda: "ran") is None


def test_run_if_current_runs_action_while_epoch_unchanged(runtime: AppRuntime) -> None:
    calls: list[str] = []
    with runtime.sync_lease() as lease:
        assert lease.run_if_current(lambda: calls.append("ran") or "result") == "result"
    assert calls == ["ran"]


def test_run_if_current_runs_action_under_lifecycle_lock(runtime: AppRuntime) -> None:
    with runtime.sync_lease() as lease:
        assert _lock_free_from_other_thread(runtime)  # anti-tautology: the lease itself does not hold the lock
        assert lease.run_if_current(lambda: _lock_free_from_other_thread(runtime)) is False


def test_run_if_current_skips_action_after_restore_bumps_epoch(runtime: AppRuntime) -> None:
    calls: list[str] = []
    with runtime.sync_lease() as lease:
        runtime._restore_epoch[lease.demo] += 1
        assert lease.run_if_current(lambda: calls.append("ran")) is None
    assert calls == []


def test_run_if_current_ignores_epoch_bump_in_other_mode(runtime: AppRuntime) -> None:
    calls: list[str] = []
    with runtime.sync_lease() as lease:
        runtime._restore_epoch[not lease.demo] += 1
        lease.run_if_current(lambda: calls.append("ran"))
    assert calls == ["ran"]


def test_run_if_current_raises_after_lease_released(runtime: AppRuntime) -> None:
    with runtime.sync_lease() as lease:
        assert lease.run_if_current(lambda: "ok") == "ok"
    calls: list[str] = []
    with pytest.raises(RuntimeError, match="already been released"):
        lease.run_if_current(lambda: calls.append("ran"))
    assert calls == []


@pytest.mark.parametrize(
    ("reload_profile", "expected_calls"),
    [pytest.param(True, 1, id="reload-true"), pytest.param(False, 0, id="reload-false")],
)
def test_reload_profile_flag_controls_profile_reload(
    runtime: AppRuntime,
    monkeypatch: pytest.MonkeyPatch,
    reload_profile: bool,
    expected_calls: int,
) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(runtime, "reload_live_profile_if_changed", lambda: calls.append(True))
    with runtime.sync_lease(reload_profile=reload_profile):
        pass
    assert len(calls) == expected_calls


def test_failed_profile_reload_takes_no_lease(runtime: AppRuntime, monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken_reload() -> None:
        raise RuntimeError("profile.yaml is invalid")

    monkeypatch.setattr(runtime, "reload_live_profile_if_changed", _broken_reload)
    entered = False
    with pytest.raises(RuntimeError, match="profile.yaml is invalid"), runtime.sync_lease(reload_profile=True):
        entered = True
    assert entered is False
    assert not _sync_is_active(runtime)
    assert runtime._active_sync_count == 0


def test_orchestrator_build_failure_takes_no_lease(runtime: AppRuntime, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(self: AppRuntime) -> None:
        raise RuntimeError("connector init failed")

    monkeypatch.setattr(AppRuntime, "orchestrator", property(_boom))
    with pytest.raises(RuntimeError, match="connector init failed"), runtime.sync_lease():
        pass
    assert not _sync_is_active(runtime)
    assert runtime._active_sync_count == 0


@pytest.mark.parametrize(
    ("tool_name", "expected_reload"),
    [
        pytest.param("sync_sources", True, id="sync_sources"),
        pytest.param("import_sheets_bootstrap", False, id="import_sheets_bootstrap"),
        pytest.param("ingest_documents", False, id="ingest_documents"),
        pytest.param("record_parsed_statement", False, id="record_parsed_statement"),
    ],
)
async def test_sync_tools_acquire_sync_lease_with_expected_reload_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    expected_reload: bool,
) -> None:
    mcp, rt = create_server(data_dir=tmp_path / tool_name, demo=False, secret_store=MemorySecretStore())

    args: dict[str, Any]
    if tool_name == "sync_sources":
        args = {"institution_ids": ["does_not_exist"], "skip_vpn_check": True}
    elif tool_name == "import_sheets_bootstrap":
        nw_path = rt.imports_dir / "nw.json"
        nw_path.write_text(
            json.dumps(
                {
                    "values": [
                        ["Date", "Total USD", "Total EUR", "USD/EUR", "Stock Brokers", "Cash"],
                        ["2026-01-31", "1000", "900", "1.11", "800", "200"],
                    ]
                }
            ),
            encoding="utf-8",
        )
        args = {"net_worth_json_path": str(nw_path)}
    elif tool_name == "ingest_documents":
        args = {"source": "local_import", "manifest": []}
    else:
        txt_path = rt.imports_dir / "manual_stmt.txt"
        txt_path.write_text("Manual Tax Statement\nForm 1099-DIV\n", encoding="utf-8")
        needs_rev = (
            await mcp.call_tool(
                "ingest_documents",
                {"source": "local_import", "manifest": [{"local_path": str(txt_path), "filename": txt_path.name}]},
            )
        ).structured_content
        assert needs_rev is not None
        doc_id = needs_rev["needs_review"][0]["document_id"]
        args = {
            "document_id": doc_id,
            "record_type": "tax_document_summary",
            "payload": {"form_type": "1099-DIV", "tax_year": 2026, "totals": {"ordinary_dividends_usd": 100.0}},
        }

    recorded: list[bool] = []
    real_sync_lease = rt.sync_lease

    @contextmanager
    def _spy_sync_lease(*, reload_profile: bool = False) -> Iterator[SyncLease]:
        recorded.append(reload_profile)
        with real_sync_lease(reload_profile=reload_profile) as lease:
            assert _sync_is_active(rt)
            yield lease

    monkeypatch.setattr(rt, "sync_lease", _spy_sync_lease)
    await mcp.call_tool(tool_name, args)
    assert recorded == [expected_reload]
    assert not _sync_is_active(rt)
    assert rt._active_sync_count == 0
