"""`tools.auth_flows._apply_plaid_link_to_config`: the shared Plaid link-completion config transition.

Both `app_plaid_complete_link` paths (manual `public_token` exchange and Hosted Link) used to repeat this
transition inline. The two reference functions below are verbatim copies of those inline blocks; the
differential test pins the helper to them, including the key order of the persisted `config_json`.
"""

from __future__ import annotations

import copy
import itertools
import json
from typing import Any

import pytest

from factories import make_institution
from financial_planner.connectors.plaid import DEFAULT_PLAID_ENVIRONMENT, is_canonical_plaid_origin
from financial_planner.db.repository import LedgerRepository
from financial_planner.tools.auth_flows import _PLAID_LINK_UPDATE_SQL, _apply_plaid_link_to_config


def _reference_manual(latest_cfg: dict[str, Any], exchanged: dict[str, Any], inferred_env: str) -> bool:
    """Verbatim pre-refactor manual `public_token` block."""
    prev_item_id = str(latest_cfg.get("plaid_item_id") or "").strip()
    prev_env = (
        str(latest_cfg.get("environment") or DEFAULT_PLAID_ENVIRONMENT).strip().lower()
        or DEFAULT_PLAID_ENVIRONMENT
    )
    new_item_id = str(exchanged.get("item_id") or "").strip()
    item_changed = (not new_item_id) or (new_item_id != prev_item_id) or (inferred_env != prev_env)
    latest_cfg["environment"] = inferred_env
    if new_item_id:
        latest_cfg["plaid_item_id"] = new_item_id
    elif item_changed:
        latest_cfg.pop("plaid_item_id", None)
    if item_changed:
        latest_cfg.pop("transactions_cursor", None)
        latest_cfg.pop("plaid_institution_name", None)
        latest_cfg.pop("pending_residual_cash_reconcile", None)
    if inferred_env != prev_env and is_canonical_plaid_origin(latest_cfg.get("api_base_url")):
        latest_cfg.pop("api_base_url", None)
    return item_changed


def _reference_hosted(
    latest_cfg: dict[str, Any],
    exchanged: dict[str, Any],
    pending_env: str,
    pending: dict[str, Any],
    linked_bank_name: Any,
) -> bool:
    """Verbatim pre-refactor Hosted Link block."""
    prev_item_id = str(latest_cfg.get("plaid_item_id") or "").strip()
    prev_env = (
        str(latest_cfg.get("environment") or DEFAULT_PLAID_ENVIRONMENT).strip().lower()
        or DEFAULT_PLAID_ENVIRONMENT
    )
    new_item_id = str(exchanged.get("item_id") or "").strip()
    item_changed = (not new_item_id) or (new_item_id != prev_item_id) or (pending_env != prev_env)
    latest_cfg["environment"] = pending_env
    if pending.get("country_codes"):
        latest_cfg["country_codes"] = list(pending["country_codes"])
    if new_item_id:
        latest_cfg["plaid_item_id"] = new_item_id
    elif item_changed:
        latest_cfg.pop("plaid_item_id", None)
    if linked_bank_name:
        latest_cfg["plaid_institution_name"] = linked_bank_name
    elif item_changed:
        latest_cfg.pop("plaid_institution_name", None)
    if item_changed:
        latest_cfg.pop("transactions_cursor", None)
        latest_cfg.pop("pending_residual_cash_reconcile", None)
    if pending_env != prev_env and is_canonical_plaid_origin(latest_cfg.get("api_base_url")):
        latest_cfg.pop("api_base_url", None)
    return item_changed


_ITEM_STATE: dict[str, Any] = {
    "transactions_cursor": "cursor-synthetic",
    "plaid_institution_name": "Synthetic Bank",
    "pending_residual_cash_reconcile": True,
}
STARTING_CONFIGS: tuple[dict[str, Any], ...] = (
    {},
    {"label": "kept"},
    {"environment": "sandbox", "plaid_item_id": "item-a", **_ITEM_STATE, "api_base_url": "https://sandbox.plaid.com"},
    {"environment": "production", "plaid_item_id": "item-a", **_ITEM_STATE, "api_base_url": "https://production.plaid.com"},
    {"environment": " Production ", "plaid_item_id": " item-a ", **_ITEM_STATE, "country_codes": ["GB"]},
    {"plaid_item_id": "item-a", "api_base_url": "https://proxy.example.test", **_ITEM_STATE},
    {"environment": "", "plaid_item_id": "", "transactions_cursor": "c"},
    {"environment": "   ", "plaid_item_id": "item-a", **_ITEM_STATE},
)
EXCHANGED_ITEM_IDS: tuple[Any, ...] = ("item-a", " item-a ", "item-b", "", None)
ENVIRONMENTS: tuple[str, ...] = ("sandbox", "production")
COUNTRY_CODES: tuple[Any, ...] = (None, [], ["US", "CA"])
BANK_NAMES: tuple[Any, ...] = (None, "", "Synthetic Credit Union")


def _persisted(cfg: dict[str, Any]) -> str:
    return json.dumps(cfg)


@pytest.mark.parametrize("start", STARTING_CONFIGS, ids=[f"cfg{i}" for i in range(len(STARTING_CONFIGS))])
def test_manual_path_matches_pre_refactor_block(start: dict[str, Any]) -> None:
    for item_id, env in itertools.product(EXCHANGED_ITEM_IDS, ENVIRONMENTS):
        expected_cfg = copy.deepcopy(start)
        expected_changed = _reference_manual(expected_cfg, {"item_id": item_id}, env)
        actual_cfg = copy.deepcopy(start)
        actual_changed = _apply_plaid_link_to_config(actual_cfg, exchanged_item_id=item_id, environment=env)
        assert (actual_changed, _persisted(actual_cfg)) == (expected_changed, _persisted(expected_cfg)), (item_id, env)


@pytest.mark.parametrize("start", STARTING_CONFIGS, ids=[f"cfg{i}" for i in range(len(STARTING_CONFIGS))])
def test_hosted_path_matches_pre_refactor_block(start: dict[str, Any]) -> None:
    for item_id, env, codes, bank in itertools.product(EXCHANGED_ITEM_IDS, ENVIRONMENTS, COUNTRY_CODES, BANK_NAMES):
        pending = {} if codes is None else {"country_codes": codes}
        expected_cfg = copy.deepcopy(start)
        expected_changed = _reference_hosted(expected_cfg, {"item_id": item_id}, env, pending, bank)
        actual_cfg = copy.deepcopy(start)
        actual_changed = _apply_plaid_link_to_config(
            actual_cfg,
            exchanged_item_id=item_id,
            environment=env,
            country_codes=pending.get("country_codes"),
            linked_bank_name=bank,
        )
        assert (actual_changed, _persisted(actual_cfg)) == (expected_changed, _persisted(expected_cfg)), (
            item_id,
            env,
            codes,
            bank,
        )


def test_same_item_and_environment_keeps_item_state() -> None:
    cfg = {"environment": "production", "plaid_item_id": "item-a", **_ITEM_STATE}
    assert _apply_plaid_link_to_config(cfg, exchanged_item_id="item-a", environment="production") is False
    assert cfg == {"environment": "production", "plaid_item_id": "item-a", **_ITEM_STATE}


def test_new_item_drops_item_scoped_state() -> None:
    cfg = {"environment": "production", "plaid_item_id": "item-a", **_ITEM_STATE}
    assert _apply_plaid_link_to_config(cfg, exchanged_item_id="item-b", environment="production") is True
    assert cfg == {"environment": "production", "plaid_item_id": "item-b"}


def test_missing_item_id_counts_as_changed_and_clears_stored_item() -> None:
    cfg = {"environment": "production", "plaid_item_id": "item-a", **_ITEM_STATE}
    assert _apply_plaid_link_to_config(cfg, exchanged_item_id=None, environment="production") is True
    assert cfg == {"environment": "production"}


def test_environment_change_drops_only_canonical_api_base() -> None:
    canonical = {"environment": "sandbox", "plaid_item_id": "item-a", "api_base_url": "https://sandbox.plaid.com"}
    assert _apply_plaid_link_to_config(canonical, exchanged_item_id="item-a", environment="production") is True
    assert "api_base_url" not in canonical
    same_env_new_item = {
        "environment": "sandbox",
        "plaid_item_id": "item-a",
        "api_base_url": "https://sandbox.plaid.com",
    }
    assert _apply_plaid_link_to_config(same_env_new_item, exchanged_item_id="item-b", environment="sandbox") is True
    assert same_env_new_item["api_base_url"] == "https://sandbox.plaid.com"
    custom = {"environment": "sandbox", "plaid_item_id": "item-a", "api_base_url": "https://proxy.example.test"}
    _apply_plaid_link_to_config(custom, exchanged_item_id="item-a", environment="production")
    assert custom["api_base_url"] == "https://proxy.example.test"


def test_reported_bank_name_and_country_codes_are_stored() -> None:
    codes = ["US", "CA"]
    cfg: dict[str, Any] = {}
    _apply_plaid_link_to_config(
        cfg,
        exchanged_item_id="item-a",
        environment="sandbox",
        country_codes=codes,
        linked_bank_name="Synthetic Credit Union",
    )
    assert cfg == {
        "environment": "sandbox",
        "country_codes": ["US", "CA"],
        "plaid_item_id": "item-a",
        "plaid_institution_name": "Synthetic Credit Union",
    }
    assert cfg["country_codes"] is not codes


@pytest.mark.parametrize(
    ("item_changed", "initial_status", "initial_error", "expected_synced_at", "expected_status", "expected_error"),
    [
        pytest.param(False, "ok", None, "2026-12-01T00:00:00Z", "ok", None, id="same-item-ok"),
        pytest.param(
            False, "error", "transient timeout", "2026-12-01T00:00:00Z", "error", "transient timeout", id="same-item-error"
        ),
        pytest.param(
            False, "needs_consent", "ITEM_LOGIN_REQUIRED", "2026-12-01T00:00:00Z", None, None, id="same-item-needs-consent"
        ),
        pytest.param(True, "ok", None, None, None, None, id="changed-item-ok"),
        pytest.param(True, "error", "transient timeout", None, None, None, id="changed-item-error"),
        pytest.param(True, "needs_consent", "ITEM_LOGIN_REQUIRED", None, None, None, id="changed-item-needs-consent"),
    ],
)
def test_plaid_link_update_sql_clears_sync_state_selectively(
    ledger_repo: LedgerRepository,
    item_changed: bool,
    initial_status: str,
    initial_error: str | None,
    expected_synced_at: str | None,
    expected_status: str | None,
    expected_error: str | None,
) -> None:
    """`_PLAID_LINK_UPDATE_SQL` clears all sync state on item change, or only stale `needs_consent` otherwise."""
    make_institution(
        ledger_repo,
        "plaid_inst",
        connector_type="plaid",
        last_synced_at="2026-12-01T00:00:00Z",
        last_sync_status=initial_status,
        last_sync_error=initial_error,
    )
    updated_cfg = {"environment": "production", "plaid_item_id": "item-b"}
    with ledger_repo.immediate_transaction() as conn:
        conn.execute(
            _PLAID_LINK_UPDATE_SQL,
            (json.dumps(updated_cfg), int(item_changed), int(item_changed), int(item_changed), "plaid_inst"),
        )
    row = ledger_repo.get_institution("plaid_inst")
    assert row is not None
    assert row["config"] == updated_cfg
    assert row["last_synced_at"] == expected_synced_at
    assert row["last_sync_status"] == expected_status
    assert row["last_sync_error"] == expected_error
