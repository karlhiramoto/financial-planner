"""Tests for Google Drive ingestion, path confinement, Sheets bootstrap, market carry-forward & VPN sync."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from financial_planner.connectors.base import HealthStatus, IpCountryChecker, SyncOrchestrator, SyncResult, redact_secrets
from financial_planner.connectors.gdrive_statements import commit_reviewed_statement, ingest_document_manifest
from financial_planner.connectors.market_data import MarketDataConnector, normalize_ticker_for_yahoo
from financial_planner.connectors.sheets_bootstrap import import_net_worth_totals_json, import_tmoap_holdings_json
from financial_planner.db.repository import LedgerRepository
from financial_planner.profile import load_profile


class StubIpChecker(IpCountryChecker):
    def __init__(self, country: str | None) -> None:
        super().__init__()
        self._country = country

    async def detect_country(self) -> str | None:
        return self._country


class StubConnector:
    connector_type = "ibkr_flex"

    def __init__(self, fail_with: str | None = None) -> None:
        self.calls = 0
        self.fail_with = fail_with

    async def check_health(self, institution: dict) -> HealthStatus:
        return HealthStatus(institution_id=institution["id"], ok=True, has_credentials=True)

    async def sync(self, institution: dict, repo: LedgerRepository, force: bool = False) -> SyncResult:
        del repo, force
        self.calls += 1
        if self.fail_with:
            raise RuntimeError(self.fail_with)
        return SyncResult(institution_id=institution["id"], status="ok", holdings_updated=5)


def test_ticker_normalizer_preserves_synthetic_and_normalizes_eu_exchanges() -> None:
    assert normalize_ticker_for_yahoo("BME:ANA") == "ANA.MC"
    assert normalize_ticker_for_yahoo("ANA:BME") == "ANA.MC"
    assert normalize_ticker_for_yahoo("ETR:DBK") == "DBK.DE"
    assert normalize_ticker_for_yahoo("AMS:PHIA") == "PHIA.AS"
    assert normalize_ticker_for_yahoo("LON:BT A") == "BT-A.L"
    assert normalize_ticker_for_yahoo("BT A:LON") == "BT-A.L"
    # ISO 10383 MIC exchange suffixes (ClickTrade / SaxoTrader format)
    assert normalize_ticker_for_yahoo("ANA:xmce") == "ANA.MC"
    assert normalize_ticker_for_yahoo("BBVA:XMAD") == "BBVA.MC"
    assert normalize_ticker_for_yahoo("480S:xmce") == "480S.MC"
    assert normalize_ticker_for_yahoo("DBK:xetr") == "DBK.DE"
    assert normalize_ticker_for_yahoo("PHIA:xams") == "PHIA.AS"
    assert normalize_ticker_for_yahoo("MC:xpar") == "MC.PA"
    assert normalize_ticker_for_yahoo("VOD:xlon") == "VOD.L"
    assert normalize_ticker_for_yahoo("BT.A:xlon") == "BT-A.L"
    assert normalize_ticker_for_yahoo("RR.:xlon") == "RR.L"
    assert normalize_ticker_for_yahoo("BATS:xlon") == "BATS.L"
    assert normalize_ticker_for_yahoo("NESN:xswx") == "NESN.SW"
    assert normalize_ticker_for_yahoo("VOLV.B:xsto") == "VOLV-B.ST"
    assert normalize_ticker_for_yahoo("7203:xtks") == "7203.T"
    assert normalize_ticker_for_yahoo("6758:xtks") == "6758.T"
    assert normalize_ticker_for_yahoo("AAPL:xnas") == "AAPL"
    assert normalize_ticker_for_yahoo("AAPL:xngs") == "AAPL"
    assert normalize_ticker_for_yahoo("MSFT:xngs") == "MSFT"
    assert normalize_ticker_for_yahoo("KO:xnys") == "KO"
    assert normalize_ticker_for_yahoo("VOO:arcx") == "VOO"
    assert normalize_ticker_for_yahoo("BRK.B:xnys") == "BRK-B"
    # US tickers whose symbols match 3-char Google Finance exchange keys must NOT collide
    assert normalize_ticker_for_yahoo("ETR:xnys") == "ETR"
    assert normalize_ticker_for_yahoo("NYSE:ETR") == "ETR"
    assert normalize_ticker_for_yahoo("ETR:NYSE") == "ETR"
    assert normalize_ticker_for_yahoo("ETR:bats") == "ETR"
    assert normalize_ticker_for_yahoo("LON:BATS") == "BATS.L"
    assert normalize_ticker_for_yahoo("BATS:LON") == "BATS.L"
    assert normalize_ticker_for_yahoo("RR.:xunk") == "RR"
    assert normalize_ticker_for_yahoo("SWX:xnys") == "SWX"
    assert normalize_ticker_for_yahoo("NYSE:SWX") == "SWX"
    assert normalize_ticker_for_yahoo("SWX:NYSE") == "SWX"
    assert normalize_ticker_for_yahoo("BME:xnys") == "BME"
    assert normalize_ticker_for_yahoo("BME:NYSE") == "BME"
    assert normalize_ticker_for_yahoo("BIT:xnys") == "BIT"
    assert normalize_ticker_for_yahoo("AMS:xase") == "AMS"
    # Saxo underscore share classes and empty-side colons
    assert normalize_ticker_for_yahoo("NOVO_B:xcse") == "NOVO-B.CO"
    assert normalize_ticker_for_yahoo("BRK_B:xnys") == "BRK-B"
    assert normalize_ticker_for_yahoo(":xmce") == "XMCE"
    assert normalize_ticker_for_yahoo("BME:") == "BME"
    # Unknown lowercase or X??? MIC suffixes keep left symbol instead of colliding on the MIC
    assert normalize_ticker_for_yahoo("FOO:xunk") == "FOO"
    assert normalize_ticker_for_yahoo("BAR:xunk") == "BAR"
    assert normalize_ticker_for_yahoo("ALPHA:XZZZ") == "ALPHA"
    assert normalize_ticker_for_yahoo("MUTF:VFIAX") == "VFIAX"
    assert normalize_ticker_for_yahoo("NYSEARCA:SLYG") == "SLYG"
    assert normalize_ticker_for_yahoo("BRK.B") == "BRK-B"
    assert normalize_ticker_for_yahoo("BRK B") == "BRK-B"
    assert normalize_ticker_for_yahoo("BF B") == "BF-B"
    assert normalize_ticker_for_yahoo("  brk   b ") == "BRK-B"
    assert normalize_ticker_for_yahoo("NYSE:BRK B") == "BRK-B"
    assert normalize_ticker_for_yahoo("CASH:EUR") == "CASH:EUR"
    assert normalize_ticker_for_yahoo("CASH:USD B") == "CASH:USD B"
    assert normalize_ticker_for_yahoo("MANUAL:NOTE") == "MANUAL:NOTE"
    assert normalize_ticker_for_yahoo("TR-IBONDS") == "TR-IBONDS"
    assert normalize_ticker_for_yahoo("OPT:AAPL:2026-12-18:C:200") == "OPT:AAPL:2026-12-18:C:200"
    assert normalize_ticker_for_yahoo("VOO 261218C00550000") == "VOO 261218C00550000"


def test_gdrive_ingestion_path_confinement_dedup_and_overlapping_tx_csv(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "docs.db")
    repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.14, "test")
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()

    # 1. Path traversal outside imports_dir MUST be rejected cleanly
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("TOP SECRET KEY", encoding="utf-8")
    escape_res = ingest_document_manifest(
        repo,
        source="gdrive",
        manifest=[{"local_path": str(outside_secret), "filename": "secret.txt"}],
        allowed_root=imports_dir,
    )
    assert escape_res["parsed"] == 0
    assert len(escape_res["errors"]) == 1
    assert "Access denied" in escape_res["errors"][0]["error"]

    # 2. Holdings CSV inside imports_dir parses and deduplicates
    csv_file = imports_dir / "broker_holdings.csv"
    csv_file.write_text(
        "Ticker,Currency,Category,Quantity,Price,Account\n"
        "VOO,USD,S&P 500,10,560.00,test_broker\n"
        "BME:ANA,EUR,European Equity,20,130.00,test_broker\n",
        encoding="utf-8",
    )
    manifest = [
        {
            "file_id": "DRIVE_FILE_CSV_1",
            "filename": "broker_holdings.csv",
            "modified_time": "2026-11-20T10:00:00Z",
            "local_path": str(csv_file),
            "folder_id": "DRIVE_FOLDER_1",
        }
    ]
    res1 = ingest_document_manifest(repo, source="gdrive", manifest=manifest, allowed_root=imports_dir)
    assert res1["parsed"] == 1
    assert len(repo.list_latest_holdings()) == 2

    res2 = ingest_document_manifest(repo, source="gdrive", manifest=manifest, allowed_root=imports_dir)
    assert res2["parsed"] == 0
    assert res2["skipped_duplicate"] == 1

    # 3. Overlapping bank transaction CSVs must not duplicate shared rows
    tx_csv_1 = imports_dir / "bank_oct.csv"
    tx_csv_1.write_text("Date,Amount,Description\n2026-10-31,-45.00,Coffee Shop\n", encoding="utf-8")
    tx_csv_2 = imports_dir / "bank_nov.csv"
    tx_csv_2.write_text(
        "Date,Amount,Description\n2026-10-31,-45.00,Coffee Shop\n2026-11-01,-120.00,Grocery\n",
        encoding="utf-8",
    )
    r_tx1 = ingest_document_manifest(repo, source="local_import", manifest=[{"local_path": str(tx_csv_1)}], allowed_root=imports_dir)
    r_tx2 = ingest_document_manifest(repo, source="local_import", manifest=[{"local_path": str(tx_csv_2)}], allowed_root=imports_dir)
    assert r_tx1["parsed"] == 1 and r_tx2["parsed"] == 1
    with repo.connect() as conn:
        tx_count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    assert tx_count == 2  # Overlap on 2026-10-31 Coffee Shop deduplicated!

    # 4. Unrecognized text statement -> needs_review -> commit via record_parsed_statement
    txt_stmt = imports_dir / "owner_statement_custom.txt"
    txt_stmt.write_text("Owner Statement\nProperty: Demo Rental\nRent: 2000\n", encoding="utf-8")
    repo.upsert_property({"id": "prop_1", "name": "Demo Rental", "property_role": "managed_rental", "country": "US", "currency": "USD"})

    res3 = ingest_document_manifest(
        repo,
        source="gdrive",
        manifest=[
            {
                "file_id": "DRIVE_FILE_PDF_2",
                "filename": "owner_statement_custom.txt",
                "modified_time": "2026-11-21T10:00:00Z",
                "local_path": str(txt_stmt),
            }
        ],
        allowed_root=imports_dir,
    )
    assert res3["needs_review_count"] == 1
    doc_id = res3["needs_review"][0]["document_id"]
    committed = commit_reviewed_statement(
        repo,
        document_id=doc_id,
        record_type="property_cashflow",
        payload={"property_id": "prop_1", "month": "2026-11", "gross_rent": 2000.0, "management_fee": 160.0},
    )
    assert committed["status"] == "parsed"


async def test_market_data_sync_carries_forward_unquoted_and_manual_holdings(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "mkt.db")
    repo.upsert_fx_rate("2026-11-01", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "mkt", "name": "Market", "connector_type": "market_data", "country_group": "GLOBAL"})
    repo.upsert_account({"id": "acc1", "institution_id": "mkt", "name": "Broker", "account_type": "taxable", "currency": "USD"})
    repo.upsert_holding(
        {
            "account_id": "acc1", "as_of_date": "2026-11-01", "ticker": "VOO", "normalized_ticker": "VOO",
            "asset_category": "S&P 500", "currency": "USD", "quantity": 10, "market_price_local": 500.0,
            "market_value_local": 5000.0, "market_value_usd": 5000.0, "market_value_eur": 4545.45, "source": "test",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc1", "as_of_date": "2026-11-01", "ticker": "MANUAL:BOND", "normalized_ticker": "MANUAL:BOND",
            "asset_category": "Fixed Income", "currency": "USD", "quantity": 100, "market_price_local": 10.0,
            "market_value_local": 1000.0, "market_value_usd": 1000.0, "market_value_eur": 909.09, "source": "manual",
        }
    )

    def fake_price(sym: str) -> float | None:
        if sym == "EURUSD=X":
            return 1.15
        if sym == "VOO":
            return 550.0
        return None  # Simulate failure for anything else

    connector = MarketDataConnector(benchmarks=["^GSPC"], price_fetcher=fake_price, benchmark_fetcher=lambda _: [("2026-11-01", 6000.0)])
    res = await connector.sync({"id": "mkt"}, repo)
    assert res.status == "ok"
    assert res.holdings_updated == 1

    # CRITICAL: BOTH VOO (updated to 550) AND MANUAL:BOND (carried forward at 10) MUST remain visible!
    latest = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert set(latest.keys()) == {"VOO", "MANUAL:BOND"}
    assert latest["VOO"]["market_value_usd"] == pytest.approx(5500.0, abs=0.01)
    assert latest["MANUAL:BOND"]["market_value_usd"] == pytest.approx(1000.0, abs=0.01)


def test_sheets_bootstrap_imports_dates_decimal_targets_and_empty_eur(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "boot.db")
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    totals_json = imports_dir / "totals.json"
    totals_json.write_text(
        json.dumps(
            [
                ["Date", "Total USD", "Total EUR", "USD/EUR", "Stock Brokers", "Cash"],
                ["12/31/2025", "$500,000.00", "", "1.10", "$350,000.00", "$50,000.00"],
                ["2026-09-30", "$560,000.00", "€491,228.07", "1.14", "$400,000.00", "$60,000.00"],
            ]
        ),
        encoding="utf-8",
    )
    tmoap_json = imports_dir / "holdings.json"
    tmoap_json.write_text(
        json.dumps(
            [
                ["Stock / ETF Ticker Symbol", "Currency", "Investment Category", "Quantity of Units", "Cost Base", "Market Value (from Google Finance)", "Market Value (MANUAL INPUT)"],
                ["VOO", "USD", "S&P 500", "100", "400.00", "550.00", ""],
                ["SHADOW_NOTE", "USD", "US Fixed Income", "5000", "1.00", "0.00", "1.00"],
            ]
        ),
        encoding="utf-8",
    )
    rebal_json = imports_dir / "rebal.json"
    rebal_json.write_text(
        json.dumps(
            [
                ["Investment Category", "Your Target Asset Allocation %"],
                ["S&P 500", "0.70"],
                ["US Fixed Income", "0.30"],
            ]
        ),
        encoding="utf-8",
    )

    nw_res = import_net_worth_totals_json(repo, totals_json, allowed_root=imports_dir)
    assert nw_res["snapshots_imported"] == 2
    snaps = repo.list_net_worth_snapshots()
    assert snaps[0]["as_of_date"] == "2025-12-31"
    assert snaps[0]["total_eur"] == pytest.approx(500_000.0 / 1.10, abs=0.05)

    p_res = import_tmoap_holdings_json(
        repo,
        tmoap_json,
        rebalancing_json_path=rebal_json,
        dedup_tickers={"SHADOW_NOTE"},
        allowed_root=imports_dir,
    )
    assert p_res["holdings_imported"] == 1
    assert p_res["targets_imported"] == 2
    targets = {t["category"]: t["target_pct"] for t in repo.list_allocation_targets()}
    assert targets["S&P 500"] == pytest.approx(70.0, abs=0.01)


async def test_vpn_preflight_freshness_cache_and_secret_redaction(tmp_path: Path) -> None:
    repo = LedgerRepository(tmp_path / "sync.db")
    profile = load_profile(tmp_path)
    repo.upsert_institution(
        {
            "id": "us_broker",
            "name": "US Broker",
            "connector_type": "ibkr_flex",
            "country_group": "US",
            "require_vpn_match": True,
            "sync_cadence_hours": 24,
        }
    )

    stub = StubConnector()
    orch_es = SyncOrchestrator(repo, profile, connectors={"ibkr_flex": stub}, ip_checker=StubIpChecker("ES"))
    blocked = await orch_es.run_sync(country="US")
    assert blocked["overall_status"] == "blocked_vpn"
    assert stub.calls == 0

    # skip_vpn_check=True overrides VPN block explicitly
    skipped_vpn = await orch_es.run_sync(country="US", skip_vpn_check=True)
    assert skipped_vpn["overall_status"] == "ok"
    assert stub.calls == 1

    # Same-day cached -> skipped_fresh
    cached = await orch_es.run_sync(country="US", skip_vpn_check=True, force=False)
    assert cached["results"][0]["status"] == "skipped_fresh"
    assert stub.calls == 1

    # >24h -> refreshes again
    future_now = datetime.now(timezone.utc) + timedelta(hours=25)
    orch_us = SyncOrchestrator(repo, profile, connectors={"ibkr_flex": stub}, ip_checker=StubIpChecker("US"))
    next_day = await orch_us.run_sync(country="US", force=False, now=future_now)
    assert next_day["results"][0]["status"] == "ok"
    assert stub.calls == 2

    # Secret redaction in connector error strings
    failing = StubConnector(fail_with="Failed GET https://user:supersecret@bridge.example.invalid/accounts?token=abc123")
    orch_fail = SyncOrchestrator(repo, profile, connectors={"ibkr_flex": failing}, ip_checker=StubIpChecker("US"))
    err_res = await orch_fail.run_sync(country="US", force=True)
    err_text = err_res["results"][0]["error"]
    assert "supersecret" not in err_text
    assert "abc123" not in err_text
    assert "[REDACTED]" in err_text
    assert redact_secrets("Bearer xyz987") == "Bearer [REDACTED]"


class _UnpricedBrokerStub:
    """Stub broker connector that writes holdings without market prices (e.g., Robinhood equity positions)."""

    connector_type = "robinhood_mcp"

    def __init__(self, holdings_to_write: list[dict[str, object]]) -> None:
        self.holdings_to_write = holdings_to_write
        self.calls = 0

    async def check_health(self, institution: dict) -> HealthStatus:
        return HealthStatus(institution_id=institution["id"], ok=True, has_credentials=True)

    async def sync(self, institution: dict, repo: LedgerRepository, force: bool = False) -> SyncResult:
        del force
        self.calls += 1
        inst_id = institution["id"]
        repo.upsert_account(
            {
                "id": f"{inst_id}_acc1",
                "institution_id": inst_id,
                "external_id": "ACC1",
                "name": "Demo Broker Account",
                "account_type": "taxable",
                "tax_bucket": "taxable",
                "currency": "USD",
                "balance_local": 10.0,
                "balance_as_of": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            }
        )
        for h in self.holdings_to_write:
            repo.upsert_holding(
                {
                    "account_id": f"{inst_id}_acc1",
                    "as_of_date": h.get("as_of_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    "ticker": h["ticker"],
                    "normalized_ticker": h.get("normalized_ticker", h["ticker"]),
                    "name": h.get("name", h["ticker"]),
                    "asset_category": h.get("asset_category", "Small Cap"),
                    "raw_asset_class": h.get("raw_asset_class"),
                    "currency": h.get("currency", "USD"),
                    "quantity": h["quantity"],
                    "cost_basis_local": h.get("cost_basis_local", 0.0),
                    "market_price_local": h.get("market_price_local", 0.0),
                    "market_value_local": h.get("market_value_local", 0.0),
                    "market_value_usd": h.get("market_value_usd", 0.0),
                    "market_value_eur": h.get("market_value_eur", 0.0),
                    "source": "robinhood_mcp",
                }
            )
        return SyncResult(institution_id=inst_id, status="ok", accounts_updated=1, holdings_updated=len(self.holdings_to_write))


async def test_auto_market_data_unblock_targeted_when_fresh_and_full_when_stale(tmp_path: Path) -> None:
    """SyncOrchestrator auto-unblocks unpriced holdings via targeted fetch (when fresh) or full sync (when stale)."""
    repo = LedgerRepository(tmp_path / "auto_md.db")
    profile = load_profile(tmp_path)
    repo.upsert_fx_rate("2026-12-07", "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "market_data_global",
            "name": "Daily Market Prices, FX & Benchmarks",
            "connector_type": "market_data",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "sync_cadence_hours": 24,
        }
    )
    repo.upsert_institution(
        {
            "id": "robinhood",
            "name": "Robinhood",
            "connector_type": "robinhood_mcp",
            "country_group": "US",
            "require_vpn_match": True,
            "sync_cadence_hours": 24,
        }
    )

    # Mark market_data_global FRESH (< 24h) -> must use targeted resolve_unpriced_holdings (NO benchmark fetch!)
    fresh_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo.update_institution_sync_state("market_data_global", status="ok", synced_at=fresh_ts)

    price_calls: list[str] = []
    bench_calls: list[str] = []

    def fake_price(sym: str) -> float | None:
        price_calls.append(sym)
        return {"VTWO": 111.50, "EURUSD=X": 1.10}.get(sym)

    def fake_bench(sym: str) -> list[tuple[str, float]]:
        bench_calls.append(sym)
        return [("2026-12-01", 6000.0)]

    broker = _UnpricedBrokerStub(
        [
            {"ticker": "VTWO", "quantity": 100.0, "cost_basis_local": 8000.0, "market_price_local": 0.0, "market_value_local": 0.0},
            {"ticker": "OPT:AAPL:2027-01-15:C:250", "asset_category": "Options", "raw_asset_class": "OPT", "quantity": 1.0, "market_price_local": 0.0, "market_value_local": 0.0},
            {"ticker": "CASH:ZERO", "asset_category": "Cash", "quantity": 0.0, "market_price_local": 0.0, "market_value_local": 0.0},
        ]
    )
    md = MarketDataConnector(benchmarks=["^GSPC"], price_fetcher=fake_price, benchmark_fetcher=fake_bench)
    orch = SyncOrchestrator(
        repo,
        profile,
        connectors={"robinhood_mcp": broker, "market_data": md},
        ip_checker=StubIpChecker("US"),
    )

    res_fresh = await orch.run_sync(country="US", force=True)
    assert res_fresh["overall_status"] == "ok"
    assert [r["institution_id"] for r in res_fresh["results"]] == ["robinhood", "market_data_global"]
    assert price_calls == ["VTWO"]  # Strictly targeted: no FX re-fetch (cached), no OPT, no CASH:ZERO
    assert bench_calls == []  # Fresh market_data_global skips 5y benchmarks

    latest = {h["normalized_ticker"]: h for h in repo.list_latest_holdings()}
    assert latest["VTWO"]["market_price_local"] == pytest.approx(111.50)
    assert latest["VTWO"]["market_value_usd"] == pytest.approx(11150.0)
    assert latest["VTWO"]["source"] == "market_data"
    # Options contract MUST remain excluded from Yahoo equity quoting
    assert latest["OPT:AAPL:2027-01-15:C:250"]["market_price_local"] == 0.0

    # Now mark market_data_global STALE (> 24h) -> must run full sync (including benchmarks) and update last_synced_at
    stale_ts = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo.update_institution_sync_state("market_data_global", status="ok", synced_at=stale_ts)
    price_calls.clear()
    bench_calls.clear()

    res_stale = await orch.run_sync(country="US", force=True)
    assert res_stale["overall_status"] == "ok"
    assert [r["institution_id"] for r in res_stale["results"]] == ["robinhood", "market_data_global"]
    assert "^GSPC" in bench_calls
    md_row = next(i for i in repo.list_institutions(enabled_only=False) if i["id"] == "market_data_global")
    assert md_row["last_synced_at"] != stale_ts


async def test_last_known_price_fallback_same_day_prior_day_cross_account_and_disabled(tmp_path: Path) -> None:
    """Offline/Yahoo-failure/disabled market_data_global falls back to last known price in matching currency."""
    repo = LedgerRepository(tmp_path / "fallback.db")
    profile = load_profile(tmp_path)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    yesterday_str = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")
    repo.upsert_institution(
        {
            "id": "market_data_global",
            "name": "Market Data",
            "connector_type": "market_data",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
        }
    )
    repo.upsert_institution(
        {
            "id": "robinhood",
            "name": "Robinhood",
            "connector_type": "robinhood_mcp",
            "country_group": "US",
            "require_vpn_match": True,
        }
    )
    repo.upsert_institution(
        {
            "id": "schwab",
            "name": "Schwab",
            "connector_type": "manual",
            "country_group": "US",
            "require_vpn_match": False,
        }
    )
    repo.upsert_account({"id": "schwab_acc", "institution_id": "schwab", "name": "Schwab", "account_type": "taxable", "currency": "USD"})
    repo.upsert_account({"id": "robinhood_acc1", "institution_id": "robinhood", "name": "RH", "account_type": "taxable", "currency": "USD"})

    # Seed same-day positive price for VTWO (USD) on robinhood_acc1 and cross-account positive price for VOO (USD) on schwab_acc
    repo.upsert_holding(
        {
            "account_id": "robinhood_acc1",
            "as_of_date": today_str,
            "ticker": "VTWO",
            "normalized_ticker": "VTWO",
            "asset_category": "Small Cap",
            "currency": "USD",
            "quantity": 10.0,
            "cost_basis_local": 800.0,
            "market_price_local": 111.44,
            "market_value_local": 1114.40,
            "market_value_usd": 1114.40,
            "market_value_eur": 1013.09,
            "source": "market_data",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "schwab_acc",
            "as_of_date": yesterday_str,
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 5.0,
            "market_price_local": 550.0,
            "market_value_local": 2750.0,
            "market_value_usd": 2750.0,
            "market_value_eur": 2500.0,
            "source": "csv_statement",
        }
    )

    # 1. Same-day re-sync overwrites VTWO with 0.0 (and new quantity=12), adds unpriced VOO (USD) + unpriced VOO (EUR),
    # while Yahoo raises RuntimeError -> must preserve 111.44 for VTWO, borrow 550.0 for USD VOO, and NEVER borrow USD price for EUR VOO!
    broker = _UnpricedBrokerStub(
        [
            {"ticker": "VTWO", "quantity": 12.0, "cost_basis_local": 960.0, "market_price_local": 0.0},
            {"ticker": "VOO", "currency": "USD", "quantity": 2.0, "cost_basis_local": 1000.0, "market_price_local": 0.0},
            {"ticker": "VOO_EUR", "normalized_ticker": "VOO", "currency": "EUR", "quantity": 3.0, "cost_basis_local": 1500.0, "market_price_local": 0.0},
        ]
    )
    # Use distinct normalized_ticker for EUR test so UNIQUE(account_id, as_of_date, normalized_ticker) doesn't collide
    broker.holdings_to_write[2]["normalized_ticker"] = "VOO_EUR_ONLY"
    # Seed a USD price for VOO_EUR_ONLY in schwab_acc to prove currency isolation
    repo.upsert_holding(
        {
            "account_id": "schwab_acc",
            "as_of_date": yesterday_str,
            "ticker": "VOO_EUR_ONLY",
            "normalized_ticker": "VOO_EUR_ONLY",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 1.0,
            "market_price_local": 500.0,
            "market_value_local": 500.0,
            "market_value_usd": 500.0,
            "market_value_eur": 454.55,
            "source": "csv_statement",
        }
    )

    def failing_price(_sym: str) -> float | None:
        raise RuntimeError("offline")

    repo.update_institution_sync_state("market_data_global", status="ok", synced_at=f"{today_str}T00:01:00Z")
    md_offline = MarketDataConnector(benchmarks=["^GSPC"], price_fetcher=failing_price, benchmark_fetcher=lambda _: [])
    orch = SyncOrchestrator(
        repo,
        profile,
        connectors={"robinhood_mcp": broker, "market_data": md_offline},
        ip_checker=StubIpChecker("US"),
    )
    res = await orch.run_sync(institution_ids=["robinhood"], force=True)
    assert res["overall_status"] == "ok"

    rh_holdings = {
        h["normalized_ticker"]: h
        for h in repo.list_latest_holdings()
        if h["account_id"] == "robinhood_acc1"
    }
    assert rh_holdings["VTWO"]["market_price_local"] == pytest.approx(111.44)
    assert rh_holdings["VTWO"]["market_value_usd"] == pytest.approx(12.0 * 111.44, abs=0.02)
    assert rh_holdings["VOO"]["market_price_local"] == pytest.approx(550.0)
    assert rh_holdings["VOO"]["market_value_usd"] == pytest.approx(1100.0)
    # Currency isolation: EUR holding MUST NOT borrow USD price (and MUST NOT borrow cost_basis!)
    assert rh_holdings["VOO_EUR_ONLY"]["market_price_local"] == 0.0

    # 2. Disable market_data_global -> zero outbound price_fetcher calls, still falls back offline!
    with repo.connect() as conn:
        conn.execute("UPDATE institutions SET enabled = 0 WHERE id = 'market_data_global'")
    calls_when_disabled: list[str] = []
    md_spy = MarketDataConnector(price_fetcher=lambda s: calls_when_disabled.append(s) or 999.0)
    orch_disabled = SyncOrchestrator(
        repo,
        profile,
        connectors={"robinhood_mcp": broker, "market_data": md_spy},
        ip_checker=StubIpChecker("US"),
    )
    res_dis = await orch_disabled.run_sync(institution_ids=["robinhood"], force=True)
    assert res_dis["overall_status"] == "ok"
    assert calls_when_disabled == []
    assert [r["institution_id"] for r in res_dis["results"]] == ["robinhood"]
    assert any("fell back to last known price" in w for w in res_dis["results"][0]["warnings"])

    # 3. VPN-blocked US sync MUST NOT trigger market_data_global
    with repo.connect() as conn:
        conn.execute("UPDATE institutions SET enabled = 1 WHERE id = 'market_data_global'")
    orch_vpn = SyncOrchestrator(
        repo,
        profile,
        connectors={"robinhood_mcp": broker, "market_data": md_spy},
        ip_checker=StubIpChecker("ES"),
    )
    res_vpn = await orch_vpn.run_sync(country="US", force=True)
    assert res_vpn["overall_status"] == "blocked_vpn"
    assert calls_when_disabled == []
    assert "market_data_global" not in [r["institution_id"] for r in res_vpn["results"]]
    assert next(r for r in res_vpn["results"] if r["institution_id"] == "robinhood")["status"] == "vpn_mismatch"


async def test_resolve_unpriced_holdings_preserves_siblings_and_future_utc_dates(tmp_path: Path) -> None:
    """Targeted price unblock carries forward siblings on date advance and preserves future UTC+ dates."""
    repo = LedgerRepository(tmp_path / "siblings.db")
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    older_str = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
    future_str = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "market_data_global", "name": "Market", "connector_type": "market_data", "country_group": "GLOBAL"})
    repo.upsert_account({"id": "acc_old", "institution_id": "market_data_global", "name": "Old CSV", "account_type": "taxable", "currency": "USD"})
    repo.upsert_account({"id": "acc_fut", "institution_id": "market_data_global", "name": "Future TZ", "account_type": "taxable", "currency": "USD"})

    repo.upsert_holding(
        {
            "account_id": "acc_old", "as_of_date": older_str, "ticker": "VOO", "normalized_ticker": "VOO",
            "asset_category": "S&P 500", "currency": "USD", "quantity": 10.0,
            "market_price_local": 560.0, "market_value_local": 5600.0, "market_value_usd": 5600.0, "market_value_eur": 5090.91, "source": "csv_statement",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_old", "as_of_date": older_str, "ticker": "VTWO", "normalized_ticker": "VTWO",
            "asset_category": "Small Cap", "currency": "USD", "quantity": 20.0,
            "market_price_local": 0.0, "market_value_local": 0.0, "market_value_usd": 0.0, "market_value_eur": 0.0, "source": "csv_statement",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "acc_fut", "as_of_date": future_str, "ticker": "QQQ", "normalized_ticker": "QQQ",
            "asset_category": "Tech", "currency": "USD", "quantity": 5.0,
            "market_price_local": 0.0, "market_value_local": 0.0, "market_value_usd": 0.0, "market_value_eur": 0.0, "source": "csv_statement",
        }
    )

    md = MarketDataConnector(price_fetcher=lambda s: {"VTWO": 110.0, "QQQ": 500.0}.get(s))
    unpriced = [h for h in repo.list_latest_holdings(primary_only=False) if h["market_price_local"] == 0.0]
    res = await md.resolve_unpriced_holdings({"id": "market_data_global"}, repo, unpriced_holdings=unpriced)
    assert res.status == "ok"
    assert res.holdings_updated == 2

    latest = {(h["account_id"], h["normalized_ticker"]): h for h in repo.list_latest_holdings(primary_only=False)}
    # Sibling VOO in acc_old MUST NOT disappear when VTWO advances to today_str!
    assert ("acc_old", "VOO") in latest
    assert latest[("acc_old", "VOO")]["market_value_usd"] == pytest.approx(5600.0)
    assert latest[("acc_old", "VTWO")]["market_value_usd"] == pytest.approx(2200.0)
    # Future UTC+1 date stays at future_str so MAX(as_of_date) returns the priced row!
    assert latest[("acc_fut", "QQQ")]["as_of_date"] == future_str
    assert latest[("acc_fut", "QQQ")]["market_value_usd"] == pytest.approx(2500.0)


async def test_loop1_review_regressions_ordering_liquidation_options_bonds_and_crash_fallback(tmp_path: Path) -> None:
    """Covers Loop 1 review catches: target ordering, same-day liquidation, option isolation, sibling MV preservation, non-quoteable skip, sync() fallback, and crash recovery."""
    from financial_planner.connectors.ibkr import _persist_broker_snapshot

    repo = LedgerRepository(tmp_path / "loop1.db")
    profile = load_profile(tmp_path)
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    yesterday_str = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    repo.upsert_fx_rate(today_str, "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "market_data_global", "name": "Market Data", "connector_type": "market_data", "country_group": "GLOBAL", "require_vpn_match": False})
    repo.upsert_institution({"id": "robinhood", "name": "Robinhood", "connector_type": "robinhood_mcp", "country_group": "US", "require_vpn_match": False})

    # 1. Explicit institution_ids=["robinhood", "market_data_global"]: robinhood MUST run BEFORE market_data_global!
    order_log: list[str] = []

    class _OrderedBroker(_UnpricedBrokerStub):
        async def sync(self, institution: dict, r: LedgerRepository, force: bool = False) -> SyncResult:
            order_log.append(institution["id"])
            return await super().sync(institution, r, force=force)

    broker = _OrderedBroker([{"ticker": "VTWO", "quantity": 10.0, "market_price_local": 0.0}])
    md = MarketDataConnector(
        benchmarks=["^GSPC"],
        price_fetcher=lambda s: order_log.append(f"quote:{s}") or {"VTWO": 115.0, "EURUSD=X": 1.10}.get(s),
        benchmark_fetcher=lambda _: [("2026-12-01", 6000.0)],
    )
    orch = SyncOrchestrator(repo, profile, connectors={"robinhood_mcp": broker, "market_data": md})
    res_both = await orch.run_sync(institution_ids=["robinhood", "market_data_global"], force=True)
    assert res_both["overall_status"] == "ok"
    assert [r["institution_id"] for r in res_both["results"]] == ["robinhood", "market_data_global"]
    assert order_log[0] == "robinhood"
    assert "quote:VTWO" in order_log
    assert {h["normalized_ticker"]: h["market_price_local"] for h in repo.list_latest_holdings()}["VTWO"] == pytest.approx(115.0)

    # 2. Same-day sale/liquidation via _persist_broker_snapshot MUST delete 'market_data'-tagged sold holding (zero ghost!)
    _persist_broker_snapshot(
        repo,
        inst_id="robinhood",
        source_tag="robinhood_mcp",
        parsed={
            "accounts": [{"external_id": "ACC1", "name": "Demo Broker Account", "account_type": "taxable", "tax_bucket": "taxable", "currency": "USD", "balance_local": 1160.0, "balance_as_of": today_str}],
            "holdings": [],
            "tax_lots": [],
            "transactions": [],
        },
    )
    assert [h for h in repo.list_latest_holdings() if h["account_id"] == "robinhood_acc1"] == []

    # 3. Option-premium isolation: non-OPT: option row must NEVER poison equity fallback snapshot
    repo.upsert_account({"id": "opt_acc", "institution_id": "robinhood", "name": "Opt Acc", "account_type": "taxable", "currency": "USD"})
    repo.upsert_holding(
        {
            "account_id": "opt_acc", "as_of_date": yesterday_str, "ticker": "AAPL", "normalized_ticker": "AAPL",
            "asset_category": "Options", "raw_asset_class": "OPT", "currency": "USD", "quantity": 1.0,
            "market_price_local": 3.50, "market_value_local": 350.0, "market_value_usd": 350.0, "market_value_eur": 318.18, "source": "robinhood_mcp",
        }
    )
    assert repo.get_last_known_price("AAPL", "USD", account_id="opt_acc") is None
    assert repo.get_last_known_price("AAPL", "USD") is None

    # 4. Sibling value-only (price=0, mv>0) and contract-scaled bond (qty=10000, price=98.5, mv=9850) preserved on date advance!
    repo.upsert_account({"id": "bond_acc", "institution_id": "robinhood", "name": "Bond Acc", "account_type": "taxable", "currency": "USD"})
    repo.upsert_holding(
        {
            "account_id": "bond_acc", "as_of_date": yesterday_str, "ticker": "MANUAL:FUND", "normalized_ticker": "MANUAL:FUND",
            "asset_category": "Multi-Asset", "currency": "USD", "quantity": 1.0,
            "market_price_local": 0.0, "market_value_local": 5000.0, "market_value_usd": 5000.0, "market_value_eur": 4545.45, "source": "manual",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "bond_acc", "as_of_date": yesterday_str, "ticker": "BOND99", "normalized_ticker": "BOND99",
            "asset_category": "US Fixed Income", "raw_asset_class": "BOND", "currency": "USD", "quantity": 10000.0,
            "market_price_local": 98.5, "market_value_local": 9850.0, "market_value_usd": 9850.0, "market_value_eur": 8954.55, "source": "csv_statement",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "bond_acc", "as_of_date": yesterday_str, "ticker": "VTI", "normalized_ticker": "VTI",
            "asset_category": "US Equity", "currency": "USD", "quantity": 10.0,
            "market_price_local": 0.0, "market_value_local": 0.0, "market_value_usd": 0.0, "market_value_eur": 0.0, "source": "csv_statement",
        }
    )
    md_vti = MarketDataConnector(price_fetcher=lambda s: {"VTI": 280.0}.get(s))
    unp = [h for h in repo.list_latest_holdings(primary_only=False) if h["account_id"] == "bond_acc" and h["normalized_ticker"] == "VTI"]
    await md_vti.resolve_unpriced_holdings({"id": "market_data_global"}, repo, unpriced_holdings=unp)
    bond_latest = {h["normalized_ticker"]: h for h in repo.list_latest_holdings(primary_only=False) if h["account_id"] == "bond_acc"}
    assert bond_latest["VTI"]["market_value_usd"] == pytest.approx(2800.0)
    assert bond_latest["MANUAL:FUND"]["market_value_usd"] == pytest.approx(5000.0)
    assert bond_latest["BOND99"]["market_value_usd"] == pytest.approx(9850.0)

    # 5. Non-quoteable-only (MANUAL:NOTE) skips outbound market_data_global and uses offline fallback
    repo.upsert_holding(
        {
            "account_id": "robinhood_acc1", "as_of_date": yesterday_str, "ticker": "MANUAL:NOTE", "normalized_ticker": "MANUAL:NOTE",
            "asset_category": "US Fixed Income", "currency": "USD", "quantity": 10.0,
            "market_price_local": 100.0, "market_value_local": 1000.0, "market_value_usd": 1000.0, "market_value_eur": 909.09, "source": "manual",
        }
    )
    outbound_calls: list[str] = []
    md_spy = MarketDataConnector(price_fetcher=lambda s: outbound_calls.append(s) or 999.0)
    broker_manual = _UnpricedBrokerStub([{"ticker": "MANUAL:NOTE", "quantity": 10.0, "market_price_local": 0.0}])
    orch_manual = SyncOrchestrator(repo, profile, connectors={"robinhood_mcp": broker_manual, "market_data": md_spy})
    res_manual = await orch_manual.run_sync(institution_ids=["robinhood"], force=True)
    assert outbound_calls == []
    assert [r["institution_id"] for r in res_manual["results"]] == ["robinhood"]
    assert {h["normalized_ticker"]: h["market_value_usd"] for h in repo.list_latest_holdings() if h["account_id"] == "robinhood_acc1"}["MANUAL:NOTE"] == pytest.approx(1000.0)

    # 6. MarketDataConnector.sync() fallback on advancing + non-advancing accounts AND secret redaction in warnings
    repo.upsert_account({"id": "non_adv_acc", "institution_id": "robinhood", "name": "Non Adv", "account_type": "taxable", "currency": "USD"})
    repo.upsert_holding(
        {
            "account_id": "non_adv_acc", "as_of_date": yesterday_str, "ticker": "SCHD", "normalized_ticker": "SCHD",
            "asset_category": "US Equity", "currency": "USD", "quantity": 10.0,
            "market_price_local": 80.0, "market_value_local": 800.0, "market_value_usd": 800.0, "market_value_eur": 727.27, "source": "robinhood_mcp",
        }
    )
    repo.upsert_holding(
        {
            "account_id": "non_adv_acc", "as_of_date": today_str, "ticker": "SCHD", "normalized_ticker": "SCHD",
            "asset_category": "US Equity", "currency": "USD", "quantity": 10.0,
            "market_price_local": 0.0, "market_value_local": 0.0, "market_value_usd": 0.0, "market_value_eur": 0.0, "source": "robinhood_mcp",
        }
    )

    def secret_err_fetcher(sym: str) -> float | None:
        if sym == "SCHD":
            raise RuntimeError("Proxy error https://user:topsecret@proxy.invalid/quote?token=abc999")
        return {"VTI": 285.0, "EURUSD=X": 1.10}.get(sym)

    md_sec = MarketDataConnector(benchmarks=["^GSPC"], price_fetcher=secret_err_fetcher, benchmark_fetcher=lambda _: [])
    res_sec = await md_sec.sync({"id": "market_data_global"}, repo)
    assert res_sec.status == "ok"
    assert all("topsecret" not in w and "abc999" not in w for w in res_sec.warnings)
    assert {h["normalized_ticker"]: h["market_price_local"] for h in repo.list_latest_holdings() if h["account_id"] == "non_adv_acc"}["SCHD"] == pytest.approx(80.0)

    # 7. Unexpected exception from market_data connector: recovers via fallback (status='ok') vs unrecoverable (status='error')
    class _CrashingMdConnector:
        connector_type = "market_data"

        async def check_health(self, institution: dict) -> HealthStatus:
            return HealthStatus(institution_id=institution["id"], ok=True, has_credentials=True)

        async def sync(self, institution: dict, r: LedgerRepository, force: bool = False) -> SyncResult:
            del institution, r, force
            raise RuntimeError("Bearer secret_md_tok boom")

    broker_crash_ok = _UnpricedBrokerStub([{"ticker": "SCHD", "quantity": 5.0, "market_price_local": 0.0}])
    orch_crash_ok = SyncOrchestrator(repo, profile, connectors={"robinhood_mcp": broker_crash_ok, "market_data": _CrashingMdConnector()})
    res_cok = await orch_crash_ok.run_sync(institution_ids=["robinhood"], force=True)
    assert res_cok["overall_status"] == "ok"
    md_cok = next(r for r in res_cok["results"] if r["institution_id"] == "market_data_global")
    assert md_cok["status"] == "ok"
    assert md_cok["holdings_updated"] == 1
    assert all("secret_md_tok" not in w for w in md_cok["warnings"])

    broker_crash_err = _UnpricedBrokerStub([{"ticker": "NEVER_SEEN_TICKER", "quantity": 5.0, "market_price_local": 0.0}])
    orch_crash_err = SyncOrchestrator(repo, profile, connectors={"robinhood_mcp": broker_crash_err, "market_data": _CrashingMdConnector()})
    res_cerr = await orch_crash_err.run_sync(institution_ids=["robinhood"], force=True)
    assert res_cerr["overall_status"] == "partial"
    md_cerr = next(r for r in res_cerr["results"] if r["institution_id"] == "market_data_global")
    assert md_cerr["status"] == "error"
    assert "secret_md_tok" not in (md_cerr["error"] or "")

    # 8. Loop 2 regression: explicit market_data_global in targets when skipped_fresh or failed must NOT duplicate results or double-call
    fresh_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo.update_institution_sync_state("market_data_global", status="ok", synced_at=fresh_ts)
    repo.update_institution_sync_state("robinhood", status="ok", synced_at=f"{yesterday_str}T00:00:00Z")
    targeted_calls: list[str] = []
    md_targeted = MarketDataConnector(
        benchmarks=["^GSPC"],
        price_fetcher=lambda s: targeted_calls.append(s) or {"SCHD": 82.0}.get(s),
        benchmark_fetcher=lambda _: [("2026-12-01", 6000.0)],
    )
    broker_fresh_md = _UnpricedBrokerStub([{"ticker": "SCHD", "quantity": 5.0, "market_price_local": 0.0}])
    orch_fresh_md = SyncOrchestrator(repo, profile, connectors={"robinhood_mcp": broker_fresh_md, "market_data": md_targeted})
    res_single_md = await orch_fresh_md.run_sync(institution_ids=["robinhood", "market_data_global"], force=False)
    assert [r["institution_id"] for r in res_single_md["results"]] == ["robinhood", "market_data_global"]
    assert res_single_md["results"][1]["status"] == "ok"
    assert "SCHD" in targeted_calls
    assert "EURUSD=X" not in targeted_calls

    # When market_data_global is in targets and fails in main loop, it must NOT be invoked a second time
    class _CountingCrashMd:
        connector_type = "market_data"

        def __init__(self) -> None:
            self.calls = 0

        async def check_health(self, institution: dict) -> HealthStatus:
            return HealthStatus(institution_id=institution["id"], ok=True, has_credentials=True)

        async def sync(self, institution: dict, r: LedgerRepository, force: bool = False) -> SyncResult:
            del institution, r, force
            self.calls += 1
            raise RuntimeError("boom once")

    counting_crash = _CountingCrashMd()
    orch_once = SyncOrchestrator(repo, profile, connectors={"robinhood_mcp": broker_fresh_md, "market_data": counting_crash})
    res_once = await orch_once.run_sync(institution_ids=["robinhood", "market_data_global"], force=True)
    assert counting_crash.calls == 1
    assert [r["institution_id"] for r in res_once["results"]] == ["robinhood", "market_data_global"]
    assert res_once["results"][1]["status"] == "error"
    assert res_once["results"][1]["holdings_updated"] == 1



