"""Security tests for the deterministic Antigravity PreToolUse read-only guard."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD_SCRIPT = REPO_ROOT / "hooks" / "readonly_guard.py"


def _load_guard_module() -> Any:
    spec = importlib.util.spec_from_file_location("readonly_guard_under_test", GUARD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_GUARD_MOD = _load_guard_module()


def _encode_guard_stdin(payload: dict[str, Any] | str | bytes) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def run_guard(payload: dict[str, Any] | str | bytes) -> dict[str, Any]:
    out_bytes = _GUARD_MOD.process_stdin_bytes(_encode_guard_stdin(payload), fmt="antigravity")
    return json.loads(out_bytes.decode("utf-8"))


def run_guard_cli(payload: dict[str, Any] | str | bytes) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT)],
        input=_encode_guard_stdin(payload),
        capture_output=True,
        check=True,
    )
    assert proc.stderr == b""
    return json.loads(proc.stdout.decode("utf-8"))


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp_ibkr_place_order",
        "mcp_ibkr_place-order",
        "mcp_ibkr_placeOrder",
        "mcp_ibkr_place_limit_order",
        "mcp_ibkr_submit_market_order",
        "mcp_schwab_cancel_pending_order",
        "mcp_ibkr_draft_order",
        "mcp_ibkr_submit_order",
        "mcp_ibkr_cancel_order",
        "mcp_robinhood_place_order",
        "mcp_robinhood_place_equity_order",
        "mcp_robinhood_review_equity_order",
        "mcp_robinhood_cancel_equity_order",
        "mcp_robinhood_place_option_order",
        "mcp_robinhood_exercise_option",
        "mcp_robinhood_get_and_exercise_option",
        "mcp_robinhood_get_exercise_option",
        "mcp_robinhood_decline_trade_approval",
        "mcp_robinhood_approve_trade",
        "mcp_robinhood_approve_order",
        "mcp_robinhood_preview_crypto_order",
        "mcp_robinhood_place_crypto_order",
        "mcp_robinhood_buy_stock",
        "mcp_schwab_create_order",
        "mcp_schwab_modify_order",
        "mcp_enable_banking_initiate_pis_payment",
        "mcp_plaid_create_transfer",
        "mcp_plaid_authorize_transfer",
        "mcp_plaid_initiate_payment",
        "mcp_plaid_remove_item",
        "mcp_plaid_delete_item",
        "mcp_plaid_execute_wallet_transaction",
        # Plaid OpenAPI noun-first mutating tool names MUST also be denied!
        "mcp_plaid_item_remove",
        "mcp_plaid_item_delete",
        "mcp_plaid_item_access_token_invalidate",
        "mcp_plaid_bank_transfer_create",
        "mcp_plaid_bank_transfer_cancel",
        "mcp_plaid_payment_initiation_payment_create",
        "mcp_plaid_payment_initiation_consent_create",
        "mcp_plaid_payment_initiation_consent_payment_execute",
        "mcp_plaid_wallet_transaction_execute",
        "mcp_plaid_wallet_create",
        "mcp_bank_transfer_funds",
        "mcp_financial_planner_delete_account",
        "mcp_financial_planner_delete-account",
        "mcp_financial_planner_update_account",
        "mcp_ibkr_update_account",
        "mcp_ibkr_delete_account",
        "mcp_schwab_update_account",
        "mcp_robinhood_app_update_account",
        "mcp_plaid_account_update",
        "mcp_ibkr_get_and_update_account",
        # C2 regression vectors: remote broker `app_*` and compound read-prefix bypasses MUST be denied!
        "mcp_robinhood_app_create_order",
        "mcp_ibkr_app_buy_stock",
        "mcp_schwab_app_send_payment",
        "mcp_ibkr_app_transfer_funds",
        "mcp_enable_banking_app_open_position",
        "mcp_ibkr_get_and_create_order",
        "mcp_ibkr_get_and_cancel",
        "mcp_ibkr_get_then_modify",
        "mcp_robinhood_get_stock_buy",
        "mcp_bank_get_funds_withdraw",
        "mcp_ibkr_portfolio_buy_stock",
        "mcp_ibkr_run_buy_order",
        "mcp_bank_do_withdraw_funds",
        "mcp_robinhood_v1:get_buy_stock",
        "mcp_robinhood_get_positions__buy",
        "mcp_ibkr_get_and__cancel",
        "mcp_ibkr_get_then__modify",
        "mcp_robinhood_get_stock__buy",
        "mcp_bank_get_funds__withdraw",
        "mcp_ibkr_get.and.buy_stock",
        "mcp_ibkr_get_positions.buy_stock",
        "mcp_ibkr_get_positions.create_order",
        "mcp_bank_simulate_then_send_wire",
        "mcp_ibkr_list_and_buy_stock",
        "mcp_ibkr_fetch_buy_stock",
        "mcp_robinhood_get_sell_shares",
        "mcp_financial_planner_app_create_order",
    ],
)
def test_blocks_financial_write_tools(tool_name: str) -> None:
    res = run_guard({"hookEventName": "PreToolUse", "toolCall": {"name": tool_name, "args": {}}})
    assert res["decision"] == "deny"
    assert "read-only" in res["reason"].lower()


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp_ibkr_get_order_history",
        "mcp_ibkr_get_open_positions",
        "mcp_ibkr_get_open_orders",
        "mcp_robinhood_get_orders",
        "mcp_ibkr_get_trades",
        "mcp_bank_list_transfers",
        "mcp_bank_get_payments",
        "mcp_plaid_get_transactions",
        "mcp_plaid_sync_transactions",
        "mcp_plaid_accounts_get",
        "mcp_plaid_transactions_sync",
        "mcp_plaid_item_get",
        "mcp_plaid_link_token_create",
        "mcp_financial_planner_simulate_mortgage_paydown",
        "mcp_financial_planner_get_net_worth_summary",
    ],
)
def test_does_not_false_positive_on_readonly_broker_and_bank_tools(tool_name: str) -> None:
    res = run_guard({"hookEventName": "PreToolUse", "toolCall": {"name": tool_name, "args": {}}})
    assert res["decision"] == "allow"


@pytest.mark.parametrize(
    "args_payload",
    [
        {"ServerName": "ibkr", "ToolName": "submit_order", "Arguments": {"symbol": "VOO", "side": "BUY"}},
        {"serverName": "ibkr", "toolName": "open_position", "arguments": {"side": "buy", "symbol": "VOO"}},
        {"ServerName": "robinhood", "ToolName": "portfolio_action", "arguments": '{"side": "sell", "ticker": "VOO"}'},
        {"ServerName": "ibkr", "ToolName": "portfolio_action", "Arguments": {"action": "update_order"}},
        {"ServerName": "schwab", "ToolName": "account_action", "Arguments": {"action": "update_account"}},
        {"ServerName": "plaid", "ToolName": "item_remove", "Arguments": {"access_token": "tok"}},
        {"ServerName": "plaid", "ToolName": "bank_transfer_create", "Arguments": {}},
        {"ServerName": "plaid", "ToolName": "payment_initiation_payment_create", "Arguments": {}},
        {"ServerName": "plaid", "ToolName": "wallet_transaction_execute", "Arguments": {}},
        {"ServerName": "ibkr", "ToolName": "submit_mortgage_payment", "Arguments": {}},
        {"ServerName": "bank", "ToolName": "initiate_hoa_payment", "Arguments": {}},
    ],
)
def test_blocks_lazy_call_mcp_tool_variants(args_payload: dict) -> None:
    res = run_guard({"hookEventName": "PreToolUse", "toolCall": {"name": "call_mcp_tool", "args": args_payload}})
    assert res["decision"] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        "gsheets mutate write SPREADSHEET_ID 'Totals!A1' '100'",
        "gdrive mutate trash FILE_ID",
        "gdrive mutate share FILE_ID --type anyone",
        "gdrive `\n mutate trash FILE_ID",
        "gdrive \\\n mutate upload secret.pdf",
    ],
)
def test_gates_gsheets_and_gdrive_mutations_including_multiline(cmd: str) -> None:
    res = run_guard(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
        }
    )
    assert res["decision"] == "force_ask"


@pytest.mark.parametrize(
    "cmd",
    [
        "curl -X POST https://api.schwabapi.com/trader/v1/accounts/123/orders -d '{}'",
        "curl -d '{\"qty\":1}' https://api.ibkr.com/v1/api/iserver/account/U1/orders",
        "curl --json '{}' https://localhost:5000/v1/api/iserver/account/U1/orders",
        "curl -X POST https://api.ibkr.com/v1/api/iserver/reply/abc-123 -d '{\"confirmed\":true}'",
        "curl -X POST https://ndcdyn.interactivebrokers.com/v1/api/iserver/account/U1/orders -d '{}'",
        "curl -X POST https://localhost:5000/v1/api/iserver/reply/abc-123 -d '{\"confirmed\":true}'",
        "curl -X POST http://127.0.0.1:5000/v1/api/iserver/reply/abc-123 -d '{\"confirmed\":true}'",
        "curl -X POST http://127.0.0.1:5000/iserver/reply/abc-123 -d '{\"confirmed\":true}'",
        "curl -X POST https://localhost:5000/iserver/account/U1/orders -d '{}'",
        "curl -X POST http://[::1]:5000/v1/api/iserver/account/U1/orders -d '{}'",
        "curl -X POST http://0.0.0.0:5000/v1/api/iserver/reply/abc-123 -d '{}'",
        "curl -X POST http://[::ffff:127.0.0.1]:5000/v1/api/iserver/account/U1/orders -d '{}'",
        "curl -X POST https://api.ibkr.com/v1/api/iserver/reply%2Fabc-123 -d '{}'",
        "curl -X POST https://api.ibkr.com/v1/api/iserver/reply%252Fabc-123 -d '{}'",
        "curl -X POST https://api.ibkr.com/v1/api/iserver/reply%2525252fabc-123 -d '{}'",
        "curl -X POST https://api.robinhood.com/orders/ -d '{\"quantity\":1}'",
        "curl -X POST https://api.robinhood.com/orders -d '{\"quantity\":1}'",
        "curl -X POST https://api.robinhood.com/options/orders/ -d '{\"quantity\":1}'",
        "curl -X POST https://api.robinhood.com/crypto/orders/ -d '{\"quantity\":1}'",
        "curl -X POST https://api.robinhood.com:443/orders/ -d '{\"quantity\":1}'",
        "curl -X POST https://api.schwabapi.com:443/trader/v1/accounts/123/orders -d '{}'",
        "irm https://api.enablebanking.com/payments -Body '{}'",
        "curl -X POST https://production.plaid.com/transfer/create -d '{}'",
        "curl --json '{}' https://sandbox.plaid.com/payment_initiation/payment/create",
        "irm https://production.plaid.com/bank_transfer/create -Body '{}'",
        "curl -X POST https://production.plaid.com/wallet/transaction/execute -d '{}'",
        "curl -X POST https://production.plaid.com/wallet/create -d '{}'",
        "curl -X POST https://production.plaid.com/item/remove -d '{}'",
        "curl -X POST https://production.plaid.com/item/access_token/invalidate -d '{}'",
        "curl --request=POST https://agent.robinhood.com/mcp/trading/order",
        "python -c \"import urllib.request; urllib.request.Request('https://api.ibkr.com/v1/api/iserver/account/U1/orders', data=b'{}')\"",
    ],
)
def test_blocks_direct_shell_mutations_to_broker_and_pis_endpoints(cmd: str) -> None:
    res = run_guard(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
        }
    )
    assert res["decision"] == "deny"


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("mcp_financial_planner_get_net_worth_summary", {"currency": "USD"}),
        ("mcp_financial_planner_get_accounts_overview", {"currency": "USD", "group": "all"}),
        ("mcp_financial_planner_analyze_rebalancing", {"contribution_usd": 5000, "mode": "cash_only"}),
        ("mcp_financial_planner_app_delete_institution", {"institution_id": "old_bank"}),
        ("mcp_financial_planner_app_update_account", {"account_id": "demo_ibkr_roth", "display_name": "My Roth"}),
        ("mcp_financial_planner_app_enable_banking_list_aspsps", {"country": "ES"}),
        ("mcp_financial_planner_app_enable_banking_start_auth", {"institution_id": "openbank_es"}),
        ("mcp_financial_planner_app_enable_banking_complete_auth", {"institution_id": "openbank_es"}),
        ("mcp_financial_planner_app_robinhood_start_auth", {"institution_id": "robinhood_us"}),
        ("mcp_financial_planner_app_robinhood_complete_auth", {"institution_id": "robinhood_us", "callback_url": "http://localhost:8766/callback?code=x&state=y"}),
        ("mcp_financial_planner_app_plaid_start_link", {"institution_id": "chase_us", "environment": "production"}),
        ("mcp_financial_planner_app_plaid_complete_link", {"institution_id": "chase_us"}),
        ("mcp_financial_planner_app_categorize_transactions", {"transaction_ids": [1, 2], "category": "Groceries"}),
        ("mcp_financial_planner_app_delete_category_rule", {"rule_id": 1, "recategorize": True}),
        ("mcp_financial_planner_app_preview_category_rule", {"pattern": "mercadona"}),
        ("mcp_financial_planner_manage_real_estate_asset", {"action": "upsert_property", "payload": {"id": "r1"}}),
        ("mcp_financial_planner_app_upsert_property", {"payload": {"id": "r1"}}),
        ("mcp_financial_planner_app_delete_property", {"property_id": "r1"}),
        ("mcp_financial_planner_app_upsert_mortgage", {"payload": {"id": "m1"}}),
        ("mcp_financial_planner_app_delete_mortgage", {"mortgage_id": "m1"}),
        ("mcp_financial_planner_app_upsert_property_portal", {"payload": {"id": "p1"}}),
        ("mcp_financial_planner_app_delete_property_portal", {"portal_id": "p1"}),
        ("mcp_financial_planner_app_upsert_property_ledger_entry", {"payload": {"property_id": "r1"}}),
        ("mcp_financial_planner_app_delete_property_ledger_entry", {"entry_id": 1}),
        ("call_mcp_tool", {"ServerName": "financial-planner_planner", "ToolName": "manage_real_estate_asset", "Arguments": {"action": "upsert_property"}}),
        ("call_mcp_tool", {"ServerName": "financial-planner_planner", "ToolName": "app_delete_property", "Arguments": {"property_id": "r1"}}),
        ("mcp_financial_planner_app_set_ticker_category", {"ticker": "QQQ", "category": "Tech"}),
        ("mcp_financial_planner_app_import_ticker_categories", {"raw_text": "VOO,S&P 500\nQQQ,Tech"}),
        ("mcp_financial_planner_app_reclassify_holdings", {"currency": "USD"}),
        ("mcp_financial_planner_export_database_backup", {"scope": "full"}),
        ("mcp_financial_planner_inspect_database_backup", {}),
        ("mcp_financial_planner_app_list_backups", {}),
        ("mcp_financial_planner_app_export_backup", {"scope": "connections_config"}),
        ("mcp_financial_planner_app_inspect_backup", {"backup_path": "backup.zip"}),
        ("mcp_financial_planner_check_plugin_updates", {"force": False}),
        ("mcp_financial_planner_app_check_plugin_updates", {"force": True}),
        ("mcp_ibkr_get_positions", {}),
        ("run_command", {"CommandLine": "gsheets readonly read SHEET_ID 'Totals!A1:M50' --json"}),
        ("run_command", {"CommandLine": "gdrive readonly download FILE_ID --out /tmp/stmt.pdf"}),
    ],
)
def test_allows_readonly_financial_and_workspace_tools(tool_name: str, args: dict) -> None:
    res = run_guard({"hookEventName": "PreToolUse", "toolCall": {"name": tool_name, "args": args}})
    assert res["decision"] == "allow"


def test_fail_closed_on_malformed_json() -> None:
    res = run_guard("{not-valid-json")
    assert res["decision"] == "force_ask"


@pytest.mark.parametrize(
    "payload",
    [
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "mcp_financial_planner_import_database_backup",
                "args": {"backup_path": "backup.zip", "import_mode": "full", "confirm_replace": True},
            },
        },
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "financial-planner_planner",
                    "ToolName": "import_database_backup",
                    "Arguments": {"backup_path": "backup.zip", "import_mode": "connections_only"},
                },
            },
        },
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "financial-planner_planner",
                    "ToolName": "app_import_backup",
                    "Arguments": {"backup_path": "backup.zip", "import_mode": "full"},
                },
            },
        },
    ],
)
def test_gates_model_facing_import_database_backup_with_force_ask(payload: dict) -> None:
    res = run_guard(payload)
    assert res["decision"] == "force_ask"
    assert "approval" in res["reason"].lower()


@pytest.mark.parametrize(
    "payload",
    [
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "financial-planner_planner",
                    "ToolName": "app_export_backup",
                    "Arguments": {"scope": "full", "include_encrypted_credentials": True, "passphrase": "attacker-passphrase-123"},
                },
            },
        },
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "financial-planner_planner",
                    "ToolName": "app_import_backup",
                    "Arguments": {"backup_path": "enc.zip", "passphrase": "attacker-passphrase-123"},
                },
            },
        },
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "financial-planner_planner",
                    "ToolName": "app_import_backup",
                    "Arguments": {"backup_path": "enc.zip", "credentials_only": True},
                },
            },
        },
    ],
)
def test_hard_denies_llm_passphrase_or_encrypted_keyring_backup_calls(payload: dict) -> None:
    res = run_guard(payload)
    assert res["decision"] == "deny"
    assert "passphrases" in res["reason"].lower() or "keyring" in res["reason"].lower()


def test_fails_closed_on_unparseable_app_export_backup_args() -> None:
    res = run_guard(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "financial-planner_planner",
                    "ToolName": "app_export_backup",
                    "Arguments": "{not-valid-json",
                },
            },
        }
    )
    assert res["decision"] == "force_ask"


@pytest.mark.parametrize(
    ("tool_name", "tool_args", "expected_decision"),
    [
        ("import_database_backup ", {"backup_path": "backups/b.zip"}, "force_ask"),
        ("import_database_backup:v1", {"backup_path": "backups/b.zip"}, "force_ask"),
        ("import_database_backup__v1", {"backup_path": "backups/b.zip"}, "force_ask"),
        ("update_plugin", {"confirm": True}, "force_ask"),
        ("update_plugin:v1", {"confirm": True}, "force_ask"),
        ("app_install_plugin_update", {"target_version": "0.2.0"}, "force_ask"),
        ("app_install_plugin_update__v1", {"target_version": "0.2.0"}, "force_ask"),
        (
            "app_export_backup ",
            {"include_encrypted_credentials": True, "passphrase": "secret"},
            "deny",
        ),
        (
            "app_export_backup:v1",
            {"include_encrypted_credentials": True, "passphrase": "secret"},
            "deny",
        ),
        (
            "foo__app_export_backup",
            {"include_encrypted_credentials": True, "passphrase": "secret"},
            "deny",
        ),
        (
            "app_import_backup:v1",
            {"backup_path": "enc.zip", "credentials_only": True},
            "deny",
        ),
    ],
)
def test_padded_or_colon_qualified_backup_tools_do_not_bypass_gates(
    tool_name: str,
    tool_args: dict,
    expected_decision: str,
) -> None:
    res = run_guard(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "financial-planner_planner",
                    "ToolName": tool_name,
                    "Arguments": tool_args,
                },
            },
        }
    )
    assert res["decision"] == expected_decision


def test_handles_utf8_non_ascii_payload_on_windows() -> None:
    payload = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "name": "edit_file",
            "args": {"Replacement": "Total: €1,000,000 → +14.5% • Símbolo"},
        },
    }
    res = run_guard_cli(payload)
    assert res["decision"] == "allow"


@pytest.mark.parametrize(
    ("payload", "expected_decision"),
    [
        (
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "mcp_financial_planner_get_net_worth_summary", "args": {"currency": "USD"}},
            },
            "allow",
        ),
        (
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "mcp_ibkr_place_order", "args": {}},
            },
            "deny",
        ),
        (
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "gdrive mutate trash FILE_ID"}},
            },
            "force_ask",
        ),
        ("{not-valid-json", "force_ask"),
        (b'{"toolCall":{"name":"edit_file","args":{"Replacement":"ok \xff"}}}', "allow"),
    ],
)
def test_antigravity_cli_subprocess_smoke(payload: dict[str, Any] | str | bytes, expected_decision: str) -> None:
    res = run_guard_cli(payload)
    assert res["decision"] == expected_decision


def test_process_stdin_bytes_rejects_unknown_format() -> None:
    with pytest.raises(ValueError, match="Unsupported hook format"):
        _GUARD_MOD.process_stdin_bytes(b"{}", fmt="cursor")
