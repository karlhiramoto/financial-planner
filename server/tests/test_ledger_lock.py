"""Cross-process ledger lock: syncs share it, restores and demo resets need it alone.

Two `AppRuntime`s on one data dir stand in for the two server processes Claude Desktop runs; a real
child process covers release on a crash.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.apps.config import UI_EXTENSION_ID
from mcp.client import advertise

import financial_planner.runtime as runtime_mod
from financial_planner.main import create_server
from financial_planner.runtime import AppRuntime
from financial_planner.secrets import MemorySecretStore
from financial_planner.util.ledger_lock import LedgerBusyError, _prepare_lock_path, acquire_ledger_lock


def _server(data_dir: Path) -> tuple[Any, AppRuntime]:
    return create_server(data_dir=data_dir, secret_store=MemorySecretStore(), host_mode="claude-desktop")


def _ui_client(mcp: Any) -> Client[Any]:
    return Client(mcp, extensions=[advertise(UI_EXTENSION_ID, {"mimeTypes": ["text/html;profile=mcp-app"]})])


def _free(db_path: Path) -> bool:
    try:
        acquire_ledger_lock(db_path, exclusive=True, busy_message="busy").close()
    except LedgerBusyError:
        return False
    return True


async def _backup(mcp: Any) -> str:
    result = await mcp.call_tool("export_database_backup", {})
    return str(result.structured_content["backup_path"])


def _spawn_lock_holder(db: Path, *, exclusive: bool) -> subprocess.Popen[str]:
    code = (
        "import sys, pathlib, financial_planner.util.ledger_lock as l\n"
        f"held = l.acquire_ledger_lock(pathlib.Path(sys.argv[1]), exclusive={exclusive!r}, busy_message='busy')\n"
        "print('held', flush=True); sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    ready: list[str] = []

    def _read() -> None:
        assert proc.stdout is not None
        ready.append(proc.stdout.readline().strip())

    t = threading.Thread(target=_read, daemon=True)
    t.start()
    t.join(timeout=10.0)
    if t.is_alive() or ready != ["held"]:
        proc.kill()
        _, err = proc.communicate(timeout=5)
        raise AssertionError(f"Lock-holder subprocess failed to acquire lock (stdout={ready!r}, stderr={err!r})")
    return proc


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


async def test_app_import_backup_respects_lock_and_allows_credentials_only(tmp_path: Path) -> None:
    chat, chat_rt = _server(tmp_path)
    _, code_rt = _server(tmp_path)
    chat_rt.live_repo.upsert_institution(
        {"id": "ibkr_us", "name": "IBKR US", "connector_type": "ibkr_flex", "country_group": "US"}
    )
    chat_rt.live_secrets.set_secret("ibkr_us", "token", "synthetic-flex-token")
    async with _ui_client(chat) as client:
        exp = await client.call_tool(
            "app_export_backup",
            {"scope": "full", "include_encrypted_credentials": True, "passphrase": "synthetic-passphrase-123"},
        )
        backup_path = str(exp.structured_content["backup_path"])
        with code_rt.sync_lease():
            with pytest.raises(Exception, match="app_import_backup.*another Financial Planner window"):
                await client.call_tool(
                    "app_import_backup",
                    {"backup_path": backup_path, "import_mode": "full", "credentials_only": False},
                )
            cred_res = await client.call_tool(
                "app_import_backup",
                {
                    "backup_path": backup_path,
                    "import_mode": "full",
                    "passphrase": "synthetic-passphrase-123",
                    "credentials_only": True,
                },
            )
            assert cred_res.structured_content["status"] == "imported"
        # credentials_only still acquires shared_ledger, so an active exclusive restore blocks it.
        with code_rt.exclusive_ledger("import_database_backup", code_rt.live_repo.db_path):
            with pytest.raises(Exception, match="app_import_backup.*another Financial Planner window"):
                await client.call_tool(
                    "app_import_backup",
                    {
                        "backup_path": backup_path,
                        "import_mode": "full",
                        "passphrase": "synthetic-passphrase-123",
                        "credentials_only": True,
                    },
                )
    assert _free(chat_rt.live_repo.db_path)


async def test_export_checkpoints_and_profile_mutations_respect_exclusive_lock(tmp_path: Path) -> None:
    chat, chat_rt = _server(tmp_path)
    _, code_rt = _server(tmp_path)
    chat_rt.live_repo.upsert_institution(
        {"id": "bank_us", "name": "Bank US", "connector_type": "manual", "country_group": "US"}
    )
    chat_rt.live_repo.upsert_account(
        {
            "id": "acct_1",
            "institution_id": "bank_us",
            "name": "Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 1000.0,
        }
    )

    with code_rt.exclusive_ledger("import_database_backup", code_rt.live_repo.db_path):
        with pytest.raises(Exception, match="export_database_backup.*another Financial Planner window"):
            await chat.call_tool("export_database_backup", {})
        with pytest.raises(Exception, match="another Financial Planner window"):
            await chat.call_tool(
                "record_account_balance_checkpoints",
                {"checkpoints": [{"account_id": "acct_1", "as_of_date": "2026-01-01", "total_local": 1000.0}]},
            )
        with pytest.raises(LedgerBusyError, match="profile update.*another Financial Planner window"):
            chat_rt.mutate_active_profile(lambda p: p)
        async with _ui_client(chat) as client:
            with pytest.raises(Exception, match="export_database_backup.*another Financial Planner window"):
                await client.call_tool("app_export_backup", {})
            with pytest.raises(Exception, match="another Financial Planner window"):
                await client.call_tool(
                    "app_upsert_balance_checkpoint",
                    {"account_id": "acct_1", "as_of_date": "2026-01-01", "total_local": 1000.0},
                )

    # Exports still overlap with shared sync leases.
    with code_rt.sync_lease():
        assert await _backup(chat)
    assert _free(chat_rt.live_repo.db_path)


async def test_sync_is_refused_while_another_process_restores(tmp_path: Path) -> None:
    chat, chat_rt = _server(tmp_path)
    _, code_rt = _server(tmp_path)
    with chat_rt.exclusive_ledger("import_database_backup", chat_rt.live_repo.db_path):
        with pytest.raises(LedgerBusyError, match="another Financial Planner window"), code_rt.sync_lease():
            pytest.fail("the lease must not be granted")
        assert code_rt._active_sync_count == 0
        with (
            pytest.raises(LedgerBusyError, match="another Financial Planner window"),
            code_rt.exclusive_ledger("second_restore", code_rt.live_repo.db_path),
        ):
            pytest.fail("second exclusive lock must not be granted")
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
        # Verify from an external child process that closing the second in-process fd
        # did NOT drop POSIX kernel locks held by the first sync lease.
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys, pathlib, financial_planner.util.ledger_lock as l\n"
                    "try:\n"
                    "    l.acquire_ledger_lock(pathlib.Path(sys.argv[1]), exclusive=True, busy_message='busy').close()\n"
                    "except l.LedgerBusyError:\n"
                    "    sys.exit(0)\n"
                    "sys.exit(1)\n"
                ),
                str(db),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert probe.returncode == 0, f"Child unexpectedly acquired exclusive lock: {probe.stderr}"
    assert _free(db)


async def test_demo_reset_and_non_reset_reseed_guard_demo_ledger(tmp_path: Path) -> None:
    chat, _ = _server(tmp_path)
    _, code_rt = _server(tmp_path)
    demo_db = tmp_path / "demo_ledger.db"

    # Live sync does not block demo reset.
    with code_rt.sync_lease():
        await chat.call_tool("load_demo_data", {"reset": True})

    # Demo sync blocks load_demo_data(reset=True), but allows non-reset load_demo_data(reset=False) when current.
    code_rt.activate_demo_mode(reset=False)
    with code_rt.sync_lease():
        with pytest.raises(Exception, match="load_demo_data.*another Financial Planner window"):
            await chat.call_tool("load_demo_data", {"reset": True})
        res = await chat.call_tool("load_demo_data", {"reset": False})
        assert res.structured_content["data_mode"] == "demo"

    # When demo seed is outdated, even switch_data_mode("demo") and load_demo_data(reset=False) need exclusive lock.
    code_rt.repo.set_user_version(0)
    with code_rt.sync_lease():
        with pytest.raises(Exception, match="switch_data_mode.*another Financial Planner window"):
            await chat.call_tool("switch_data_mode", {"mode": "demo"})
        with pytest.raises(Exception, match="load_demo_data.*another Financial Planner window"):
            await chat.call_tool("load_demo_data", {"reset": False})

    # Re-seed cleanly once sync finishes; exclusive lock blocks non-reset demo switches too.
    await chat.call_tool("load_demo_data", {"reset": False})
    with code_rt.exclusive_ledger("demo_restore", demo_db):
        with pytest.raises(Exception, match="switch_data_mode.*another Financial Planner window"):
            await chat.call_tool("switch_data_mode", {"mode": "demo"})
    assert _free(demo_db)


def test_failed_lease_setup_and_body_exceptions_release_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rt = _server(tmp_path)
    db = rt.live_repo.db_path

    def _boom() -> bool:
        raise RuntimeError("profile.yaml is invalid")

    monkeypatch.setattr(rt, "reload_live_profile_if_changed", _boom)
    with pytest.raises(RuntimeError, match="invalid"), rt.sync_lease(reload_profile=True):
        pytest.fail("the lease must not be granted")
    assert _free(db)

    with pytest.raises(RuntimeError, match="sync body boom"), rt.sync_lease():
        raise RuntimeError("sync body boom")
    assert _free(db)

    with pytest.raises(RuntimeError, match="exclusive body boom"), rt.exclusive_ledger("restore", db):
        raise RuntimeError("exclusive body boom")
    assert _free(db)


def test_lock_can_be_released_from_another_thread(tmp_path: Path) -> None:
    db = tmp_path / "ledger.db"
    held = acquire_ledger_lock(db, exclusive=True, busy_message="busy")
    err: list[BaseException] = []

    def _close_in_worker() -> None:
        try:
            held.close()
        except BaseException as exc:  # noqa: BLE001
            err.append(exc)

    worker = threading.Thread(target=_close_in_worker)
    worker.start()
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert not err
    assert _free(db)

    # Exiting AppRuntime leases from another thread must decrement the acquiring thread's lock depth
    # so subsequent calls on the acquiring thread still respect cross-process exclusive locks.
    _, rt1 = _server(tmp_path / "rt")
    _, rt2 = _server(tmp_path / "rt")
    for cm in (rt1.sync_lease(), rt1.auth_ledger_lease("cross_thread_auth")):
        cm.__enter__()
        assert rt1._thread_holds_ledger_lock(rt1.live_repo.db_path) is True
        exit_err: list[BaseException] = []

        def _exit_in_worker(target_cm: Any = cm, target_err: list[BaseException] = exit_err) -> None:
            try:
                target_cm.__exit__(None, None, None)
            except BaseException as exc:  # noqa: BLE001
                target_err.append(exc)

        t = threading.Thread(target=_exit_in_worker)
        t.start()
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert not exit_err
        assert rt1._thread_holds_ledger_lock(rt1.live_repo.db_path) is False
        assert _free(rt1.live_repo.db_path)

    (tmp_path / "rt" / "profile.yaml").write_text("base_currency: EUR\n", encoding="utf-8")
    with rt2.exclusive_ledger("import_database_backup", rt2.live_repo.db_path):
        assert rt1.reload_live_profile_if_changed() is False
        assert rt1.live_profile.base_currency == "USD"


def test_startup_init_does_not_mutate_ledger_while_exclusive_lock_held(tmp_path: Path) -> None:
    from financial_planner.db.migrations import UnsupportedSchemaVersionError

    _, rt1 = _server(tmp_path)
    with rt1.live_repo.immediate_transaction() as conn:
        conn.execute("DELETE FROM allocation_targets;")
        conn.execute("DELETE FROM institutions;")
    (tmp_path / "profile.yaml").write_text("base_currency: EUR\n", encoding="utf-8")

    with rt1.exclusive_ledger("import_database_backup", rt1.live_repo.db_path):
        _, rt2 = _server(tmp_path)
        assert rt1.live_repo.list_allocation_targets() == []
        assert rt1.live_repo.list_institutions(enabled_only=False) == []
        assert rt2.live_profile.base_currency == "USD"

    assert rt2.reload_live_profile_if_changed() is True
    assert rt2.live_profile.base_currency == "EUR"

    # Case (a): Empty dir locked exclusively at startup — ledger.db is NOT created while locked,
    # then initializes schema + market_data_global lazily on first live access after unlock.
    empty_dir = tmp_path / "empty_start"
    empty_dir.mkdir()
    empty_db = empty_dir / "ledger.db"
    held = acquire_ledger_lock(empty_db, exclusive=True, busy_message="busy")
    try:
        _, rt_empty = _server(empty_dir)
        assert not empty_db.exists()
        with pytest.raises(LedgerBusyError, match="another Financial Planner window"):
            _ = rt_empty.repo
    finally:
        held.close()
    insts = rt_empty.repo.list_institutions(enabled_only=False)
    assert any(i["id"] == "market_data_global" for i in insts)

    # Case (b): Future schema_migrations.version locked exclusively at startup — UnsupportedSchemaVersionError
    # is enforced lazily once the exclusive lock releases.
    future_dir = tmp_path / "future_schema"
    future_dir.mkdir()
    future_db = future_dir / "ledger.db"
    conn = sqlite3.connect(str(future_db))
    conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);")
    conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (99, '2099-01-01T00:00:00Z');")
    conn.commit()
    conn.close()
    held_future = acquire_ledger_lock(future_db, exclusive=True, busy_message="busy")
    try:
        _, rt_future = _server(future_dir)
    finally:
        held_future.close()
    with pytest.raises(UnsupportedSchemaVersionError):
        _ = rt_future.repo


    # Case (c): Starting in Demo Mode while live ledger.db is locked exclusively — switch_data_mode("live")
    # must fail loud with LedgerBusyError (staying in Demo Mode) until the exclusive lock clears.
    demo_start_dir = tmp_path / "demo_start_live_locked"
    demo_start_dir.mkdir()
    demo_start_live_db = demo_start_dir / "ledger.db"
    held_live = acquire_ledger_lock(demo_start_live_db, exclusive=True, busy_message="busy")
    try:
        _, rt_demo_start = create_server(
            data_dir=demo_start_dir, demo=True, secret_store=MemorySecretStore(), host_mode="claude-desktop"
        )
        assert rt_demo_start.demo is True
        with pytest.raises(LedgerBusyError, match="another Financial Planner window"):
            rt_demo_start.activate_live_mode()
        assert rt_demo_start.demo is True
    finally:
        held_live.close()
    rt_demo_start.activate_live_mode()
    assert rt_demo_start.demo is False
    assert any(i["id"] == "market_data_global" for i in rt_demo_start.repo.list_institutions(enabled_only=False))


def test_demo_readonly_probe_handles_relative_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    rel_dir = Path("rel_demo")
    rt = AppRuntime(data_dir=rel_dir, demo=True, secret_store=MemorySecretStore())
    assert rt.demo is True
    assert runtime_mod._demo_db_is_already_seeded_readonly(rel_dir / "demo_ledger.db") is True
    assert runtime_mod._demo_db_is_already_seeded_readonly(rel_dir / "missing.db") is False


def test_cross_process_lock_matrix_and_release_on_kill(tmp_path: Path) -> None:
    db = tmp_path / "ledger.db"
    # Child holds shared lock: parent can also take shared, cannot take exclusive; killing child releases it.
    child = _spawn_lock_holder(db, exclusive=False)
    try:
        assert not _free(db)
        shared = acquire_ledger_lock(db, exclusive=False, busy_message="busy")
        shared.close()
        child.kill()
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)
    assert _free(db)

    # Child holds exclusive lock: parent cannot take shared or exclusive until child exits.
    excl_child = _spawn_lock_holder(db, exclusive=True)
    try:
        with pytest.raises(LedgerBusyError, match="busy"):
            acquire_ledger_lock(db, exclusive=False, busy_message="busy")
        assert not _free(db)
        excl_child.kill()
        excl_child.wait(timeout=10)
    finally:
        if excl_child.poll() is None:
            excl_child.kill()
        excl_child.communicate(timeout=5)
    assert _free(db)


def test_non_regular_lock_path_rejected(tmp_path: Path) -> None:
    db = tmp_path / "ledger.db"
    lock_dir = tmp_path / "ledger.db.lock"
    lock_dir.mkdir()
    with pytest.raises(OSError) as exc_info:
        acquire_ledger_lock(db, exclusive=False, busy_message="busy")
    assert exc_info.value.errno in (errno.EINVAL, errno.EISDIR, errno.EACCES)


async def test_absent_demo_db_not_created_while_exclusive_locked_and_sibling_seed_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rt1 = _server(tmp_path)
    _, rt2 = _server(tmp_path)
    demo_db = tmp_path / "demo_ledger.db"
    assert not demo_db.exists()

    # Holding exclusive lock on absent demo_db must prevent rt2 from creating demo_ledger.db before locking.
    monkeypatch.setattr(runtime_mod, "_DEMO_SEED_WAIT_SECONDS", 0.06)
    with rt1.exclusive_ledger("demo_restore", demo_db):
        with pytest.raises(LedgerBusyError, match="another Financial Planner window"):
            rt2.activate_demo_mode(reset=False)
        assert not demo_db.exists()

    # Concurrent sibling seed: rt1 seeds normally under exclusive_ledger while rt2 waits briefly,
    # then succeeds via shared lock.
    monkeypatch.setattr(runtime_mod, "_DEMO_SEED_WAIT_SECONDS", 5.0)
    started = threading.Event()
    errors: list[BaseException] = []
    real_seed = runtime_mod.seed_demo_data

    def _signaling_seed(repo: Any, profile: Any) -> dict[str, int]:
        started.set()
        return real_seed(repo, profile)

    monkeypatch.setattr(runtime_mod, "seed_demo_data", _signaling_seed)

    def _seed_worker() -> None:
        try:
            rt1.activate_demo_mode(reset=True)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=_seed_worker)
    t.start()
    assert started.wait(timeout=5.0)
    rt2.activate_demo_mode(reset=False)
    t.join(timeout=10.0)
    assert not t.is_alive()
    assert not errors
    assert rt2.demo is True
    assert _free(demo_db)


async def test_write_tools_and_auth_flows_respect_exclusive_lock(tmp_path: Path) -> None:
    chat, chat_rt = _server(tmp_path)
    _, code_rt = _server(tmp_path)
    chat_rt.live_repo.upsert_institution(
        {"id": "bank_es", "name": "Bank ES", "connector_type": "enable_banking", "country_group": "ES"}
    )
    chat_rt.live_repo.upsert_institution(
        {"id": "rh_us", "name": "Robinhood US", "connector_type": "robinhood_mcp", "country_group": "US"}
    )
    chat_rt.live_repo.upsert_institution(
        {"id": "plaid_us", "name": "Plaid US", "connector_type": "plaid", "country_group": "US"}
    )
    chat_rt.live_repo.upsert_account(
        {
            "id": "acct_1",
            "institution_id": "bank_es",
            "name": "Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "EUR",
            "balance_local": 500.0,
        }
    )

    with code_rt.exclusive_ledger("import_database_backup", code_rt.live_repo.db_path):
        with pytest.raises(Exception, match="analyze_spending.*another Financial Planner window"):
            await chat.call_tool("analyze_spending", {})
        with pytest.raises(Exception, match="manage_real_estate_asset.*another Financial Planner window"):
            await chat.call_tool(
                "manage_real_estate_asset",
                {"action": "upsert_property", "payload": {"id": "p1", "name": "Home", "property_role": "primary_residence"}},
            )
        async with _ui_client(chat) as client:
            for tool_name, args in [
                ("app_get_dashboard_state", {"tab": "spending"}),
                ("app_toggle_institution", {"institution_id": "bank_es", "enabled": False}),
                ("app_delete_institution", {"institution_id": "bank_es"}),
                (
                    "app_add_institution",
                    {
                        "payload": {
                            "id": "new_bank",
                            "name": "New Bank",
                            "connector_type": "manual",
                            "country_group": "US",
                        }
                    },
                ),
                ("app_update_account", {"account_id": "acct_1", "display_name": "Renamed"}),
                (
                    "app_upsert_property",
                    {"payload": {"id": "p2", "name": "Rental", "property_role": "self_managed_rental"}},
                ),
                (
                    "app_categorize_transactions",
                    {"transaction_ids": [1], "category": "Groceries"},
                ),
                ("app_set_ticker_category", {"ticker": "VTI", "category": "US Equity"}),
                ("app_reclassify_holdings", {}),
                (
                    "app_enable_banking_start_auth",
                    {"institution_id": "bank_es", "aspsp_name": "DemoBank", "aspsp_country": "ES"},
                ),
                (
                    "app_enable_banking_complete_auth",
                    {"institution_id": "bank_es", "callback_url_or_code": "https://localhost/cb?code=c&state=s"},
                ),
                ("app_robinhood_start_auth", {"institution_id": "rh_us"}),
                (
                    "app_robinhood_complete_auth",
                    {"institution_id": "rh_us", "callback_url": "http://localhost:8766/callback?code=c&state=s"},
                ),
                ("app_plaid_start_link", {"institution_id": "plaid_us"}),
                ("app_plaid_complete_link", {"institution_id": "plaid_us"}),
            ]:
                with pytest.raises(Exception, match="another Financial Planner window"):
                    await client.call_tool(tool_name, args)
        # Non-lean open_financial_dashboard(tab="spending") also guards its spending pipeline write.
        ag_mcp, _ = create_server(data_dir=tmp_path, secret_store=MemorySecretStore(), host_mode="antigravity")
        with pytest.raises(Exception, match="open_financial_dashboard.*another Financial Planner window"):
            await ag_mcp.call_tool("open_financial_dashboard", {"tab": "spending"})
    assert _free(chat_rt.live_repo.db_path)


def test_profile_reload_and_legacy_session_migration_respect_exclusive_lock(tmp_path: Path) -> None:
    _, chat_rt = _server(tmp_path)
    _, code_rt = _server(tmp_path)
    # Seed a legacy Enable Banking institution with session_id still in config_json.
    chat_rt.live_repo.upsert_institution(
        {
            "id": "legacy_eb",
            "name": "Legacy EB",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "config_json": '{"session_id": "synthetic-legacy-session"}',
        }
    )
    chat_rt._live_sessions_migrated = False
    # Write a modified profile.yaml on disk while code_rt holds exclusive_ledger.
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text("base_currency: EUR\n", encoding="utf-8")

    with code_rt.exclusive_ledger("import_database_backup", code_rt.live_repo.db_path):
        assert chat_rt.reload_live_profile_if_changed() is False
        assert chat_rt.live_profile.base_currency == "USD"
        assert chat_rt.retry_pending_live_session_migration() is True
        assert chat_rt._live_sessions_migrated is False
        inst = chat_rt.live_repo.get_institution("legacy_eb")
        assert inst is not None and (inst.get("config") or {}).get("session_id") == "synthetic-legacy-session"

    # Once the exclusive restore lock releases, both reload and migration complete cleanly.
    assert chat_rt.reload_live_profile_if_changed() is True
    assert chat_rt.live_profile.base_currency == "EUR"
    assert chat_rt.retry_pending_live_session_migration() is True
    assert chat_rt._live_sessions_migrated is True
    assert chat_rt.live_secrets.get_secret("legacy_eb", "session_id") == "synthetic-legacy-session"
    inst_after = chat_rt.live_repo.get_institution("legacy_eb")
    assert inst_after is not None and "session_id" not in (inst_after.get("config") or {})


def test_non_reset_demo_reseed_bumps_epoch_and_clears_pending_auth(tmp_path: Path) -> None:
    _, rt = _server(tmp_path)
    rt.activate_demo_mode(reset=False)
    rt.store_pending_eb_auth("demo_bank_es", "synthetic-state", demo=True)
    rt._demo_secrets.set_secret("custom_demo", "token", "keep-on-reseed")
    epoch_before = rt._restore_epoch[True]
    # Simulate an outdated demo DB version; non-reset reseed must wipe pending auth and bump epoch.
    rt.repo.set_user_version(0)
    rt.activate_demo_mode(reset=False)
    assert rt._restore_epoch[True] == epoch_before + 1
    with pytest.raises(ValueError, match="No active Enable Banking authorization session"):
        rt.acquire_pending_eb_auth("demo_bank_es", "synthetic-state", demo=True)
    assert rt._demo_secrets.get_secret("custom_demo", "token") == "keep-on-reseed"


def test_symlink_lock_rejected_and_posix_mode_is_0600(tmp_path: Path) -> None:
    db = tmp_path / "ledger.db"
    lock_path = tmp_path / "ledger.db.lock"

    held = acquire_ledger_lock(db, exclusive=False, busy_message="busy")
    held.close()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.lstat(lock_path).st_mode) == 0o600
    lock_path.unlink()

    target = tmp_path / "target.db"
    target.write_bytes(b"")
    try:
        lock_path.symlink_to(target)
    except OSError:
        pytest.skip("Platform does not permit creating symlinks in temp dir")
    with pytest.raises(OSError) as exc_info:
        acquire_ledger_lock(db, exclusive=False, busy_message="busy")
    assert exc_info.value.errno == errno.ELOOP


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fcntl semantics; Windows never opens the lock file itself")
def test_sibling_lock_survives_first_creation_of_the_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the creating fd must not drop a lock that a sibling thread took on the new file meanwhile."""
    db = tmp_path / "ledger.db"
    created, sibling_locked = threading.Event(), threading.Event()
    real_fchmod = os.fchmod

    def _pause_before_close(fd: int, mode: int) -> None:
        real_fchmod(fd, mode)
        created.set()
        # Returns at once if the sibling can lock the half-created file; times out when it is kept waiting.
        sibling_locked.wait(timeout=0.5)

    monkeypatch.setattr("financial_planner.util.ledger_lock.os.fchmod", _pause_before_close)
    held: list[sqlite3.Connection] = []

    def _lock_as_sibling() -> None:
        held.append(acquire_ledger_lock(db, exclusive=True, busy_message="busy"))
        sibling_locked.set()

    creator = threading.Thread(target=_prepare_lock_path, args=(tmp_path / "ledger.db.lock",), daemon=True)
    sibling = threading.Thread(target=_lock_as_sibling, daemon=True)
    creator.start()
    assert created.wait(timeout=5.0)
    sibling.start()
    creator.join(timeout=5.0)
    sibling.join(timeout=5.0)
    assert not creator.is_alive() and not sibling.is_alive()
    assert len(held) == 1

    # Only another process can see a dropped `fcntl` lock: SQLite still tracks it inside this one.
    probe = (
        "import sys, pathlib, financial_planner.util.ledger_lock as l\n"
        "try:\n"
        "    l.acquire_ledger_lock(pathlib.Path(sys.argv[1]), exclusive=True, busy_message='busy')\n"
        "    print('acquired')\n"
        "except l.LedgerBusyError:\n"
        "    print('refused')\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", probe, str(db)], capture_output=True, text=True, timeout=30, check=False
        )
    finally:
        held[0].close()
    assert result.stdout.strip() == "refused", result.stderr
    assert _free(db)


def test_extended_busy_and_other_sqlite_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Extended SQLITE_BUSY_* codes map to LedgerBusyError; disk errors surface untouched."""

    class _FakeConn:
        def __init__(self, code: int, msg: str) -> None:
            self.code = code
            self.msg = msg
            self.closed = False

        def execute(self, _sql: str) -> None:
            exc = sqlite3.OperationalError(self.msg)
            exc.sqlite_errorcode = self.code
            raise exc

        def close(self) -> None:
            self.closed = True

    busy_conn = _FakeConn(sqlite3.SQLITE_BUSY_SNAPSHOT, "database is locked")
    monkeypatch.setattr("financial_planner.util.ledger_lock.sqlite3.connect", lambda *_a, **_k: busy_conn)
    with pytest.raises(LedgerBusyError, match="busy"):
        acquire_ledger_lock(tmp_path / "ledger.db", exclusive=False, busy_message="busy")
    assert busy_conn.closed

    io_conn = _FakeConn(sqlite3.SQLITE_IOERR, "disk I/O error")
    monkeypatch.setattr("financial_planner.util.ledger_lock.sqlite3.connect", lambda *_a, **_k: io_conn)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        acquire_ledger_lock(tmp_path / "ledger.db", exclusive=False, busy_message="busy")
    assert io_conn.closed

    class _PlainOpErrorConn:
        def __init__(self) -> None:
            self.closed = False

        def execute(self, _sql: str) -> None:
            # OperationalError constructed in Python without sqlite_errorcode must propagate unchanged.
            raise sqlite3.OperationalError("plain operational error")

        def close(self) -> None:
            self.closed = True

    plain_conn = _PlainOpErrorConn()
    monkeypatch.setattr("financial_planner.util.ledger_lock.sqlite3.connect", lambda *_a, **_k: plain_conn)
    with pytest.raises(sqlite3.OperationalError, match="plain operational error"):
        acquire_ledger_lock(tmp_path / "ledger.db", exclusive=False, busy_message="busy")
    assert plain_conn.closed
