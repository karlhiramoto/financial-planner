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
