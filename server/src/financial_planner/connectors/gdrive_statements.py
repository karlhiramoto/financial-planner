"""Linked Google Drive & Local Statement Ingestion Pipeline (strictly read-only).

Supports:
1. Primary Antigravity Mode: `gdrive readonly` CLI downloads files into
   `${PLUGIN_DATA}/imports/gdrive/` and invokes `ingest_documents(...)` with
   Drive metadata (`file_id`, `modified_time`, `source_url`).
2. Optional Standalone Mode: Direct Google Drive API v3 (`drive.readonly` scope)
   using an OAuth token stored in OS Keyring.
3. Strict path confinement to `${PLUGIN_DATA}/imports/`, atomic per-document
   SQLite transactions, deduplication by `(source_type, external_id, modified_time)`
   and `file_hash_sha256`, plus a `needs_review` queue for unrecognized PDFs.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx

from ..db.repository import LedgerRepository, parse_iso_utc, utc_now_iso
from ..profile import GDriveFolderConfig
from ..secrets import SecretStore
from .market_data import normalize_ticker_for_yahoo

MAX_PREVIEW_CHARS = 3000
GDRIVE_FILES_API = "https://www.googleapis.com/drive/v3/files"
TEXT_PREVIEW_EXTENSIONS = {".txt", ".csv", ".tsv", ".json", ".xml", ".ofx", ".qfx", ".md"}
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)?$")


def resolve_confined_path(raw_path: str | Path, allowed_root: Path) -> Path:
    """Resolve `raw_path` and reject any path (or symlink) escaping `allowed_root`."""
    root = allowed_root.resolve()
    candidate = Path(raw_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(
            f"Access denied: path '{raw_path}' must reside inside the configured imports directory '{root}'."
        ) from exc
    return candidate


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_pdf_preview(path: Path, max_chars: int = MAX_PREVIEW_CHARS) -> str:
    """Extract text preview from a PDF safely via pdfplumber."""
    try:
        import pdfplumber  # noqa: PLC0415

        chunks: list[str] = []
        total = 0
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages[:5]:
                txt = page.extract_text() or ""
                if txt:
                    chunks.append(txt)
                    total += len(txt)
                    if total >= max_chars:
                        break
        return "\n\n".join(chunks)[:max_chars]
    except Exception as exc:  # noqa: BLE001
        return f"[PDF text extraction unavailable: {exc}]"


def _parse_float(raw: str | None) -> float:
    if raw is None:
        return 0.0
    cleaned = str(raw).strip().replace(",", "").replace("$", "").replace("€", "").replace("%", "")
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _ensure_import_account(
    repo: LedgerRepository,
    account_id: str,
    *,
    account_type: str,
    tax_bucket: str,
    conn: sqlite3.Connection,
) -> None:
    existing = {a["id"] for a in repo.list_accounts(active_only=False, conn=conn)}
    if account_id in existing:
        return
    repo.upsert_institution(
        {
            "id": "statement_imports",
            "name": "Statement Imports (Drive / Local)",
            "connector_type": "gdrive_folder",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
        },
        conn=conn,
    )
    repo.upsert_account(
        {
            "id": account_id,
            "institution_id": "statement_imports",
            "name": account_id.replace("_", " ").title(),
            "account_type": account_type,
            "tax_bucket": tax_bucket,
            "currency": "USD",
        },
        conn=conn,
    )


def _try_parse_generic_csv(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    default_account_id: str | None,
    fx_usd_per_eur: float,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse standard holding or transaction CSV exports inside an atomic transaction."""
    raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(raw_text))
    if not reader.fieldnames:
        return None
    headers = {h.strip().lower(): h for h in reader.fieldnames if h}

    # Case 1: Holdings CSV (ticker/symbol + quantity/shares)
    ticker_col = headers.get("ticker") or headers.get("symbol") or headers.get("stock / etf ticker symbol")
    qty_col = headers.get("quantity") or headers.get("shares") or headers.get("quantity of units")
    if ticker_col and qty_col:
        price_col = headers.get("price") or headers.get("market_price") or headers.get("market price")
        val_col = headers.get("market_value") or headers.get("market value") or headers.get("value")
        cat_col = headers.get("category") or headers.get("asset_category") or headers.get("investment category")
        ccy_col = headers.get("currency")
        acct_col = headers.get("account") or headers.get("account_id")
        cost_total_col = headers.get("cost_basis") or headers.get("total_cost_basis")
        cost_unit_col = headers.get("cost base") or headers.get("avg_cost") or headers.get("unit_cost")

        as_of = utc_now_iso()[:10]
        count = 0
        for row in reader:
            raw_ticker = (row.get(ticker_col) or "").strip()
            qty = _parse_float(row.get(qty_col))
            if not raw_ticker or abs(qty) < 1e-9:
                continue
            acc_id = (row.get(acct_col) or "").strip() if acct_col else ""
            acc_id = acc_id or default_account_id or "imported_holdings"
            _ensure_import_account(repo, acc_id, account_type="taxable", tax_bucket="taxable", conn=conn)

            ccy = ((row.get(ccy_col) or "USD").strip().upper()) if ccy_col else "USD"
            price = _parse_float(row.get(price_col)) if price_col else 0.0
            mv_local = _parse_float(row.get(val_col)) if val_col else qty * price
            if price == 0.0 and qty != 0:
                price = mv_local / qty

            if cost_total_col:
                cost_basis_local = _parse_float(row.get(cost_total_col))
            elif cost_unit_col:
                cost_basis_local = _parse_float(row.get(cost_unit_col)) * qty
            else:
                cost_basis_local = 0.0

            mv_usd, _ = repo.convert_to_usd(mv_local, ccy)
            mv_eur = mv_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else mv_usd

            repo.upsert_holding(
                {
                    "account_id": acc_id,
                    "as_of_date": as_of,
                    "ticker": raw_ticker,
                    "normalized_ticker": normalize_ticker_for_yahoo(raw_ticker),
                    "asset_category": ((row.get(cat_col) or "").strip() if cat_col else "") or "Uncategorized",
                    "currency": ccy,
                    "quantity": qty,
                    "cost_basis_local": round(cost_basis_local, 2),
                    "market_price_local": round(price, 6),
                    "market_value_local": round(mv_local, 2),
                    "market_value_usd": round(mv_usd, 2),
                    "market_value_eur": round(mv_eur, 2),
                    "source": "csv_statement",
                    "source_document_id": document_id,
                },
                conn=conn,
            )
            count += 1
        if count > 0:
            return "broker_csv_ofx", {"record_type": "holdings", "holdings_ingested": count}

    # Case 2: Transactions CSV (date + amount)
    date_col = headers.get("date") or headers.get("booking_date") or headers.get("transaction date")
    amt_col = headers.get("amount") or headers.get("amount_local")
    if date_col and amt_col:
        desc_col = headers.get("description") or headers.get("memo") or headers.get("merchant")
        merch_col = headers.get("merchant") or desc_col
        ccy_col = headers.get("currency")
        cat_col = headers.get("category")
        acc_id = default_account_id or "imported_bank"
        _ensure_import_account(repo, acc_id, account_type="checking", tax_bucket="cash", conn=conn)

        # Deterministic per-day occurrence counter prevents duplicates across overlapping monthly statements!
        day_seen: dict[tuple[str, str, str], int] = {}
        count = 0
        for row in reader:
            dt = (row.get(date_col) or "").strip()
            if not dt:
                continue
            amt = _parse_float(row.get(amt_col))
            ccy = ((row.get(ccy_col) or "USD").strip().upper()) if ccy_col else "USD"
            amt_usd, _ = repo.convert_to_usd(amt, ccy)
            amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd
            merchant = (row.get(merch_col) or "").strip() if merch_col else ""
            desc = (row.get(desc_col) or "").strip() if desc_col else merchant
            sig = (dt[:10], f"{amt:.2f}", desc.lower())
            occ = day_seen.get(sig, 0) + 1
            day_seen[sig] = occ
            ext_id = hashlib.sha256(f"{acc_id}:{sig[0]}:{sig[1]}:{sig[2]}:{occ}".encode("utf-8")).hexdigest()[:24]
            repo.upsert_transaction(
                {
                    "account_id": acc_id,
                    "external_tx_id": ext_id,
                    "booking_date": dt[:10],
                    "amount_local": amt,
                    "currency": ccy,
                    "amount_usd": round(amt_usd, 2),
                    "amount_eur": round(amt_eur, 2),
                    "merchant": merchant,
                    "description": desc,
                    "category": ((row.get(cat_col) or "").strip() if cat_col else "") or "Uncategorized",
                    "tx_type": "income" if amt > 0 else "spend",
                    "source": "csv_statement",
                    "source_document_id": document_id,
                },
                conn=conn,
            )
            count += 1
        if count > 0:
            return "bank_csv_ofx", {"record_type": "transactions", "transactions_ingested": count}

    return None


def ingest_document_manifest(
    repo: LedgerRepository,
    *,
    source: str,
    manifest: list[dict[str, Any]],
    allowed_root: Path | None = None,
) -> dict[str, Any]:
    """Deduplicate, parse, and record local or Google-Drive-downloaded statements atomically."""
    fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
    parsed_count = 0
    skipped_count = 0
    needs_review_items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_hashes_in_batch: set[str] = set()

    for item in manifest:
        raw_local = str(item.get("local_path") or "")
        filename = str(item.get("filename") or item.get("name") or Path(raw_local).name)
        try:
            local_path = (
                resolve_confined_path(raw_local, allowed_root)
                if allowed_root is not None
                else Path(raw_local).resolve()
            )
        except ValueError as exc:
            errors.append({"filename": filename, "error": str(exc)})
            continue

        if not local_path.exists() or not local_path.is_file():
            errors.append({"filename": filename, "error": f"File not found: {filename}"})
            continue

        file_hash = sha256_file(local_path)
        if file_hash in seen_hashes_in_batch:
            skipped_count += 1
            continue
        seen_hashes_in_batch.add(file_hash)

        external_id = item.get("file_id") or item.get("external_id")
        modified_time = item.get("modified_time") or item.get("modifiedTime")
        source_url = item.get("source_url")
        if not source_url and source == "gdrive" and external_id:
            source_url = f"https://drive.google.com/file/d/{external_id}/view"

        existing = repo.find_existing_document(
            source_type=source,
            external_id=external_id,
            modified_time=modified_time,
            file_hash_sha256=file_hash,
        )
        if existing and existing["status"] == "parsed":
            skipped_count += 1
            continue
        if existing and existing["status"] == "needs_review":
            needs_review_items.append(
                {
                    "document_id": existing["id"],
                    "filename": existing["filename"],
                    "source_url": existing.get("source_url"),
                    "raw_preview_text": existing.get("raw_preview_text"),
                }
            )
            continue

        mime_type = str(item.get("mime_type") or item.get("mimeType") or "").lower()
        suffix = local_path.suffix.lower()

        try:
            with repo.connect() as conn:
                if existing:
                    doc_id = int(existing["id"])
                    repo.update_ingested_document_status(doc_id, status="needs_review", conn=conn)
                else:
                    doc_id = repo.record_ingested_document(
                        {
                            "source_type": source,
                            "external_id": external_id,
                            "source_url": source_url,
                            "folder_id": item.get("folder_id"),
                            "filename": filename,
                            "mime_type": mime_type or suffix,
                            "file_hash_sha256": file_hash,
                            "modified_time": modified_time,
                            "parser_used": None,
                            "status": "needs_review",
                            "raw_preview_text": None,
                        },
                        conn=conn,
                    )

                parsed_result: tuple[str, dict[str, Any]] | None = None
                if suffix == ".csv" or "csv" in mime_type:
                    parsed_result = _try_parse_generic_csv(
                        local_path,
                        repo,
                        document_id=doc_id,
                        default_account_id=item.get("account_id") or item.get("institution_id"),
                        fx_usd_per_eur=fx_rate,
                        conn=conn,
                    )

                if parsed_result is not None:
                    parser_name, summary = parsed_result
                    repo.update_ingested_document_status(
                        doc_id,
                        status="parsed",
                        parser_used=parser_name,
                        extracted_summary=summary,
                        conn=conn,
                    )
                    parsed_count += 1
                else:
                    if suffix == ".pdf" or "pdf" in mime_type:
                        preview = extract_pdf_preview(local_path)
                    elif suffix in TEXT_PREVIEW_EXTENSIONS:
                        preview = local_path.read_text(encoding="utf-8", errors="replace")[:MAX_PREVIEW_CHARS]
                    else:
                        preview = f"[Binary file ({suffix or mime_type}); manual or dedicated parser required]"

                    repo.update_ingested_document_status(
                        doc_id,
                        status="needs_review",
                        raw_preview_text=preview,
                        conn=conn,
                    )
                    needs_review_items.append(
                        {
                            "document_id": doc_id,
                            "filename": filename,
                            "source_url": source_url,
                            "parser_hint": item.get("parser_hint", "auto"),
                            "raw_preview_text": preview,
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            errors.append({"filename": filename, "error": f"{type(exc).__name__}: {exc}"})

    return {
        "source": source,
        "parsed": parsed_count,
        "skipped_duplicate": skipped_count,
        "needs_review_count": len(needs_review_items),
        "needs_review": needs_review_items,
        "errors": errors,
    }


def commit_reviewed_statement(
    repo: LedgerRepository,
    *,
    document_id: int,
    record_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Commit human-verified structured fields from a `needs_review` document."""
    doc = repo.get_ingested_document(document_id)
    if not doc:
        raise ValueError(f"Document ID {document_id} not found")

    if record_type == "property_cashflow":
        repo.upsert_property_cashflow(
            {
                **payload,
                "source": payload.get("source") or f"{doc['source_type']}_verified",
                "source_document_id": document_id,
            }
        )
    elif record_type == "mortgage_update":
        repo.upsert_mortgage(
            {
                **payload,
                "source_document_id": document_id,
            }
        )
    elif record_type == "holding_snapshot":
        fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
        ccy = str(payload.get("currency", "USD")).upper()
        mv_local = float(
            payload.get("market_value_local")
            or (float(payload["quantity"]) * float(payload["market_price_local"]))
        )
        mv_usd, _ = repo.convert_to_usd(mv_local, ccy)
        repo.upsert_holding(
            {
                **payload,
                "normalized_ticker": normalize_ticker_for_yahoo(str(payload["ticker"])),
                "market_value_local": round(mv_local, 2),
                "market_value_usd": round(mv_usd, 2),
                "market_value_eur": round(mv_usd / fx_rate if fx_rate > 0 else mv_usd, 2),
                "source": payload.get("source") or f"{doc['source_type']}_verified",
                "source_document_id": document_id,
            }
        )
    elif record_type == "tax_document_summary":
        pass
    else:
        raise ValueError(
            f"Unsupported record_type '{record_type}'. Expected one of: "
            "property_cashflow, mortgage_update, holding_snapshot, tax_document_summary."
        )

    repo.update_ingested_document_status(
        document_id,
        status="parsed",
        parser_used=f"verified_{record_type}",
        extracted_summary={"record_type": record_type, "payload": payload},
    )
    return {
        "document_id": document_id,
        "status": "parsed",
        "record_type": record_type,
        "source_url": doc.get("source_url"),
    }


async def list_gdrive_folder_standalone(
    folder: GDriveFolderConfig,
    secret_store: SecretStore,
) -> list[dict[str, Any]]:
    """Optional standalone Google Drive API v3 read-only file lister with pagination."""
    raw_token = secret_store.get_secret("gdrive_oauth", "token_json")
    if not raw_token:
        raise RuntimeError(
            "Standalone gdrive_oauth token not configured. Use Antigravity's built-in "
            "`gdrive readonly` skill workflow from chat or the Connections tab."
        )
    token_data = json.loads(raw_token)
    access_token = token_data.get("access_token")
    if not access_token:
        raise RuntimeError("Stored gdrive_oauth token_json is missing access_token")

    query = f"'{folder.folder_id}' in parents and trashed = false"
    if folder.last_synced_at:
        if not ISO_DATE_RE.match(folder.last_synced_at) or parse_iso_utc(folder.last_synced_at) is None:
            raise ValueError(f"Invalid last_synced_at timestamp: {folder.last_synced_at}")
        query += f" and modifiedTime > '{folder.last_synced_at}'"

    files: list[dict[str, Any]] = []
    page_token: str | None = None
    async with httpx.AsyncClient(timeout=15.0) as client:
        while True:
            params: dict[str, Any] = {
                "q": query,
                "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,md5Checksum,webViewLink)",
                "pageSize": 100,
            }
            if page_token:
                params["pageToken"] = page_token
            resp = await client.get(
                GDRIVE_FILES_API,
                headers={"Authorization": f"Bearer {access_token}"},
                params=params,
            )
            resp.raise_for_status()
            body = resp.json()
            files.extend(body.get("files") or [])
            page_token = body.get("nextPageToken")
            if not page_token:
                break
    return files
