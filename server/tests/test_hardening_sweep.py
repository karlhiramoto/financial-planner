"""Regression tests for PR 1 security, accounting, SQL index/FX cache, and parser hardening."""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from financial_planner.backup import (
    create_backup_archive,
    import_backup_source,
    inspect_backup_source,
    validate_and_sanitize_institution,
)
from financial_planner.connectors.base import (
    allow_local_api_base,
    validate_pinned_endpoint_url,
    validate_secure_endpoint_url,
)
from financial_planner.connectors.ibkr import (
    IBKR_MCP_DEFAULT_URL,
    IbkrMcpConnector,
    validate_ibkr_flex_base_url,
    validate_ibkr_mcp_url,
)
from financial_planner.connectors.mcp_readonly_client import (
    ReadOnlyMcpClient,
    is_strictly_readonly_tool_name,
)
from financial_planner.connectors.schwab import (
    SchwabApiConnector,
    SchwabMcpConnector,
    validate_schwab_api_base_url,
    validate_schwab_mcp_url,
    validate_schwab_token_url,
)
from financial_planner.connectors.statement_parsers.broker_csv_ofx import _map_broker_csv_action
from financial_planner.connectors.teller import TellerConnector, validate_teller_api_base_url
from financial_planner.db.repository import LedgerRepository
from financial_planner.engines.drawdown import (
    _compute_initial_drawdown_buckets,
    _run_mc_vectorized,
    _simulate_single_path,
)
from financial_planner.engines.net_worth_history import rebuild_net_worth_history
from financial_planner.engines.spending import analyze_spending
from financial_planner.engines.tax_planner import (
    _canonical_ticker_set,
    _is_pfic_candidate,
    _ticker_patterns,
    analyze_tax_loss_harvesting,
    simulate_tax_plan,
)
from financial_planner.profile import UserProfile
from financial_planner.secrets import MemorySecretStore

# ── 1. SSRF Host-Pinning & Ungated Localhost Hardening ──────────────────────


@pytest.mark.parametrize(
    ("validator", "bad_url", "err_match"),
    [
        (validate_ibkr_flex_base_url, "https://evil.example.invalid/Flex", "not permitted"),
        (validate_ibkr_flex_base_url, "http://127.0.0.1:8080/Flex", "must use HTTPS"),
        (validate_ibkr_flex_base_url, "https://127.0.0.1:8080/Flex", "not permitted"),
        (validate_ibkr_mcp_url, "https://evil.example.invalid/mcp", "not permitted"),
        (validate_ibkr_mcp_url, "https://ibkr.com/mcp", "not permitted"),
        (validate_ibkr_mcp_url, "http://localhost:9000/mcp", "must use HTTPS"),
        (validate_ibkr_mcp_url, "https://api.ibkr.com/mcp?foo=1\r\nX-Inj: 1", "control characters"),
        (validate_ibkr_mcp_url, "https://api.ibkr.com\t/mcp", "control characters"),
        (validate_ibkr_mcp_url, "https://@api.ibkr.com/mcp", "userinfo"),
        (validate_ibkr_mcp_url, "https://api.ibkr.com:9999/mcp", "Non-default port"),
        (validate_ibkr_mcp_url, "https://api.ibkr.com/mcp#frag", "query parameters"),
        (validate_ibkr_mcp_url, "https://api.ibkr.com/mcp?", "query parameters"),
        (validate_ibkr_mcp_url, "https://api.ibkr.com/mcp#", "query parameters"),
        (validate_ibkr_mcp_url, "https://api.ibkr.com/mcp;", "query parameters"),
        (validate_ibkr_mcp_url, r"https://evil.example\.ibkr.com/mcp", "backslash"),
        (validate_schwab_api_base_url, "https://evil.example.invalid", "not permitted"),
        (validate_schwab_api_base_url, "https://api.schwabapi.com?x=1", "query parameters"),
        (validate_schwab_api_base_url, "http://127.0.0.1:8081", "must use HTTPS"),
        (validate_schwab_token_url, "https://evil.example.invalid/v1/oauth/token", "not permitted"),
        (validate_schwab_mcp_url, "https://evil.example.invalid/mcp", "not permitted"),
        (validate_schwab_mcp_url, "https://schwab.com/mcp", "not permitted"),
        (validate_schwab_mcp_url, "http://localhost:9001/mcp", "must use HTTPS"),
        (validate_teller_api_base_url, "https://evil.example.invalid", "not permitted"),
        (validate_teller_api_base_url, "http://127.0.0.1:8082", "must use HTTPS"),
    ],
)
def test_connector_url_validators_reject_untrusted_and_ungated_localhost(
    monkeypatch: pytest.MonkeyPatch,
    validator: Any,
    bad_url: str,
    err_match: str,
) -> None:
    monkeypatch.delenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", raising=False)
    with pytest.raises(ValueError, match=err_match):
        validator(bad_url)


@pytest.mark.parametrize(
    ("inst_id", "connector_type", "cfg", "err_match"),
    [
        ("ib_flex_b", "ibkr_flex", {"base_url": "https://attacker.example.invalid/flex"}, "not permitted"),
        ("ib_flex_a", "ibkr_flex", {"api_base_url": "https://127.0.0.1:9999/flex"}, "not permitted"),
        ("ib_mcp_b", "ibkr_mcp", {"mcp_url": "https://attacker.example.invalid/mcp"}, "not permitted"),
        ("sw_api_b", "schwab_api", {"api_base_url": "https://attacker.example.invalid"}, "not permitted"),
        ("sw_base_b", "schwab_api", {"base_url": "https://127.0.0.1:9999"}, "not permitted"),
        ("sw_tok_b", "schwab_api", {"oauth_token_url": "https://attacker.example.invalid/tok"}, "not permitted"),
        ("sw_mcp_b", "schwab_mcp", {"mcp_url": "https://attacker.example.invalid/mcp"}, "not permitted"),
        ("tl_b", "teller", {"api_base_url": "https://attacker.example.invalid"}, "not permitted"),
        ("tl_l", "teller", {"api_base_url": "http://127.0.0.1:8082"}, "must use HTTPS"),
    ],
)
def test_backup_validate_and_sanitize_institution_pins_all_connectors(
    monkeypatch: pytest.MonkeyPatch,
    inst_id: str,
    connector_type: str,
    cfg: dict[str, Any],
    err_match: str,
) -> None:
    monkeypatch.delenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", raising=False)
    with pytest.raises(ValueError, match=err_match):
        validate_and_sanitize_institution(
            {
                "id": inst_id,
                "name": f"Bad {inst_id}",
                "connector_type": connector_type,
                "country_group": "US",
                "config": cfg,
            }
        )


def test_allow_local_api_base_strict_and_backup_redirect_url(monkeypatch: pytest.MonkeyPatch) -> None:
    for val in ("", "0", "true", "yes"):
        monkeypatch.setenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", val)
        assert allow_local_api_base() is False

    monkeypatch.delenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", raising=False)
    with pytest.raises(ValueError, match="must use HTTPS"):
        validate_pinned_endpoint_url("http://127.0.0.1:5000/mcp", allowed_host_suffixes=(".ibkr.com",))
    with pytest.raises(ValueError, match="not permitted"):
        validate_pinned_endpoint_url("https://127.0.0.1:5000/mcp", allowed_host_suffixes=(".ibkr.com",))
    assert validate_secure_endpoint_url("http://127.0.0.1:8766/callback", allow_localhost=True).startswith(
        "http://127.0.0.1"
    )
    sanitized, _ = validate_and_sanitize_institution(
        {
            "id": "eb_cb",
            "name": "Enable Banking CB",
            "connector_type": "enable_banking",
            "country_group": "ES",
            "config": {
                "api_base_url": "https://api.enablebanking.com",
                "redirect_url": "http://127.0.0.1:8766/callback",
            },
        }
    )
    assert sanitized["config"]["redirect_url"] == "http://127.0.0.1:8766/callback"

    monkeypatch.setenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", "1")
    assert allow_local_api_base() is True
    assert (
        validate_pinned_endpoint_url("http://127.0.0.1:5000/mcp", allowed_host_suffixes=(".ibkr.com",))
        == "http://127.0.0.1:5000/mcp"
    )
    assert validate_ibkr_mcp_url(IBKR_MCP_DEFAULT_URL) == IBKR_MCP_DEFAULT_URL


async def test_readonly_mcp_client_host_pinning_and_regex_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", raising=False)
    assert is_strictly_readonly_tool_name("get_open_positions") is True
    assert is_strictly_readonly_tool_name("get_open_orders") is True
    for bad_name in (
        "get_and_create_order",
        "get_then_buy_stock",
        "get_item_remove",
        "get_bank_transfer_create",
        "get_withdraw_funds",
        "get_and_cancel",
        "get_then_modify",
        "get_stock_buy",
        "get_funds_withdraw",
        "get_positions__buy",
        "get_and buy_stock",
        "get_positions buy_stock",
        "get_positions\tbuy_stock",
        "get_authorize_payment",
        "get_remove_account",
        "submit_order:get_positions",
    ):
        assert is_strictly_readonly_tool_name(bad_name) is False, bad_name

    with pytest.raises(ValueError, match="must use HTTPS"):
        ReadOnlyMcpClient(
            endpoint_url="http://127.0.0.1:8765/mcp",
            allowed_tools=frozenset({"get_accounts"}),
            access_token="tok",
        )
    monkeypatch.setenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", "1")
    with pytest.raises(ValueError, match="must use HTTPS"):
        ReadOnlyMcpClient(
            endpoint_url="http://127.0.0.1:8765/mcp",
            allowed_tools=frozenset({"get_accounts"}),
            access_token="tok",
            allow_localhost=False,
        )
    monkeypatch.delenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", raising=False)
    with pytest.raises(ValueError, match="not permitted"):
        ReadOnlyMcpClient(
            endpoint_url="https://evil.example.invalid/mcp",
            allowed_tools=frozenset({"get_accounts"}),
            access_token="tok",
            allowed_host_suffixes=(".schwabapi.com",),
        )

    repo = LedgerRepository(tmp_path / "pin.db")
    secrets = MemorySecretStore()
    secrets.set_secret("ib1", "oauth_token_json", json.dumps({"access_token": "tok"}))
    secrets.set_secret("sw1", "oauth_token_json", json.dumps({"access_token": "tok"}))
    secrets.set_secret("tl1", "access_token", "tok")
    secrets.set_secret("tl1", "cert_pem", "dummy-cert")
    secrets.set_secret("tl1", "key_pem", "dummy-key")
    res_ib = await IbkrMcpConnector(secrets).sync(
        {"id": "ib1", "connector_type": "ibkr_mcp", "config": {"mcp_url": "https://evil.example.invalid/mcp"}},
        repo,
    )
    assert res_ib.status == "error" and "not permitted" in (res_ib.error or "")
    res_sw = await SchwabMcpConnector(secrets).sync(
        {"id": "sw1", "connector_type": "schwab_mcp", "config": {"mcp_url": "https://evil.example.invalid/mcp"}},
        repo,
    )
    assert res_sw.status == "error" and "not permitted" in (res_sw.error or "")
    res_sw_api = await SchwabApiConnector(secrets).sync(
        {"id": "sw1", "connector_type": "schwab_api", "config": {"api_base_url": "https://evil.example.invalid"}},
        repo,
    )
    assert res_sw_api.status == "error" and "not permitted" in (res_sw_api.error or "")
    res_sw_tok = await SchwabApiConnector(secrets).sync(
        {"id": "sw1", "connector_type": "schwab_api", "config": {"oauth_token_url": "https://evil.example.invalid/tok"}},
        repo,
    )
    assert res_sw_tok.status == "error" and "not permitted" in (res_sw_tok.error or "")
    res_tl = await TellerConnector(secrets).sync(
        {"id": "tl1", "connector_type": "teller", "config": {"api_base_url": "https://evil.example.invalid"}},
        repo,
    )
    assert res_tl.status == "error" and "not permitted" in (res_tl.error or "")


# ── 2. Stock Split Corporate Action Classification ───────────────────────────


@pytest.mark.parametrize(
    ("action", "amount", "expected_type", "expected_cat"),
    [
        ("Stock Split", 0.0, "corporate_action", "Investment"),
        ("Reverse Split", 0.0, "corporate_action", "Investment"),
        ("Reorg Merger", 0.0, "corporate_action", "Investment"),
        ("Spin-Off", -10.0, "corporate_action", "Investment"),
        ("Stock Split", 50.0, "corporate_action", "Investment"),
        ("Spinoff Cash", 15.0, "corporate_action", "Investment"),
        ("Reorganization - Cash Merger", 5000.0, "corporate_action", "Investment"),
        ("Cash in Lieu", 12.5, "sell", "Investment"),
        ("Spinning Class", -25.0, "spend", "Uncategorized"),
    ],
)
def test_broker_csv_splits_and_reorgs_map_to_corporate_action(
    action: str, amount: float, expected_type: str, expected_cat: str
) -> None:
    tx_type, cat = _map_broker_csv_action(action, amount, has_symbol=True)
    assert tx_type == expected_type
    assert cat == expected_cat


def test_broker_csv_cash_bill_split_without_symbol_stays_spend() -> None:
    tx_type, cat = _map_broker_csv_action("Bill Split", -40.0, has_symbol=False)
    assert tx_type == "spend"
    assert cat == "Uncategorized"


# ── 3. Tax Planner: normalized_ticker Wash-Sale & Profile Tax-Rate Defaults ──


def test_canonical_ticker_set_cross_exchange_and_short_ticker_guards() -> None:
    assert "VOO" in _canonical_ticker_set("NYSE:VOO")
    assert "DBK.DE" in _canonical_ticker_set("ETR:DBK")
    # Cross-exchange listings for >=3-char tickers match on bare base (wash-sale safe)
    assert _canonical_ticker_set("VUSA.L") & _canonical_ticker_set("VUSA")
    assert _canonical_ticker_set("VUSA.L") & _canonical_ticker_set("VUSA.AS")
    assert _canonical_ticker_set("AMS:VUSA") & _canonical_ticker_set("VUSA.L")
    # Colon-prefixed symbols that also carry dot suffixes strip down to bare base cleanly without -L/-AS artifacts
    for sym in ("LON:VUSA.L", "AMS:VUSA.AS", "LSE:VUSA.L"):
        canon = _canonical_ticker_set(sym)
        assert "VUSA" in canon, (sym, canon)
        assert "LON:VUSA" not in canon and "AMS:VUSA" not in canon and "LSE:VUSA" not in canon, (sym, canon)
        assert "VUSA-L" not in canon and "VUSA-AS" not in canon, (sym, canon)
        assert any(p.search("Bought VUSA today") for p in _ticker_patterns(sym)), sym
    # Short <=2-char foreign tickers stay separate to avoid false collisions
    assert not (_canonical_ticker_set("BP.L") & _canonical_ticker_set("BP"))
    assert not (_canonical_ticker_set("LSE:BP.L") & _canonical_ticker_set("BP"))
    assert not (_canonical_ticker_set("VTI") & _canonical_ticker_set("VOO"))
    # Synthetic PRESERVE_PREFIXES never strip down to bare tickers
    assert "VOO" not in _canonical_ticker_set("MANUAL:VOO")
    assert "USD" not in _canonical_ticker_set("CASH:USD")
    # Fallback regex patterns respect the same short-ticker and PRESERVE_PREFIXES guards
    assert not any(p.search("Bought BP today") for p in _ticker_patterns("LSE:BP"))
    assert not any(p.search("Bought VOO today") for p in _ticker_patterns("MANUAL:VOO"))


def test_pfic_candidate_keeps_narrow_fund_suffixes() -> None:
    # Ordinary shares on non-European exchanges with expense_ratio_bps=None must NOT false-positive
    for ticker, name, ccy in [
        ("7203.T", "Toyota Motor Corp", "JPY"),
        ("NOVO-B.CO", "Novo Nordisk A/S", "DKK"),
        ("0700.HK", "Tencent Holdings", "HKD"),
        ("BHP.AX", "BHP Group Ltd", "AUD"),
    ]:
        assert (
            _is_pfic_candidate(
                {
                    "normalized_ticker": ticker,
                    "name": name,
                    "currency": ccy,
                    "expense_ratio_bps": None,
                    "tax_bucket": "taxable",
                    "account_type": "taxable",
                }
            )
            is False
        ), ticker

    # European pooled fund tickers still trigger PFIC review
    for ticker, name, ccy in [
        ("VWCE.DE", "Vanguard FTSE All-World", "EUR"),
        ("VUSA.L", "Vanguard S&P 500", "GBP"),
    ]:
        assert (
            _is_pfic_candidate(
                {
                    "normalized_ticker": ticker,
                    "name": name,
                    "currency": ccy,
                    "expense_ratio_bps": None,
                    "tax_bucket": "taxable",
                    "account_type": "taxable",
                }
            )
            is True
        ), ticker


def test_tax_planner_uses_normalized_ticker_and_profile_tax_rates(tmp_path: Path) -> None:
    as_of = date(2026, 6, 15)
    repo = LedgerRepository(tmp_path / "tax.db")
    profile = UserProfile(tax_residency_pack="US")
    profile.planning_assumptions.effective_income_tax_rate = 0.12
    profile.planning_assumptions.capital_gains_tax_rate = 0.20
    repo.upsert_fx_rate(as_of.isoformat(), "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account(
        {
            "id": "acct_tax",
            "institution_id": "b1",
            "name": "Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 1000.0,
        }
    )
    repo.upsert_account(
        {
            "id": "acct_ira",
            "institution_id": "b1",
            "name": "Traditional IRA",
            "account_type": "traditional_ira",
            "tax_bucket": "tax_deferred",
            "currency": "USD",
            "balance_local": 50000.0,
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acct_tax",
            "as_of_date": as_of.isoformat(),
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "name": "S&P 500 ETF",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 10.0,
            "cost_basis_local": 6000.0,
            "market_price_local": 400.0,
            "market_value_local": 4000.0,
            "market_value_usd": 4000.0,
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "acct_tax",
            "normalized_ticker": "VOO",
            "acquired_date": (as_of - timedelta(days=500)).isoformat(),
            "quantity": 10.0,
            "cost_basis_local": 6000.0,
            "currency": "USD",
            "cost_basis_usd": 6000.0,
            "source": "test",
        }
    )

    # Buy of VTI whose description mentions "Swap from VOO" MUST NOT false-positive
    repo.upsert_transaction(
        {
            "account_id": "acct_tax",
            "external_tx_id": "vti_swap",
            "booking_date": (as_of - timedelta(days=5)).isoformat(),
            "amount_local": -1000.0,
            "currency": "USD",
            "description": "Swap from VOO into index fund",
            "tx_type": "buy",
            "normalized_ticker": "VTI",
            "source": "test",
        }
    )
    # Corporate action split for VOO MUST NOT trigger wash sale
    repo.upsert_transaction(
        {
            "account_id": "acct_tax",
            "external_tx_id": "voo_split",
            "booking_date": (as_of - timedelta(days=3)).isoformat(),
            "amount_local": 0.0,
            "currency": "USD",
            "description": "Stock Split VOO 2:1",
            "tx_type": "corporate_action",
            "normalized_ticker": "VOO",
            "source": "test",
        }
    )
    # DRIP dividend on VTI mentioning VOO MUST NOT trigger wash sale
    repo.upsert_transaction(
        {
            "account_id": "acct_tax",
            "external_tx_id": "vti_drip",
            "booking_date": (as_of - timedelta(days=2)).isoformat(),
            "amount_local": -50.0,
            "currency": "USD",
            "description": "DRIP reinvest VOO-like fund",
            "tx_type": "dividend",
            "normalized_ticker": "VTI",
            "source": "test",
        }
    )

    clean = analyze_tax_loss_harvesting(repo, profile, as_of_date=as_of.isoformat())
    assert clean["opportunities"][0]["status"] == "ready"
    assert clean["summary"]["estimated_tax_savings_usd"] == pytest.approx(400.0)

    # Explicit 0.0 overrides MUST NOT fall back to profile defaults
    zero_override = analyze_tax_loss_harvesting(
        repo, profile, as_of_date=as_of.isoformat(), marginal_tax_rate_pct=0.0, ltcg_tax_rate_pct=0.0
    )
    assert zero_override["summary"]["estimated_tax_savings_usd"] == 0.0

    # Roth conversion defaults marginal_tax_rate_pct to 24.0% (NOT retirement effective_income_tax_rate=12%)
    plan = simulate_tax_plan(repo, profile, roth_conversion_usd=10000.0, as_of_date=as_of.isoformat())
    assert plan["roth_conversion_plan"]["estimated_conversion_tax_usd"] == pytest.approx(2400.0)
    plan_zero = simulate_tax_plan(
        repo, profile, roth_conversion_usd=10000.0, as_of_date=as_of.isoformat(), marginal_tax_rate_pct=0.0
    )
    assert plan_zero["roth_conversion_plan"]["estimated_conversion_tax_usd"] == 0.0
    # Gain-harvesting honors profile capital_gains_tax_rate (20%) and explicit 0.0 override
    repo.upsert_holding(
        {
            "account_id": "acct_tax",
            "as_of_date": as_of.isoformat(),
            "ticker": "GAIN",
            "normalized_ticker": "GAIN",
            "name": "Gain ETF",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 10.0,
            "cost_basis_local": 1000.0,
            "market_price_local": 300.0,
            "market_value_local": 3000.0,
            "market_value_usd": 3000.0,
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "acct_tax",
            "normalized_ticker": "GAIN",
            "acquired_date": (as_of - timedelta(days=500)).isoformat(),
            "quantity": 10.0,
            "cost_basis_local": 1000.0,
            "currency": "USD",
            "cost_basis_usd": 1000.0,
            "source": "test",
        }
    )
    gh_plan = simulate_tax_plan(repo, profile, gain_harvest_target_usd=1000.0, as_of_date=as_of.isoformat())
    assert gh_plan["gain_harvest_candidates"][0]["estimated_tax_usd"] == pytest.approx(200.0)
    gh_zero = simulate_tax_plan(
        repo, profile, gain_harvest_target_usd=1000.0, as_of_date=as_of.isoformat(), ltcg_tax_rate_pct=0.0
    )
    assert gh_zero["gain_harvest_candidates"][0]["estimated_tax_usd"] == 0.0

    # Short-term lot uses profile marginal rate (32%)
    repo.upsert_holding(
        {
            "account_id": "acct_tax",
            "as_of_date": as_of.isoformat(),
            "ticker": "QQQ",
            "normalized_ticker": "QQQ",
            "name": "Nasdaq ETF",
            "asset_category": "Tech",
            "currency": "USD",
            "quantity": 10.0,
            "cost_basis_local": 5000.0,
            "market_price_local": 400.0,
            "market_value_local": 4000.0,
            "market_value_usd": 4000.0,
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "acct_tax",
            "normalized_ticker": "QQQ",
            "acquired_date": (as_of - timedelta(days=90)).isoformat(),
            "quantity": 10.0,
            "cost_basis_local": 5000.0,
            "currency": "USD",
            "cost_basis_usd": 5000.0,
            "source": "test",
        }
    )
    # Short-term lot defaults marginal_tax_rate_pct to 24.0% (not profile retirement effective rate 12%)
    st_rep = analyze_tax_loss_harvesting(repo, profile, as_of_date=as_of.isoformat())
    qqq_opp = next(o for o in st_rep["opportunities"] if o["ticker"] == "QQQ")
    assert qqq_opp["estimated_tax_savings_usd"] == pytest.approx(240.0)

    # Buy with normalized_ticker='VOO' and generic description lacking 'VOO' MUST trigger wash sale
    repo.upsert_transaction(
        {
            "account_id": "acct_ira",
            "external_tx_id": "generic_voo_buy",
            "booking_date": (as_of - timedelta(days=4)).isoformat(),
            "amount_local": -400.0,
            "currency": "USD",
            "description": "BUY S&P 500 INDEX ETF",
            "tx_type": "buy",
            "normalized_ticker": "VOO",
            "source": "test",
        }
    )
    # Cross-exchange wash sale: VUSA.L lot blocked by VUSA.AS buy (and VUSA buy) even with generic descriptions
    repo.upsert_holding(
        {
            "account_id": "acct_tax",
            "as_of_date": as_of.isoformat(),
            "ticker": "VUSA.L",
            "normalized_ticker": "VUSA.L",
            "name": "Vanguard S&P 500 UCITS ETF",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 10.0,
            "cost_basis_local": 2000.0,
            "market_price_local": 100.0,
            "market_value_local": 1000.0,
            "market_value_usd": 1000.0,
            "source": "test",
        }
    )
    repo.insert_tax_lot(
        {
            "account_id": "acct_tax",
            "normalized_ticker": "VUSA.L",
            "acquired_date": (as_of - timedelta(days=500)).isoformat(),
            "quantity": 10.0,
            "cost_basis_local": 2000.0,
            "currency": "USD",
            "cost_basis_usd": 2000.0,
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "acct_tax",
            "external_tx_id": "vusa_as_buy",
            "booking_date": (as_of - timedelta(days=6)).isoformat(),
            "amount_local": -100.0,
            "currency": "USD",
            "description": "ETF purchase",
            "tx_type": "buy",
            "normalized_ticker": "VUSA.AS",
            "source": "test",
        }
    )
    blocked = analyze_tax_loss_harvesting(repo, profile, as_of_date=as_of.isoformat())
    voo_opp = next(o for o in blocked["opportunities"] if o["ticker"] == "VOO")
    assert voo_opp["status"] == "wash_sale_blocked"
    vusa_opp = next(o for o in blocked["opportunities"] if o["ticker"] == "VUSA.L")
    assert vusa_opp["status"] == "wash_sale_blocked"


# ── 4. Spending Positive Credit-Card Refund Netting & corporate_action ──────


@pytest.mark.parametrize("refund_tx_type", ["spend", "fee", "tax", "property_expense"])
def test_spending_nets_positive_refunds_and_excludes_corporate_action(
    tmp_path: Path, refund_tx_type: str
) -> None:
    repo = LedgerRepository(tmp_path / f"spend_{refund_tx_type}.db")
    repo.upsert_fx_rate("2026-05-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "bank1", "name": "Bank", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account(
        {
            "id": "cc1",
            "institution_id": "bank1",
            "name": "Credit Card",
            "account_type": "credit_card",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": -120.0,
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "cc1",
            "external_tx_id": "inc1",
            "booking_date": "2026-05-01",
            "amount_local": 1000.0,
            "currency": "USD",
            "merchant": "Employer",
            "category": "Income",
            "tx_type": "income",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "cc1",
            "external_tx_id": "buy1",
            "booking_date": "2026-05-05",
            "amount_local": -200.0,
            "currency": "USD",
            "merchant": "Shop Co",
            "category": "Shopping",
            "category_locked": True,
            "tx_type": refund_tx_type,
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "cc1",
            "external_tx_id": "ref1",
            "booking_date": "2026-05-07",
            "amount_local": 80.0,
            "currency": "USD",
            "merchant": "Shop Co Refund",
            "category": "Shopping",
            "category_locked": True,
            "tx_type": refund_tx_type,
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "cc1",
            "external_tx_id": "uncat_buy",
            "booking_date": "2026-05-10",
            "amount_local": -50.0,
            "currency": "USD",
            "merchant": "Mystery Shop",
            "category": "Uncategorized",
            "tx_type": "spend",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "cc1",
            "external_tx_id": "uncat_ref",
            "booking_date": "2026-05-11",
            "amount_local": 50.0,
            "currency": "USD",
            "merchant": "Mystery Shop",
            "category": "Uncategorized",
            "tx_type": "spend",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "cc1",
            "external_tx_id": "corp1",
            "booking_date": "2024-01-01",
            "amount_local": 0.0,
            "currency": "USD",
            "merchant": "Split",
            "category": "Investment",
            "tx_type": "corporate_action",
            "source": "test",
        }
    )

    repo.upsert_transaction(
        {
            "account_id": "cc1",
            "external_tx_id": "locked_to_corp",
            "booking_date": "2026-05-12",
            "amount_local": 0.0,
            "currency": "USD",
            "merchant": "Split",
            "category": "Shopping",
            "category_locked": True,
            "tx_type": "spend",
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "cc1",
            "external_tx_id": "locked_to_corp",
            "booking_date": "2026-05-12",
            "amount_local": 0.0,
            "currency": "USD",
            "merchant": "Split",
            "category": "Investment",
            "tx_type": "corporate_action",
            "source": "test",
        }
    )
    reclassified = [t for t in repo.list_transactions() if t["external_tx_id"] == "locked_to_corp"][0]
    assert reclassified["tx_type"] == "corporate_action"
    assert reclassified["category"] == "Investment"

    # Non-finite amount row must NOT enter display_transactions, effective_dates, or monthly_trend
    with sqlite3.connect(repo.db_path) as conn:
        conn.execute(
            "INSERT INTO transactions(account_id, external_tx_id, booking_date, amount_local, currency, "
            "merchant, category, tx_type, source) VALUES ('cc1', 'nan_tx', '2026-05-02', 9e999, 'USD', "
            "'Corrupt', 'Shopping', 'spend', 'test')"
        )
        conn.commit()

    rep = analyze_spending(repo, start_date="2026-05-01", end_date="2026-05-31", currency="USD", run_pipeline=False)
    assert rep["summary"]["total_spend_usd"] == pytest.approx(120.0)
    assert rep["summary"]["net_savings_usd"] == pytest.approx(880.0)
    cats = {c["category"]: c for c in rep["by_category"]}
    assert cats["Shopping"]["total_usd"] == pytest.approx(120.0)
    assert cats["Shopping"]["tx_count"] == 1
    assert cats["Uncategorized"]["total_usd"] == 0.0
    assert math.copysign(1.0, cats["Uncategorized"]["total_usd"]) > 0
    assert cats["Uncategorized"]["tx_count"] == 1
    assert rep["uncategorized_summary"]["total_usd"] == 0.0
    assert math.copysign(1.0, rep["uncategorized_summary"]["total_usd"]) > 0
    assert rep["uncategorized_summary"]["share_pct"] == 0.0
    assert rep["uncategorized_summary"]["categorized_pct"] == 100.0
    assert rep["uncategorized_summary"]["total_spend_tx_count"] == 2
    assert rep["uncategorized_summary"]["categorized_tx_count"] == 1
    assert rep["uncategorized_summary"]["tx_count"] == 1
    assert rep["recurring_charges"] == []
    assert all(t.get("merchant") != "Corrupt" for t in rep.get("transactions", []))
    assert all(m["month"] != "2020-01" for m in rep["monthly_trend"])

    # Net-negative refund period clamps share_pct cleanly and avoids -0.0
    repo.upsert_transaction(
        {
            "account_id": "cc1",
            "external_tx_id": "big_ref",
            "booking_date": "2026-05-15",
            "amount_local": 500.0,
            "currency": "USD",
            "merchant": "Prior Return",
            "category": "Shopping",
            "category_locked": True,
            "tx_type": "spend",
            "source": "test",
        }
    )
    neg = analyze_spending(repo, start_date="2026-05-01", end_date="2026-05-31", currency="USD", run_pipeline=False)
    assert neg["summary"]["total_spend_usd"] == pytest.approx(-380.0)
    assert neg["uncategorized_summary"]["share_pct"] == 0.0
    assert neg["uncategorized_summary"]["categorized_pct"] == 100.0


# ── 5. Drawdown Standalone Debt, Mortgage Exclusion & Guardrails ────────────


def test_drawdown_debt_mortgage_rules_and_guardrails_parity(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "dd.db")
    repo.upsert_institution({"id": "b1", "name": "Bank", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account(
        {
            "id": "chk",
            "institution_id": "b1",
            "name": "Checking",
            "account_type": "checking",
            "tax_bucket": "cash",
            "currency": "USD",
            "balance_local": 50000.0,
        }
    )
    # Positive stored loan balance MUST still subtract -abs(bal_usd)
    repo.upsert_account(
        {
            "id": "loan1",
            "institution_id": "b1",
            "name": "Auto Loan",
            "account_type": "loan",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": 20000.0,
        }
    )
    # Synced property mortgage MUST NOT drain liquid/retirement buckets
    repo.upsert_account(
        {
            "id": "mtg1",
            "institution_id": "b1",
            "name": "Home Mortgage",
            "account_type": "mortgage",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": -400000.0,
        }
    )
    repo.upsert_account(
        {
            "id": "tax1",
            "institution_id": "b1",
            "name": "Taxable",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 100000.0,
        }
    )

    buckets, _, _ = _compute_initial_drawdown_buckets(repo, {"totals": {}})
    assert buckets[0] == pytest.approx(30000.0)
    assert buckets[1] == pytest.approx(100000.0)

    # (a) Near-zero Year-1 withdrawal (< 0.5%): no runaway raises, and Year-2 rental drop triggers 4.8% ceiling cut
    init_b = np.array([100000.0, 500000.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
    init_bases = (500000.0, 0.0)
    years = [2030, 2031, 2032, 2033, 2034]
    ages = [60, 61, 62, 63, 64]
    _, bridge_flat, _, _ = _simulate_single_path(
        init_buckets=init_b,
        init_bases=init_bases,
        years=years,
        ages=ages,
        returns=np.full(5, 0.04, dtype=np.float64),
        payoff_notes_by_year={},
        base_spend_usd=50000.0,
        rental_net_by_year=[49990.0] * 5,  # $10 gap on $600k (< 0.5%)
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_expectancy=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
    )
    assert all(row["total_spend_usd"] == pytest.approx(50000.0) for row in bridge_flat)

    _, bridge_drop, _, _ = _simulate_single_path(
        init_buckets=init_b,
        init_bases=init_bases,
        years=years,
        ages=ages,
        returns=np.full(5, 0.0, dtype=np.float64),
        payoff_notes_by_year={},
        base_spend_usd=50000.0,
        rental_net_by_year=[50000.0, 0.0, 0.0, 0.0, 0.0],  # Year 2: 50k/600k = 8.3% > 4.8% -> cut
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_expectancy=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
    )
    assert bridge_drop[1]["total_spend_usd"] == pytest.approx(45000.0)

    # Near-zero Year-1 withdrawal (< 0.5%) where Year-2 rate jumps to ~2% (between raw_init_wr*1.2 and 4.8%) -> NO cut
    _, bridge_mid, _, _ = _simulate_single_path(
        init_buckets=init_b,
        init_bases=init_bases,
        years=years,
        ages=ages,
        returns=np.full(5, 0.0, dtype=np.float64),
        payoff_notes_by_year={},
        base_spend_usd=50000.0,
        rental_net_by_year=[49990.0, 38000.0, 38000.0, 38000.0, 38000.0],  # Year 2: 12k/600k = 2.0% < 4.8%
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_expectancy=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
    )
    assert bridge_mid[1]["total_spend_usd"] == pytest.approx(50000.0)

    # Continuous ceiling floor: $1M portfolio, $6k spend (0.6% WR >= 0.5%), -25% Yr 1 -> 0.8% WR << 4.8% (NO cut)
    rets_dip = np.array([-0.25, 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
    _, bridge_low_wr, _, _ = _simulate_single_path(
        init_buckets=np.array([0.0, 1_000_000.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
        init_bases=(1_000_000.0, 0.0),
        years=years,
        ages=ages,
        returns=rets_dip,
        payoff_notes_by_year={},
        base_spend_usd=6000.0,
        rental_net_by_year=[0.0] * 5,
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_expectancy=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
    )
    assert bridge_low_wr[1]["total_spend_usd"] == pytest.approx(6000.0)
    mc_low_bal, _ = _run_mc_vectorized(
        init_buckets=np.array([0.0, 1_000_000.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
        init_bases=(1_000_000.0, 0.0),
        ages=ages,
        port_returns=np.tile(rets_dip, (2, 1)),
        base_spend_usd=6000.0,
        rental_net_by_year=[0.0] * 5,
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_exp=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
        record_matrix=True,
    )
    assert mc_low_bal is not None
    assert mc_low_bal[0, -1] == pytest.approx(bridge_low_wr[-1]["ending_balance_usd"], abs=0.05)

    # Zero portfolio and 0.49% vs 0.50% raise-threshold boundary
    _, bridge_zero_port, _, _ = _simulate_single_path(
        init_buckets=np.zeros(6, dtype=np.float64),
        init_bases=(0.0, 0.0),
        years=years,
        ages=ages,
        returns=np.zeros(5, dtype=np.float64),
        payoff_notes_by_year={},
        base_spend_usd=10000.0,
        rental_net_by_year=[0.0] * 5,
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_expectancy=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
    )
    assert all(row["ending_balance_usd"] == 0.0 for row in bridge_zero_port)

    # 0.49% initial WR disables automatic raises even when portfolio surges
    _, bridge_49, _, _ = _simulate_single_path(
        init_buckets=np.array([0.0, 1_000_000.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
        init_bases=(1_000_000.0, 0.0),
        years=years,
        ages=ages,
        returns=np.array([1.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
        payoff_notes_by_year={},
        base_spend_usd=4900.0,
        rental_net_by_year=[0.0] * 5,
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_expectancy=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
    )
    assert bridge_49[1]["total_spend_usd"] == pytest.approx(4900.0)

    # 0.50% initial WR enables automatic +10% raise after strong year
    _, bridge_50, _, _ = _simulate_single_path(
        init_buckets=np.array([0.0, 1_000_000.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
        init_bases=(1_000_000.0, 0.0),
        years=years,
        ages=ages,
        returns=np.array([1.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
        payoff_notes_by_year={},
        base_spend_usd=5000.0,
        rental_net_by_year=[0.0] * 5,
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_expectancy=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
    )
    assert bridge_50[1]["total_spend_usd"] == pytest.approx(5500.0)

    # (b) Non-zero initial withdrawal (4%) hitting both raise and cut branches with scalar-vs-vectorized parity
    rets_swing = np.array([0.40, -0.50, 0.04, 0.04, 0.04], dtype=np.float64)
    _, bridge_sw, _, _ = _simulate_single_path(
        init_buckets=np.array([0.0, 1_000_000.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
        init_bases=(1_000_000.0, 0.0),
        years=years,
        ages=ages,
        returns=rets_swing,
        payoff_notes_by_year={},
        base_spend_usd=40000.0,
        rental_net_by_year=[0.0] * 5,
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_expectancy=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
    )
    assert bridge_sw[1]["total_spend_usd"] == pytest.approx(44000.0)  # +10% raise after +40% year
    assert bridge_sw[2]["total_spend_usd"] < 44000.0  # cut after -50% crash

    mc_bal, _ = _run_mc_vectorized(
        init_buckets=np.array([0.0, 1_000_000.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64),
        init_bases=(1_000_000.0, 0.0),
        ages=ages,
        port_returns=np.tile(rets_swing, (4, 1)),
        base_spend_usd=40000.0,
        rental_net_by_year=[0.0] * 5,
        pensions_by_year=[0.0] * 5,
        strategy="guardrails",
        mu_port=0.04,
        life_exp=90,
        income_tax_rate=0.0,
        cap_gains_tax_rate=0.0,
        record_matrix=True,
    )
    assert mc_bal is not None
    assert mc_bal[0, -1] == pytest.approx(bridge_sw[-1]["ending_balance_usd"], abs=0.05)


# ── 6. Net Worth History: Tier 4 Closed-Lot Splits & Tier 1 Debt Signs ──────


def test_history_tier4_closed_lot_splits_and_tier1_debt_signs(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "hist.db")
    repo.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account(
        {
            "id": "tax_lot_acct",
            "institution_id": "b1",
            "name": "Lot Broker",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )
    repo.upsert_account(
        {
            "id": "cc_acct",
            "institution_id": "b1",
            "name": "Card",
            "account_type": "credit_card",
            "tax_bucket": "debt",
            "currency": "USD",
            "balance_local": 0.0,
            "balance_as_of": "2024-03-31",
        }
    )
    # Closed pre-split lot (10 raw shares sold 2024-01-20 before 2:1 split -> 20 adj shares)
    repo.insert_tax_lot(
        {
            "account_id": "tax_lot_acct",
            "normalized_ticker": "ACME",
            "acquired_date": "2023-12-01",
            "disposed_date": "2024-01-20",
            "is_open": False,
            "quantity": 10.0,
            "cost_basis_local": 1000.0,
            "currency": "USD",
            "cost_basis_usd": 1000.0,
            "proceeds_usd": 2000.0,
            "source": "test",
        }
    )
    # Closed post-split lot (sold 2024-02-20 after 2:1 split -> stays 5 shares, NOT doubled)
    repo.insert_tax_lot(
        {
            "account_id": "tax_lot_acct",
            "normalized_ticker": "ACME",
            "acquired_date": "2024-02-16",
            "disposed_date": "2024-02-20",
            "is_open": False,
            "quantity": 5.0,
            "cost_basis_local": 250.0,
            "currency": "USD",
            "cost_basis_usd": 250.0,
            "proceeds_usd": 300.0,
            "source": "test",
        }
    )
    # Open post-split lot (40 shares; NOT doubled again)
    repo.insert_tax_lot(
        {
            "account_id": "tax_lot_acct",
            "normalized_ticker": "ACME",
            "acquired_date": "2023-12-01",
            "is_open": True,
            "quantity": 40.0,
            "cost_basis_local": 2000.0,
            "currency": "USD",
            "cost_basis_usd": 2000.0,
            "source": "test",
        }
    )
    # Reverse split (1:5 -> ratio 0.2) closed lot: 50 raw shares -> 10 adj shares
    repo.insert_tax_lot(
        {
            "account_id": "tax_lot_acct",
            "normalized_ticker": "REVS",
            "acquired_date": "2023-12-01",
            "disposed_date": "2024-01-20",
            "is_open": False,
            "quantity": 50.0,
            "cost_basis_local": 500.0,
            "currency": "USD",
            "cost_basis_usd": 500.0,
            "proceeds_usd": 450.0,
            "source": "test",
        }
    )
    repo.upsert_security_splits_bulk(
        [
            ("ACME", "2024-02-15", 2.0, "yfinance"),
            ("REVS", "2024-02-15", 0.2, "yfinance"),
        ]
    )
    repo.upsert_security_prices_bulk(
        [
            ("ACME", "2023-12-31", 50.0, 50.0, "USD", "yfinance"),
            ("ACME", "2024-01-31", 60.0, 60.0, "USD", "yfinance"),
            ("ACME", "2024-02-29", 65.0, 65.0, "USD", "yfinance"),
            ("REVS", "2023-12-31", 10.0, 10.0, "USD", "yfinance"),
        ]
    )
    repo.upsert_account_balance_history(
        {
            "account_id": "cc_acct",
            "as_of_date": "2023-12-31",
            "currency": "USD",
            "cash_balance_local": 1000.0,
            "holdings_value_local": 0.0,
            "total_value_local": 1000.0,
            "source": "manual_checkpoint",
        }
    )
    repo.upsert_account_balance_history(
        {
            "account_id": "cc_acct",
            "as_of_date": "2024-02-29",
            "currency": "USD",
            "cash_balance_local": 500.0,
            "holdings_value_local": 0.0,
            "total_value_local": 500.0,
            "source": "manual_checkpoint",
        }
    )
    repo.upsert_account_balance_history(
        {
            "account_id": "cc_acct",
            "as_of_date": "2024-03-31",
            "currency": "USD",
            "cash_balance_local": 0.0,
            "holdings_value_local": 0.0,
            "total_value_local": 0.0,
            "source": "manual_checkpoint",
        }
    )

    rebuild_net_worth_history(repo, start_date="2023-12-01", today="2024-04-01")
    snaps = {s["as_of_date"]: s for s in repo.list_net_worth_snapshots()}
    # 2023-12-31: ACME (20 + 40) * 50 = 3000 + REVS (50 * 0.2 = 10) * 10 = 100 -> 3100
    assert snaps["2023-12-31"]["brokers_usd"] == pytest.approx(3100.0)
    assert snaps["2024-01-31"]["brokers_usd"] == pytest.approx(2400.0)
    assert snaps["2023-12-31"]["cash_usd"] == pytest.approx(-1000.0)
    assert snaps["2024-01-31"]["cash_usd"] == pytest.approx(-741.67, abs=0.05)
    assert snaps["2024-02-29"]["cash_usd"] == pytest.approx(-500.0)
    assert snaps["2024-03-31"]["cash_usd"] == 0.0
    assert math.copysign(1.0, snaps["2024-03-31"]["cash_usd"]) > 0


# ── 7. SQL Index, Query Plan & LatestFxConverter Parity ─────────────────────


def test_fx_rates_index_and_latest_fx_converter_parity(tmp_path: Path) -> None:
    db_path = tmp_path / "fx.db"
    repo = LedgerRepository(db_path)
    with sqlite3.connect(db_path) as conn:
        indexes = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
        }
        assert "idx_fx_rates_pair_date" in indexes
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT rate, as_of_date, base_currency, quote_currency FROM fx_rates "
            "WHERE UPPER(base_currency) = 'EUR' AND UPPER(quote_currency) = 'USD' "
            "ORDER BY as_of_date DESC, "
            "(CASE WHEN base_currency = UPPER(base_currency) AND quote_currency = UPPER(quote_currency) THEN 0 ELSE 1 END) ASC "
            "LIMIT 1"
        ).fetchall()
        assert any("idx_fx_rates_pair_date" in str(row) for row in plan)

    repo.upsert_fx_rate("2026-01-01", "EUR", "USD", 1.08, "test")
    repo.upsert_fx_rate("2026-06-01", "EUR", "USD", 1.12, "test")
    repo.upsert_fx_rate("2026-05-01", "USD", "GBP", 0.80, "test")
    # Mixed-case older row + corrupt newer non-positive row: both methods MUST agree
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO fx_rates(as_of_date, base_currency, quote_currency, rate, source) "
            "VALUES ('2026-05-01', 'chf', 'usd', 1.15, 'legacy')"
        )
        conn.execute(
            "INSERT INTO fx_rates(as_of_date, base_currency, quote_currency, rate, source) "
            "VALUES ('2026-06-15', 'eur', 'usd', 1.14, 'legacy_newer')"
        )
        conn.execute(
            "INSERT INTO fx_rates(as_of_date, base_currency, quote_currency, rate, source) "
            "VALUES ('2026-07-01', 'JPY', 'USD', 0.0, 'corrupt')"
        )
        conn.execute(
            "INSERT INTO fx_rates(as_of_date, base_currency, quote_currency, rate, source) "
            "VALUES ('2026-06-20', 'JPY', 'USD', 0.0068, 'valid_older')"
        )
        conn.execute(
            "INSERT INTO fx_rates(as_of_date, base_currency, quote_currency, rate, source) "
            "VALUES ('2026-07-02', 'EUR', 'USD', 0.0, 'corrupt_newer')"
        )
        conn.commit()

    conv = repo.make_fx_converter()
    assert conv.get_display_fx_rates() == repo.get_display_fx_rates()
    assert conv.get_latest_fx_rate("JPY", "USD") == (pytest.approx(0.0068), "2026-06-20")
    assert conv.get_latest_fx_rate("EUR", "USD") == (pytest.approx(1.14), "2026-06-15")
    assert conv.get_latest_fx_rate("USD", "USD") == repo.get_latest_fx_rate("USD", "USD")
    for base, quote in [("EUR", "USD"), ("USD", "EUR"), ("GBP", "USD"), ("EUR", "GBP"), ("CHF", "USD"), ("JPY", "USD"), ("XYZ", "USD")]:
        assert conv.get_latest_fx_rate(base, quote) == repo.get_latest_fx_rate(base, quote)
        # Repeat lookup exercises cache path cleanly
        assert conv.get_latest_fx_rate(base, quote) == repo.get_latest_fx_rate(base, quote)
    for amt, ccy in [(100.0, "USD"), (100.0, "EUR"), (100.0, "GBP"), (100.0, "CHF"), (100.0, "JPY"), (100.0, "XYZ")]:
        assert conv.convert_to_usd(amt, ccy) == repo.convert_to_usd(amt, ccy)


# ── 8. Direct `app_add_institution` SSRF & Callback-Redirect Checks ─────────


@pytest.mark.parametrize(
    ("inst_id", "connector_type", "cfg", "err_match"),
    [
        ("ibkr_evil", "ibkr_flex", {"base_url": "https://attacker.example.invalid/flex"}, "not permitted"),
        ("ibkr_api_url", "ibkr_flex", {"api_base_url": "https://attacker.example.invalid/flex"}, "not permitted"),
        ("ibkr_local", "ibkr_flex", {"base_url": "http://127.0.0.1:8080/flex"}, "must use HTTPS"),
        ("ibkr_local_tls", "ibkr_flex", {"base_url": "https://127.0.0.1:8080/flex"}, "not permitted"),
        ("ibkr_mcp_evil", "ibkr_mcp", {"mcp_url": "https://attacker.example.invalid/mcp"}, "not permitted"),
        ("ibkr_mcp_local", "ibkr_mcp", {"mcp_url": "http://localhost:9000/mcp"}, "must use HTTPS"),
        ("ibkr_mcp_local_tls", "ibkr_mcp", {"mcp_url": "https://localhost:9000/mcp"}, "not permitted"),
        ("sw_evil", "schwab_api", {"api_base_url": "https://attacker.example.invalid"}, "not permitted"),
        ("sw_base_evil", "schwab_api", {"base_url": "https://attacker.example.invalid"}, "not permitted"),
        ("sw_local", "schwab_api", {"api_base_url": "http://127.0.0.1:8081"}, "must use HTTPS"),
        ("sw_local_tls", "schwab_api", {"api_base_url": "https://127.0.0.1:8081"}, "not permitted"),
        ("sw_tok_evil", "schwab_api", {"oauth_token_url": "https://attacker.example.invalid/token"}, "not permitted"),
        ("sw_mcp_evil", "schwab_mcp", {"mcp_url": "https://attacker.example.invalid/mcp"}, "not permitted"),
        ("sw_mcp_local", "schwab_mcp", {"mcp_url": "http://localhost:9001/mcp"}, "must use HTTPS"),
        ("sw_mcp_local_tls", "schwab_mcp", {"mcp_url": "https://localhost:9001/mcp"}, "not permitted"),
        ("tl_evil", "teller", {"api_base_url": "https://attacker.example.invalid"}, "not permitted"),
        ("tl_local", "teller", {"api_base_url": "http://127.0.0.1:8082"}, "must use HTTPS"),
        ("tl_local_tls", "teller", {"api_base_url": "https://127.0.0.1:8082"}, "not permitted"),
    ],
)
async def test_app_add_institution_rejects_unpinned_and_ungated_localhost_urls(
    live_app: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
    inst_id: str,
    connector_type: str,
    cfg: dict[str, Any],
    err_match: str,
) -> None:
    mcp, runtime = live_app
    monkeypatch.delenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", raising=False)
    with pytest.raises(Exception, match=err_match):
        await mcp.call_tool(
            "app_add_institution",
            {
                "payload": {
                    "id": inst_id,
                    "name": f"Bad {inst_id}",
                    "connector_type": connector_type,
                    "country_group": "US",
                    "config": cfg,
                    "mode": "create",
                },
            },
        )
    assert runtime.repo.get_institution(inst_id) is None


async def test_app_add_institution_allows_localhost_redirect_url_for_oauth_callback(
    live_app: tuple[Any, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp, runtime = live_app
    monkeypatch.delenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", raising=False)
    await mcp.call_tool(
        "app_add_institution",
        {
            "payload": {
                "id": "eb_cb_ok",
                "name": "Enable Banking OAuth Callback",
                "connector_type": "enable_banking",
                "country_group": "ES",
                "config": {
                    "api_base_url": "https://api.enablebanking.com",
                    "redirect_url": "http://127.0.0.1:8766/callback",
                },
                "mode": "create",
            },
        },
    )
    inst = runtime.repo.get_institution("eb_cb_ok")
    assert inst is not None
    assert inst["config"]["redirect_url"] == "http://127.0.0.1:8766/callback"


# ── 9. PR #193 Review-Comment Regressions (Non-443, Legacy Backups, Spin-Off) ─


def test_validate_secure_endpoint_allows_non_443_only_when_unpinned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE", raising=False)
    assert (
        validate_secure_endpoint_url("https://simplefin.example.org:8443/simplefin")
        == "https://simplefin.example.org:8443/simplefin"
    )
    assert (
        validate_secure_endpoint_url("https://host.example:8766/callback", allow_localhost=True)
        == "https://host.example:8766/callback"
    )
    with pytest.raises(ValueError, match="Non-default port"):
        validate_secure_endpoint_url(
            "https://host.example:8443/x",
            allow_localhost=False,
            allowed_host_suffixes=("host.example",),
        )
    with pytest.raises(ValueError, match="invalid port number"):
        validate_secure_endpoint_url(
            "https://host.example:supersecret/x",
            allow_localhost=False,
            allowed_host_suffixes=("host.example",),
        )
    with pytest.raises(ValueError, match="invalid port number"):
        validate_secure_endpoint_url("https://host.example:supersecret/x")
    with pytest.raises(ValueError, match="Non-default port"):
        validate_ibkr_mcp_url("https://api.ibkr.com:9999/mcp")


def test_backup_gracefully_drops_legacy_unpinned_urls_with_warnings(tmp_path: Path) -> None:
    import zipfile

    db_path = tmp_path / "legacy_urls.db"
    backups_dir = tmp_path / "backups"
    imports_dir = tmp_path / "imports"
    backups_dir.mkdir()
    imports_dir.mkdir()

    repo = LedgerRepository(db_path)
    profile = UserProfile(tax_residency_pack="US")
    secrets = MemorySecretStore()
    repo.upsert_institution(
        {
            "id": "schwab_leg",
            "name": "Legacy Schwab MCP",
            "connector_type": "schwab_mcp",
            "country_group": "US",
            "config_json": json.dumps(
                {
                    "mcp_url": "https://pilot.example.com/mcp",
                    "oauth_token_url": "https://evil-oauth.example.com/token",
                }
            ),
        }
    )
    repo.upsert_institution(
        {
            "id": "ibkr_leg",
            "name": "Legacy IBKR Flex",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "config_json": json.dumps({"query_id": "12345", "base_url": "http://localhost:9000/flex"}),
        }
    )
    repo.upsert_institution(
        {
            "id": "ibkr_tok_leg",
            "name": "Legacy IBKR MCP",
            "connector_type": "ibkr_mcp",
            "country_group": "US",
            "config_json": json.dumps({"oauth_token_url": "https://ibkr.example.com:supersecret/tok"}),
        }
    )

    # Full export succeeds, drops legacy URLs from manifest AND staged ledger.db, emits redacted warnings
    full_exp = create_backup_archive(
        repo=repo,
        profile=profile,
        source_secrets=secrets,
        backups_dir=backups_dir,
        data_mode="live",
        scope="full",
        include_encrypted_credentials=False,
    )
    assert full_exp["status"] == "exported"
    assert len(full_exp["warnings"]) == 4
    assert any("mcp_url" in w and "schwab_leg" in w for w in full_exp["warnings"])
    assert any("oauth_token_url" in w and "schwab_leg" in w for w in full_exp["warnings"])
    assert any("base_url" in w and "ibkr_leg" in w for w in full_exp["warnings"])
    assert any("oauth_token_url" in w and "ibkr_tok_leg" in w for w in full_exp["warnings"])
    # Malformed port value must NEVER leak into warning text
    assert all("supersecret" not in w for w in full_exp["warnings"])

    # Open the exported ZIP and verify BOTH manifest.json AND staged ledger.db scrubbed legacy URLs
    with zipfile.ZipFile(full_exp["backup_path"], "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        m_insts = {i["id"]: i for i in manifest["connections_config"]["institutions"]}
        assert "mcp_url" not in m_insts["schwab_leg"]["config"]
        assert "oauth_token_url" not in m_insts["schwab_leg"]["config"]
        assert "base_url" not in m_insts["ibkr_leg"]["config"]
        assert "oauth_token_url" not in m_insts["ibkr_tok_leg"]["config"]
        extracted_db = tmp_path / "verify_exported.db"
        extracted_db.write_bytes(zf.read("ledger.db"))
    with sqlite3.connect(str(extracted_db)) as conn:
        cfg_rows = {
            r[0]: json.loads(r[1] or "{}")
            for r in conn.execute("SELECT id, config_json FROM institutions").fetchall()
        }
    assert "mcp_url" not in cfg_rows["schwab_leg"]
    assert "oauth_token_url" not in cfg_rows["schwab_leg"]
    assert "base_url" not in cfg_rows["ibkr_leg"]
    assert "oauth_token_url" not in cfg_rows["ibkr_tok_leg"]

    # connections_config export also succeeds with warnings and connections_only import drops legacy URLs
    cfg_exp = create_backup_archive(
        repo=repo,
        profile=profile,
        source_secrets=secrets,
        backups_dir=backups_dir,
        data_mode="live",
        scope="connections_config",
        include_encrypted_credentials=False,
    )
    assert cfg_exp["status"] == "exported"
    assert len(cfg_exp["warnings"]) == 4

    # Inspect raw legacy SQLite DB succeeds with warnings (no bricked inspect)
    raw_copy = backups_dir / "raw_legacy.db"
    repo.snapshot_to_file(raw_copy)
    insp_raw = inspect_backup_source(
        backup_path=raw_copy.name,
        backups_dir=backups_dir,
        imports_dir=imports_dir,
        active_data_mode="live",
        target_secrets=secrets,
    )
    assert insp_raw["status"] == "ok"
    assert any("schwab_leg" in w for w in insp_raw["warnings"])
    assert any("ibkr_leg" in w for w in insp_raw["warnings"])
    assert all("supersecret" not in w for w in insp_raw["warnings"])

    # Import full backup into a fresh ledger (even when target live DB still has legacy URLs, pre-import safety backup succeeds)
    target_repo = LedgerRepository(tmp_path / "target.db")
    target_repo.upsert_institution(
        {
            "id": "ibkr_target_leg",
            "name": "Target Legacy IBKR",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "config_json": json.dumps({"query_id": "999", "base_url": "http://localhost:9001/flex"}),
        }
    )
    imp = import_backup_source(
        target_repo=target_repo,
        current_profile=profile,
        replace_profile_fn=lambda p: p,
        target_secrets=secrets,
        backups_dir=backups_dir,
        imports_dir=imports_dir,
        active_data_mode="live",
        ensure_default_global_fn=lambda r: None,
        backup_path=raw_copy.name,
        import_mode="full",
    )
    assert imp["status"] == "imported"
    assert any("schwab_leg" in w for w in imp["warnings"])
    assert any("ibkr_leg" in w for w in imp["warnings"])
    assert any("ibkr_target_leg" in w for w in imp["warnings"])
    sw_after = target_repo.get_institution("schwab_leg")
    ib_after = target_repo.get_institution("ibkr_leg")
    assert sw_after is not None and "mcp_url" not in sw_after["config"] and "oauth_token_url" not in sw_after["config"]
    assert ib_after is not None and "base_url" not in ib_after["config"] and ib_after["config"]["query_id"] == "12345"

    # connections_only import also succeeds cleanly while surfacing legacy URL drop warnings
    co_repo = LedgerRepository(tmp_path / "co_target.db")
    co_imp = import_backup_source(
        target_repo=co_repo,
        current_profile=profile,
        replace_profile_fn=lambda p: p,
        target_secrets=secrets,
        backups_dir=backups_dir,
        imports_dir=imports_dir,
        active_data_mode="live",
        ensure_default_global_fn=lambda r: None,
        backup_path=raw_copy.name,
        import_mode="connections_only",
    )
    assert co_imp["status"] == "imported"
    assert any("schwab_leg" in w for w in co_imp["warnings"])

    # Core connectors (`plaid`, `enable_banking`, `robinhood_mcp`) and `redirect_url` remain STRICT even with drop_unpinned_legacy_urls=True
    for strict_inst in (
        {"id": "p_bad", "name": "P", "connector_type": "plaid", "config": {"environment": "production", "api_base_url": "https://evil.example.com"}},
        {"id": "e_bad", "name": "E", "connector_type": "enable_banking", "config": {"api_base_url": "https://evil.example.com"}},
        {"id": "r_bad", "name": "R", "connector_type": "robinhood_mcp", "config": {"mcp_url": "https://evil.example.com/mcp"}},
        {"id": "cb_bad", "name": "C", "connector_type": "enable_banking", "config": {"redirect_url": "http://evil.example.com/cb"}},
    ):
        with pytest.raises(ValueError):
            validate_and_sanitize_institution(strict_inst, drop_unpinned_legacy_urls=True, warnings_out=[])

    # Strict validation (default) still rejects legacy unpinned URLs and oauth_token_url on ibkr_mcp/schwab_mcp
    for strict_unpinned in (
        {"id": "schwab_leg", "name": "S", "connector_type": "schwab_mcp", "country_group": "US", "config": {"mcp_url": "https://pilot.example.com/mcp"}},
        {"id": "sw_tok", "name": "S", "connector_type": "schwab_mcp", "country_group": "US", "config": {"oauth_token_url": "https://evil.example.com/tok"}},
        {"id": "ib_tok", "name": "I", "connector_type": "ibkr_mcp", "country_group": "US", "config": {"oauth_token_url": "https://evil.example.com/tok"}},
    ):
        with pytest.raises(ValueError, match="not permitted"):
            validate_and_sanitize_institution(strict_unpinned)


def test_history_tier3_replays_spinoff_corporate_action_and_skips_splits(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "spinoff.db")
    repo.upsert_institution({"id": "b1", "name": "CSV Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account(
        {
            "id": "csv_acct",
            "institution_id": "b1",
            "name": "Trades Only",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "csv_acct",
            "external_tx_id": "buy_parent",
            "booking_date": "2024-01-10",
            "amount_local": -1000.0,
            "currency": "USD",
            "description": "BUY 100 PARENT",
            "tx_type": "buy",
            "normalized_ticker": "PARENT",
            "quantity": 100.0,
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "csv_acct",
            "external_tx_id": "spinoff_child",
            "booking_date": "2024-01-15",
            "amount_local": 0.0,
            "currency": "USD",
            "merchant": "Spin-Off",
            "description": "Spin-Off distribution 50 CHILD",
            "tx_type": "corporate_action",
            "normalized_ticker": "CHILD",
            "quantity": 50.0,
            "source": "test",
        }
    )
    # Non-split / split-adjusted / stock-split-adjusted / non-stock-split spin-offs MUST still replay
    for ext_id, desc, qty in (
        ("spinoff_adj", "Stock-split-adjusted spin-off 5 ADJ", 5.0),
        ("spinoff_non_stock_split", "Non-stock-split spin-off 5 ADJ", 5.0),
    ):
        repo.upsert_transaction(
            {
                "account_id": "csv_acct",
                "external_tx_id": ext_id,
                "booking_date": "2024-01-16",
                "amount_local": 0.0,
                "currency": "USD",
                "merchant": "Spin-Off",
                "description": desc,
                "tx_type": "corporate_action",
                "normalized_ticker": "ADJ",
                "quantity": qty,
                "source": "test",
            }
        )
    # Negative-quantity cash merger removes shares (sell)
    repo.upsert_transaction(
        {
            "account_id": "csv_acct",
            "external_tx_id": "buy_old",
            "booking_date": "2024-01-05",
            "amount_local": -500.0,
            "currency": "USD",
            "description": "BUY 50 OLD",
            "tx_type": "buy",
            "normalized_ticker": "OLD",
            "quantity": 50.0,
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "csv_acct",
            "external_tx_id": "merger_old",
            "booking_date": "2024-01-18",
            "amount_local": 600.0,
            "currency": "USD",
            "merchant": "Reorganization - Cash Merger",
            "description": "Cash merger surrender",
            "tx_type": "corporate_action",
            "normalized_ticker": "OLD",
            "quantity": -50.0,
            "source": "test",
        }
    )
    # Positive-quantity cash payout/merger/return-of-capital rows MUST be skipped (never add phantom shares)
    for ext_id, merch, desc in (
        ("cash_merger_pos", "Reorganization - Cash Merger", "Cash merger payout"),
        ("reorg_cash_pos", "Reorg - Cash", "Cash settlement"),
        ("merger_cash_pos", "Merger - Cash", "Cash payout"),
        ("spinoff_dash_cash_pos", "Spin-Off - Cash", "Cash payout"),
        ("roc_pos", "Reorg - Return of Capital", "Return of capital adjustment"),
        ("roc_hyph_pos", "Reorg - Return-of-Capital", "Return-of-capital adjustment"),
        ("cashout_pos", "Cashout Merger", "Cashout Merger payout"),
        ("in_lieu_pos", "Fractional Shares", "In lieu of fractional shares"),
        ("post_split_adj_pos", "Adjustment", "Post-split share adjustment"),
    ):
        repo.upsert_transaction(
            {
                "account_id": "csv_acct",
                "external_tx_id": ext_id,
                "booking_date": "2024-01-19",
                "amount_local": 5000.0,
                "currency": "USD",
                "merchant": merch,
                "description": desc,
                "tx_type": "corporate_action",
                "normalized_ticker": "PHANTOM",
                "quantity": 100.0,
                "source": "test",
            }
        )
    # Missing-quantity corporate_action MUST be skipped
    repo.upsert_transaction(
        {
            "account_id": "csv_acct",
            "external_tx_id": "missing_qty_corp",
            "booking_date": "2024-01-19",
            "amount_local": 0.0,
            "currency": "USD",
            "merchant": "Spin-Off",
            "description": "Spin-Off 25 NOQTY",
            "tx_type": "corporate_action",
            "normalized_ticker": "NOQTY",
            "quantity": None,
            "source": "test",
        }
    )
    # EN & ES stock splits MUST be skipped
    repo.upsert_transaction(
        {
            "account_id": "csv_acct",
            "external_tx_id": "split_parent",
            "booking_date": "2024-01-20",
            "amount_local": 0.0,
            "currency": "USD",
            "merchant": "Stock Split",
            "description": "Stock Split 2:1",
            "tx_type": "corporate_action",
            "normalized_ticker": "PARENT",
            "quantity": 100.0,
            "source": "test",
        }
    )
    repo.upsert_transaction(
        {
            "account_id": "csv_acct",
            "external_tx_id": "es_split_parent",
            "booking_date": "2024-01-21",
            "amount_local": 0.0,
            "currency": "USD",
            "merchant": "Fraccionamiento",
            "description": "Desdoblamiento de acciones",
            "tx_type": "corporate_action",
            "normalized_ticker": "PARENT",
            "quantity": 100.0,
            "source": "test",
        }
    )
    repo.upsert_security_prices_bulk(
        [
            ("PARENT", "2024-01-31", 10.0, 10.0, "USD", "yfinance"),
            ("CHILD", "2024-01-31", 8.0, 8.0, "USD", "yfinance"),
            ("ADJ", "2024-01-31", 5.0, 5.0, "USD", "yfinance"),
            ("OLD", "2024-01-31", 12.0, 12.0, "USD", "yfinance"),
            ("PHANTOM", "2024-01-31", 50.0, 50.0, "USD", "yfinance"),
            ("NOQTY", "2024-01-31", 20.0, 20.0, "USD", "yfinance"),
        ]
    )

    rebuild_net_worth_history(repo, start_date="2024-01-01", today="2024-02-05")
    snaps = {s["as_of_date"]: s for s in repo.list_net_worth_snapshots()}
    # 100 PARENT * $10 + 50 CHILD * $8 + 10 ADJ * $5 = $1,450
    # (OLD removed via negative qty, PHANTOM/NOQTY/EN+ES splits skipped)
    assert snaps["2024-01-31"]["brokers_usd"] == pytest.approx(1450.0)


def test_broker_csv_preserves_negative_corporate_action_quantity(tmp_path: Path) -> None:
    from financial_planner.connectors.statement_parsers.broker_csv_ofx import parse_broker_or_bank_csv

    csv_path = tmp_path / "schwab_reorg.csv"
    csv_path.write_text(
        "Date,Action,Symbol,Description,Quantity,Price,Fees & Comm,Amount\n"
        '01/05/2024,Buy,OLD,Initial buy,50,$10.00,$0.00,-$500.00\n'
        '01/18/2024,Reorganization - Cash Merger,OLD,Cash merger surrender,-50,$12.00,$0.00,$600.00\n',
        encoding="utf-8",
    )
    repo = LedgerRepository(tmp_path / "bcsv_corp.db")
    repo.upsert_fx_rate("2024-01-18", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "statement_imports", "name": "Statements", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account(
        {
            "id": "csv_reorg_acct",
            "institution_id": "statement_imports",
            "name": "Schwab CSV",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
            "balance_local": 0.0,
        }
    )
    with repo.immediate_transaction() as conn:
        doc_id = repo.record_ingested_document(
            {
                "source_type": "local_import",
                "external_id": "schwab_reorg.csv",
                "filename": "schwab_reorg.csv",
                "file_hash_sha256": "abc123",
                "status": "parsed",
            },
            conn=conn,
        )
        parsed = parse_broker_or_bank_csv(
            csv_path,
            repo,
            document_id=doc_id,
            default_account_id="csv_reorg_acct",
            fx_usd_per_eur=1.10,
            conn=conn,
        )
    assert parsed is not None
    txs = {t["tx_type"]: t for t in repo.list_transactions()}
    assert "corporate_action" in txs
    assert txs["corporate_action"]["quantity"] == pytest.approx(-50.0)
    # End-to-end Tier 3 replay: +50 buy followed by -50 cash merger removes the position cleanly -> $0
    repo.upsert_security_prices_bulk([("OLD", "2024-01-31", 12.0, 12.0, "USD", "yfinance")])
    rebuild_net_worth_history(repo, start_date="2024-01-01", today="2024-02-05")
    snaps = {s["as_of_date"]: s for s in repo.list_net_worth_snapshots()}
    assert snaps["2024-01-31"]["brokers_usd"] == pytest.approx(0.0)
