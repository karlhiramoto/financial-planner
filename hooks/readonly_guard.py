#!/usr/bin/env python3
"""Deterministic Antigravity PreToolUse read-only safety guard.

Reads camelCase PreToolUse JSON from stdin and emits a JSON decision object
(`allow`, `deny`, or `force_ask`) on stdout. Uses Python standard library only
so startup latency remains minimal inside the synchronous Antigravity hook loop.

See `design/01-security-and-readonly.md` for the authoritative specification.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

FINANCIAL_NAMESPACE_RE = re.compile(
    r"(ibkr|interactive[_-]?brokers|schwab|robinhood|broker|bank|"
    r"financial[_-]?planner|enable[_-]?banking|simplefin|teller|plaid|lunchflow)",
    re.IGNORECASE,
)

# Read-only prefix verbs that clearly indicate query/inspection tools (e.g. get_orders, get_open_positions)
READONLY_TOOL_PREFIX_RE = re.compile(
    r"^(?:(?:get|list|read|fetch|describe|search|view|inspect|show|check|analyze|simulate|load|app)(?:_|$)|open_financial_dashboard$)",
    re.IGNORECASE,
)

# Unambiguous mutating verb + up to 2 qualifier tokens + financial noun (checked on snake_case)
UNAMBIGUOUS_VERB_NOUN_RE = re.compile(
    r"(?:^|_)(?:place|submit|execute|confirm|modify|replace|cancel|draft|stage|initiate|delete|disable)"
    r"(?:_[a-z0-9]+){0,2}_"
    r"(?:order|orders|trade|trades|execution|instruction|option|position|positions|transfer|wire|ach|sepa|payment|payments|withdrawal|deposit|pis|account)(?:_|$)",
    re.IGNORECASE,
)

# Broader mutating verbs (including create/send/preview/open/close) for non-readonly-prefixed tools
BROAD_VERB_NOUN_RE = re.compile(
    r"(?:^|_)(?:place|submit|create|send|execute|confirm|modify|replace|cancel|draft|stage|preview|initiate|open|close|delete|disable)"
    r"(?:_[a-z0-9]+){0,2}_"
    r"(?:order|orders|trade|trades|execution|instruction|option|position|positions|transfer|wire|ach|sepa|payment|payments|withdrawal|deposit|pis|account)(?:_|$)",
    re.IGNORECASE,
)

# Standalone start-anchored write verbs on financial tools (checked after stripping server prefix)
FORBIDDEN_START_VERB_RE = re.compile(
    r"^(?:buy|sell|short|cover|trade|order|transfer|wire|withdraw|deposit|pay|initiate_pis|pis)(?:_|$)",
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
    "analyze_rebalancing",
    "get_connections_status",
    "sync_sources",
    "import_sheets_bootstrap",
    "ingest_documents",
    "record_parsed_statement",
    "load_demo_data",
    "switch_data_mode",
    "analyze_portfolio_performance",
    "analyze_tax_loss_harvesting",
    "simulate_tax_plan",
    "analyze_spending",
    "get_real_estate_summary",
    "simulate_working_years_plan",
    "simulate_retirement_drawdown",
    "app_get_dashboard_state",
    "app_save_profile_settings",
    "app_add_gdrive_folder",
    "app_remove_gdrive_folder",
    "app_add_institution",
    "app_toggle_institution",
    "app_delete_institution",
    "app_enable_banking_list_aspsps",
    "app_enable_banking_start_auth",
    "app_enable_banking_complete_auth",
    "app_store_credential",
    "app_update_category_rule",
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
    r"|api\.enablebanking\.com[^\s\"']*/payments)",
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


def _is_forbidden_financial_tool(effective_tool: str) -> bool:
    """Check whether a financial MCP tool name represents a mutating/trading operation."""
    short = effective_tool.split(":")[-1]
    stripped = SERVER_PREFIX_RE.sub("", short)
    norm_full = _camel_to_snake(short)
    norm_stripped = _camel_to_snake(stripped)

    # Always deny explicit PIS markers
    for candidate in (short, stripped, norm_full, norm_stripped):
        if FORBIDDEN_PIS_RE.search(candidate):
            return True

    # Clearly read-only prefixed tools (e.g. get_open_positions, get_open_orders, list_transfers):
    # allow unless an unambiguous execution verb+noun combo is embedded.
    if READONLY_TOOL_PREFIX_RE.search(norm_stripped):
        return bool(UNAMBIGUOUS_VERB_NOUN_RE.search(norm_stripped))

    # Non-read-only tools: deny broad verb+(<=2 qualifiers)+noun combos or start-anchored write verbs.
    if BROAD_VERB_NOUN_RE.search(norm_stripped) or BROAD_VERB_NOUN_RE.search(norm_full):
        return True
    if FORBIDDEN_START_VERB_RE.search(norm_stripped):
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

        if _is_forbidden_financial_tool(effective_tool):
            return {
                "decision": "deny",
                "reason": (
                    f"Financial Planner read-only guard blocked '{effective_tool}': "
                    "order execution, order drafting, transfers, and payment initiation are forbidden."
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


def main() -> int:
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
        sys.stdout.buffer.write((json.dumps(result) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
        return 0

    result = evaluate_pre_tool_use(payload)
    sys.stdout.buffer.write((json.dumps(result) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
