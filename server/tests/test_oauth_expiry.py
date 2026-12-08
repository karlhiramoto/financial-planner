"""Shared OAuth token-expiry helpers (`connectors/oauth.py`) and their Schwab/Robinhood adoption.

Schwab used `float(expires_at or 0)` and `float(expires_in or 1800)`: a malformed stored expiry
crashed the sync, and a garbage, non-positive or non-finite `expires_in` from the token endpoint
was persisted as an already-expired, `NaN` or never-expiring token. Both brokers and `tools/auth_flows.py`
now share the finite-number and timestamp-overflow guards in `connectors/oauth.py`.
"""

from __future__ import annotations

import ast
import json
import math
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from factories import FakeSchemaMcpSession, make_mcp_factory

from financial_planner.connectors import oauth, robinhood, schwab
from financial_planner.connectors.robinhood import (
    ROBINHOOD_DEFAULT_AUTHORIZATION_ENDPOINT,
    ROBINHOOD_DEFAULT_ISSUER,
    ROBINHOOD_DEFAULT_REGISTRATION_ENDPOINT,
    ROBINHOOD_DEFAULT_TOKEN_ENDPOINT,
    ROBINHOOD_MCP_DEFAULT_URL,
    RobinhoodMcpConnector,
)
from financial_planner.connectors.schwab import SchwabApiConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.main import create_server
from financial_planner.secrets import MemorySecretStore
from financial_planner.tools import auth_flows as auth_flows_tools

assert oauth.__file__ is not None
OAUTH_MODULE_PATH = Path(oauth.__file__).resolve()
ALLOWED_STDLIB_MODULES = frozenset(sys.stdlib_module_names) | {"__future__"}

SCHWAB_INST: dict[str, Any] = {
    "id": "sw_api",
    "name": "Synthetic Schwab",
    "connector_type": "schwab_api",
    "country_group": "US",
    "config": {"api_base_url": "https://schwab.example.invalid"},
}

ROBINHOOD_INST: dict[str, Any] = {
    "id": "rh_us",
    "name": "Synthetic Robinhood",
    "connector_type": "robinhood_mcp",
    "country_group": "US",
    "config": {},
}


# ── Unit: parse_expires_at / expires_at_to_iso / token_needs_refresh / compute_expires_at ──


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(1_900_000_000, 1_900_000_000.0, id="positive-int"),
        pytest.param(1_900_000_000.5, 1_900_000_000.5, id="positive-float"),
        pytest.param(None, 0.0, id="none"),
        pytest.param("1900000000", 0.0, id="numeric-string"),
        pytest.param("not-a-number", 0.0, id="garbage-string"),
        pytest.param("", 0.0, id="empty-string"),
        pytest.param("   ", 0.0, id="whitespace-string"),
        pytest.param("inf", 0.0, id="string-inf"),
        pytest.param("-inf", 0.0, id="string-neg-inf"),
        pytest.param("nan", 0.0, id="string-nan"),
        pytest.param("1e400", 0.0, id="string-overflow"),
        pytest.param(True, 0.0, id="bool-true"),
        pytest.param(False, 0.0, id="bool-false"),
        pytest.param(float("nan"), 0.0, id="nan"),
        pytest.param(float("inf"), 0.0, id="pos-inf"),
        pytest.param(float("-inf"), 0.0, id="neg-inf"),
        pytest.param(-5.0, 0.0, id="negative"),
        pytest.param(0, 0.0, id="zero"),
        pytest.param(-0.0, 0.0, id="neg-zero"),
        pytest.param(10**400, 0.0, id="huge-pos-int-overflow"),
        pytest.param(-(10**400), 0.0, id="huge-neg-int-overflow"),
    ],
)
def test_parse_expires_at_accepts_only_finite_positive_numbers(raw: Any, expected: float) -> None:
    result = oauth.parse_expires_at(raw)
    assert result == expected
    if expected == 0.0:
        assert math.copysign(1.0, result) == 1.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(1_900_000_000, "2030-03-17T17:46:40Z", id="valid-int"),
        pytest.param(1_900_000_000.9, "2030-03-17T17:46:40Z", id="valid-float-truncates-subsecond"),
        pytest.param(None, None, id="none"),
        pytest.param(0, None, id="zero"),
        pytest.param(-0.0, None, id="neg-zero"),
        pytest.param(-5.0, None, id="negative"),
        pytest.param(True, None, id="bool-true"),
        pytest.param(False, None, id="bool-false"),
        pytest.param("1900000000", None, id="numeric-string"),
        pytest.param("abc", None, id="garbage-string"),
        pytest.param(float("nan"), None, id="nan"),
        pytest.param(float("inf"), None, id="pos-inf"),
        pytest.param(float("-inf"), None, id="neg-inf"),
        pytest.param(10**400, None, id="huge-int-overflow"),
        pytest.param(1e12, None, id="past-year-9999"),
        pytest.param(1e20, None, id="past-platform-time-t"),
        pytest.param(1e308, None, id="max-finite-float"),
    ],
)
def test_expires_at_to_iso_formats_valid_epochs_and_guards_overflow(raw: Any, expected: str | None) -> None:
    assert oauth.expires_at_to_iso(raw) == expected


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(OSError(22, "Invalid argument"), id="oserror-windows-gmtime"),
        pytest.param(OverflowError("timestamp out of range"), id="overflow-error"),
        pytest.param(ValueError("year is out of range"), id="value-error"),
    ],
)
def test_expires_at_to_iso_handles_platform_fromtimestamp_errors(
    monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    """Exercises all platform `datetime.fromtimestamp` failure types (incl. Windows `OSError`) on any OS."""

    class _FailingDatetime:
        @staticmethod
        def fromtimestamp(_ts: float, *, tz: Any = None) -> Any:
            raise exc

    monkeypatch.setattr(oauth, "datetime", _FailingDatetime)
    assert oauth.expires_at_to_iso(1_900_000_000) is None


@pytest.mark.parametrize(
    ("token_data", "force", "skew_s", "expected"),
    [
        pytest.param({"access_token": "tok", "expires_at": 2_000.0}, False, 60.0, False, id="valid-outside-skew"),
        pytest.param({"access_token": "tok", "expires_at": 1_060.0}, False, 60.0, True, id="exact-skew-boundary"),
        pytest.param({"access_token": "tok", "expires_at": 1_060.001}, False, 60.0, False, id="just-outside-skew"),
        pytest.param({"access_token": "tok", "expires_at": 1_050.0}, False, 60.0, True, id="inside-skew"),
        pytest.param({"access_token": "tok", "expires_at": 900.0}, False, 60.0, True, id="expired"),
        pytest.param({"access_token": "tok", "expires_at": 1_100.0}, False, 120.0, True, id="custom-skew-triggers"),
        pytest.param({"access_token": "tok", "expires_at": 1_100.0}, False, 60.0, False, id="custom-skew-default-ok"),
        pytest.param({"access_token": "tok"}, False, 60.0, False, id="missing-expiry-rely-on-401"),
        pytest.param({"access_token": "tok", "expires_at": "garbage"}, False, 60.0, False, id="garbage-expiry"),
        pytest.param({"access_token": "tok", "expires_at": float("nan")}, False, 60.0, False, id="nan-expiry"),
        pytest.param({"access_token": "tok", "expires_at": float("inf")}, False, 60.0, False, id="pos-inf-expiry"),
        pytest.param({"access_token": "tok", "expires_at": float("-inf")}, False, 60.0, False, id="neg-inf-expiry"),
        pytest.param({"access_token": "tok", "expires_at": 0}, False, 60.0, False, id="zero-expiry"),
        pytest.param({"access_token": "tok", "expires_at": -10}, False, 60.0, False, id="negative-expiry"),
        pytest.param({"access_token": "tok", "expires_at": False}, False, 60.0, False, id="bool-false-expiry"),
        pytest.param({"access_token": "tok", "expires_at": 10**400}, False, 60.0, False, id="huge-int-expiry"),
        pytest.param({"access_token": "  ", "expires_at": 2_000.0}, False, 60.0, True, id="blank-token"),
        pytest.param({"expires_at": 2_000.0}, False, 60.0, True, id="missing-token"),
        pytest.param({"access_token": "tok", "expires_at": 2_000.0}, True, 60.0, True, id="forced"),
    ],
)
def test_token_needs_refresh(token_data: dict[str, Any], force: bool, skew_s: float, expected: bool) -> None:
    assert oauth.token_needs_refresh(token_data, force_refresh=force, now=1_000.0, skew_s=skew_s) is expected


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(None, id="none"),
        pytest.param(True, id="bool-true"),
        pytest.param(False, id="bool-false"),
        pytest.param("abc", id="garbage-string"),
        pytest.param("", id="empty-string"),
        pytest.param("  ", id="whitespace-string"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="pos-inf"),
        pytest.param(float("-inf"), id="neg-inf"),
        pytest.param("inf", id="string-inf"),
        pytest.param("-inf", id="string-neg-inf"),
        pytest.param("nan", id="string-nan"),
        pytest.param("1e400", id="string-overflow"),
        pytest.param(0, id="zero"),
        pytest.param(-0.0, id="neg-zero"),
        pytest.param(-30, id="neg-int"),
        pytest.param("-30", id="neg-string"),
        pytest.param(10**400, id="huge-pos-int-overflow"),
        pytest.param(-(10**400), id="huge-neg-int-overflow"),
    ],
)
def test_compute_expires_at_rejects_invalid_lifetimes(raw: Any) -> None:
    assert oauth.compute_expires_at(raw, now=1_000.0) is None


@pytest.mark.parametrize(
    ("raw_expires_in", "now"),
    [
        pytest.param(1e308, 1e308, id="sum-overflows-to-inf"),
        pytest.param(1800, float("nan"), id="nan-now"),
        pytest.param(1800, float("inf"), id="pos-inf-now"),
        pytest.param(1800, float("-inf"), id="neg-inf-now"),
        pytest.param(1800, True, id="bool-now"),
        pytest.param(1800, 10**400, id="huge-int-now"),
        pytest.param(1800, -5_000.0, id="sum-non-positive"),
        pytest.param(1e-5, 0.0, id="rounds-to-zero"),
    ],
)
def test_compute_expires_at_rejects_overflow_and_invalid_now(raw_expires_in: Any, now: Any) -> None:
    assert oauth.compute_expires_at(raw_expires_in, now=now) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(1800, 2_800.0, id="int"),
        pytest.param(1800.0, 2_800.0, id="float"),
        pytest.param("1800", 2_800.0, id="numeric-string"),
        pytest.param(" 1800 ", 2_800.0, id="padded-string"),
        pytest.param(1800.1234, 2_800.123, id="rounded-3-decimals"),
    ],
)
def test_compute_expires_at_adds_lifetime_to_now(raw: Any, expected: float) -> None:
    assert oauth.compute_expires_at(raw, now=1_000.0) == expected


def _find_non_stdlib_imports(source: str) -> list[str]:
    """Return any non-stdlib or relative imports anywhere in `source` (including local scopes)."""
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level = alias.name.split(".", 1)[0]
                if top_level not in ALLOWED_STDLIB_MODULES:
                    violations.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imported = ", ".join(alias.name for alias in node.names)
            if node.level > 0:
                dots = "." * node.level
                violations.append(f"from {dots}{mod} import {imported}")
                continue
            top_level = mod.split(".", 1)[0]
            if top_level not in ALLOWED_STDLIB_MODULES:
                violations.append(f"from {mod} import {imported}")
    return violations


def test_oauth_module_only_imports_stdlib() -> None:
    """`connectors/oauth.py` stays a dependency-free stdlib-only leaf module."""
    violations = _find_non_stdlib_imports(OAUTH_MODULE_PATH.read_text(encoding="utf-8"))
    assert violations == [], f"connectors/oauth.py must stay a stdlib-only leaf module, found: {violations}"


@pytest.mark.parametrize(
    "bad_source",
    [
        pytest.param("import httpx\n", id="third-party-import"),
        pytest.param("from pydantic import BaseModel\n", id="third-party-from"),
        pytest.param("import financial_planner.connectors.schwab\n", id="internal-absolute-import"),
        pytest.param("from financial_planner.util.numbers import safe_float\n", id="internal-util-from"),
        pytest.param("from .base import redact_secrets\n", id="sibling-connector-from"),
        pytest.param("from . import robinhood\n", id="sibling-connector-bare-dot"),
        pytest.param("from ..db import repository\n", id="parent-package-from"),
        pytest.param("def lazy():\n    import httpx\n    return httpx\n", id="local-scope-third-party"),
        pytest.param("def lazy_rel():\n    from . import schwab\n    return schwab\n", id="local-scope-relative"),
    ],
)
def test_oauth_leaf_ast_guard_catches_forbidden_imports(bad_source: str) -> None:
    """Anti-tautology guard: every forbidden import shape is caught by `_find_non_stdlib_imports`."""
    assert _find_non_stdlib_imports(bad_source), f"Guard missed forbidden import: {bad_source!r}"


@pytest.mark.parametrize(
    ("module", "attr_name", "expected_obj"),
    [
        pytest.param(schwab, "token_needs_refresh", oauth.token_needs_refresh, id="schwab-token_needs_refresh"),
        pytest.param(schwab, "compute_expires_at", oauth.compute_expires_at, id="schwab-compute_expires_at"),
        pytest.param(robinhood, "token_needs_refresh", oauth.token_needs_refresh, id="robinhood-token_needs_refresh"),
        pytest.param(robinhood, "_compute_expires_at", oauth.compute_expires_at, id="robinhood-_compute_expires_at"),
        pytest.param(robinhood, "_expires_at_to_iso", oauth.expires_at_to_iso, id="robinhood-_expires_at_to_iso"),
        pytest.param(auth_flows_tools, "expires_at_to_iso", oauth.expires_at_to_iso, id="auth_flows-expires_at_to_iso"),
    ],
)
def test_consumers_use_shared_oauth_helpers(module: ModuleType, attr_name: str, expected_obj: Any) -> None:
    assert getattr(module, attr_name) is expected_obj


def test_robinhood_removed_private_finite_number_helper() -> None:
    assert not hasattr(robinhood, "_is_finite_number")


# ── Schwab Individual Developer API adoption ──────────────────────────────


def _schwab_handler(token_response: dict[str, Any], seen: list[str]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/v1/oauth/token":
            return httpx.Response(200, json=token_response)
        if request.url.path == "/trader/v1/accounts":
            return httpx.Response(
                200,
                json=[
                    {
                        "securitiesAccount": {
                            "type": "INDIVIDUAL",
                            "accountNumber": "11112222",
                            "currentBalances": {"cashBalance": 10.0},
                        }
                    }
                ],
            )
        if request.url.path == "/trader/v1/accounts/accountNumbers":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    return handler


def _schwab_secrets(token_bundle: dict[str, Any] | str) -> MemorySecretStore:
    secrets = MemorySecretStore()
    secrets.set_secret("sw_api", "client_id", "synthetic-client-id")
    secrets.set_secret("sw_api", "client_secret", "synthetic-client-secret")
    raw_json = token_bundle if isinstance(token_bundle, str) else json.dumps(token_bundle)
    secrets.set_secret("sw_api", "oauth_token_json", raw_json)
    return secrets


@pytest.mark.parametrize(
    "raw_bundle",
    [
        pytest.param(
            json.dumps({"access_token": "still-valid", "refresh_token": "ref", "expires_at": "not-a-number"}),
            id="string-expiry",
        ),
        pytest.param(
            '{"access_token": "still-valid", "refresh_token": "ref", "expires_at": ' + "9" * 400 + "}",
            id="huge-int-overflow",
        ),
        pytest.param(
            json.dumps({"access_token": "still-valid", "refresh_token": "ref", "expires_at": False}),
            id="bool-false",
        ),
        pytest.param(
            json.dumps({"access_token": "still-valid", "refresh_token": "ref", "expires_at": -10}),
            id="negative",
        ),
    ],
)
async def test_schwab_malformed_stored_expiry_does_not_crash_sync(
    ledger_repo: LedgerRepository, raw_bundle: str
) -> None:
    ledger_repo.upsert_institution(SCHWAB_INST)
    secrets = _schwab_secrets(raw_bundle)
    seen: list[str] = []

    res = await SchwabApiConnector(secrets, http_transport=httpx.MockTransport(_schwab_handler({}, seen))).sync(
        SCHWAB_INST, ledger_repo
    )

    assert res.status == "ok", res.error
    assert "/v1/oauth/token" not in seen  # unknown expiry -> use the stored token


@pytest.mark.parametrize(
    "raw_bundle",
    [
        pytest.param(
            json.dumps({"access_token": "stale", "refresh_token": "ref", "expires_at": "not-a-number"}),
            id="string-expiry-401-recovery",
        ),
        pytest.param(
            '{"access_token": "stale", "refresh_token": "ref", "expires_at": ' + "9" * 400 + "}",
            id="huge-int-expiry-401-recovery",
        ),
    ],
)
async def test_schwab_malformed_stored_expiry_recovers_on_401_retry(
    ledger_repo: LedgerRepository, raw_bundle: str
) -> None:
    ledger_repo.upsert_institution(SCHWAB_INST)
    secrets = _schwab_secrets(raw_bundle)
    seen: list[tuple[str, str]] = []
    before = time.time()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("Authorization") or ""))
        if request.url.path == "/v1/oauth/token":
            return httpx.Response(200, json={"access_token": "fresh", "refresh_token": "ref-2", "expires_in": 3600})
        if request.url.path == "/trader/v1/accounts":
            if request.headers.get("Authorization") == "Bearer stale":
                return httpx.Response(401, json={"error": "invalid_token"})
            assert request.headers.get("Authorization") == "Bearer fresh"
            return httpx.Response(
                200,
                json=[
                    {
                        "securitiesAccount": {
                            "type": "INDIVIDUAL",
                            "accountNumber": "11112222",
                            "currentBalances": {"cashBalance": 10.0},
                        }
                    }
                ],
            )
        if request.url.path == "/trader/v1/accounts/accountNumbers":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    res = await SchwabApiConnector(secrets, http_transport=httpx.MockTransport(handler)).sync(
        SCHWAB_INST, ledger_repo
    )

    assert res.status == "ok", res.error
    paths = [p for p, _ in seen]
    assert paths.count("/v1/oauth/token") == 1
    assert paths.count("/trader/v1/accounts") == 2
    saved_raw = secrets.get_secret("sw_api", "oauth_token_json")
    assert saved_raw is not None
    saved = json.loads(saved_raw)
    assert saved["access_token"] == "fresh"
    assert isinstance(saved["expires_at"], float)
    assert math.isfinite(saved["expires_at"])
    assert before + 3600 - 5 <= saved["expires_at"] <= time.time() + 3600 + 5


@pytest.mark.parametrize(
    ("raw_expires_in", "expected_lifetime_s"),
    [
        pytest.param(3600, 3600.0, id="int-3600"),
        pytest.param("900", 900.0, id="numeric-string-900"),
        pytest.param(2700.5, 2700.5, id="float-2700-5"),
    ],
)
async def test_schwab_refresh_honors_valid_non_default_expires_in(
    ledger_repo: LedgerRepository, raw_expires_in: Any, expected_lifetime_s: float
) -> None:
    """Anti-tautology guard: valid `expires_in` values != 1800 s are honored instead of falling back to 30 minutes."""
    assert expected_lifetime_s != schwab.SCHWAB_DEFAULT_TOKEN_LIFETIME_S
    ledger_repo.upsert_institution(SCHWAB_INST)
    secrets = _schwab_secrets({"access_token": "expired", "refresh_token": "ref", "expires_at": time.time() - 100})
    seen: list[str] = []
    before = time.time()
    token_response = {"access_token": "fresh", "refresh_token": "ref-2", "expires_in": raw_expires_in}

    res = await SchwabApiConnector(
        secrets, http_transport=httpx.MockTransport(_schwab_handler(token_response, seen))
    ).sync(SCHWAB_INST, ledger_repo)

    assert res.status == "ok", res.error
    assert "/v1/oauth/token" in seen
    saved_raw = secrets.get_secret("sw_api", "oauth_token_json")
    assert saved_raw is not None
    saved = json.loads(saved_raw)
    assert saved["access_token"] == "fresh"
    assert isinstance(saved["expires_at"], float)
    assert math.isfinite(saved["expires_at"])
    assert saved["expires_at"] == round(saved["expires_at"], 3)
    assert before + expected_lifetime_s - 5 <= saved["expires_at"] <= time.time() + expected_lifetime_s + 5


@pytest.mark.parametrize(
    "token_response",
    [
        pytest.param({"access_token": "fresh", "refresh_token": "ref-2", "expires_in": "abc"}, id="garbage-string"),
        pytest.param({"access_token": "fresh", "refresh_token": "ref-2", "expires_in": -30}, id="negative"),
        pytest.param({"access_token": "fresh", "refresh_token": "ref-2", "expires_in": 0}, id="zero"),
        pytest.param({"access_token": "fresh", "refresh_token": "ref-2", "expires_in": None}, id="null"),
        pytest.param({"access_token": "fresh", "refresh_token": "ref-2", "expires_in": True}, id="bool-true"),
        pytest.param({"access_token": "fresh", "refresh_token": "ref-2", "expires_in": False}, id="bool-false"),
        pytest.param({"access_token": "fresh", "refresh_token": "ref-2"}, id="omitted-key"),
    ],
)
async def test_schwab_refresh_with_invalid_expires_in_defaults_to_30_minutes(
    ledger_repo: LedgerRepository, token_response: dict[str, Any]
) -> None:
    ledger_repo.upsert_institution(SCHWAB_INST)
    secrets = _schwab_secrets({"access_token": "expired", "refresh_token": "ref", "expires_at": time.time() - 100})
    seen: list[str] = []
    before = time.time()

    res = await SchwabApiConnector(
        secrets, http_transport=httpx.MockTransport(_schwab_handler(token_response, seen))
    ).sync(SCHWAB_INST, ledger_repo)

    assert res.status == "ok", res.error
    assert "/v1/oauth/token" in seen
    saved_raw = secrets.get_secret("sw_api", "oauth_token_json")
    assert saved_raw is not None
    saved = json.loads(saved_raw)
    assert saved["access_token"] == "fresh"
    assert math.isfinite(saved["expires_at"])
    assert saved["expires_at"] == round(saved["expires_at"], 3)
    assert before + 1800 - 5 <= saved["expires_at"] <= time.time() + 1800 + 5


@pytest.mark.parametrize(
    "raw_literal",
    [
        pytest.param(b"Infinity", id="pos-infinity"),
        pytest.param(b"-Infinity", id="neg-infinity"),
        pytest.param(b"NaN", id="nan"),
        pytest.param(b"9" * 400, id="huge-int-overflow"),
    ],
)
async def test_schwab_refresh_with_non_finite_expires_in_defaults_to_30_minutes(
    ledger_repo: LedgerRepository, raw_literal: bytes
) -> None:
    ledger_repo.upsert_institution(SCHWAB_INST)
    secrets = _schwab_secrets({"access_token": "expired", "refresh_token": "ref", "expires_at": time.time() - 100})
    seen: list[str] = []
    before = time.time()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth/token":
            seen.append(request.url.path)
            return httpx.Response(200, content=b'{"access_token": "fresh", "expires_in": ' + raw_literal + b"}")
        return _schwab_handler({}, seen)(request)

    res = await SchwabApiConnector(secrets, http_transport=httpx.MockTransport(handler)).sync(
        SCHWAB_INST, ledger_repo
    )

    assert res.status == "ok", res.error
    assert "/v1/oauth/token" in seen
    saved_raw = secrets.get_secret("sw_api", "oauth_token_json")
    assert saved_raw is not None
    saved = json.loads(saved_raw)
    assert saved["access_token"] == "fresh"
    assert math.isfinite(saved["expires_at"])
    assert saved["expires_at"] == round(saved["expires_at"], 3)
    assert before + 1800 - 5 <= saved["expires_at"] <= time.time() + 1800 + 5


# ── Robinhood & tools/auth_flows.py overflow / out-of-range expiry guards ──


@pytest.mark.parametrize(
    "raw_expires_at",
    [
        pytest.param("9" * 400, id="huge-int-overflow"),
        pytest.param("1e12", id="past-year-9999"),
        pytest.param("1e20", id="past-platform-time-t"),
    ],
)
async def test_robinhood_check_health_and_sync_survive_overflow_and_out_of_range_expires_at(
    ledger_repo: LedgerRepository, raw_expires_at: str
) -> None:
    ledger_repo.upsert_institution(ROBINHOOD_INST)
    secrets = MemorySecretStore()
    # Non-refreshable bundle exercises consent_expires_at ISO formatting in both check_health() and sync().
    secrets.set_secret("rh_us", "oauth_token_json", '{"access_token": "tok-valid", "expires_at": ' + raw_expires_at + "}")

    session = FakeSchemaMcpSession([("get_accounts", {})], lambda n, a: {"accounts": []})
    connector = RobinhoodMcpConnector(secrets, session_factory=make_mcp_factory(session))

    health = await connector.check_health(ROBINHOOD_INST)
    assert health.ok is True
    assert health.consent_expires_at is None

    res = await connector.sync(ROBINHOOD_INST, ledger_repo)
    assert res.status == "ok", res.error
    inst_row = ledger_repo.get_institution("rh_us")
    assert inst_row is not None
    assert inst_row["consent_expires_at"] is None


@pytest.mark.parametrize(
    "raw_expires_in",
    [
        pytest.param(b"1e12", id="past-year-9999"),
        pytest.param(b"1e20", id="past-platform-time-t"),
        pytest.param(b"9" * 400, id="huge-int-overflow"),
    ],
)
async def test_app_robinhood_complete_auth_survives_out_of_range_expires_in(
    tmp_path: Path, raw_expires_in: bytes
) -> None:
    def oauth_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if ".well-known/oauth-protected-resource" in url:
            return httpx.Response(200, json={"resource": ROBINHOOD_MCP_DEFAULT_URL, "authorization_servers": [ROBINHOOD_DEFAULT_ISSUER]})
        if ".well-known/oauth-authorization-server" in url:
            return httpx.Response(
                200,
                json={
                    "issuer": ROBINHOOD_DEFAULT_ISSUER,
                    "authorization_endpoint": ROBINHOOD_DEFAULT_AUTHORIZATION_ENDPOINT,
                    "registration_endpoint": ROBINHOOD_DEFAULT_REGISTRATION_ENDPOINT,
                    "token_endpoint": ROBINHOOD_DEFAULT_TOKEN_ENDPOINT,
                },
            )
        if url == ROBINHOOD_DEFAULT_REGISTRATION_ENDPOINT:
            return httpx.Response(201, json={"client_id": "rh-synthetic-client"})
        if url == ROBINHOOD_DEFAULT_TOKEN_ENDPOINT:
            return httpx.Response(
                200,
                content=b'{"access_token": "rh-non-refreshable-tok", "token_type": "Bearer", "expires_in": '
                + raw_expires_in
                + b"}",
            )
        return httpx.Response(404)

    secrets = MemorySecretStore()
    rh_override = RobinhoodMcpConnector(secrets, http_transport=httpx.MockTransport(oauth_handler))
    mcp, runtime = create_server(
        data_dir=tmp_path,
        demo=False,
        secret_store=secrets,
        connector_overrides=[rh_override],
    )
    add_inst = await mcp.get_tool("app_add_institution")
    start_auth = await mcp.get_tool("app_robinhood_start_auth")
    complete_auth = await mcp.get_tool("app_robinhood_complete_auth")

    add_inst.fn(
        {
            "mode": "create",
            "id": "rh_overflow",
            "name": "Synthetic Robinhood",
            "connector_type": "robinhood_mcp",
            "country_group": "US",
            "config": {},
        }
    )
    start_res = await start_auth.fn(institution_id="rh_overflow", redirect_url="http://localhost:8766/callback")
    state = parse_qs(urlparse(start_res["auth_url"]).query)["state"][0]
    cb = f"http://localhost:8766/callback?code=synthetic-code&state={state}&iss=https%3A%2F%2Fagent.robinhood.com%2Fmcp%2Ftrading"

    comp_res = await complete_auth.fn(institution_id="rh_overflow", callback_url=cb)
    assert comp_res["status"] == "authorized"
    assert comp_res["expires_at"] is None
    inst_row = runtime.repo.get_institution("rh_overflow")
    assert inst_row is not None
    assert inst_row["consent_expires_at"] is None
