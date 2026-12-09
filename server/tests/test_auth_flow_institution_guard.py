"""`tools/auth_flows.py` institution guard: every read-only auth flow rejects unknown or wrong-connector institutions.

All six Enable Banking / Robinhood / Plaid start-complete tools look up their institution through
`_require_institution(repo, clean_id, connector_type)` before any network call, pending-auth lease, or
OS Keyring access, and keep the exact pre-refactor error messages.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastmcp import FastMCP

from factories import make_institution
from financial_planner.db.repository import LedgerRepository
from financial_planner.runtime import AppRuntime
from financial_planner.tools.auth_flows import _require_institution

AUTH_FLOW_TOOLS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    ("app_enable_banking_start_auth", "enable_banking", {}),
    ("app_enable_banking_complete_auth", "enable_banking", {"callback_url_or_code": "synthetic-code"}),
    ("app_robinhood_start_auth", "robinhood_mcp", {}),
    ("app_robinhood_complete_auth", "robinhood_mcp", {"callback_url": "http://127.0.0.1/callback?code=x&state=y"}),
    ("app_plaid_start_link", "plaid", {}),
    ("app_plaid_complete_link", "plaid", {"public_token": "public-sandbox-synthetic"}),
)


def _forbid_post_guard_side_effects(monkeypatch: pytest.MonkeyPatch, runtime: AppRuntime) -> None:
    """Fail immediately if a rejected auth-flow call touches keyring, HTTP transports, or pending leases."""

    def _fail(name: str) -> Any:
        def _blocked(*_args: Any, **_kwargs: Any) -> Any:
            pytest.fail(f"Unexpected post-guard call to {name} before institution validation rejected.")

        return _blocked

    for attr in ("get_secret", "set_secret", "delete_secret", "has_secret"):
        monkeypatch.setattr(runtime.secrets, attr, _fail(f"secrets.{attr}"))
    for attr in (
        "get_enable_banking_transport",
        "get_robinhood_http_transport",
        "get_plaid_http_transport",
        "store_pending_eb_auth",
        "acquire_pending_eb_auth",
        "store_pending_rh_auth",
        "acquire_pending_rh_auth",
        "store_pending_plaid_auth",
        "acquire_pending_plaid_auth",
        "clear_pending_plaid_auth",
    ):
        monkeypatch.setattr(runtime, attr, _fail(f"runtime.{attr}"))


@pytest.mark.parametrize(("tool", "_connector_type", "extra_args"), AUTH_FLOW_TOOLS, ids=[t[0] for t in AUTH_FLOW_TOOLS])
async def test_auth_flow_rejects_unknown_institution(
    live_app: tuple[FastMCP, AppRuntime],
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    _connector_type: str,
    extra_args: dict[str, Any],
) -> None:
    mcp, runtime = live_app
    _forbid_post_guard_side_effects(monkeypatch, runtime)
    with pytest.raises(Exception, match=re.escape("Institution 'missing_inst' not found.")):
        await mcp.call_tool(tool, {"institution_id": "  missing_inst  ", **extra_args})


@pytest.mark.parametrize(("tool", "connector_type", "extra_args"), AUTH_FLOW_TOOLS, ids=[t[0] for t in AUTH_FLOW_TOOLS])
async def test_auth_flow_rejects_wrong_connector(
    live_app: tuple[FastMCP, AppRuntime],
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    connector_type: str,
    extra_args: dict[str, Any],
) -> None:
    mcp, runtime = live_app
    make_institution(runtime.repo, "manual_inst", connector_type="manual")
    _forbid_post_guard_side_effects(monkeypatch, runtime)
    expected = f"Institution 'manual_inst' uses connector 'manual', not '{connector_type}'."
    with pytest.raises(Exception, match=re.escape(expected)):
        await mcp.call_tool(tool, {"institution_id": "  manual_inst  ", **extra_args})


@pytest.mark.parametrize(("tool", "connector_type", "extra_args"), AUTH_FLOW_TOOLS, ids=[t[0] for t in AUTH_FLOW_TOOLS])
async def test_auth_flow_guard_uses_demo_repo_in_demo_mode(
    demo_app: tuple[FastMCP, AppRuntime],
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    connector_type: str,
    extra_args: dict[str, Any],
) -> None:
    mcp, runtime = demo_app
    _forbid_post_guard_side_effects(monkeypatch, runtime)
    expected = f"Institution 'demo_ibkr' uses connector 'ibkr_flex', not '{connector_type}'."
    with pytest.raises(Exception, match=re.escape(expected)):
        await mcp.call_tool(tool, {"institution_id": "demo_ibkr", **extra_args})


def test_require_institution_returns_matching_row(ledger_repo: LedgerRepository) -> None:
    make_institution(ledger_repo, "plaid_inst", connector_type="plaid")
    inst = _require_institution(ledger_repo, "plaid_inst", "plaid")
    assert inst["id"] == "plaid_inst"
    assert inst["connector_type"] == "plaid"


@pytest.mark.parametrize(
    ("inst_id", "connector_type", "message"),
    [
        pytest.param("missing_inst", "plaid", "Institution 'missing_inst' not found.", id="missing"),
        pytest.param("", "plaid", "Institution '' not found.", id="blank"),
        pytest.param(
            "plaid_inst",
            "robinhood_mcp",
            "Institution 'plaid_inst' uses connector 'plaid', not 'robinhood_mcp'.",
            id="wrong-connector",
        ),
    ],
)
def test_require_institution_rejects(ledger_repo: LedgerRepository, inst_id: str, connector_type: str, message: str) -> None:
    make_institution(ledger_repo, "plaid_inst", connector_type="plaid")
    with pytest.raises(ValueError, match=re.escape(message)):
        _require_institution(ledger_repo, inst_id, connector_type)
