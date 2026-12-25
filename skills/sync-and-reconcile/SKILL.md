---
name: sync-and-reconcile
description: >-
  Run VPN-safe, country-partitioned on-demand syncs for configured financial
  institutions, refresh daily market prices/FX/benchmarks, perform an optional
  one-time read-only Google Sheets bootstrap, or export/inspect/import portable
  database and connection backups (with legacy schema auto-upgrade and Required
  Keys checklists for moving between computers). Use when the user asks to
  refresh balances, sync US or EU accounts, check connection health, import
  historical spreadsheets, or back up, export, import, or migrate their ledger.
---

# Sync & Reconcile Financial Data (Read-Only)

## 1. Check Current Connections & Freshness First

Always call `get_connections_status` before triggering any remote sync:
- Review each institution's `country_group` (`US`, `ES`, `EU`, `GLOBAL`), `last_synced_at`, `is_fresh_24h`, and `consent_expires_at`.
- Never run a full cross-country sync blindly when the user may be traveling on a single-country VPN.

## 2. Country / VPN-Partitioned On-Demand Sync

1. Confirm which country group or specific institution(s) the user wants refreshed (`GLOBAL`, `US`, `ES`, or explicit `institution_ids`).
2. If syncing a country-restricted group (`require_vpn_match: true`), call `sync_sources(country="<GROUP>", force=False)`.
   - If the IP pre-flight check returns `status: "vpn_mismatch"`, **stop** and tell the user which VPN country is required before retrying (do not bypass unless the user explicitly says `skip_vpn_check=True`).
   - Respect the 24-hour freshness cache (`skipped_fresh`) unless the user specifically asks for a forced same-day refresh (`force=True`).
3. Report per-institution sync results, updated FX rate, and any expiring consents (e.g., EU PSD2 180-day renewal warnings).
4. **Automatic Price Unblocking (`market_data_global` + Last-Known Price Fallback):**
   - `sync_sources` automatically unblocks unpriced non-cash/non-option holdings (`market_price_local == 0`) via `market_data_global` (fast targeted quote fetch when fresh `< 24h`, full sync when stale `> 24h`), while `ingest_documents`, `record_parsed_statement`, and `import_sheets_bootstrap` always run the fast targeted quote fetch; all four paths fall back offline to the last known positive price in matching currency when `market_data_global` is disabled, offline, or Yahoo cannot quote the ticker.
   - Because `market_data_global` is strictly public read-only `GLOBAL` data (no VPN required), if you ever observe an unpriced quoteable holding in Live Mode while `market_data_global` is enabled, run `sync_sources(institution_ids=["market_data_global"], force=True)` automatically without pausing to ask the user.

## 3. Optional One-Time Read-Only Google Sheets Bootstrap

Use this **only** when the user wants to migrate existing Net Worth or TMOAP-style Google Spreadsheets into the local SQLite ledger:

1. Never hardcode or commit spreadsheet IDs into the repository.
2. Export spreadsheet tabs strictly via `gsheets readonly` to temporary local files inside `<imports_dir>/bootstrap/` (never `gsheets mutate`; `import_sheets_bootstrap` confines reads strictly to `<imports_dir>/`):
   - `gsheets readonly read <NET_WORTH_ID> "'Totals'!A1:M100" --json` → `totals.json`
   - `gsheets readonly read <TMOAP_ID> "'Your Portfolio Holdings'!A1:T120" --json` → `holdings.json`
   - `gsheets readonly read <TMOAP_ID> "'Setup'!A1:E200" --json` → `setup.json` *(optional; imports sync-safe ticker → investment category overrides into `ticker_categories`)*
   - `gsheets readonly read <TMOAP_ID> "'Re-Balancing'!A1:P45" --json` → `rebalancing.json` *(optional; also works standalone and syncs imported target weights back into `profile.yaml`)*
3. Call `import_sheets_bootstrap(net_worth_json_path=..., tmoap_json_path=..., setup_json_path=..., rebalancing_json_path=..., dedup_tickers=[...])` with any non-empty subset of those files to import historical net worth snapshots, holdings, sync-safe ticker category overrides, and/or target allocation weights into the local SQLite ledger.
4. Verify with `get_net_worth_summary` (and `analyze_rebalancing` when holdings/categories/targets were imported) and confirm zero double-counting across `dedup_group` accounts. Once migrated, remind the user that the spreadsheets are no longer required for day-to-day planning.

## 4. Portable Backups, Migration to Another Computer & Key Setup

1. **Exporting via Chat (Strictly Secret-Free):**
   - Call `export_database_backup(scope="full" | "connections_config", label=...)` to write a checksummed `.zip` archive into the `backups/` folder of the planner's private data directory.
   - Never ask for a passphrase or API keys in chat. If the user wants an optional passphrase-encrypted keyring bundle (`credentials.enc`), direct them to the **Connections → Database Backup, Export & Import** panel in the Financial Planner dashboard UI (which bypasses chat).
2. **Inspecting & Importing on Another Computer:**
   - Call `inspect_database_backup()` (no args) to list available `.zip` / raw `.db` backups in the data directory's `backups/` and `imports/` folders, or `inspect_database_backup(backup_path=...)` to preview schema upgrades (`v0`..`v5` → `v6`), warnings, and the live **Required Keys Setup Checklist** compared against the target computer's OS Keyring.
   - Call `import_database_backup(backup_path=..., import_mode="full" | "connections_only", confirm_replace=True)` only after reviewing the preview with the user (`hooks/readonly_guard.py` enforces `force_ask` host confirmation). Full imports automatically save a `pre-import-*.zip` safety snapshot before replacing `ledger.db` and `profile.yaml`.
   - After import, report every missing key (`secret_id:field`) and interactive OAuth/SCA/Plaid Link step from `credential_setup_checklist`, and direct the user to the **Connections** tab to enter keys or unlock any `credentials.enc` bundle securely.

## 5. Checking & Installing Plugin Updates

1. Call `check_plugin_updates(force=True)` when the user asks whether a newer Financial Planner release is available (respects the 24h ETag cache when `force=False`).
2. Only call `update_plugin(confirm=True)` after explicit user confirmation (`hooks/readonly_guard.py` enforces `force_ask`). The updater verifies SHA-256 checksums and CSP integrity on GitHub Release bundles (or fast-forwards a clean `main` git checkout and refreshes the dashboard UI) without ever touching `ledger.db`, `profile.yaml`, or OS Keyring.
3. If `restart_required` is `true`, follow the returned restart guidance (Antigravity: restart `financial-planner_planner` in MCP Servers settings; Claude Code: restart or reconnect with `/mcp`; Claude Desktop: quit and reopen the app) to activate the new server code.
