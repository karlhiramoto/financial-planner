"""Regression & anti-tautology tests for Phase 1 drift-bug fixes."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from financial_planner.connector_config import ALLOWED_CONFIG_KEYS_BY_CONNECTOR
from financial_planner.connectors.statement_parsers._common import parse_number_optional
from financial_planner.connectors.statement_parsers.ibkr_statement import parse_ibkr_activity_csv
from financial_planner.connectors.statement_parsers.registry import dispatch_statement_parser
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines import analyst, rebalancer, spending, tax_planner
from financial_planner.main import create_server
from financial_planner.profile import UserProfile
from financial_planner.secrets import MemorySecretStore
from financial_planner.util.currency import format_fx_fallback_warning, validate_iso_currency_code
from financial_planner.util.dates import utc_today


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("--", None),
        ("N/A", None),
        ("not-a-number", None),
        ("NaN", None),
        ("Infinity", None),
        ("0", 0.0),
        ("0.00", 0.0),
        ("-0.00", 0.0),
        ("$1,234.50", 1234.5),
        ("(42.10)", -42.1),
    ],
)
def test_parse_number_optional_distinguishes_blank_from_zero(raw: str | None, expected: float | None) -> None:
    res = parse_number_optional(raw)
    if expected is None:
        assert res is None
    else:
        assert res == pytest.approx(expected)


def test_ibkr_activity_csv_blank_nav_cell_does_not_overwrite_with_zero(
    ledger_repo: LedgerRepository,
    tmp_path: Path,
) -> None:
    """Blank/N/A NAV rows must be skipped via `parse_number_optional` instead of zeroing cash/stock/total."""
    csv_text = "\n".join(
        [
            "Statement,Header,Field Name,Field Value",
            "Statement,Data,Period,\"January 1, 2026 - March 31, 2026\"",
            "Account Information,Header,Field Name,Field Value",
            "Account Information,Data,Account,U1234567",
            "Account Information,Data,Base Currency,USD",
            "Net Asset Value,Header,Asset Class,Current Total",
            "Net Asset Value,Data,Cash,1500.00",
            "Net Asset Value,Data,Cash,--",
            "Net Asset Value,Data,Total,1500.00",
            "Net Asset Value,Data,Total,",
        ]
    )
    p = tmp_path / "ibkr_nav.csv"
    p.write_text(csv_text, encoding="utf-8")

    with ledger_repo.immediate_transaction() as conn:
        res = parse_ibkr_activity_csv(p, ledger_repo, document_id=None, conn=conn)
    assert res is not None
    accts = ledger_repo.list_accounts(active_only=False)
    assert len(accts) == 1
    assert accts[0]["balance_local"] == pytest.approx(1500.0)


def test_registry_explicit_ibkr_activity_csv_hint_dispatches_correctly(
    ledger_repo: LedgerRepository,
    tmp_path: Path,
) -> None:
    csv_text = "\n".join(
        [
            "Statement,Header,Field Name,Field Value",
            "Statement,Data,Period,\"January 1, 2026 - March 31, 2026\"",
            "Account Information,Header,Field Name,Field Value",
            "Account Information,Data,Account,U7654321",
            "Account Information,Data,Base Currency,USD",
            "Net Asset Value,Header,Asset Class,Current Total",
            "Net Asset Value,Data,Cash,250.00",
            "Net Asset Value,Data,Total,250.00",
        ]
    )
    p = tmp_path / "ibkr_hint.csv"
    p.write_text(csv_text, encoding="utf-8")

    with ledger_repo.immediate_transaction() as conn:
        res = dispatch_statement_parser(p, ledger_repo, document_id=None, parser_hint="ibkr_activity_csv", conn=conn)
    assert res is not None
    parser_name, summary = res
    assert parser_name == "ibkr_activity_csv"
    assert summary["accounts_updated"] == 1


def test_connector_config_keys_include_schwab_lookback_and_teller_tx_count() -> None:
    assert "tx_lookback_days" in ALLOWED_CONFIG_KEYS_BY_CONNECTOR["schwab_api"]
    assert "tx_count" in ALLOWED_CONFIG_KEYS_BY_CONNECTOR["teller"]
    assert "tx_lookback_days" in ALLOWED_CONFIG_KEYS_BY_CONNECTOR["teller"]


async def test_institutions_accepts_schwab_lookback_teller_tx_count_and_rejects_non_ascii_aspsp_country(
    tmp_path: Path,
) -> None:
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "id": "schwab_cfg_test",
                "name": "Schwab Test",
                "connector_type": "schwab_api",
                "config": {"tx_lookback_days": 180},
            }
        },
    )
    schwab_inst = runtime.repo.get_institution("schwab_cfg_test")
    assert schwab_inst is not None
    assert schwab_inst["config"]["tx_lookback_days"] == 180

    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "id": "teller_cfg_test",
                "name": "Teller Test",
                "connector_type": "teller",
                "config": {"tx_count": 250},
            }
        },
    )
    teller_inst = runtime.repo.get_institution("teller_cfg_test")
    assert teller_inst is not None
    assert teller_inst["config"]["tx_count"] == 250

    with pytest.raises(Exception, match="aspsp_country"):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "id": "eb_non_ascii",
                    "name": "EB Test",
                    "connector_type": "enable_banking",
                    "config": {"aspsp_country": "ΕΓ"},
                }
            },
        )


def test_validate_iso_currency_code_rejects_non_ascii_and_formats_fallback_warning() -> None:
    assert validate_iso_currency_code(" eur ") == "EUR"
    with pytest.raises(ValueError, match="3-letter ISO-4217"):
        validate_iso_currency_code("ΕΥΡ")
    msg = format_fx_fallback_warning("JPY", 1.0 / 150.0, subject="retirement spend")
    assert "JPY/USD" in msg
    assert "USD/JPY 150.00" in msg
    assert "for retirement spend" in msg


async def test_enable_banking_complete_auth_uses_snapshotted_mode_demo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Flipping runtime.demo mid-await must not strand or mis-commit the pending EB auth lease."""
    secrets = MemorySecretStore()
    mcp, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=secrets)
    runtime.repo.upsert_institution(
        {
            "id": "eb_mode_test",
            "name": "EB Mode Test",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "config": {"app_id": "11111111-2222-3333-4444-555555555555", "aspsp_name": "DemoBank"},
            "enabled": True,
        }
    )
    secrets.set_secret("eb_mode_test", "app_id", "11111111-2222-3333-4444-555555555555")
    synthetic_pem = "-----BEGIN " + "PRIVATE KEY-----\nTEST\n-----END " + "PRIVATE KEY-----"
    secrets.set_secret("eb_mode_test", "private_key_pem", synthetic_pem)
    runtime.store_pending_eb_auth("eb_mode_test", "state_abc", "2026-12-31T00:00:00Z", demo=False)

    async def _fake_exchange(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        # Simulate user switching to demo mode while HTTP exchange is in flight
        runtime.demo = True
        return {
            "session_id": "sess_123",
            "valid_until": "2026-12-31T00:00:00Z",
            "accounts_count": 0,
            "accounts_summary": [],
        }

    monkeypatch.setattr("financial_planner.tools.auth_flows.exchange_enable_banking_session", _fake_exchange)

    res = await mcp.call_tool(
        "app_enable_banking_complete_auth",
        {
            "institution_id": "eb_mode_test",
            "callback_url_or_code": "https://localhost/cb?code=code_123&state=state_abc",
        },
    )
    assert res.structured_content["institution_id"] == "eb_mode_test"
    # Pending lease in Live mode (demo=False) must have been committed (consumed), not leaked!
    with pytest.raises(ValueError, match="No active Enable Banking authorization session"):
        runtime.acquire_pending_eb_auth("eb_mode_test", "state_abc", demo=False)


def test_rebalancer_validates_finite_inputs_and_case_insensitive_lot_lookup(
    ledger_repo: LedgerRepository,
) -> None:
    with pytest.raises(ValueError, match="contribution_usd"):
        rebalancer.compute_rebalancing_plan(ledger_repo, contribution_usd=float("nan"))
    with pytest.raises(ValueError, match="max_drift_pct"):
        rebalancer.compute_rebalancing_plan(ledger_repo, max_drift_pct=float("inf"))
    with pytest.raises(ValueError, match="single_stock_limit_pct"):
        rebalancer.compute_rebalancing_plan(ledger_repo, single_stock_limit_pct=float("nan"))

    lots = [
        {
            "normalized_ticker": "vti",
            "quantity": 10.0,
            "cost_basis_usd": 1000.0,
            "acquired_date": "2024-01-01",
        }
    ]
    gain, label = rebalancer._estimate_lot_ordered_gain(
        lots,
        {"VTI": 150.0},
        sell_usd=750.0,
        today=date(2026, 6, 1),
    )
    assert gain == pytest.approx(250.0)
    assert label == "LT lots"


def test_analyst_rejects_non_finite_risk_free_and_benchmark_weights(ledger_repo: LedgerRepository) -> None:
    with pytest.raises(ValueError, match="risk_free_rate"):
        analyst.analyze_portfolio_performance(ledger_repo, risk_free_rate=float("nan"))
    with pytest.raises(ValueError, match="custom_benchmark"):
        analyst.analyze_portfolio_performance(ledger_repo, custom_benchmark={"^GSPC": float("nan")})


def test_spending_classifies_past_disposed_date_property_as_sold(ledger_repo: LedgerRepository) -> None:
    past_date = (utc_today() - timedelta(days=5)).isoformat()
    ledger_repo.upsert_property(
        {
            "id": "prop_sold_by_date",
            "name": "Past Disposed Rental",
            "property_role": "managed_rental",
            "country": "US",
            "currency": "USD",
            "estimated_value": 200_000.0,
            "active": True,
            "disposed_date": past_date,
        }
    )
    res = spending.analyze_spending(ledger_repo, run_pipeline=False)
    assert all(p["id"] != "prop_sold_by_date" for p in res["available_properties"])
    assert any(p["id"] == "prop_sold_by_date" for p in res["sold_properties"])


def test_tax_planner_uses_trimmed_display_name_for_account_labels(ledger_repo: LedgerRepository) -> None:
    ledger_repo.upsert_institution(
        {"id": "eu_broker", "name": "EU Broker", "connector_type": "manual", "country_group": "ES", "enabled": True}
    )
    ledger_repo.upsert_account(
        {
            "id": "acc_nick",
            "institution_id": "eu_broker",
            "external_id": "ext_nick",
            "name": "Raw Synced Name",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "EUR",
            "balance_local": 20_000.0,
            "active": True,
            "include_in_net_worth": True,
            "is_dedup_primary": True,
        }
    )
    ledger_repo.update_account_metadata("acc_nick", display_name="  My Nickname  ")
    plan = tax_planner.simulate_tax_plan(ledger_repo, UserProfile(), tax_residency_pack="US_ES")
    fbar = next(w for w in plan["cross_border_watchpoints"] if w["code"] == "FBAR")
    assert "My Nickname" in fbar["detail"]
    assert "Raw Synced Name" not in fbar["detail"]


def test_runtime_reset_live_state_clears_ledger_and_profile_bytes(tmp_path: Path) -> None:
    _, runtime = create_server(data_dir=tmp_path, demo=False, secret_store=MemorySecretStore())
    runtime.store_pending_eb_auth("eb_tmp", "st", demo=False)
    before_epoch = runtime._restore_epoch[False]
    runtime.reset_live_state()
    assert runtime._restore_epoch[False] == before_epoch + 1
    assert runtime._live_profile_bytes is None
    assert not (tmp_path / "profile.yaml").exists()
    with pytest.raises(ValueError, match="No active Enable Banking authorization session"):
        runtime.acquire_pending_eb_auth("eb_tmp", "st", demo=False)


def test_schwab_connector_accepts_base_url_fallback(
    ledger_repo: LedgerRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify SchwabConnector reads `base_url` when `api_base_url` is absent."""
    from financial_planner.connectors.schwab import SchwabApiConnector

    monkeypatch.setenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", "1")

    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, json=[])

    secrets = MemorySecretStore()
    secrets.set_secret(
        "schwab_test",
        "oauth_token_json",
        json.dumps({"access_token": "tok", "expires_at": "2099-01-01T00:00:00Z"}),
    )
    conn = SchwabApiConnector(secrets, http_transport=httpx.MockTransport(_handler))
    import asyncio

    res = asyncio.run(
        conn.sync(
            {
                "id": "schwab_test",
                "config": {"base_url": "https://127.0.0.1:9999/schwab-custom"},
            },
            ledger_repo,
        )
    )
    assert res.status == "ok"
    assert any(u.startswith("https://127.0.0.1:9999/schwab-custom/trader/v1/accounts") for u in seen_urls)
