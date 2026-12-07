"""SimpleFIN account lifecycle parity with Plaid / Enable Banking.

Accounts that disappear from a clean (error-free, well-formed) SimpleFIN ``/accounts`` response
are closed or unlinked: they must go inactive so their last balance stops counting toward net
worth, while preserving ``institution_locked`` rows, other institutions' accounts, and
``dedup_group`` primary invariants on deactivation and reactivation. Partial responses (non-empty
``errors``, including non-list or whitespace-only entries), malformed ``accounts`` payloads, and
empty responses must never deactivate anything.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from financial_planner.connectors.base import SyncResult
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

SECOND_INST: dict[str, Any] = {
    "id": "sf_bank_two",
    "name": "Second Demo SimpleFIN Bank",
    "connector_type": "simplefin",
    "country_group": "US",
    "config": {},
}

SIBLING_INST: dict[str, Any] = {
    "id": "manual_sib",
    "name": "Demo Manual Sibling Bank",
    "connector_type": "statement_imports",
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


async def _sync(
    repo: LedgerRepository,
    accounts: Any,
    errors: Any = None,
    *,
    inst: dict[str, Any] = INST,
) -> SyncResult:
    secrets = MemorySecretStore()
    secrets.set_secret(inst["id"], "access_url", "https://user:pass@bridge.example.invalid/simplefin")
    payload: dict[str, Any] = {
        "errors": [] if errors is None else errors,
        "accounts": accounts,
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/accounts"):
            return httpx.Response(200, json=payload)
        return httpx.Response(404)

    return await SimpleFinConnector(secrets, http_transport=httpx.MockTransport(handler)).sync(inst, repo)


def _active_by_name(repo: LedgerRepository, institution_id: str = INST["id"]) -> dict[str, bool]:
    with repo.connect() as conn:
        rows = conn.execute(
            "SELECT name, active FROM accounts WHERE institution_id = ?",
            (institution_id,),
        ).fetchall()
    return {str(r["name"]): bool(r["active"]) for r in rows}


def _account_by_name(repo: LedgerRepository, name: str, institution_id: str = INST["id"]) -> dict[str, Any]:
    with repo.connect() as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE institution_id = ? AND name = ?",
            (institution_id, name),
        ).fetchone()
    assert row is not None, f"Account {name!r} not found under {institution_id!r}"
    item = dict(row)
    item["active"] = bool(item["active"])
    item["is_dedup_primary"] = bool(item["is_dedup_primary"])
    item["institution_locked"] = bool(item["institution_locked"])
    return item


async def test_clean_response_deactivates_missing_and_reactivates_returning(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf.db")
    repo.upsert_institution(INST)
    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")
    savings = _acct("sf_sav_0002", "Demo Savings", "200.00")

    res1 = await _sync(repo, [checking, savings])
    assert res1.status == "ok"
    assert res1.warnings == []
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}

    res2 = await _sync(repo, [checking])
    assert res2.status == "ok"
    assert res2.warnings == []
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": False}

    res3 = await _sync(repo, [checking, savings])
    assert res3.status == "ok"
    assert res3.warnings == []
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}


async def test_clean_sync_preserves_institution_locked_and_other_institution_accounts(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf_scope.db")
    repo.upsert_institution(INST)
    repo.upsert_institution(SECOND_INST)
    repo.upsert_institution(SIBLING_INST)

    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")
    savings = _acct("sf_sav_0002", "Demo Savings", "200.00")
    other_checking = _acct("sf_other_0009", "Second Bank Checking", "350.00")

    assert (await _sync(repo, [checking, savings], inst=INST)).status == "ok"
    assert (await _sync(repo, [other_checking], inst=SECOND_INST)).status == "ok"

    # Reassigned/locked account attached to sf_bank (institution_locked=1) must survive clean syncs.
    repo.upsert_account(
        {
            "id": "manual_sib:locked_stmt_01",
            "institution_id": INST["id"],
            "origin_institution_id": SIBLING_INST["id"],
            "name": "Locked Statement Account",
            "account_type": "savings",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 500.0,
            "institution_locked": True,
        }
    )
    locked = repo.get_account("manual_sib:locked_stmt_01")
    assert locked is not None and locked["institution_locked"] is True

    res = await _sync(repo, [checking], inst=INST)
    assert res.status == "ok"
    assert _active_by_name(repo, INST["id"]) == {
        "Demo Checking": True,
        "Demo Savings": False,
        "Locked Statement Account": True,
    }
    assert _active_by_name(repo, SECOND_INST["id"]) == {"Second Bank Checking": True}


async def test_partial_response_with_errors_never_deactivates(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf.db")
    repo.upsert_institution(INST)
    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")
    savings = _acct("sf_sav_0002", "Demo Savings", "200.00")

    assert (await _sync(repo, [checking, savings])).status == "ok"
    res = await _sync(repo, [checking], errors=["Connection to Demo Savings Bank failed"])
    assert res.status == "ok"
    assert any("Connection to Demo Savings Bank failed" in w for w in res.warnings)
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}


async def test_non_list_and_whitespace_errors_suppress_deactivation_with_clean_warnings(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf_err_shapes.db")
    repo.upsert_institution(INST)
    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")
    savings = _acct("sf_sav_0002", "Demo Savings", "200.00")

    assert (await _sync(repo, [checking, savings])).status == "ok"

    # 1. Non-list string error must be treated as a single warning (not iterated char-by-char).
    res_str = await _sync(repo, [checking], errors="Connection to Demo Savings Bank timed out")
    assert res_str.status == "ok"
    assert res_str.warnings == ["Connection to Demo Savings Bank timed out"]
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}

    # 2. Non-list dict error must be treated as a single scrubbed warning and suppress deactivation.
    res_dict = await _sync(
        repo,
        [checking],
        errors={
            "code": "upstream_timeout",
            "detail": "https://user:pass@bridge.example.invalid/simplefin",
        },
    )
    assert res_dict.status == "ok"
    assert len(res_dict.warnings) == 1
    assert "upstream_timeout" in res_dict.warnings[0]
    assert "pass" not in res_dict.warnings[0]
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}

    # 3. Whitespace-only items still suppress deactivation while emitting clean non-blank warnings.
    res_ws = await _sync(repo, [checking], errors=["   ", "\t\n"])
    assert res_ws.status == "ok"
    assert len(res_ws.warnings) == 1
    assert all(w.strip() for w in res_ws.warnings)
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}


async def test_empty_response_never_deactivates(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf.db")
    repo.upsert_institution(INST)
    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")

    assert (await _sync(repo, [checking])).status == "ok"
    assert (await _sync(repo, [])).status == "ok"
    assert _active_by_name(repo) == {"Demo Checking": True}


async def test_malformed_accounts_never_deactivate_and_emit_zero_pii_warning(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sf_malformed.db")
    repo.upsert_institution(INST)
    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")
    savings = _acct("sf_sav_0002", "Demo Savings", "200.00")

    assert (await _sync(repo, [checking, savings])).status == "ok"

    # 1. All-malformed list (non-dict, missing id, whitespace id)
    res_all = await _sync(
        repo,
        [
            "not-a-dict",
            {"name": "Synthetic Private Bank 99887766", "balance": "99999.00"},
            {"id": "   ", "name": "Another Synthetic 11223344", "balance": "12345.00"},
        ],
    )
    assert res_all.status == "ok"
    assert res_all.accounts_updated == 0
    assert len(res_all.warnings) == 1
    assert "3 malformed" in res_all.warnings[0]
    for leaked in ("Synthetic Private", "99887766", "11223344", "99999", "not-a-dict"):
        assert leaked not in res_all.warnings[0]
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}

    # 2. Non-list accounts field
    res_non_list = await _sync(repo, {"sf_chk_0001": checking})
    assert res_non_list.status == "ok"
    assert res_non_list.accounts_updated == 0
    assert len(res_non_list.warnings) == 1
    assert "not a list" in res_non_list.warnings[0]
    assert "sf_chk_0001" not in res_non_list.warnings[0]
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}

    # 3. Mixed valid + non-dict entry: valid account updates, missing account is NOT deactivated.
    res_mixed_type = await _sync(repo, [_acct("sf_chk_0001", "Demo Checking", "150.00"), "corrupt-entry"])
    assert res_mixed_type.status == "ok"
    assert res_mixed_type.accounts_updated == 1
    assert len(res_mixed_type.warnings) == 1
    assert "1 malformed" in res_mixed_type.warnings[0]
    assert "corrupt-entry" not in res_mixed_type.warnings[0]
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}
    assert _account_by_name(repo, "Demo Checking")["balance_local"] == pytest.approx(150.0)

    # 4. Mixed valid + empty-id dict entry: valid account updates, missing account is NOT deactivated.
    res_mixed_id = await _sync(
        repo,
        [
            _acct("sf_chk_0001", "Demo Checking", "175.00"),
            {"id": "", "name": "Hidden Synthetic 55443322", "balance": "500.00"},
        ],
    )
    assert res_mixed_id.status == "ok"
    assert res_mixed_id.accounts_updated == 1
    assert len(res_mixed_id.warnings) == 1
    assert "1 malformed" in res_mixed_id.warnings[0]
    assert "Hidden Synthetic" not in res_mixed_id.warnings[0]
    assert "55443322" not in res_mixed_id.warnings[0]
    assert _active_by_name(repo) == {"Demo Checking": True, "Demo Savings": True}
    assert _account_by_name(repo, "Demo Checking")["balance_local"] == pytest.approx(175.0)


async def test_dedup_group_reactivation_preserves_primary_invariants(tmp_path: Path) -> None:
    """Cover both branches of ``prepare_account_reactivation``:

    (a) Demoting a returning inactive primary when a sibling is already active primary
        (preventing ``sqlite3.IntegrityError`` on ``idx_accounts_dedup_primary``).
    (b) Promoting a returning inactive non-primary back to ``is_dedup_primary=1`` once
        the sibling primary has been deactivated/deleted.
    """
    repo = LedgerRepository(tmp_path / "sf_dedup.db")
    repo.upsert_institution(INST)
    repo.upsert_institution(SIBLING_INST)

    checking = _acct("sf_chk_0001", "Demo Checking", "100.00")
    savings = _acct("sf_sav_0002", "Demo Savings", "200.00")
    reserve = _acct("sf_res_0003", "Demo Reserve", "300.00")
    assert (await _sync(repo, [checking, savings, reserve])).status == "ok"

    sav_id = _account_by_name(repo, "Demo Savings")["id"]
    res_id = _account_by_name(repo, "Demo Reserve")["id"]

    # Configure two dedup groups:
    # - "grp_shared": Demo Savings (primary=1) + active sibling manual_sib:sav (primary=0)
    # - "grp_solo":   Demo Reserve (primary=1) alone initially (sibling added while inactive)
    with repo.immediate_transaction() as conn:
        conn.execute(
            "UPDATE accounts SET dedup_group = 'grp_shared', is_dedup_primary = 1 WHERE id = ?",
            (sav_id,),
        )
        conn.execute(
            "UPDATE accounts SET dedup_group = 'grp_solo', is_dedup_primary = 1 WHERE id = ?",
            (res_id,),
        )
    repo.upsert_account(
        {
            "id": "manual_sib:sav",
            "institution_id": SIBLING_INST["id"],
            "name": "Sibling Savings",
            "account_type": "savings",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 200.0,
            "dedup_group": "grp_shared",
            "is_dedup_primary": False,
        }
    )

    # Clean sync drops Demo Savings and Demo Reserve:
    # - In "grp_shared", manual_sib:sav is promoted to primary=1 and Demo Savings demoted to primary=0.
    # - In "grp_solo", no other active member exists so Demo Reserve stays inactive with primary=1.
    assert (await _sync(repo, [checking])).status == "ok"

    sav_inactive = repo.get_account(sav_id)
    sib_sav = repo.get_account("manual_sib:sav")
    res_inactive = repo.get_account(res_id)
    assert sav_inactive is not None and sav_inactive["active"] is False and sav_inactive["is_dedup_primary"] is False
    assert sib_sav is not None and sib_sav["active"] is True and sib_sav["is_dedup_primary"] is True
    assert res_inactive is not None and res_inactive["active"] is False and res_inactive["is_dedup_primary"] is True

    # While Demo Reserve is inactive (with is_dedup_primary=1), a sibling becomes active primary in "grp_solo".
    repo.upsert_account(
        {
            "id": "manual_sib:res",
            "institution_id": SIBLING_INST["id"],
            "name": "Sibling Reserve",
            "account_type": "savings",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 300.0,
            "dedup_group": "grp_solo",
            "is_dedup_primary": True,
        }
    )

    # Mode (a): Both SimpleFIN accounts return while siblings are active primaries.
    # Without prepare_account_reactivation, reactivating Demo Reserve raises IntegrityError on idx_accounts_dedup_primary.
    react_res = await _sync(repo, [checking, savings, reserve])
    assert react_res.status == "ok"
    assert react_res.error is None

    sav_re = repo.get_account(sav_id)
    sib_sav_re = repo.get_account("manual_sib:sav")
    res_re = repo.get_account(res_id)
    sib_res_re = repo.get_account("manual_sib:res")
    assert sav_re is not None and sav_re["active"] is True and sav_re["is_dedup_primary"] is False
    assert sib_sav_re is not None and sib_sav_re["active"] is True and sib_sav_re["is_dedup_primary"] is True
    assert res_re is not None and res_re["active"] is True and res_re["is_dedup_primary"] is False
    assert sib_res_re is not None and sib_res_re["active"] is True and sib_res_re["is_dedup_primary"] is True

    # Mode (b): Demo Savings disappears (stays active=0, is_dedup_primary=0), sibling is deleted,
    # and Demo Savings returns — prepare_account_reactivation must promote it back to is_dedup_primary=1.
    assert (await _sync(repo, [checking, reserve])).status == "ok"
    sav_gone = repo.get_account(sav_id)
    assert sav_gone is not None and sav_gone["active"] is False and sav_gone["is_dedup_primary"] is False

    deleted, _ = repo.delete_institution(SIBLING_INST["id"])
    assert deleted is True

    promo_res = await _sync(repo, [checking, savings, reserve])
    assert promo_res.status == "ok"
    sav_promoted = repo.get_account(sav_id)
    assert sav_promoted is not None and sav_promoted["active"] is True and sav_promoted["is_dedup_primary"] is True
