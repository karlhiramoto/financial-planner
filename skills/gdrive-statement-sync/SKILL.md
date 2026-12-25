---
name: gdrive-statement-sync
description: >-
  Incrementally pull and parse financial statements (AppFolio/Propertyware owner
  PDFs & CSVs, mortgage statements & payment-history CSVs, HOA statements &
  account ledgers, brokerage CSV/PDFs, bank/card exports, 1099/1098 tax forms)
  from the user's linked Google Drive folders using strictly read-only
  `gdrive readonly` commands and local deduplicated ingestion. Use when the user
  asks to sync Google Drive statements or clicks Sync Drive Statements in the
  Connections tab.
---

# Linked Google Drive Statement Sync (Read-Only)

Google Drive sync belongs to `country_group = "GLOBAL"` and works safely while traveling with **no VPN switching required**.

## Guardrails

- **Strictly Read-Only:** Use **only** `gdrive readonly` commands (`ls`, `tree`, `search`, `info`, `download`, `export`). Never run `gdrive mutate` (upload, move, rename, share, trash).
- **Zero Duplicate Ingestion:** Always pass Drive `fileId`, `modifiedTime`, and clickable `source_url` (`https://drive.google.com/file/d/<fileId>/view`) into `ingest_documents` so `ingested_documents` deduplicates by `(source_type, external_id, modified_time)` and `file_hash_sha256`.

## Procedure

1. **Discover Linked Folders:**
   Call `get_connections_status(country="GLOBAL")` to retrieve configured `gdrive_folders` (`folder_id`, `label`, `recursive`, `parser_hint`, `last_synced_at`) and the target local import directory path.
   - If no folders are linked yet, when running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension), call `open_financial_dashboard(tab="connections")` and invite the user to paste a Google Drive folder URL/ID directly into the **Linked Google Drive Statement Folders** form in the **Connections** tab (stored privately in the planner's `profile.yaml`, outside git); in chat-only hosts such as the Claude Code plugin, guide the user to add the folder entry under `gdrive_folders` in their local `profile.yaml` outside git.

2. **Incremental Read-Only Listing via `gdrive readonly`:**
   For each enabled folder:
   - If `last_synced_at` is set and `recursive` is false:
     `gdrive readonly search --parent-id <FOLDER_ID> --modified-after <LAST_SYNC_ISO> --json`
   - On initial sync or when `recursive` is true:
     `gdrive readonly tree <FOLDER_ID> --json` (or `gdrive readonly ls <FOLDER_ID> --max 200 --json`).
   - Filter to supported statement file types (`.pdf`, `.csv`, `.ofx`, `.qfx`, `.xlsx`, Google Sheets).

3. **Download Only New / Updated Statements:**
   - Download binary statements into `<imports_dir>/gdrive/<folder_slug>/`:
     `gdrive readonly download <FILE_ID> --out "<LOCAL_PATH>"`
   - Export native Google Sheets if present:
     `gdrive readonly export <FILE_ID> "<LOCAL_PATH>.csv" --format csv`

4. **Ingest, Validate & Resolve `needs_review` Items:**
   - Call `ingest_documents(source="gdrive", manifest=[...], portal_id=..., property_id=..., parser_hint=..., reprocess_needs_review=False)` with metadata for each downloaded file (pass `portal_id`, `property_id`, or `parser_hint` when the folder maps to a known property manager, mortgage servicer, or HOA portal, and set `reprocess_needs_review=True` when retrying previously unmatched `needs_review` files after adding properties, aliases, or `loan_suffix`).
   - Report how many documents were `parsed`, `skipped_duplicate`, or `needs_review`.
   - For any `needs_review` document (unrecognized layout or unmatched multi-property/mortgage/HOA statement), inspect **both** `extracted_summary` (which contains any already-parsed numbers and warnings) and `raw_preview_text`, present the proposed structured fields to the user in chat for confirmation, and upon approval commit them via `record_parsed_statement(document_id=..., record_type=..., payload=...)` (supporting `property_cashflow` — including batch `{"cashflows": [...]}` for multi-property owner PDFs — `mortgage_update`, `property_ledger_entry` — including batch `{"entries": [...]}` for HOA/mortgage payment ledgers — `tax_document_summary`, and `holding_snapshot`).
   - When running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension), finish by calling `open_financial_dashboard(tab="connections")` (or `tab="real_estate"` / the relevant data tab) to refresh the side pane.
