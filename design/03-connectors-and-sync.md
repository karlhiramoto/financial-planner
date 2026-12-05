# 03 — Connectors, VPN-Safe Sync & Statement Parser Specification

## 1. Strictly Read-Only Connector Protocol (`connectors/base.py`)

Every data source implements a common async read-only interface:
```python
class SyncResult(BaseModel):
    institution_id: str
    status: Literal["ok", "skipped_fresh", "needs_consent", "vpn_mismatch", "error"]
    accounts_updated: int = 0
    holdings_updated: int = 0
    transactions_added: int = 0
    documents_ingested: int = 0
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None
    synced_at: str

class BaseConnector(Protocol):
    connector_type: str
    async def check_health(self, institution: InstitutionConfig) -> HealthStatus: ...
    async def sync(self, institution: InstitutionConfig, repo: LedgerRepository, force: bool = False) -> SyncResult: ...
```

## 2. Country / VPN Partitioning & Daily Freshness State Machine

Executed by `SyncOrchestrator.run_sync(country=None, institution_ids=None, force=False)`:

1. **Resolve Target Institutions:** Filter enabled institutions matching `country_group == country` OR `id in institution_ids`.
2. **24-Hour Freshness Guard:** For each target, if `not force` and `last_synced_at` is within `sync_cadence_hours` (default `24h`), record `status="skipped_fresh"` without making any network request.
3. **Optional IP Geolocation Pre-Flight Check:**
   - Applies only to targets with `require_vpn_match == 1` and non-empty `expected_ip_countries` (never blocks `GLOBAL` sources like Google Drive or public market data).
   - Queries a lightweight, zero-auth IP country endpoint (e.g., `https://api.country.is` with 3s timeout; injectable for tests).
   - If detected ISO-2 country is NOT in `expected_ip_countries`, returns `status="vpn_mismatch"` with actionable guidance (e.g., *"Detected IP country ES; connect US VPN before syncing US institutions, or pass skip_vpn_check=True"*).
4. **Sequential Per-Institution Pull & Local Persistence:** Persists normalized records into SQLite inside per-institution transactions, records a `sync_runs` audit row, and recomputes the daily `net_worth_snapshots` row.

## 3. Broker Connectors (Strictly Read-Only)

### 3.1 On-Demand Read-Only MCP Client (`connectors/mcp_readonly_client.py`)
Used to sync official remote broker MCP servers **only when triggered** (never at Antigravity startup):
- Transport: MCP Streamable HTTP (`mcp.client.streamable_http`) + OAuth 2.1 PKCE tokens persisted in OS Keyring.
- **Double Read-Only Gate:**
  1. Discovers remote tools (and optional `inputSchema` parameter definitions via `list_tool_definitions` when supported) via `list_tools()`.
  2. Intersects discovered tools against a per-broker **explicit read-only allowlist** AND rejects any tool matching the write/order regex from `design/01-security-and-readonly.md`.
  3. Calls only account/balance/position/lot/transaction read tools, normalizes outputs into `accounts`, `holdings`, `tax_lots`, and `transactions`, and closes the session immediately.

### 3.2 Interactive Brokers (`connectors/ibkr.py`)
- **Mode A — `ibkr_flex` (Primary, Zero Order Endpoints):**
  - Uses IBKR Flex Web Service (`SendRequest` + `GetStatement` polling with Flex Token from OS Keyring + configured `query_id`).
  - Parses XML `<AccountInformation>`, `<CashReport>`, `<OpenPositions>` (`SUMMARY` + `LOT`), `<Trades>`, and `<CashTransactions>` into accounts, holdings, tax lots, and cash/dividend/deposit/withdrawal transactions.
- **Mode B — `ibkr_mcp` (Official Remote MCP):**
  - Endpoint: `https://api.ibkr.com/v1/api/mcp-public` via `mcp_readonly_client.py`.
  - Allowlisted read-only portfolio/account/market-data tools only; never opts into IBKR Autonomous Trading.
- **Account-Type Detection & Asset Classification (`acctAlias` + `connectors/asset_classification.py`):**
  - `_map_ibkr_account_type(raw_type, acct_alias=None)` inspects both `accountType`/`ibEntity` and `acctAlias` (or `raw_name`/alias in `IbkrMcpConnector`) with false-positive-safe token matching (supporting both spaced and compact forms like `Roth IRA`, `Traditional IRA`/`TRADITIONALIRA`/`Rollover IRA`/`ROLLOVERIRA`/`SEPIRA`/`SIMPLEIRA`/`IRARollover`, and `401K`/`401(K)`/`Solo401k` while rejecting substring false positives such as `"Miranda Trust"` or `"Broth Holding"`) to map to `("roth_ira", "tax_free")`, `("traditional_ira", "tax_deferred")`, and `("401k", "tax_deferred")`.
  - `_map_ibkr_asset_category(raw_cat, currency, *, ticker=None, description=None, existing_category=None)` (also used by `connectors/robinhood.py` with `ticker`, `description`, and `existing_category`) delegates to the shared deterministic `connectors/asset_classification.py` (`infer_asset_category(...)`) module:
    1. Preserves explicit non-generic categories while rejecting placeholder values (`Uncategorized`, `Equity`, `ETF`, `STK`, `Stock`, `FUND`).
    2. Maps common index, growth, fixed-income, international, European, and REIT tickers to default allocation categories (`S&P 500`, `Growth`, `US Fixed Income`, `International Equity`, `European Equity`, `REIT`, `Cash`, `Single Stock`).
    3. Falls back to `description` keyword matching (gating broad fund keywords like `INTERNATIONAL`/`INTL`/`DEVELOPED`/`GROWTH`/`NASDAQ` on fund/ETF/index/trust context when `raw_asset_class == "STK"` so corporate names like `IBM` or `NASDAQ INC` remain `Single Stock`), then `raw_asset_class` (`BOND`/`BILL`/`FIXED_INCOME` → `US Fixed Income`, `CASH` → `Cash`), then `European Equity` for EUR securities or `Single Stock` for individual non-broad-fund equities. *(PR #19's conservative Schwab CSV `_map_schwab_csv_asset_category` mapping remains independent and intact.)*

### 3.3 Robinhood (`connectors/robinhood.py`)
- **Mode — `robinhood_mcp` (Official Remote MCP):**
  - Endpoint: `https://agent.robinhood.com/mcp/trading` (host-pinned to `agent.robinhood.com`, localhost allowed only with `FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE=1`) via `mcp_readonly_client.py`.
  - **Built-In OAuth 2.1 PKCE (`S256`) + Dynamic Client Registration (RFC 7591):**
    - Discovers metadata via RFC 9728 (`/.well-known/oauth-protected-resource/mcp/trading`) and RFC 8414 (`/.well-known/oauth-authorization-server/mcp/trading`), pinning discovered `authorization_endpoint` (`https://robinhood.com/oauth`), `registration_endpoint` (`https://agent.robinhood.com/oauth/trading/register`), and `token_endpoint` (`https://api.robinhood.com/oauth2/token/`) strictly to official Robinhood hosts (`agent.robinhood.com`, `robinhood.com`, `api.robinhood.com`).
    - Registers a public PKCE client (`token_endpoint_auth_method="none"`) against a validated loopback redirect URI (`http://localhost:8766/callback` by default, reusing `<inst_id>:client_id` when the redirect URI matches) via `start_robinhood_oauth_auth`, and exchanges the full callback URL via `exchange_robinhood_oauth_code` with constant-time CSRF `state` verification, RFC 9207 `iss` verification, and two-phase in-flight leasing (`app_robinhood_start_auth` / `app_robinhood_complete_auth`).
    - Persists `oauth_token_json` and `client_id` directly in OS Keyring, proactively refreshes expired access tokens via `refresh_robinhood_oauth_token` (plus single retry on HTTP 401, including `ExceptionGroup`-wrapped 401s), and returns `status="needs_consent"` if refresh tokens are absent or revoked (400/401/403).
  - **Read-Only Tool Allowlist & Normalization:**
    - Official read-only allowlist covers brokerage accounts & uninvested cash (`get_accounts`, `get_portfolio`, `get_realized_pnl`, `get_pnl_trade_history`), equities & tax lots (`get_equity_positions`, `get_equity_tax_lots`, `get_equity_orders`), crypto & tax lots (`get_crypto_positions`, `get_crypto_tax_lots`, `get_crypto_orders`), options (`get_option_positions`, `get_option_orders`), optional Robinhood Banking & Credit Card (`get_bank_accounts`, `get_banking_transactions`, `get_credit_card_account` using owed balance only with negative debt convention, `get_credit_transactions`), plus backward-compatible generic aliases (`get_account`, `get_balances`, `get_positions`, `get_holdings`, `get_crypto_holdings`, `get_order_history`, `get_orders`, `get_dividends`, `get_transfers`, `get_transactions`).
    - Uses `ReadOnlyMcpClient` `inputSchema` discovery to populate required `account_number`/`symbol` query parameters (tagging queried account IDs onto returned payloads and querying actual held `(account, symbol)` pairs for tax lots), isolates optional tool failures with warnings, fails closed if zero allowlisted tools are discovered, skips canceled/expired/open orders, stores per-contract option prices (excluded from Yahoo equity quoting in `market_data.py`), masks raw account numbers in display names, and never double-counts total equity as cash.
  - Safety requirement documented in Connections UI & setup: **Leave any Robinhood MCP / Agentic sub-account unfunded ($0) and toggle Trade approvals ON** in the Robinhood app (`MCP account -> Agent Settings -> Safety Controls`); client hard-refuses every order/trade/review/preview/exercise/mutation tool.

### 3.4 Charles Schwab (`connectors/schwab.py`)
- **Mode A — `schwab_api` (Individual Developer API, GA):**
  - OAuth 2.0 PKCE against `https://api.schwabapi.com/v1/oauth/authorize` and `/token` (user's own `developer.schwab.com` app; secrets in OS Keyring).
  - Strictly HTTP `GET` calls only: `/trader/v1/accounts?fields=positions`, `/trader/v1/accounts/{hash}/transactions`, `/marketdata/v1/quotes`. Zero `POST`/`PUT`/`DELETE` code exists.
- **Mode B — `schwab_mcp` (Official Schwab MCP Server, Nov 2026 rollout):**
  - Pluggable endpoint URL in `config_json` using `mcp_readonly_client.py` with read-only allowlist once publicly opened beyond pilot partners.

## 4. Open Banking & Credit Card Connectors

### 4.1 European PSD2 / XS2A (`connectors/enable_banking.py`)
- Provider: **Enable Banking** (FIN-FSA regulated AISP; free Restricted Production tier for personal accounts; replaces GoCardless Bank Account Data which closed new free signups).
- Authentication & Shared Multi-Bank Credentials: RS256 JWT (`build_enable_banking_jwt`: `kid`, `iss="enablebanking.com"`, `aud="api.enablebanking.com"`, `iat`, `exp <= iat+3600`, validated via `validate_enable_banking_app_id`) signed with user's private RSA key stored in OS Keyring (`<inst_id>:private_key_pem`, falling back to shared `enable_banking:private_key_pem`) and `config.application_id` / `<inst_id>:app_id` (falling back to shared `enable_banking:app_id`) so multiple EU bank rows share one Enable Banking application cleanly while each bank retains its own `<inst_id>:session_id` in OS Keyring (with automatic one-time migration of legacy SQLite `config.session_id`) and 180-day `consent_expires_at` (normalized to UTC `YYYY-MM-DDTHH:MM:SSZ`). API base URL is host-pinned to `api.enablebanking.com` via `validate_enable_banking_api_base` (localhost allowed only with explicit `FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE=1`).
- Scope & AIS SCA Handshake: **AIS only** — strictly HTTP `GET` on `/aspsps`, `/sessions/{session_id}` (supporting both real Enable Banking `accounts` UID strings + `accounts_data` `{uid, identification_hash}` via `GET /accounts/{uid}/details` and inline account dicts), `/accounts/{uid}/balances` (never applying `*AV` available-limit types to `credit_card`, preserving previous stored balance on empty/unusable balance responses, rejecting non-finite amounts), and `/accounts/{uid}/transactions` (with `continuation_key` pagination capped at 20 pages, per-account error isolation for HTTP 429/5xx, IBAN/digit masking, occurrence-indexed fallback transaction IDs, undated-tx skipping, stale `pending` transaction cleanup per successfully synced account, and persistent `ebih:<hash24>` matching in `accounts.external_id` so multi-currency pockets, same-currency pockets, bank renames, and UID-only accounts with `identification_hash` all survive 180-day `uid` rotation without renaming or duplicating transactions, plus atomic deactivation `active = 0` of unreturned stale accounts when no per-account sync error occurred, preserving `dedup_group` primary invariants), plus strictly AIS-only consent creation (`POST /auth` via `start_enable_banking_ais_auth` honoring bank `maximum_consent_validity` and `psu_types`, and `POST /sessions` via `exchange_enable_banking_session` requiring the full callback URL with both `code` and mode-scoped two-phase leased server-verified CSRF `state`, persisting `session_id` directly in OS Keyring). **Zero PIS or `/payments` code.**
- Consent Lifecycle: Tracks `consent_expires_at` (`valid_until`, up to 180 days per PSD2 RTS), returns `status="needs_consent"` when expired or HTTP 401/403, adds warning when `< 14 days` remain, and surfaces warning badge + inline **Authorize / Renew SCA** panel in **Connections** tab with `app.openLink()` bank login launcher.

### 4.2 US/CA Banks & Credit Cards (`connectors/simplefin.py`, `connectors/plaid.py`, and deprecated `connectors/teller.py`)
- **SimpleFIN Bridge (`simplefin`, Recommended Paid Multi-Bank Bridge):**
  - `claim_simplefin_setup_token(setup_token, secret_store, inst_id)` decodes the Base64 HTTPS claim URL, POSTs once to exchange for a read-only Access URL, validates HTTPS, and stores it in OS Keyring (`<inst_id>:access_url`).
  - Separates BasicAuth credentials from the clean HTTPS base URL (`httpx.BasicAuth`, never embedded in URLs/logs, scrubbed via `redact_secrets`) and calls strictly HTTP `GET <clean_base>/accounts?start-date=<epoch>`, normalizing checking, savings, credit cards, holdings, and pending transactions atomically.
- **Plaid (`plaid`, Recommended Free Option — Trial Plan up to 10 Live US/CA Connections):**
  - **Shared App Credentials & Host Pinning:** Resolves `client_id` + `secret` (or `sandbox_secret` in sandbox) from per-institution OS Keyring entries falling back to shared `plaid:client_id` / `plaid:secret` (reserved shared slug `plaid`), while each bank institution keeps its own `<inst_id>:access_token` in OS Keyring. API calls use `follow_redirects=False` and are pinned strictly to the canonical bare origin matching the selected environment (`https://production.plaid.com` for `production`, `https://sandbox.plaid.com` for `sandbox`, rejecting any path/query/fragment injection; localhost allowed only with `FINANCIAL_PLANNER_ALLOW_LOCAL_API_BASE=1`), Hosted Link URLs are pinned to `https://hosted.plaid.com` / `*.plaid.com`, and endpoints are strictly allowlisted (`/link/token/create`, `/link/token/get`, `/item/public_token/exchange`, `/accounts/get`, `/transactions/sync`, `/investments/holdings/get` — zero `/transfer/*`, `/payment_initiation/*`, `/bank_transfer/*`, `/wallet/transaction/execute`, or `/item/remove` code).
  - **Plaid Hosted Link & Update Mode:** `start_plaid_hosted_link` creates a Hosted Link session (`products: ["transactions"]`, `optional_products: ["investments", "liabilities"]` with automatic `INVALID_PRODUCT`/`PRODUCT_NOT_ENABLED` fallback to `transactions`-only, or **Update Mode** passing existing `access_token` without `products` and validating environment/token match so `ITEM_LOGIN_REQUIRED` repairs never consume another slot of Plaid's 10-Item Trial cap) without mutating SQLite `config_json` until completion. `poll_plaid_hosted_link` (`POST /link/token/get`) retrieves the completed `public_token` (or verifies clean Update Mode completion where `finished_at` is set, `exit`/`on_exit` are absent, and `events` did not end in `EXIT` without `HANDOFF`), and `exchange_plaid_public_token` exchanges it for `<inst_id>:access_token` stored directly in OS Keyring, resetting stale `transactions_cursor`, `plaid_institution_name`, and 24h freshness when a new Item replaces a prior Item.
  - **Read-Only Sync & Sign Normalization:** Verifies `access_token` environment compatibility before any HTTP call (clearing stale `plaid_item_id`, `plaid_institution_name`, `transactions_cursor`, canonical `api_base_url`, and sync freshness when switching environments via `app_add_institution`), syncs `/accounts/get` (deterministic SHA-256 `plaid:<hash12>` IDs, US + Canadian `tfsa`/`fhsa`/`rrsp`/`rrif`/`lira` classification, negative balance convention for credit cards/loans strictly using `balances.current` and never `available` credit limit, preserving prior balance if omitted, guarding against concurrent re-link Item/env/cursor/access-token changes before commit, and deactivating removed accounts while preserving `dedup_group` primaries), incremental `/transactions/sync` (up to 50 pages with stalled-cursor early exit, persisting `transactions_cursor` + delta atomically ONLY when `has_more` reaches `false`, automatic restart from initial cursor on `TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION`, inverted Plaid outflow/inflow sign normalized to negative=spend / positive=income, plus atomic deletion of `removed` and superseded `pending_transaction_id` rows across all accounts of the institution — un-pairing surviving internal-transfer counterparts before deletion and carrying over manual `category_locked = 1` overrides onto newly posted transactions), and optional `/investments/holdings/get` (unified snapshot `as_of_today` date, currency-aligned cash residual / cash-equivalent calculation, duplicate-ticker aggregation, same-day stale ticker deletion, latest-snapshot `MAX(as_of_date)` `CASH:ZERO` liquidation marker, and preserving prior cash `balance_local` on transient holdings fetch failure only while latest holdings remain non-zero so `net_worth.py` never double-counts or freezes liquidated cash balances).
- **Teller.io (`teller`, Deprecated — API Shut Down July 2026):**
  - Retained strictly for backward compatibility with existing local ledgers; removed from the UI Add Institution dropdown and flagged as **Discontinued** on legacy rows. Migrate existing Teller connections to **Plaid (`plaid`)** or **SimpleFIN Bridge (`simplefin`)**.

## 5. Linked Google Drive Statement Sync (`connectors/gdrive_statements.py`)

Tagged `country_group = "GLOBAL"` (works while traveling without VPN).

### Dual Execution Modes
1. **Zero-Config Antigravity Mode (Primary):**
   - Leverages Antigravity's already-authenticated `gdrive` plugin via `skills/gdrive-statement-sync/SKILL.md`.
   - Connections tab button (`aux_pane`) triggers `app.sendMessage(...)` instructing the agent to run strictly `gdrive readonly` commands:
     - Incremental check: `gdrive readonly search --parent-id <FOLDER_ID> --modified-after <LAST_SYNC_ISO> --json` (or `gdrive readonly tree <FOLDER_ID> --json` on initial sync / `recursive=true`).
     - Download new/updated files: `gdrive readonly download <FILE_ID> --out "<PLUGIN_DATA>/imports/gdrive/<label>/<filename>"` (or `gdrive readonly export <FILE_ID> <out> --format csv` for native Google Sheets).
     - Call MCP tool `ingest_documents(source="gdrive", manifest=[...])` passing `{file_id, name, mime_type, modified_time, source_url, local_path, folder_id, parser_hint}`.
2. **Optional Standalone `drive.readonly` OAuth Mode:**
   - When `gdrive_oauth:token_json` is configured in OS Keyring, `gdrive_statements.py` queries Google Drive REST API v3 directly (`https://www.googleapis.com/drive/v3/files`) with `drive.readonly` scope — enabling direct sync from the `global` full-screen view or CLI.

### Deduplication & Provenance
- Compute `sha256` of downloaded file bytes.
- Check `ingested_documents` for existing `(source_type, external_id, modified_time)` OR existing `file_hash_sha256`. If already `parsed`, skip cleanly (`skipped_duplicate`) without re-inserting rows.
- Every inserted holding, transaction, tax lot, mortgage update, or property cash flow stores `source_document_id` linking back to `ingested_documents.source_url` (`https://drive.google.com/file/d/<fileId>/view`).

## 6. Statement Parsers & Browser Fallback (`connectors/statement_parsers/`)

- **Registry (`registry.py`):** Dispatches using bounded header reads (`_read_header_bytes`) by file type (`.pdf`/PDF MIME/`%PDF-` magic routed lazily through PDF parsers with first-match short-circuiting before binary rejection), `parser_hint` (`propertyware_pdf`, `appfolio_pdf`, `mortgage_pdf`, `tax_doc_pdf`, or `auto` trying Propertyware → AppFolio → Mortgage/Tax PDF), `default_property_id`, filename patterns, and header signatures:
  1. `appfolio_pdf.py`: Offline `pdfplumber` extractor (`MAX_PDF_BYTES = 25 MiB`, `MAX_TEXT_CHARS = 500k`) + pure-text `parse_appfolio_owner_text` parsing AppFolio Owner Statement PDFs (`month`, `property_name`, reserves, rent, vacancy, management fee, repairs, CapEx, taxes/ins/HOA, utilities/other, debt service, owner draw); verifies Golden Vector #5 reserve equation `abs((beginning_reserve + gross_rent - vacancy_loss - management_fee - repairs_maintenance - capex - taxes_insurance_hoa - utilities_other - debt_service - owner_draw) - ending_reserve) <= 0.05` (flagging mismatch warnings when `> 0.05`), sanitizes property/entity PII, excludes `primary_residence` from auto-matching, and atomically upserts into `property_cashflows` (`source="appfolio_pdf"`, `source_document_id`) when matched to an active rental property.
  2. `propertyware_pdf.py`: Parses Propertyware Owner Statement Detail PDFs (`parse_propertyware_owner_text` / `parse_propertyware_owner_pdf`) with identical bounded PDF guards, PII sanitization, Golden Vector #5 checksum verification, and atomic `property_cashflows` upsert (`source="propertyware_pdf"`).
  3. `broker_csv_ofx.py`: Parses OFX/QFX (SGML 1.x & XML 2.x investment `INVSTMTRS` + bank/card `STMTRS`/`CCSTMTRS`) and CSV brokerage/bank exports with preamble skipping, `,`/`;` dialect detection, EU/US number normalization, and built-in profiles (Charles Schwab Positions CSV with `"Qty (Quantity)"`/`"Mkt Val (Market Value)"`/`"Cost/Share"`/`"Asset Type"` mapped conservatively without labeling ETFs as S&P 500, cash-labeled rows moved to account cash regardless of quantity, collision-resistant masked `<label>_<tail>` account IDs rejecting year-like fallbacks, and non-zero monotonic cash `balance_as_of` updates; Schwab/brokerage Transaction History CSV requiring `Symbol` or `Fees & Comm` and mapping `Buy`/`Reinvest Shares`, `Sell`/`Cash in Lieu`, `Qual Div Reinvest`/`Dividend`/`Cap Gain`, `Interest`, `Journal`/`MoneyLink`, `Tax`, `Fee`, and Schwab One debit/bill-pay spending actions accurately while skipping non-date footer rows; T. Rowe Price, Vanguard, ClickTrade/EU, and generic US/EU broker & bank exports).
     - **OFX/QFX `<ACCTTYPE>` & `<FI><ORG>` Classification:** For `<STMTRS>` bank statements, reads `<ACCTTYPE>` inside `<BANKACCTFROM>` (`SAVINGS`/`MONEYMRKT` → `("savings", "cash")`, `CHECKING` → `("checking", "cash")`, `CREDITLINE` → `("loan", "debt")`) and extracts `<FI><ORG>` from `<SONRS>` to build readable default account names (e.g., `"DemoBank Savings (...1234)"`, `"DemoBank Checking (...5678)"`) and match configured institutions. Before minting a new `ofx_savings_{suffix}` or `ofx_loan_{suffix}` account ID, checks whether an active `ofx_checking_{suffix}` row already exists under `statement_imports` or the matched target institution — either as an un-upgraded legacy row (`name == "OFX Checking (...{suffix})"`, upgraded via `allow_legacy_ofx_upgrade=True` unless `account_type_locked == 1`) or as an already-upgraded row with matching `(account_type, tax_bucket)` on Month-2+ follow-up imports — so re-importing updates cleanly without hijacking unrelated/cross-bank accounts or minting duplicate rows.
     - **Configured-Institution Auto-Attachment (`_resolve_import_institution_id`) & Lock Preservation:** Matches hints (OFX `<FI><ORG>`, CSV profile such as `schwab_csv` passing `["schwab"]`, filename stem) unambiguously against **enabled** configured `institutions` (by slug `id` or normalized `name` token, excluding `market_data`, `gdrive_folder`, `sheets_bootstrap`, and `statement_imports`); falls back to `"statement_imports"` when none or ambiguous. `_ensure_import_account(..., target_institution_id=None)` rejects `market_data` targets, attaches `target_institution_id` only when creating a **new** account, calls `prepare_account_reactivation()` when reactivating an inactive row, and always preserves existing `institution_id`, `institution_locked`, and `account_type_locked` overrides (skipping placeholder type/name upgrades when `account_type_locked == 1` or when the existing account belongs to an API-synced institution such as `schwab_api` or `schwab_mcp`).
  4. `mortgage_tax_pdf.py`: Offline `pdfplumber` extractor (capped at 25 pages / 25 MiB / 500k chars) + pure-text `parse_tax_or_mortgage_text(text, filename, parser_hint)` dispatcher. Parses `1099-DIV`, `1099-INT`, `1099-B`, `1099-CONSOLIDATED` (section-scoped with additive Box 4/6/7 merging), and `1098` tax PDFs into `("tax_doc_pdf", {"record_type": "tax_document_summary", "form_type", "tax_year", "payer", "totals"})` (stripping SSN/TIN/EIN/account identifiers), and US/EU mortgage servicer PDFs into `("mortgage_pdf", {"record_type": "mortgage_statement", ...})`. Returns `None` on malformed, encrypted, or unrecognized PDFs so ingestion falls through safely to `needs_review`.
  5. **Novel PDF Fallback (`needs_review`):** When no deterministic parser matches with high confidence, records `status="needs_review"` with truncated extracted text in `ingested_documents.raw_preview_text` (structured `.csv`/`.tsv`/`.ofx`/`.qfx` files in `needs_review` are automatically re-evaluated on subsequent `ingest_documents` runs). The agent proposes structured JSON to the user in chat and commits only after confirmation via `record_parsed_statement(...)`.
- **Browser Statement Download Fallback (`skills/browser-statement-sync/SKILL.md`):**
  - Opens `institution.portal_url` in Antigravity's browser (or user browser via `app.openLink`), pauses for the user to log in and pass MFA/CAPTCHA, navigates strictly read-only to Statements/Export, saves into `${PLUGIN_DATA}/imports/manual/<institution_id>/`, and triggers `ingest_documents(source="browser_download")`.

## 7. Daily Market Data, FX & Benchmarks (`connectors/market_data.py`)

- Tagged `country_group = "GLOBAL"`, cached 24h in `fx_rates` and `benchmark_prices`.
- Fetches daily OHLC/Adj Close for active holding tickers (`normalize_ticker_for_yahoo` normalizes space-separated single-letter share-class suffixes like `BRK B` → `BRK-B`, `BF B` → `BF-B`, and `LON:BT A` → `BT-A.L` alongside exchange prefixes `BME:ANA` → `ANA.MC`, `ETR:DBK` → `DBK.DE`, `AMS:PHIA` → `PHIA.AS`, `MUTF:VFIAX` → `VFIAX`, while preserving `CASH:`, `MANUAL:`, `TR-`, and `OPT:` exclusions) plus benchmark series (`^GSPC`, `^NDX`, `VT`, `VGK`, `AGG`) and FX pairs (`EURUSD=X`) via `yfinance` / HTTP fallback with graceful offline degradation to last cached prices.

## 8. One-Time Read-Only Google Sheets Bootstrap (`connectors/sheets_bootstrap.py`)

- Optional generic importer for users migrating from personal Net Worth / TMOAP-style spreadsheets into SQLite.
- Accepts JSON/CSV exported via `gsheets readonly` (never hardcodes any user's sheet IDs in source code!).
- Maps columns using user-provided mapping config, seeds `net_worth_snapshots`, `accounts`, `holdings`, `properties`, and `allocation_targets`, and marks `source="sheets_bootstrap"`. Once migrated, spreadsheets are no longer needed.
