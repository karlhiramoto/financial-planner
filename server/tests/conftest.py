"""Shared pytest fixtures for the server test suite.

Fixture names are deliberately specific (``ledger_repo``, ``memory_secrets``, ``live_app``,
``demo_app``) so they never shadow the local ``repo``/``secrets``/``demo_server`` variables and
fixtures that existing modules define. Helper builders live in ``factories.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastmcp import FastMCP

from financial_planner.db.repository import LedgerRepository
from financial_planner.main import AppRuntime, create_server
from financial_planner.secrets import MemorySecretStore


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
