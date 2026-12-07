"""Security tests for the Claude Code (`--format claude`) mode of the read-only guard.

Claude Code sends snake_case PreToolUse payloads (`tool_name`, `tool_input`) and expects
`hookSpecificOutput.permissionDecision` back. An `allow` decision would bypass Claude Code's
normal permission prompt, so the guard must print nothing at all when it has no objection.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD_SCRIPT = REPO_ROOT / "hooks" / "readonly_guard.py"
LOCAL = "mcp__plugin_financial-planner_planner__"


def run_claude_guard(payload: dict[str, Any] | str) -> str:
    stdin_text = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT), "--format", "claude"],
        input=stdin_text.encode("utf-8"),
        capture_output=True,
        check=True,
    )
    return proc.stdout.decode("utf-8").strip()


def claude_payload(tool_name: str, tool_input: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "session_id": "synthetic-session",
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input or {},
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
        f"{LOCAL}app_create_order",
        f"{LOCAL}initiate_pis",
        f"{LOCAL}delete_account",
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


@pytest.mark.parametrize("shell_tool", ["Bash", "PowerShell"])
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


@pytest.mark.parametrize("shell_tool", ["Bash", "PowerShell"])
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
        "mcp__plugin_financial-planner_other__get_net_worth_summary",
        "mcp__plugin_evil_financial-planner_planner__get_net_worth_summary",
    ],
)
def test_claude_local_allowlist_applies_only_to_this_plugins_exact_server(tool_name: str) -> None:
    # The local allowlist skips action-arg inspection; a look-alike server must not inherit it.
    decision, _ = decision_of(run_claude_guard(claude_payload(tool_name, {"action": "buy"})))
    assert decision == "deny"


def test_claude_local_allowlisted_tool_is_not_arg_inspected() -> None:
    # Counterpart: our own allowlisted tool may carry mode/category args without being denied.
    assert run_claude_guard(claude_payload(f"{LOCAL}get_net_worth_summary", {"action": "buy"})) == ""


def test_claude_asks_on_malformed_json() -> None:
    decision, _ = decision_of(run_claude_guard("{not-valid-json"))
    assert decision == "ask"


def test_claude_asks_on_missing_tool_name() -> None:
    decision, _ = decision_of(run_claude_guard({"hook_event_name": "PreToolUse", "tool_input": {}}))
    assert decision == "ask"


def test_default_format_is_still_antigravity() -> None:
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT)],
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
