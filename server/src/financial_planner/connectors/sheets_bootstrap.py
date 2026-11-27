"""Optional strictly read-only one-time Google Sheets bootstrap importer.

Reads exported JSON arrays produced by `gsheets readonly read ... --json`
(strictly confined inside `${PLUGIN_DATA}/imports/`) and seeds historical Net
Worth snapshots, holdings, and allocation targets into local SQLite. Contains
zero hardcoded user spreadsheet IDs or account names.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from ..db.repository import LedgerRepository, utc_now_iso
from .gdrive_statements import resolve_confined_path
from .market_data import normalize_ticker_for_yahoo


def _clean_number(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "").replace("$", "").replace("€", "").replace("%", "")
    if s in {"--", "-", "N/A", "#N/A", "#DIV/0!"}:
        return 0.0
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return float(s)
    except ValueError:
        return 0.0


def _normalize_date(raw: str) -> str | None:
    s = raw.strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:10], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _load_rows(json_path: Path, allowed_root: Path | None = None) -> tuple[Path, list[list[Any]]]:
    resolved = resolve_confined_path(json_path, allowed_root) if allowed_root is not None else json_path.resolve()
    data = json.loads(resolved.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "values" in data:
        return resolved, list(data["values"])
    if isinstance(data, list):
        return resolved, data
    raise ValueError(f"Unsupported JSON sheet export format in {resolved.name}")


def import_net_worth_totals_json(
    repo: LedgerRepository,
    totals_json_path: Path,
    *,
    spreadsheet_id: str | None = None,
    allowed_root: Path | None = None,
) -> dict[str, int]:
    """Import historical Net Worth `Totals` tab rows into `net_worth_snapshots`."""
    resolved, rows = _load_rows(totals_json_path, allowed_root=allowed_root)
    if not rows:
        return {"snapshots_imported": 0}

    header_idx = -1
    col_map: dict[str, int] = {}
    for idx, row in enumerate(rows[:10]):
        lowered = [str(c).strip().lower() for c in row]
        if "date" in lowered and any("total usd" in c for c in lowered):
            header_idx = idx
            col_map = {c: i for i, c in enumerate(lowered) if c}
            break
    if header_idx < 0:
        raise ValueError("Could not locate header row with 'Date' and 'Total USD' columns")

    date_i = col_map["date"]
    usd_i = col_map.get("total usd")
    eur_i = col_map.get("total eur")
    fx_i = col_map.get("usd/eur")
    brokers_i = col_map.get("stock brokers")
    cash_i = col_map.get("cash")

    file_hash = hashlib.sha256(resolved.read_bytes()).hexdigest()
    existing_doc = repo.find_existing_document(
        source_type="sheets_bootstrap",
        external_id=spreadsheet_id,
        modified_time=None,
        file_hash_sha256=file_hash,
    )
    if not existing_doc:
        repo.record_ingested_document(
            {
                "source_type": "sheets_bootstrap",
                "external_id": spreadsheet_id,
                "filename": resolved.name,
                "mime_type": "application/json",
                "file_hash_sha256": file_hash,
                "parser_used": "sheets_net_worth_totals",
                "status": "parsed",
            }
        )

    imported = 0
    for row in rows[header_idx + 1 :]:
        if len(row) <= date_i:
            continue
        dt = _normalize_date(str(row[date_i]))
        if not dt:
            continue
        total_usd = _clean_number(row[usd_i]) if usd_i is not None and len(row) > usd_i else 0.0
        if total_usd == 0.0:
            continue
        fx = _clean_number(row[fx_i]) if fx_i is not None and len(row) > fx_i else 1.10
        if fx <= 0:
            fx = 1.10
        raw_eur = row[eur_i] if eur_i is not None and len(row) > eur_i else None
        total_eur = _clean_number(raw_eur) if (raw_eur is not None and str(raw_eur).strip() != "") else 0.0
        if total_eur == 0.0:
            total_eur = round(total_usd / fx, 2)
        brokers_usd = _clean_number(row[brokers_i]) if brokers_i is not None and len(row) > brokers_i else 0.0
        cash_usd = _clean_number(row[cash_i]) if cash_i is not None and len(row) > cash_i else 0.0
        re_net = max(0.0, round(total_usd - brokers_usd - cash_usd, 2))

        repo.upsert_fx_rate(dt, "EUR", "USD", fx, "sheets_bootstrap")
        repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt,
                "fx_usd_per_eur": fx,
                "brokers_usd": round(brokers_usd, 2),
                "cash_usd": round(cash_usd, 2),
                "primary_residence_net_usd": 0.0,
                "rental_real_estate_net_usd": re_net,
                "total_debt_usd": 0.0,
                "total_usd": round(total_usd, 2),
                "total_eur": round(total_eur, 2),
                "source": "sheets_bootstrap",
            }
        )
        imported += 1
    return {"snapshots_imported": imported}


def import_tmoap_holdings_json(
    repo: LedgerRepository,
    holdings_json_path: Path,
    *,
    rebalancing_json_path: Path | None = None,
    default_account_id: str = "bootstrap_portfolio",
    dedup_tickers: set[str] | None = None,
    allowed_root: Path | None = None,
) -> dict[str, int]:
    """Import holdings & optional target allocation weights from TMOAP-style sheet JSON exports."""
    _, rows = _load_rows(holdings_json_path, allowed_root=allowed_root)
    header_idx = -1
    col_map: dict[str, int] = {}
    for idx, row in enumerate(rows[:15]):
        lowered = [str(c).strip().lower() for c in row]
        if any("ticker" in c for c in lowered) and any("quantity" in c for c in lowered):
            header_idx = idx
            col_map = {c: i for i, c in enumerate(lowered) if c}
            break
    if header_idx < 0:
        raise ValueError("Could not find holdings header row containing 'Ticker' and 'Quantity'")

    ticker_i = next(i for k, i in col_map.items() if "ticker" in k)
    ccy_i = col_map.get("currency")
    cat_i = next((i for k, i in col_map.items() if "category" in k), None)
    qty_i = next(i for k, i in col_map.items() if "quantity" in k)
    cost_i = col_map.get("cost base")
    gf_price_i = next((i for k, i in col_map.items() if "google finance" in k), None)
    man_price_i = next((i for k, i in col_map.items() if "manual" in k), None)

    repo.upsert_institution(
        {
            "id": "sheets_bootstrap",
            "name": "Spreadsheet Bootstrap (Read-Only Migration)",
            "connector_type": "sheets_bootstrap",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "last_synced_at": utc_now_iso(),
            "last_sync_status": "ok",
        }
    )
    repo.upsert_account(
        {
            "id": default_account_id,
            "institution_id": "sheets_bootstrap",
            "name": "Bootstrapped Investment Portfolio",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
        }
    )

    fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
    as_of = utc_now_iso()[:10]
    skip_set = {t.upper() for t in (dedup_tickers or set())}
    holdings_imported = 0

    for row in rows[header_idx + 1 :]:
        if len(row) <= max(ticker_i, qty_i):
            continue
        raw_ticker = str(row[ticker_i]).strip()
        qty = _clean_number(row[qty_i])
        if not raw_ticker or abs(qty) < 1e-6 or raw_ticker.upper() in skip_set:
            continue
        ccy = str(row[ccy_i]).strip().upper() if ccy_i is not None and len(row) > ccy_i and row[ccy_i] else "USD"
        cat = str(row[cat_i]).strip() if cat_i is not None and len(row) > cat_i and row[cat_i] else "Uncategorized"
        cost_unit = _clean_number(row[cost_i]) if cost_i is not None and len(row) > cost_i else 0.0
        gf_px = _clean_number(row[gf_price_i]) if gf_price_i is not None and len(row) > gf_price_i else 0.0
        man_px = _clean_number(row[man_price_i]) if man_price_i is not None and len(row) > man_price_i else 0.0
        px = gf_px if gf_px > 0 else man_px
        mv_local = qty * px
        mv_usd, _ = repo.convert_to_usd(mv_local, ccy)
        mv_eur = mv_usd / fx_rate if fx_rate > 0 else mv_usd

        repo.upsert_holding(
            {
                "account_id": default_account_id,
                "as_of_date": as_of,
                "ticker": raw_ticker,
                "normalized_ticker": normalize_ticker_for_yahoo(raw_ticker),
                "asset_category": cat,
                "currency": ccy,
                "quantity": qty,
                "cost_basis_local": round(qty * cost_unit, 2),
                "market_price_local": round(px, 6),
                "market_value_local": round(mv_local, 2),
                "market_value_usd": round(mv_usd, 2),
                "market_value_eur": round(mv_eur, 2),
                "source": "sheets_bootstrap",
            }
        )
        holdings_imported += 1

    targets_imported = 0
    if rebalancing_json_path:
        _, r_rows = _load_rows(rebalancing_json_path, allowed_root=allowed_root)
        raw_targets: list[tuple[str, float]] = []
        r_header = -1
        cat_col = -1
        tgt_col = -1
        for idx, row in enumerate(r_rows[:15]):
            lowered = [str(c).strip().lower() for c in row]
            if any("investment category" in c for c in lowered) and any("target asset allocation" in c for c in lowered):
                r_header = idx
                cat_col = next(i for i, c in enumerate(lowered) if "investment category" in c)
                tgt_col = next(i for i, c in enumerate(lowered) if "target asset allocation" in c)
                break
        if r_header >= 0:
            for row in r_rows[r_header + 1 :]:
                if len(row) <= max(cat_col, tgt_col):
                    continue
                cat_name = str(row[cat_col]).strip()
                if not cat_name or cat_name.lower() == "total":
                    continue
                pct = _clean_number(row[tgt_col])
                if pct > 0:
                    raw_targets.append((cat_name, pct))
            if raw_targets:
                # Auto-scale decimal weights (e.g., 0.30 + 0.70 == 1.0) to 0..100 percentages
                total_w = sum(v for _, v in raw_targets)
                scale = 100.0 if 0.9 <= total_w <= 1.1 else 1.0
                targets = [
                    {
                        "category": name,
                        "target_pct": round(val * scale, 4),
                        "drift_band_abs_pct": 2.0,
                        "drift_band_rel_pct": 20.0,
                    }
                    for name, val in raw_targets
                ]
                repo.replace_allocation_targets(targets)
                targets_imported = len(targets)

    return {"holdings_imported": holdings_imported, "targets_imported": targets_imported}
