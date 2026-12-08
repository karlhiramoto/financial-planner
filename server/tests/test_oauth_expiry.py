"""Shared OAuth token-expiry helpers (`connectors/oauth.py`) and their Schwab/Robinhood adoption.

Schwab used `float(expires_at or 0)` and `float(expires_in or 1800)`: a malformed stored expiry
crashed the sync, and a garbage, non-positive or non-finite `expires_in` from the token endpoint
was persisted as an already-expired, `NaN` or never-expiring token. Both brokers now share the
finite-number guards Robinhood already had.
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from financial_planner.connectors import oauth, robinhood
from financial_planner.connectors.schwab import SchwabApiConnector
from financial_planner.db.repository import LedgerRepository
from financial_planner.secrets import MemorySecretStore

SCHWAB_INST: dict[str, Any] = {
    "id": "sw_api",
    "name": "Synthetic Schwab",
    "connector_type": "schwab_api",
    "country_group": "US",
    "config": {"api_base_url": "https://schwab.example.invalid"},
}


# ── Unit: parse_expires_at / token_needs_refresh / compute_expires_at ─────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (1_900_000_000, 1_900_000_000.0),
        (1_900_000_000.5, 1_900_000_000.5),
        (None, 0.0),
        ("1900000000", 0.0),
        ("not-a-number", 0.0),
        (True, 0.0),
        (float("nan"), 0.0),
        (float("inf"), 0.0),
        (-5.0, 0.0),
        (0, 0.0),
    ],
)
def test_parse_expires_at_accepts_only_finite_positive_numbers(raw: Any, expected: float) -> None:
    assert oauth.parse_expires_at(raw) == expected


@pytest.mark.parametrize(
    ("token_data", "force", "expected"),
    [
        ({"access_token": "tok", "expires_at": 2_000.0}, False, False),  # valid, outside skew
        ({"access_token": "tok", "expires_at": 1_050.0}, False, True),  # inside 60 s skew
        ({"access_token": "tok", "expires_at": 900.0}, False, True),  # expired
        ({"access_token": "tok"}, False, False),  # unknown expiry: use token, rely on 401 retry
        ({"access_token": "tok", "expires_at": "garbage"}, False, False),
        ({"access_token": "tok", "expires_at": float("nan")}, False, False),
        ({"access_token": "  ", "expires_at": 2_000.0}, False, True),  # blank token
        ({"expires_at": 2_000.0}, False, True),  # missing token
        ({"access_token": "tok", "expires_at": 2_000.0}, True, True),  # forced
    ],
)
def test_token_needs_refresh(token_data: dict[str, Any], force: bool, expected: bool) -> None:
    assert oauth.token_needs_refresh(token_data, force_refresh=force, now=1_000.0) is expected


@pytest.mark.parametrize("raw", [None, True, "abc", float("nan"), float("inf"), 0, -30, "-30"])
def test_compute_expires_at_rejects_invalid_lifetimes(raw: Any) -> None:
    assert oauth.compute_expires_at(raw) is None


@pytest.mark.parametrize("raw", [1800, 1800.0, "1800"])
def test_compute_expires_at_adds_lifetime_to_now(raw: Any) -> None:
    assert oauth.compute_expires_at(raw, now=1_000.0) == 2_800.0


def test_robinhood_uses_shared_expiry_helper() -> None:
    assert robinhood._compute_expires_at is oauth.compute_expires_at


# ── Schwab Individual Developer API adoption ──────────────────────────────


def _schwab_handler(token_response: dict[str, Any], seen: list[str]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/v1/oauth/token":
            return httpx.Response(200, json=token_response)
        if request.url.path == "/trader/v1/accounts":
            return httpx.Response(
                200,
                json=[{"securitiesAccount": {"type": "INDIVIDUAL", "accountNumber": "11112222", "currentBalances": {"cashBalance": 10.0}}}],
            )
        if request.url.path == "/trader/v1/accounts/accountNumbers":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    return handler


def _schwab_secrets(token_bundle: dict[str, Any]) -> MemorySecretStore:
    secrets = MemorySecretStore()
    secrets.set_secret("sw_api", "client_id", "synthetic-client-id")
    secrets.set_secret("sw_api", "client_secret", "synthetic-client-secret")
    secrets.set_secret("sw_api", "oauth_token_json", json.dumps(token_bundle))
    return secrets


async def test_schwab_malformed_stored_expiry_does_not_crash_sync(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    repo.upsert_institution(SCHWAB_INST)
    secrets = _schwab_secrets({"access_token": "still-valid", "refresh_token": "ref", "expires_at": "not-a-number"})
    seen: list[str] = []

    res = await SchwabApiConnector(secrets, http_transport=httpx.MockTransport(_schwab_handler({}, seen))).sync(
        SCHWAB_INST, repo
    )

    assert res.status == "ok", res.error
    assert "/v1/oauth/token" not in seen  # unknown expiry -> use the stored token


@pytest.mark.parametrize("bad_expires_in", ["abc", -30, 0, None])
async def test_schwab_refresh_with_invalid_expires_in_defaults_to_30_minutes(
    tmp_path: Path, bad_expires_in: Any
) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    repo.upsert_institution(SCHWAB_INST)
    secrets = _schwab_secrets({"access_token": "expired", "refresh_token": "ref", "expires_at": time.time() - 100})
    token_response = {"access_token": "fresh", "refresh_token": "ref-2", "expires_in": bad_expires_in}
    seen: list[str] = []
    before = time.time()

    res = await SchwabApiConnector(
        secrets, http_transport=httpx.MockTransport(_schwab_handler(token_response, seen))
    ).sync(SCHWAB_INST, repo)

    assert res.status == "ok", res.error
    saved_raw = secrets.get_secret("sw_api", "oauth_token_json")
    assert saved_raw is not None
    saved = json.loads(saved_raw)
    assert saved["access_token"] == "fresh"
    assert math.isfinite(saved["expires_at"])
    assert before + 1800 - 5 <= saved["expires_at"] <= time.time() + 1800 + 5


async def test_schwab_refresh_with_non_finite_expires_in_defaults_to_30_minutes(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "ledger.db")
    repo.upsert_institution(SCHWAB_INST)
    secrets = _schwab_secrets({"access_token": "expired", "refresh_token": "ref", "expires_at": time.time() - 100})
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth/token":
            # Python's json module emits/accepts the non-standard `Infinity` literal.
            return httpx.Response(200, content=b'{"access_token": "fresh", "expires_in": Infinity}')
        return _schwab_handler({}, seen)(request)

    res = await SchwabApiConnector(secrets, http_transport=httpx.MockTransport(handler)).sync(SCHWAB_INST, repo)

    assert res.status == "ok", res.error
    saved_raw = secrets.get_secret("sw_api", "oauth_token_json")
    assert saved_raw is not None
    assert math.isfinite(json.loads(saved_raw)["expires_at"])
