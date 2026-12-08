"""`AppRuntime.sync_lease()` / `SyncLease.run_if_current` contract.

The lease backs `sync_sources`, `import_sheets_bootstrap`, `ingest_documents` and
`record_parsed_statement`: while held it blocks mode switches and restores
(`assert_no_active_sync`), it always releases (error, cancellation), it pins the mode, repository
and orchestrator taken at entry, and late writes are dropped once a restore/reset bumps the epoch.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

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
    with runtime.sync_lease():
        with runtime.sync_lease():
            assert runtime._active_sync_count == 2
        assert runtime._active_sync_count == 1
        assert _sync_is_active(runtime)
    assert runtime._active_sync_count == 0


def test_lease_pins_mode_repo_and_orchestrator(runtime: AppRuntime) -> None:
    with runtime.sync_lease() as lease:
        assert lease.runtime is runtime
        assert lease.demo is False
        assert lease.repo is runtime.repo
        # `AppRuntime.orchestrator` builds a fresh orchestrator per access; the lease keeps one, bound to its repo/mode.
        assert lease.orchestrator is lease.orchestrator
        assert lease.orchestrator.repo is lease.repo
        assert lease.orchestrator.is_demo is False
        assert lease.start_epoch == runtime._restore_epoch[False]


def test_run_if_current_runs_action_while_epoch_unchanged(runtime: AppRuntime) -> None:
    calls: list[str] = []
    with runtime.sync_lease() as lease:
        assert lease.run_if_current(lambda: calls.append("ran") or "result") == "result"
    assert calls == ["ran"]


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


@pytest.mark.parametrize(("reload_profile", "expected_calls"), [(True, 1), (False, 0)])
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
