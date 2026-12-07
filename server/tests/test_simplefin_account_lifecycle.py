"""SimpleFIN account lifecycle parity with Plaid / Enable Banking.

Accounts that disappear from a clean (error-free) SimpleFIN ``/accounts`` response are closed
or unlinked: they must go inactive so their last balance stops counting toward net worth.
Partial responses (non-empty ``errors``) must never deactivate anything, and a returning
account is reactivated.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from financial_planner.connectors.simplefin import SimpleFinConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.secrets import MemorySecretStore

INST: dict[str, Any] = {
    "id": "sf_bank",
    "name": "Demo SimpleFIN Bank",
    "connector_type": "simplefin",
    "country_group": "US",
    "config": {},
}


def _acct(raw_id: str, name: str, balance: str) -> dict[str, Any]:
    return {
        "id": raw_id,
        "name": name,
        "currency": "USD",
        "balance": balance,
        "balance-date": 1796000000,
        "transactions": [],
    }


async def _sync(repo: LedgerRepository, accounts: list[dict[str, Any]], errors: list[str] | None = None) -> str:
    secrets = MemorySecretStore()
    secrets.set_secret(INST["id"], "access_url", "https://user:pass@bridge.example.invalid/simplefin")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/accounts"):
            return httpx.Response(200, json={"errors": errors or [], "accounts": accounts})
        return httpx.Response(404)

    res = await SimpleFinConnector(secrets, http_transport=httpx.MockTransport(handler)).sync(INST, repo)
    return res.status


def _active_by_name(repo: LedgerRepository) -> dict[str, bool]:
    with repo.connect() as conn:
        rows = conn.execute("SELECT name, active FROM accounts WHERE institution_id = ?", (INST["id"],)).fetchall()
    return {str(r["name"]): bool(r["active"]) for r in rows}


async def test_clean_response_deactivates_missing_and_reactivates_returning(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf.db")
    repo.upsert_institution(INST)
    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")
    savings = _acct("sf_sav_0002", "Demo Savings", "200.00")

    assert await _sync(repo, [checking, savings]) == "ok"
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}

    assert await _sync(repo, [checking]) == "ok"
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": False}

    assert await _sync(repo, [checking, savings]) == "ok"
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}


async def test_partial_response_with_errors_never_deactivates(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf.db")
    repo.upsert_institution(INST)
    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")
    savings = _acct("sf_sav_0002", "Demo Savings", "200.00")

    assert await _sync(repo, [checking, savings]) == "ok"
    assert await _sync(repo, [checking], errors=["Connection to Demo Savings Bank failed"]) == "ok"
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}


async def test_empty_response_never_deactivates(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf.db")
    repo.upsert_institution(INST)
    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")

    assert await _sync(repo, [checking]) == "ok"
    assert await _sync(repo, []) == "ok"
    assert _active_by_name(repo) == {"Demo Checking": True}
