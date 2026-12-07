#!/usr/bin/env python3
"""Deterministic PreToolUse read-only safety guard for Antigravity and Claude Code.

Default (`--format antigravity`): reads camelCase PreToolUse JSON from stdin and emits a
JSON decision object (`allow`, `deny`, or `force_ask`) on stdout.

`--format claude`: reads Claude Code's snake_case payload (`tool_name`, `tool_input`),
evaluates it with the same rules, and emits `hookSpecificOutput.permissionDecision`
(`deny` / `ask`) — or nothing at all when there is no objection.

Uses Python standard library only so startup latency remains minimal inside the
synchronous hook loop. See `design/01-security-and-readonly.md` for the specification.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any

FINANCIAL_NAMESPACE_RE = re.compile(
    r"(ibkr|interactive[_-]?brokers|schwab|robinhood|broker|bank|"
    r"financial[_-]?planner|enable[_-]?banking|simplefin|teller|plaid|lunchflow)",
    re.IGNORECASE,
)

# Read-only prefix verbs that clearly indicate query/inspection tools (e.g. get_orders, get_open_positions).
# NOTE: `app_` is deliberately NOT treated as a read-only prefix; local `app_*` tools are allowed ONLY via
# explicit `(is_local_planner and name in LOCAL_SAFE_TOOLS)` verification.
READONLY_TOOL_PREFIX_RE = re.compile(
    r"^(?:(?:get|list|read|fetch|describe|search|view|inspect|show|check|analyze|simulate|load)(?:_|$)|open_financial_dashboard$)",
    re.IGNORECASE,
)

# Unambiguous mutating verb + up to 2 qualifier tokens + financial noun (checked on snake_case).
# Excludes `open` alone so legitimate read queries like `get_open_positions` / `get_open_orders` are not blocked.
UNAMBIGUOUS_VERB_NOUN_RE = re.compile(
    r"(?:^|_)(?:place|submit|create|send|execute|confirm|modify|update|replace|cancel|draft|stage|preview|review|exercise|approve|decline|initiate|close|delete|remove|authorize|disable|buy|sell|short|cover|withdraw)"
    r"(?:_[a-z0-9]+){0,2}_"
    r"(?:order|orders|trade|trades|approval|approvals|execution|instruction|option|position|positions|stock|stocks|share|shares|etf|funds|transfer|wire|ach|sepa|payment|payments|withdrawal|deposit|pis|account|item|wallet|transaction|transactions)(?:_|$)",
    re.IGNORECASE,
)

# Broader mutating verbs (also including `open`, `review`, `exercise`, `approve`, `decline`) for non-readonly-prefixed tools
BROAD_VERB_NOUN_RE = re.compile(
    r"(?:^|_)(?:place|submit|create|send|execute|confirm|modify|update|replace|cancel|draft|stage|preview|review|exercise|approve|decline|initiate|open|close|delete|remove|authorize|disable)"
    r"(?:_[a-z0-9]+){0,2}_"
    r"(?:order|orders|trade|trades|approval|approvals|execution|instruction|option|position|positions|transfer|wire|ach|sepa|payment|payments|withdrawal|deposit|pis|account|item|wallet|transaction|transactions)(?:_|$)",
    re.IGNORECASE,
)

# Chained write verbs inside compound names (e.g. get_and_create_order, simulate_then_send_wire, list_and_buy_stock)
CHAINED_WRITE_VERB_RE = re.compile(
    r"(?:^|_)(?:and|then)_(?:buy|sell|short|cover|trade|order|transfer|wire|withdraw|deposit|pay|open|close|create|send|place|submit|execute|exercise|review|approve|decline|initiate|update|delete|remove|authorize|disable|invalidate)(?:_|$)",
    re.IGNORECASE,
)

# Noun-first mutating API/OpenAPI tool names (e.g. Plaid's item_remove, bank_transfer_create,
# payment_initiation_payment_create, wallet_transaction_execute, wallet_create, item_access_token_invalidate)
NOUN_VERB_MUTATION_RE = re.compile(
    r"(?:^|_)(?:order|orders|trade|trades|transfer|wire|ach|sepa|payment|payments|payment_initiation|bank_transfer|wallet|item|account|withdrawal|deposit|position|positions)"
    r"(?:_[a-z0-9]+){0,3}_"
    r"(?:create|execute|submit|place|send|initiate|authorize|confirm|cancel|modify|update|replace|remove|delete|close|approve|decline|exercise|disable|invalidate)(?:_|$)",
    re.IGNORECASE,
)

# Standalone start-anchored write verbs on financial tools (checked after stripping server prefix)
FORBIDDEN_START_VERB_RE = re.compile(
    r"^(?:buy|sell|short|cover|trade|order|transfer|wire|withdraw|deposit|pay|initiate_pis|pis|exercise|approve|decline)(?:_|$)",
    re.IGNORECASE,
)

FORBIDDEN_PIS_RE = re.compile(r"(^|[_-])pis([_-]|$)", re.IGNORECASE)

FORBIDDEN_ACTION_VALUES = {
    "buy",
    "sell",
    "short",
    "cover",
    "place_order",
    "submit_order",
    "draft_order",
    "cancel_order",
    "modify_order",
    "update_order",
    "update_account",
    "transfer",
    "wire",
    "withdraw",
    "initiate_payment",
    "initiate_pis",
}

# Our own verified local financial-planner tools whose args may discuss modes/categories without executing trades
LOCAL_SAFE_TOOLS = {
    "open_financial_dashboard",
    "get_net_worth_summary",
    "get_accounts_overview",
    "analyze_rebalancing",
    "get_connections_status",
    "sync_sources",
    "import_sheets_bootstrap",
    "ingest_documents",
    "record_parsed_statement",
    "load_demo_data",
    "switch_data_mode",
    "export_database_backup",
    "inspect_database_backup",
    "analyze_portfolio_performance",
    "analyze_tax_loss_harvesting",
    "simulate_tax_plan",
    "analyze_spending",
    "get_real_estate_summary",
    "manage_real_estate_asset",
    "simulate_working_years_plan",
    "simulate_retirement_drawdown",
    "app_get_dashboard_state",
    "app_save_profile_settings",
    "app_add_gdrive_folder",
    "app_remove_gdrive_folder",
    "app_add_institution",
    "app_toggle_institution",
    "app_delete_institution",
    "app_update_account",
    "app_enable_banking_list_aspsps",
    "app_enable_banking_start_auth",
    "app_enable_banking_complete_auth",
    "app_robinhood_start_auth",
    "app_robinhood_complete_auth",
    "app_plaid_start_link",
    "app_plaid_complete_link",
    "app_store_credential",
    "app_update_category_rule",
    "app_delete_category_rule",
    "app_categorize_transactions",
    "app_preview_category_rule",
    "app_upsert_property",
    "app_delete_property",
    "app_upsert_mortgage",
    "app_delete_mortgage",
    "app_upsert_property_portal",
    "app_delete_property_portal",
    "app_upsert_property_ledger_entry",
    "app_delete_property_ledger_entry",
    "app_set_ticker_category",
    "app_import_ticker_categories",
    "app_reclassify_holdings",
    "app_list_backups",
    "app_export_backup",
    "app_inspect_backup",
}

# Verified local financial-planner tools that overwrite/merge local ledger.db / profile.yaml
# and therefore require explicit host-level user confirmation when invoked via LLM PreToolUse.
LOCAL_FORCE_ASK_TOOLS = {
    "import_database_backup",
    "app_import_backup",
}

WORKSPACE_MUTATE_CMD_RE = re.compile(
    r"\b(gsheets|gdrive)\b[^\n;&|]*\bmutate\b",
    re.IGNORECASE,
)

BROKER_OR_PIS_ENDPOINT_RE = re.compile(
    r"(api\.ibkr\.com[^\s\"']*/iserver/account/[^\s\"']*/order"
    r"|(?:localhost|127\.0\.0\.1)(?::\d+)?/v1/api/iserver/account/[^\s\"']*/order"
    r"|api\.schwabapi\.com/trader/v1/accounts/[^\s\"']*/orders"
    r"|agent\.robinhood\.com[^\s\"']*order"
    r"|api\.enablebanking\.com[^\s\"']*/payments"
    r"|(?:production|sandbox|development)\.plaid\.com[^\s\"']*/(?:transfer|payment_initiation|bank_transfer|wallet/transaction/execute|wallet/create|item/remove|item/access_token/invalidate)(?:/|\b))",
    re.IGNORECASE,
)

HTTP_MUTATING_METHOD_RE = re.compile(
    r"(-X\s*['\"]?(POST|PUT|DELETE|PATCH)"
    r"|--request(?:\s+|=)['\"]?(POST|PUT|DELETE|PATCH)"
    r"|(?:^|\s)(?:-d|--data|--data-raw|--data-binary|--data-urlencode|--json|-F|--form|--post-data|--post-file)(?:\s|=)"
    r"|-(?:Method|M)\s+['\"]?(Post|Put|Delete|Patch)"
    r"|-Body\b"
    r"|\.(?:post|put|delete|patch)\s*\("
    r"|\.request\s*\(\s*['\"](POST|PUT|DELETE|PATCH)['\"]"
    r"|urllib\.request\.Request\([^\)]*(?:method\s*=\s*['\"](POST|PUT|DELETE|PATCH)['\"]|data\s*=))",
    re.IGNORECASE,
)

# Server prefix stripping patterns (e.g., mcp_ibkr_get_orders -> get_orders, financial-planner_planner_sync -> sync)
SERVER_PREFIX_RE = re.compile(
    r"^(?:mcp[_-])?"
    r"(?:ibkr|interactive[_-]?brokers|schwab|robinhood|enable[_-]?banking|simplefin|teller|plaid|lunchflow|broker|bank|financial[_-]?planner(?:[_-]planner)?)"
    r"[_:-]+",
    re.IGNORECASE,
)


def _camel_to_snake(name: str) -> str:
    s1 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return s1.replace("-", "_").lower()


def _extract_mcp_target(tool_name: str, args: dict[str, Any]) -> tuple[str, str, bool]:
    """Return (namespace_text, effective_tool_name, is_local_planner_server)."""
    if tool_name.lower() == "call_mcp_tool":
        server_name = str(args.get("ServerName") or args.get("serverName") or "")
        inner_tool = str(args.get("ToolName") or args.get("toolName") or "")
        is_local = bool(re.match(r"^financial[_-]?planner(?:[_-]planner)?$", server_name.strip(), re.IGNORECASE))
        return f"{server_name} {inner_tool}".strip(), inner_tool, is_local
    is_local = bool(re.match(r"^(?:mcp[_-])?financial[_-]?planner(?:[_-]planner)?[_:-]", tool_name, re.IGNORECASE))
    return tool_name, tool_name, is_local


def _extract_call_args(tool_name: str, args: dict[str, Any]) -> Any:
    if tool_name.lower() != "call_mcp_tool":
        return args
    raw = args.get("Arguments") if "Arguments" in args else args.get("arguments")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    return raw


def _contains_forbidden_action(args: Any) -> str | None:
    """Recursively check MCP tool arguments for explicit trading/payment action fields."""
    if isinstance(args, dict):
        for key, value in args.items():
            key_l = str(key).lower()
            if key_l in {"action", "side", "order_action", "order_type", "operation", "intent"}:
                if isinstance(value, str) and value.strip().lower() in FORBIDDEN_ACTION_VALUES:
                    return f"{key}={value}"
            nested = _contains_forbidden_action(value)
            if nested:
                return nested
    elif isinstance(args, list):
        for item in args:
            nested = _contains_forbidden_action(item)
            if nested:
                return nested
    return None


def _normalize_shell_cmd(cmd: str) -> str:
    """Collapse PowerShell backtick and POSIX backslash line continuations."""
    collapsed = re.sub(r"[`\\]\r?\n", " ", cmd)
    return collapsed


def _is_forbidden_financial_tool(effective_tool: str, *, is_local_planner: bool = False) -> bool:
    """Check whether a financial MCP tool name represents a mutating/trading operation."""
    short = effective_tool.split(":")[-1]
    stripped = SERVER_PREFIX_RE.sub("", short)
    norm_full = _camel_to_snake(short)
    norm_stripped = _camel_to_snake(stripped)

    # Always deny explicit PIS markers (even on local planner namespace)
    for candidate in (short, stripped, norm_full, norm_stripped):
        if FORBIDDEN_PIS_RE.search(candidate):
            return True

    # Verified local financial-planner tools (strictly read-only or local ledger/keyring UI helpers)
    if is_local_planner and (norm_stripped in LOCAL_SAFE_TOOLS or norm_stripped in LOCAL_FORCE_ASK_TOOLS):
        return False

    # Clearly read-only prefixed query tools (e.g. get_open_positions, get_open_orders, list_transfers):
    # allow ONLY if no unambiguous write verb+noun, noun-first mutation, or chained write verb is embedded.
    if READONLY_TOOL_PREFIX_RE.search(norm_stripped):
        return bool(
            UNAMBIGUOUS_VERB_NOUN_RE.search(norm_stripped)
            or NOUN_VERB_MUTATION_RE.search(norm_stripped)
            or CHAINED_WRITE_VERB_RE.search(norm_stripped)
        )

    # Non-read-only tools (including any remote broker `app_*` tools):
    # deny broad verb+(<=2 qualifiers)+noun combos, noun-first mutations, chained writes, or start-anchored write verbs.
    norm_no_app = re.sub(r"^app_", "", norm_stripped)
    if BROAD_VERB_NOUN_RE.search(norm_stripped) or BROAD_VERB_NOUN_RE.search(norm_full):
        return True
    if NOUN_VERB_MUTATION_RE.search(norm_stripped) or NOUN_VERB_MUTATION_RE.search(norm_full):
        return True
    if CHAINED_WRITE_VERB_RE.search(norm_stripped) or CHAINED_WRITE_VERB_RE.search(norm_full):
        return True
    if FORBIDDEN_START_VERB_RE.search(norm_stripped) or FORBIDDEN_START_VERB_RE.search(norm_no_app):
        return True

    return False


def evaluate_pre_tool_use(payload: dict[str, Any]) -> dict[str, str]:
    """Evaluate a PreToolUse hook payload and return a decision dict."""
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {
            "decision": "force_ask",
            "reason": "Financial Planner read-only guard: missing toolCall object in hook payload.",
        }

    tool_name = str(tool_call.get("name") or "")
    raw_args = tool_call.get("args")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}

    namespace_text, effective_tool, is_local_planner = _extract_mcp_target(tool_name, args)

    # Rule 1: Hard-deny trading, order drafting, transfer, or payment tools on financial servers.
    if FINANCIAL_NAMESPACE_RE.search(namespace_text):
        stripped_snake = _camel_to_snake(SERVER_PREFIX_RE.sub("", effective_tool.split(":")[-1]))

        if _is_forbidden_financial_tool(effective_tool, is_local_planner=is_local_planner):
            return {
                "decision": "deny",
                "reason": (
                    f"Financial Planner read-only guard blocked '{effective_tool}': "
                    "order execution, order drafting, transfers, and payment initiation are forbidden."
                ),
            }

        # Zero-LLM-Keyring boundary: never allow an agent/LLM PreToolUse call to export encrypted
        # OS Keyring secrets, unlock credentials_only, or pass passphrases through chat/LLM tool calls.
        if is_local_planner and stripped_snake in {"app_export_backup", "app_import_backup"}:
            mcp_args = _extract_call_args(tool_name, args)
            if mcp_args is not None and not isinstance(mcp_args, dict):
                return {
                    "decision": "force_ask",
                    "reason": (
                        f"Financial Planner security guard: could not inspect arguments for '{effective_tool}'; "
                        "explicit user approval is required."
                    ),
                }
            if isinstance(mcp_args, dict):
                has_passphrase = bool(mcp_args.get("passphrase"))
                wants_encrypted = bool(mcp_args.get("include_encrypted_credentials"))
                wants_creds_only = bool(mcp_args.get("credentials_only"))
                if (
                    has_passphrase
                    or (stripped_snake == "app_export_backup" and wants_encrypted)
                    or (stripped_snake == "app_import_backup" and wants_creds_only)
                ):
                    return {
                        "decision": "deny",
                        "reason": (
                            f"Financial Planner security guard blocked '{effective_tool}': "
                            "passphrases and encrypted OS Keyring exports/unlocks are restricted to direct UI "
                            "interaction and cannot pass through LLM tool calls."
                        ),
                    }

        if is_local_planner and stripped_snake in LOCAL_FORCE_ASK_TOOLS:
            return {
                "decision": "force_ask",
                "reason": (
                    f"Financial Planner safety guard: '{effective_tool}' modifies local ledger.db "
                    "and profile.yaml and requires explicit per-call user approval."
                ),
            }

        # Check explicit write-action payload keys on non-allowlisted financial MCP calls.
        is_allowlisted_local = is_local_planner and stripped_snake in LOCAL_SAFE_TOOLS
        if not is_allowlisted_local:
            mcp_args = _extract_call_args(tool_name, args)
            forbidden_arg = _contains_forbidden_action(mcp_args)
            if forbidden_arg:
                return {
                    "decision": "deny",
                    "reason": (
                        f"Financial Planner read-only guard blocked '{effective_tool}' "
                        f"with forbidden financial action ({forbidden_arg})."
                    ),
                }

    # Rule 2: Inspect shell commands for broker/PIS API mutations and Google Drive/Sheets mutations.
    if tool_name == "run_command":
        raw_cmd = str(args.get("CommandLine") or args.get("command") or "")
        cmd = _normalize_shell_cmd(raw_cmd)
        if BROKER_OR_PIS_ENDPOINT_RE.search(cmd) and HTTP_MUTATING_METHOD_RE.search(cmd):
            return {
                "decision": "deny",
                "reason": (
                    "Financial Planner read-only guard blocked a mutating HTTP request "
                    "targeting a brokerage order or payment-initiation endpoint."
                ),
            }
        if WORKSPACE_MUTATE_CMD_RE.search(cmd):
            return {
                "decision": "force_ask",
                "reason": (
                    "Financial Planner read-only guard: mutating Google Sheets or Google Drive "
                    "requires explicit per-call user approval."
                ),
            }

    return {"decision": "allow"}


# ── Claude Code adapter ──────────────────────────────────────────────────────
# Claude Code names MCP tools `mcp__<server>__<tool>`; this plugin's own server is
# `plugin_financial-planner_planner`. Its shell tools are `Bash` / `PowerShell` / `Monitor`.
CLAUDE_MCP_TOOL_RE = re.compile(r"^mcp__(?P<server>.+?)__(?P<tool>.+)$")
CLAUDE_LOCAL_PLANNER_SERVER = "plugin_financial-planner_planner"
CLAUDE_SHELL_TOOLS = frozenset({"Bash", "PowerShell", "Monitor"})
CLAUDE_DECISIONS = {"deny": "deny", "force_ask": "ask"}


def normalize_claude_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Translate a Claude Code PreToolUse payload into the Antigravity shape `evaluate_pre_tool_use` reads."""
    tool_name = payload.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name.strip():
        return {}
    raw_input = payload.get("tool_input")
    tool_input: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}

    if tool_name in CLAUDE_SHELL_TOOLS:
        return {"toolCall": {"name": "run_command", "args": {"CommandLine": str(tool_input.get("command") or "")}}}

    mcp_match = CLAUDE_MCP_TOOL_RE.match(tool_name)
    if mcp_match:
        server = mcp_match.group("server")
        # Only this plugin's exact server key is the local planner; every other server keeps its
        # own name so FINANCIAL_NAMESPACE_RE still sees e.g. `ibkr` or `plugin_robinhood_trading`.
        server_name = "financial-planner_planner" if server == CLAUDE_LOCAL_PLANNER_SERVER else server
        return {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": server_name, "ToolName": mcp_match.group("tool"), "Arguments": tool_input},
            }
        }

    return {"toolCall": {"name": tool_name, "args": tool_input}}


def to_claude_output(result: dict[str, str]) -> dict[str, Any] | None:
    """Map a guard decision to Claude Code hook output; `None` means print nothing.

    `allow` is never emitted: in Claude Code it would skip the user's normal permission prompt.
    """
    decision = CLAUDE_DECISIONS.get(result.get("decision", ""))
    if decision is None:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": result.get("reason", "Financial Planner read-only guard."),
        }
    }


def _write_json(obj: dict[str, Any]) -> None:
    sys.stdout.buffer.write((json.dumps(obj) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Financial Planner read-only PreToolUse guard")
    parser.add_argument(
        "--format",
        choices=("antigravity", "claude"),
        default="antigravity",
        help="Hook payload/response format of the host (default: antigravity)",
    )
    fmt = parser.parse_args(argv).format

    # Read raw UTF-8 bytes directly so Windows cp1252 console locales never crash on Unicode tool args.
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("Payload root must be a JSON object")
    except Exception as exc:  # noqa: BLE001
        result = {
            "decision": "force_ask",
            "reason": f"Financial Planner read-only guard could not parse hook payload: {exc}",
        }
    else:
        if fmt == "claude":
            payload = normalize_claude_payload(payload)
        result = evaluate_pre_tool_use(payload)

    if fmt == "claude":
        claude_out = to_claude_output(result)
        if claude_out is not None:
            _write_json(claude_out)
        return 0

    _write_json(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
