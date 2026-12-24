"""Shared pytest fixtures for the server test suite.

Fixture names are deliberately specific (``ledger_repo``, ``memory_secrets``, ``live_app``,
``demo_app``) so they never shadow the local ``repo``/``secrets``/``demo_server`` variables and
fixtures that existing modules define. Helper builders live in ``factories.py``.
"""

from __future__ import annotations

from pathlib import Path

import keyring
import pytest
from fastmcp import FastMCP
from keyring.errors import PasswordDeleteError

from financial_planner import secrets as secrets_mod
from financial_planner.db.repository import LedgerRepository
from financial_planner.main import AppRuntime, create_server
from financial_planner.secrets import MemorySecretStore


@pytest.fixture(autouse=True)
def _isolate_os_keyring(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Prevent any test from accidentally reading, mutating, or prompting the host OS Keyring."""
    ephemeral: dict[tuple[str, str], str] = {}

    class _EphemeralTestKeyring:
        def get_password(self, service_name: str, username: str) -> str | None:
            return ephemeral.get((service_name, username))

        def set_password(self, service_name: str, username: str, password: str) -> None:
            ephemeral[(service_name, username)] = password

        def delete_password(self, service_name: str, username: str) -> None:
            if (service_name, username) not in ephemeral:
                raise PasswordDeleteError("Not found")
            del ephemeral[(service_name, username)]

    backend = _EphemeralTestKeyring()
    state_dir = tmp_path / "keyring_state"
    monkeypatch.setattr(secrets_mod, "_default_keyring_state_dir", lambda: state_dir)
    monkeypatch.setattr(keyring, "get_keyring", lambda: backend)
    monkeypatch.setattr(keyring, "get_password", backend.get_password)
    monkeypatch.setattr(keyring, "set_password", backend.set_password)
    monkeypatch.setattr(keyring, "delete_password", backend.delete_password)


@pytest.fixture
def ledger_repo(tmp_path: Path) -> LedgerRepository:
    """Fresh, empty SQLite ledger in an isolated ``tmp_path`` subdirectory (no FX rates or seed rows)."""
    return LedgerRepository(tmp_path / "ledger" / "ledger.db")


@pytest.fixture
def memory_secrets() -> MemorySecretStore:
    """In-memory secret store so tests never touch the OS keyring."""
    return MemorySecretStore()


@pytest.fixture
def live_app(tmp_path: Path, memory_secrets: MemorySecretStore) -> tuple[FastMCP, AppRuntime]:
    """``(mcp, runtime)`` for a live-mode server in an isolated data dir wired to ``memory_secrets``."""
    return create_server(data_dir=tmp_path / "live_app", demo=False, secret_store=memory_secrets)


@pytest.fixture
def demo_app(tmp_path: Path) -> tuple[FastMCP, AppRuntime]:
    """``(mcp, runtime)`` for a demo-mode server seeded with synthetic data in its own data dir and secret store."""
    return create_server(data_dir=tmp_path / "demo_app", demo=True, secret_store=MemorySecretStore())
