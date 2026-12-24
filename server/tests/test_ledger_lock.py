"""Cross-process ledger lock: syncs share it, restores and demo resets need it alone.

Two `AppRuntime`s on one data dir stand in for the two server processes Claude Desktop runs; a real
child process covers release on a crash.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from financial_planner.main import create_server
from financial_planner.runtime import AppRuntime
from financial_planner.secrets import MemorySecretStore
from financial_planner.util.ledger_lock import LedgerBusyError, acquire_ledger_lock


def _server(data_dir: Path) -> tuple[Any, AppRuntime]:
    return create_server(data_dir=data_dir, secret_store=MemorySecretStore(), host_mode="claude-desktop")


def _free(db_path: Path) -> bool:
    try:
        acquire_ledger_lock(db_path, exclusive=True, busy_message="busy").close()
    except LedgerBusyError:
        return False
    return True


async def _backup(mcp: Any) -> str:
    result = await mcp.call_tool("export_database_backup", {})
    return str(result.structured_content["backup_path"])


@pytest.mark.parametrize("import_mode", ["full", "connections_only"])
async def test_restore_is_refused_while_another_process_syncs(tmp_path: Path, import_mode: str) -> None:
    chat, chat_rt = _server(tmp_path)
    _, code_rt = _server(tmp_path)
    args = {"backup_path": await _backup(chat), "import_mode": import_mode, "confirm_replace": True}
    with code_rt.sync_lease():
        with pytest.raises(Exception, match="import_database_backup.*another Financial Planner window"):
            await chat.call_tool("import_database_backup", args)
        assert chat_rt._restore_epoch[False] == 0
    assert (await chat.call_tool("import_database_backup", args)).structured_content
    assert _free(chat_rt.live_repo.db_path)


async def test_sync_is_refused_while_another_process_restores(tmp_path: Path) -> None:
    chat, chat_rt = _server(tmp_path)
    _, code_rt = _server(tmp_path)
    with chat_rt.exclusive_ledger("import_database_backup", chat_rt.live_repo.db_path):
        with pytest.raises(LedgerBusyError, match="another Financial Planner window"), code_rt.sync_lease():
            pytest.fail("the lease must not be granted")
        assert code_rt._active_sync_count == 0
    with code_rt.sync_lease():
        pass


def test_syncs_in_two_processes_still_run_side_by_side(tmp_path: Path) -> None:
    _, first = _server(tmp_path)
    _, second = _server(tmp_path)
    db = first.live_repo.db_path
    with first.sync_lease():
        with second.sync_lease():
            pass
        assert not _free(db)
    assert _free(db)


async def test_demo_reset_waits_for_demo_syncs_only(tmp_path: Path) -> None:
    chat, _ = _server(tmp_path)
    _, code_rt = _server(tmp_path)
    with code_rt.sync_lease():
        await chat.call_tool("load_demo_data", {"reset": True})
    code_rt.activate_demo_mode(reset=False)
    with code_rt.sync_lease(), pytest.raises(Exception, match="load_demo_data.*another Financial Planner window"):
        await chat.call_tool("load_demo_data", {"reset": True})


def test_failed_lease_setup_releases_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, rt = _server(tmp_path)

    def _boom() -> bool:
        raise RuntimeError("profile.yaml is invalid")

    monkeypatch.setattr(rt, "reload_live_profile_if_changed", _boom)
    with pytest.raises(RuntimeError, match="invalid"), rt.sync_lease(reload_profile=True):
        pytest.fail("the lease must not be granted")
    assert _free(rt.live_repo.db_path)


def test_lock_is_released_when_its_process_is_killed(tmp_path: Path) -> None:
    db = tmp_path / "ledger.db"
    code = (
        "import sys, pathlib, financial_planner.util.ledger_lock as l\n"
        "held = l.acquire_ledger_lock(pathlib.Path(sys.argv[1]), exclusive=False, busy_message='busy')\n"
        "print('held', flush=True); sys.stdin.read()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code, str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as child:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "held"
        assert not _free(db)
        child.kill()
        child.wait(timeout=10)
    assert _free(db)


def test_other_sqlite_errors_are_not_reported_as_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A disk problem must not tell the user to wait for a sync that does not exist."""

    class _BrokenDisk:
        closed = False

        def execute(self, _sql: str) -> None:
            exc = sqlite3.OperationalError("disk I/O error")
            exc.sqlite_errorcode = sqlite3.SQLITE_IOERR
            raise exc

        def close(self) -> None:
            self.closed = True

    conn = _BrokenDisk()
    monkeypatch.setattr("financial_planner.util.ledger_lock.sqlite3.connect", lambda *_a, **_k: conn)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        acquire_ledger_lock(tmp_path / "ledger.db", exclusive=False, busy_message="busy")
    assert conn.closed
