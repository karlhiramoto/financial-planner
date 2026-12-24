"""Security tests for the Claude Code (`--format claude`) mode of the read-only guard.

Claude Code sends snake_case PreToolUse payloads (`tool_name`, `tool_input`) and expects
`hookSpecificOutput.permissionDecision` back. An `allow` decision would bypass Claude Code's
normal permission prompt, so the guard must print nothing at all when it has no objection.
"""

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
LOCAL = "mcp__plugin_financial-planner_planner__"


def _load_guard_module() -> Any:
    spec = importlib.util.spec_from_file_location("readonly_guard_claude_under_test", GUARD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_GUARD_MOD = _load_guard_module()


def _encode_claude_stdin(payload: dict[str, Any] | str | bytes) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    # Emit raw UTF-8 (ensure_ascii=False) so Windows cp1252 regression checks actually exercise non-ASCII bytes.
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def run_claude_guard(payload: dict[str, Any] | str | bytes) -> str:
    out_bytes = _GUARD_MOD.process_stdin_bytes(_encode_claude_stdin(payload), fmt="claude")
    return out_bytes.decode("utf-8").strip()


def run_claude_guard_cli(payload: dict[str, Any] | str | bytes) -> bytes:
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT), "--format", "claude"],
        input=_encode_claude_stdin(payload),
        capture_output=True,
        check=True,
    )
    assert proc.stderr == b""
    return proc.stdout


def claude_payload(tool_name: str, tool_input: Any = None) -> dict[str, Any]:
    return {
        "session_id": "synthetic-session",
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {} if tool_input is None else tool_input,
        "tool_use_id": "toolu_synthetic",
    }


def decision_of(stdout: str) -> tuple[str, str]:
    out = json.loads(stdout)
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    return spec["permissionDecision"], spec.get("permissionDecisionReason", "")


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp__ibkr__place_order",
        "mcp__ibkr__placeOrder",
        "mcp__ibkr__submit_market_order",
        "mcp__ibkr__place_order:v1",
        "mcp__ibkr__get_positions:open_order",
        "mcp__ibkr__get_account:buy",
        "mcp__ibkr__ place_order",
        "mcp__ibkr__place_order ",
        "mcp__schwab__cancel_pending_order",
        "mcp__robinhood__place_equity_order",
        "mcp__robinhood__get_and_exercise_option",
        "mcp__robinhood__buy_stock",
        "mcp__plaid__item_remove",
        "mcp__plaid__payment_initiation_payment_create",
        "mcp__plaid__wallet_transaction_execute",
        "mcp__enable_banking__initiate_pis_payment",
        "mcp__bank__transfer_funds",
        "mcp__plugin_ibkr_broker__place_order",
        "mcp__plugin_robinhood_trading__app_create_order",
        "mcp__financial-planner__app_update_account",
        "mcp__financial_planner__app_update_account",
        "mcp__financial-planner_planner__app_update_account",
        "mcp__ financial-planner __app_update_account",
        "mcp_financial-planner_app_update_account",
        f"{LOCAL}ibkr__app_update_account",
        f"{LOCAL}financial-planner__app_update_account",
        f"{LOCAL}app_create_order",
        f"{LOCAL}initiate_pis",
        f"{LOCAL}delete_account",
        f"{LOCAL}place_order:get_net_worth_summary",
    ],
)
def test_claude_denies_financial_write_tools(tool_name: str) -> None:
    decision, reason = decision_of(run_claude_guard(claude_payload(tool_name)))
    assert decision == "deny"
    assert "read-only" in reason.lower()


@pytest.mark.parametrize(
    "tool_input",
    [
        {"symbol": "VOO", "side": "BUY"},
        {"action": "update_order"},
        {"nested": {"order_action": "sell"}},
    ],
)
def test_claude_denies_forbidden_action_args_on_unlisted_financial_tools(tool_input: dict[str, Any]) -> None:
    decision, _ = decision_of(run_claude_guard(claude_payload("mcp__ibkr__portfolio_action", tool_input)))
    assert decision == "deny"


@pytest.mark.parametrize("shell_tool", ["Bash", "PowerShell", "Monitor"])
@pytest.mark.parametrize(
    "cmd",
    [
        "curl -X POST https://api.schwabapi.com/trader/v1/accounts/123/orders -d '{}'",
        "curl --json '{}' https://localhost:5000/v1/api/iserver/account/U1/orders",
        "irm https://api.enablebanking.com/payments -Body '{}'",
        "curl -X POST https://production.plaid.com/item/remove -d '{}'",
    ],
)
def test_claude_denies_shell_mutations_to_broker_and_pis_endpoints(shell_tool: str, cmd: str) -> None:
    decision, _ = decision_of(run_claude_guard(claude_payload(shell_tool, {"command": cmd})))
    assert decision == "deny"


@pytest.mark.parametrize("shell_tool", ["Bash", "PowerShell", "Monitor"])
@pytest.mark.parametrize(
    "cmd",
    [
        "gsheets mutate write SPREADSHEET_ID 'Totals!A1' '100'",
        "gdrive `\n mutate trash FILE_ID",
    ],
)
def test_claude_asks_for_workspace_mutations(shell_tool: str, cmd: str) -> None:
    decision, reason = decision_of(run_claude_guard(claude_payload(shell_tool, {"command": cmd})))
    assert decision == "ask"
    assert "approval" in reason.lower()


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        (f"{LOCAL}get_net_worth_summary", {"currency": "USD"}),
        (f"{LOCAL}analyze_rebalancing", {"contribution_usd": 5000, "mode": "cash_only"}),
        (f"{LOCAL}open_financial_dashboard", {}),
        (f"{LOCAL}sync_sources", {"country_group": "US"}),
        ("mcp__ibkr__get_open_orders", {}),
        ("mcp__plaid__transactions_sync", {}),
        ("Bash", {"command": "gsheets readonly read SHEET_ID 'Totals!A1:M50' --json"}),
        ("PowerShell", {"command": "Get-ChildItem"}),
        ("Monitor", {"command": "tail -f app.log"}),
        ("Read", {"file_path": "README.md"}),
        ("Edit", {"new_string": "Total: €1,000,000 → +14.5% • Símbolo"}),
    ],
)
def test_claude_prints_nothing_when_allowed(tool_name: str, tool_input: dict[str, Any]) -> None:
    # Emitting `allow` would silently skip Claude Code's permission prompt for every tool.
    assert run_claude_guard(claude_payload(tool_name, tool_input)) == ""


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp__ibkr__get_net_worth_summary",
        "mcp__financial-planner__get_net_worth_summary",
        "mcp__financial_planner__get_net_worth_summary",
        "mcp__financial-planner_planner__get_net_worth_summary",
        "mcp__financial_planner__app_delete_institution",
        "mcp__financial-planner_planner__app_delete_property",
        "mcp__FINANCIAL-PLANNER__sync_sources",
        "mcp__plugin_financial-planner_other__get_net_worth_summary",
        "mcp__plugin_evil_financial-planner_planner__get_net_worth_summary",
        f"{LOCAL}ibkr__get_net_worth_summary",
        f"{LOCAL}broker__app_delete_property",
    ],
)
def test_claude_local_allowlist_applies_only_to_this_plugins_exact_server(tool_name: str) -> None:
    # The local allowlist skips action-arg inspection; a look-alike server must not inherit it.
    decision, _ = decision_of(run_claude_guard(claude_payload(tool_name, {"action": "buy"})))
    assert decision == "deny"


def test_claude_local_allowlisted_tool_is_not_arg_inspected() -> None:
    # Counterpart: our own allowlisted tool may carry mode/category args without being denied.
    assert run_claude_guard(claude_payload(f"{LOCAL}get_net_worth_summary", {"action": "buy"})) == ""


@pytest.mark.parametrize(
    "raw_payload",
    [
        "{not-valid-json",
        "[]",
        "null",
        '"string-root"',
        b'{"tool_name":"Bash","tool_input":{"command":"gsheets mutate \xff"}}',
        {"hook_event_name": "PreToolUse", "tool_input": {}},
        {"hook_event_name": "PreToolUse", "tool_name": "   ", "tool_input": {}},
        {"hook_event_name": "PreToolUse", "tool_name": 123, "tool_input": {}},
        {"hook_event_name": "PreToolUse", "tool_name": "mcp__ibkr__foo\nplace_order", "tool_input": {}},
        {"hook_event_name": "PreToolUse", "tool_name": "mcp__ibkr__place_order\u0085", "tool_input": {}},
        {"hook_event_name": "PreToolUse", "tool_name": "mcp__ibkr__place_order\u2028", "tool_input": {}},
        {"hook_event_name": "PreToolUse", "tool_name": "mcp__ibkr__place_order\u200b", "tool_input": {}},
        {"hook_event_name": "PreToolUse", "tool_name": "mcp__ __ ", "tool_input": {}},
        {"hook_event_name": "PreToolUse", "tool_name": "mcp__ibkr__portfolio_action", "tool_input": '{"action":"buy"}'},
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": ["curl", "-X", "POST", "https://api.schwabapi.com/trader/v1/accounts/123/orders"]},
        },
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "call_mcp_tool",
            "tool_input": {
                "ServerName": "financial-planner",
                "ToolName": "app_update_account",
                "Arguments": {"action": "buy"},
            },
        },
    ],
)
def test_claude_fails_closed_with_ask_on_malformed_or_suspicious_payloads(
    raw_payload: dict[str, Any] | str | bytes,
) -> None:
    decision, _ = decision_of(run_claude_guard(raw_payload))
    assert decision == "ask"


@pytest.mark.parametrize(
    "tool_name",
    [
        f"{LOCAL}import_database_backup",
        f"{LOCAL}import_database_backup ",
        f"{LOCAL}import_database_backup:v1",
        f"{LOCAL}foo__import_database_backup",
        f"{LOCAL}import_database_backup__v1",
        "mcp__financial-planner__import_database_backup",
    ],
)
def test_claude_asks_on_local_backup_restore_tool(tool_name: str) -> None:
    decision, reason = decision_of(
        run_claude_guard(claude_payload(tool_name, {"backup_path": "backups/test.zip"}))
    )
    assert decision == "ask"
    assert "approval" in reason.lower()


def test_claude_plugin_update_tools_allow_check_and_ask_on_install() -> None:
    assert run_claude_guard(claude_payload(f"{LOCAL}check_plugin_updates", {"force": True})) == ""
    assert run_claude_guard(claude_payload(f"{LOCAL}app_check_plugin_updates", {"force": False})) == ""
    for tool_name in (
        f"{LOCAL}update_plugin",
        f"{LOCAL}update_plugin:v1",
        f"{LOCAL}app_install_plugin_update",
        f"{LOCAL}app_install_plugin_update__v1",
    ):
        decision, reason = decision_of(run_claude_guard(claude_payload(tool_name, {"confirm": True})))
        assert decision == "ask", tool_name
        assert "plugin installation" in reason.lower()


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        (f"{LOCAL}app_export_backup", {"include_encrypted_credentials": True, "passphrase": "secret"}),
        (f"{LOCAL}app_export_backup ", {"include_encrypted_credentials": True, "passphrase": "secret"}),
        (f"{LOCAL}app_export_backup:v1", {"include_encrypted_credentials": True, "passphrase": "secret"}),
        (f"{LOCAL}foo__app_export_backup", {"include_encrypted_credentials": True, "passphrase": "secret"}),
        (f"{LOCAL}app_export_backup__v1", {"include_encrypted_credentials": True, "passphrase": "secret"}),
        (f"{LOCAL}app_import_backup", {"backup_path": "enc.zip", "credentials_only": True}),
        (f"{LOCAL}foo__app_import_backup", {"backup_path": "enc.zip", "credentials_only": True}),
        ("mcp__financial-planner__app_export_backup", {"include_encrypted_credentials": True, "passphrase": "secret"}),
    ],
)
def test_claude_denies_encrypted_keyring_backup_calls(tool_name: str, tool_input: dict[str, Any]) -> None:
    decision, reason = decision_of(run_claude_guard(claude_payload(tool_name, tool_input)))
    assert decision == "deny"
    assert "passphrases" in reason.lower() or "keyring" in reason.lower()


def test_claude_denies_forbidden_action_even_on_external_backup_restore_tool() -> None:
    decision, _ = decision_of(
        run_claude_guard(claude_payload("mcp__financial-planner__import_database_backup", {"action": "buy"}))
    )
    assert decision == "deny"


def test_claude_handles_invalid_utf8_bytes_without_crashing() -> None:
    assert run_claude_guard(b'{"tool_name":"Bash","tool_input":{"command":"echo \xff"}}') == ""


@pytest.mark.parametrize("unexpected_decision", ["", "block", "unknown"])
def test_to_claude_output_fails_closed_on_unexpected_decisions(unexpected_decision: str) -> None:
    out = _GUARD_MOD.to_claude_output({"decision": unexpected_decision, "reason": "unexpected"})
    assert out is not None
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"


@pytest.mark.parametrize(
    ("raw_payload", "expected_decision"),
    [
        (claude_payload("mcp__ibkr__place_order"), "deny"),
        (claude_payload("Bash", {"command": "gdrive mutate trash FILE_ID"}), "ask"),
        ("{not-valid-json", "ask"),
        (claude_payload("Edit", {"new_string": "Total: €1,000,000 → +14.5% • Símbolo"}), None),
        (b'{"tool_name":"Bash","tool_input":{"command":"echo \xff"}}', None),
    ],
)
def test_claude_cli_subprocess_smoke(
    raw_payload: dict[str, Any] | str | bytes,
    expected_decision: str | None,
) -> None:
    raw_out = run_claude_guard_cli(raw_payload)
    if expected_decision is None:
        assert raw_out == b""
    else:
        decision, _ = decision_of(raw_out.decode("utf-8").strip())
        assert decision == expected_decision


@pytest.mark.parametrize("extra_args", [[], ["--format", "antigravity"]])
def test_default_and_explicit_antigravity_format(extra_args: list[str]) -> None:
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT), *extra_args],
        input=json.dumps(claude_payload(f"{LOCAL}get_net_worth_summary")).encode("utf-8"),
        capture_output=True,
        check=True,
    )
    # A Claude payload fed to the Antigravity format has no `toolCall`, so it must fail closed.
    assert json.loads(proc.stdout)["decision"] == "force_ask"


def test_unknown_format_flag_is_rejected() -> None:
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT), "--format", "cursor"],
        input=b"{}",
        capture_output=True,
        check=False,
    )
    assert proc.returncode != 0
