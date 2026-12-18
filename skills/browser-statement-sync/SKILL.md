---
name: browser-statement-sync
description: Guided, human-in-the-loop browser statement download workflow for non-API/non-MCP financial institutions (e.g., T. Rowe Price, Vanguard 401k, ClickTrade, pensions, TreasuryDirect, or bank CSV/OFX exports). Strictly pauses for manual user authentication/MFA/CAPTCHA and ingests exported statements locally via `ingest_documents`.
---

# Browser Statement Download Fallback (Strictly Human-in-the-Loop)

Use this workflow when a financial institution has no read-only API or official MCP connector (or the user prefers periodic statement exports).

## Non-Negotiable Security & Privacy Guardrails
1. **Zero Credential Exposure:** NEVER ask the user to type or paste passwords, PINs, MFA codes, or security answers into chat.
2. **Zero Bot/CAPTCHA Bypass:** NEVER solve, click through, or attempt to bypass any CAPTCHA, Turnstile, or anti-bot verification. Pause immediately and ask the user to complete login/MFA/CAPTCHA directly in their visible browser pane.
3. **Strictly Read-Only Navigation:** Navigate ONLY to **Accounts**, **Balances**, **Holdings**, **Activity / Transactions**, and **Statements / Export**. NEVER click Buy, Sell, Trade, Transfer, Wire, Pay, or Account Settings buttons.
4. **VPN Check Before Opening Country-Restricted Portals:** Remind the user to confirm their VPN matches the institution's `country_group` (`US`, `ES`, `EU`) before navigating.

## Procedure
1. **Identify Target Portal & Imports Folder:**
   - Call `get_connections_status()` to look up the institution's configured `portal_url`, `country_group`, and `imports_dir` path.
   - Confirm VPN alignment if `require_vpn_match` is enabled.
2. **Human Login & MFA Hand-Off (External Browser Window by Default):**
   - **Default — External Browser Window:** Prefer opening `portal_url` in an **external browser window** rather than an embedded side-panel webview (`/browser`):
     - If the `chrome-devtools` MCP server is available, open `portal_url` in an external Chrome window (using its isolated profile — never attach automation to the user's personal browser profile) via `new_page` / `navigate_page`, then pause immediately for the user to sign in, complete 2FA/MFA, and solve any CAPTCHA/bot verification manually.
     - Otherwise (or if the portal blocks automated browsers with bot protection such as Cloudflare Turnstile or `"Unable to Process Request"`, or the user prefers their own browser/password manager), ask the user to open `portal_url` in their own external desktop browser (or via the **Portal** button in the Connections tab), sign in, complete MFA/verification, and download the read-only statements into `<imports_dir>/manual/<portal_id>/`. Never attach automation to the user's personal browser profile or try to get around bot protection.
   - **Embedded Webview Only on Explicit Request:** Only use an embedded webview (`/browser` subagent) if the user explicitly asks for `/browser`.
3. **Export Read-Only Statements:**
   - Once the user confirms they are logged in, guide or navigate strictly to the **Statements / Positions / Export** page.
   - Prefer machine-readable formats in priority order: **OFX / QFX** → **CSV** (Holdings & Transactions) → **PDF** (Monthly Statement).
   - Save downloaded files into `<imports_dir>/manual/<institution_id>/`.
4. **Deduplicated Local Ingestion:**
   - Call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/<institution_id>")`.
   - Report how many holdings/transactions were parsed, skipped as duplicates, or queued in `needs_review`.
   - For any `needs_review` PDF, review the extracted preview with the user and commit structured values ONLY after explicit user confirmation via `record_parsed_statement(...)`.

## Institution Quick Recipes

### Guideline 401(k) / Gusto Retirement (`dc_participant_transaction_list.csv`, `dc_participant_annual_summary.csv`, Quarterly Statement PDFs)
- **Portal & VPN:** Set `country_group: "US"` (`https://my.guideline.com/login`). Confirm a US VPN is active before opening the portal, then pause for manual sign-in, MFA, and any CAPTCHA until the 401(k) dashboard loads.
- **Read-Only Export:**
  1. Guideline does **not** expose OFX/QFX or Portfolio Holdings CSV exports; navigate strictly read-only to **Documents → Statements** (never click Rebalance, Change Contributions, Rollover, Loan, Withdrawal, or Account Settings).
  2. Download the **Transaction Report** CSV (`dc_participant_transaction_list.csv`, selecting `All time` or the target date range) and **Annual Statement** CSV (`dc_participant_annual_summary.csv`).
  3. Download the latest **Quarterly Statement** PDF(s) (`Gusto-statement-YYYY-MM-DD-to-YYYY-MM-DD.pdf`), which contain the exact **Pre-tax + Employer Pre-tax** vs. **Roth** balances and the **Portfolio** (`FUND ... END`) holdings breakdown.
- **Save & Ingest:** Save downloaded files into `<imports_dir>/manual/guideline/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/guideline")`. The Guideline parser automatically splits holdings and transactions into separate `tax_deferred` (`guideline_401k_pretax`) and `tax_free` (`guideline_401k_roth`) accounts.

### Ally Bank (`Quicken` `.qfx`)
- **Portal & VPN:** Set `country_group: "US"` (`https://secure.ally.com`). Confirm a US VPN is active before opening the portal, then pause for manual sign-in, MFA, and any CAPTCHA until the **Snapshot** dashboard loads.
- **Read-Only Export (per account):**
  1. Click an account (e.g., Spending or Savings) on the **Snapshot** dashboard to open its account details view (never open Transfers, Payments, Profile, or Settings).
  2. Next to **Transaction History**, click **Download** (*Download Account Activity*; supports up to 18 months — older statements live under **Statements**).
  3. Set **Select File Format** → **Quicken** (downloads `.qfx`, which includes both `<LEDGERBAL>` account balance and `<STMTTRN>` transactions) and **Date Range** → **90 days** (or `30`/`60`/`120` days, `Custom`, or `All available dates`), then click **Download**.
  4. Return to **Snapshot** / **Accounts** and repeat for each additional account.
- **Save & Ingest:** Ally names every export `transactions.qfx` (`transactions_1.qfx`, etc.), so move/rename each file with an account label and date (e.g., `ally_spending_YYYY-MM-DD.qfx`, `ally_savings_YYYY-MM-DD.qfx`) inside `<imports_dir>/manual/<institution_id>/` before calling `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/<institution_id>")`.

### Bank of America (`Microsoft Excel Format` `.csv`)
- **Portal & VPN:** Set `country_group: "US"` (`https://secure.bankofamerica.com/statements-documents/home/`). Confirm a US VPN is active before opening the portal, then pause for manual sign-in, MFA, and any CAPTCHA.
- **Format Note:** Bank of America has retired Quicken (`.qfx`) file downloads (*"Quicken file downloads no longer supported"*); export **Microsoft Excel Format** (`.csv`) per account.
- **Read-Only Export (per account):**
  1. **Checking & Savings:** Open **Accounts Overview → `<Account>` → Activity → Download**, select **Custom date range** (up to 18 months) and **Microsoft Excel Format**, then download. Because every deposit export is named `stmt.csv`, rename each with account type + last 4 digits + date (e.g., `boa_adv_plus_checking_1111_YYYY-MM-DD.csv`, `boa_regular_savings_1111_YYYY-MM-DD.csv`) so checking and savings accounts sharing the same last 4 digits map cleanly to `boa_checking_1111` vs. `boa_savings_1111` (unnamed `stmt.csv` files without a 4-digit suffix route to `needs_review` rather than merging accounts).
  2. **CDs:** Certificate of Deposit accounts have no CSV/QFX download on their details page; download the latest CD statement or maturity notice PDF into `<imports_dir>/manual/bankofamerica/` (which queues in `needs_review`) and, after explicit user confirmation, commit the verified CD balance via `record_parsed_statement(record_type="holding_snapshot", ...)` (passing `institution_id="bankofamerica"`, `account_id="boa_cd_<last4>"`, `account_name`, `account_type="bond"`, `tax_bucket="taxable"`, `ticker="MANUAL:BOA_CD_<last4>"`, and `market_value_local` so the CD account is auto-created and counted in Net Worth).
  3. **Credit Cards:** Open **Accounts Overview → `<Card>` → Download transactions**, select the period and **Microsoft Excel Format** (downloads `currentTransaction_<last4>.csv`).
- **Save & Ingest:** Move files into `<imports_dir>/manual/bankofamerica/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/bankofamerica")`. The dedicated `bankofamerica_csv` parser parses summary ending balances monotonically into `accounts` + `account_balance_history`, skips the synthetic `Beginning balance` row, reuses active legacy `ofx_{checking|savings|credit_card}_<last4>` accounts when migrating from QFX, routes credit card CSVs to `credit_card`/`debt` accounts (booking positive payments/refunds as `tx_type="transfer"` and deduplicating by hashed `Reference Number` without persisting raw refs), and marks the enabled `browser_fallback` `bankofamerica` institution fresh.

### Charles Schwab (Positions CSV, Transaction History CSV & Statements)
- **Portal & VPN:** Set `country_group: "US"` (`https://client.schwab.com/retail/accounts/statements/`). Confirm a US VPN is active before navigating, then pause for manual sign-in, passkey/MFA, and any security check.
- **Read-Only Export:**
  1. Schwab does **not** expose OFX/QFX downloads on brokerage/positions pages; prefer **CSV** exports over PDFs.
  2. Navigate strictly read-only to **Accounts → Positions → Export** to download the Positions CSV **per account** (avoid `"All-Accounts"` when mixing taxable and IRA/Roth accounts so each account preserves its own `tax_bucket`; exports include `"Symbol"`, `"Qty (Quantity)"`, `"Mkt Val (Market Value)"`, `"Cost Basis"`, `"Cash & Cash Investments"`).
  3. Navigate to **Accounts → History → Export → CSV** for brokerage transaction history (`"Date"`, `"Action"`, `"Symbol"`, `"Amount"`).
  4. If an **Equity Award Center** account is present (vested shares/cash not included in standard Positions CSV), inspect **Equity Today / Equity Details** (read-only) and download the latest statement PDF under **Statements & Tax Forms** for `needs_review` confirmation via `record_parsed_statement(...)`.
- **Save & Ingest:** Move downloaded files into `<imports_dir>/manual/schwab/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/schwab")`.

### T. Rowe Price (Transaction History CSV, Holdings & Quarterly/Year-End Statements)
- **Portal & VPN:** Set `country_group: "US"` (`https://www.troweprice.com/usis/client-portal/holdings`). Confirm a US VPN is active before navigating, then pause for manual sign-in, passkey/MFA, and any security check.
- **Account Filtering (Optional):** If the login includes View-Only Trust or UTMA/UGMA accounts that should stay out of your personal ledger, configure `exclude_account_types` or `include_account_types` in the `troweprice` institution's `config_json` (e.g., `{"exclude_account_types": ["Trust", "UGMA_UTMA", "UGMA/UTMA"]}`) before ingesting.
- **Read-Only Export:**
  1. T. Rowe Price does **not** expose OFX/QFX downloads.
  2. **Activity / Transactions CSV:** Navigate strictly read-only to **My Accounts → Transactions** (`/usis/my-accounts/transactions`), select the widest date range (up to 3 years), and click **Download** (`transaction_history_*.csv`). The `t_rowe_price_csv` parser strips `Owners` and raw `Account Number` PII, groups accounts by `Account Type` (`Rollover IRA`, `Traditional IRA`, `Roth IRA`, `401(k)`, etc.), applies `include_account_types`/`exclude_account_types`, and normalizes outflow signs.
  3. **Holdings:** Navigate to **Holdings** (`/usis/client-portal/holdings`) and click **Download** if supported; if the `blob:` CSV download is interrupted by the browser, capture the Holdings table from the page or latest statement and record verified positions via `record_parsed_statement(record_type="holding_snapshot", ...)`.
  4. **Historical Statements (PDF):** Navigate to **My Accounts → Statements** (`/usis/my-accounts/statements`) to download quarterly/year-end statement PDFs (up to 8 years of archive) for historical tracking or `needs_review` verification.
- **Save & Ingest:** Save downloaded files into `<imports_dir>/manual/troweprice/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/troweprice")`.

### ClickTrade / ClickTrader (Positions CSV, Audit Balance XLSX & Transactions XLSX)
- **Portal & VPN:** Set `country_group: "ES"` (`https://www.clicktrade.es/`). Confirm a Spain (`ES`) connection/VPN if needed, then pause for manual sign-in and any 2FA/security check until ClickTrader loads.
- **Read-Only Export:**
  1. ClickTrade does **not** expose OFX/QFX downloads; export **Open Positions** as **CSV** and **Audit Balance** + **Transactions** as **Excel (`.xlsx`)** (never click any row-level Close/Buy/Sell/Order or Transfer buttons).
  2. Navigate strictly read-only to **Cartera (`Portfolio`) → Mostrar cuenta (`Show Account`)**:
     - **Open Positions CSV:** On **Visión General (`Overview`) → Posiciones (`Positions`)** table header, click **`...` (`Configuración` / Settings) → Exportar (`Export`) → `CSV (*.csv)`** (keep **Incluir encabezados** checked). Exports `Posiciones_*.csv` with exact `"Valor de mercado (<CCY>)"`, `"Precio actual"`, `"Precio de coste"`, and Saxo MIC symbols (`:xmce`, `:xetr`, `:xams`, `:xnas`, etc.).
     - **Account Cash Balance XLSX:** Click **Informes históricos (`Historical Reports`) → Informe: `Informe de auditoria` (`Audit Request`) → Excel** for the latest available date. Exports `AuditRequest_*.xlsx` containing the exact cash balance (`Dinero en efectivo`) omitted from the Positions CSV.
     - **YTD Transactions XLSX:** Open the **Transacciones (`Transactions`)** subtab (default `Año hasta la fecha` / YTD), wait for rows to load, click **Exportar (`Export`) → Excel** (`Transactions_*.xlsx`; the parser reads the primary `Transacciones`/`Transactions` summary sheet and strips IBAN/owner columns).
     - *(Optional)* Download **Informe de la cartera (`Portfolio Report`)** PDF as a read-only archive; omit overlapping secondary reports (`AggregatedAmounts`, `ShareDividends`, `ClosedPositions`) from the ingest folder to avoid extra `needs_review` items.
- **Save & Ingest:** Move `Posiciones_*.csv`, `AuditRequest_*.xlsx`, and `Transactions_*.xlsx` into `<imports_dir>/manual/clicktrade/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/clicktrade")`.

### AppFolio Owner Portal (`https://<manager>.appfolio.com/oportal/users/log_in`)
- **Portal & VPN:** Configure a `property_manager` portal with `platform: "appfolio"`, `parser_hint: "appfolio_pdf"`, `country_group: "US"` in the Real Estate tab (or via `manage_real_estate_asset(action="upsert_portal", ...)`), and ensure the managed property is linked to it (`pm_portal_id` and `property_manager` via `manage_real_estate_asset(action="upsert_property", ...)`). Confirm a US VPN is active if `require_vpn_match` is enabled before opening the portal, then pause for manual owner sign-in and 2FA/MFA.
- **Read-Only Export:**
  1. Navigate strictly read-only to **Packets** (`/oportal/statements`, paginated 5 per page) and **Reports** (`/oportal/reports`, for any annual **Income Statement / Cash Flow** CSV export) (never click **Contribution**, **Approvals**, Pay, or Bank Account Settings).
  2. For each monthly Owner Packet, prefer the **View in Browser** link (`...?owner_id=...&disposition=inline`), which typically serves the direct `.pdf` — whereas the **Download** button serves a `.zip` (`Owner%20Packet.zip?...&all=all`) whenever attachments are present. `ingest_documents` does not read `.zip` files (folder scans pick up only PDF/CSV/TSV/OFX/QFX/XLSX), so extract or re-download any zip as the packet PDF.
  3. Because AppFolio names recent packets `Owner Packet.pdf` (colliding in `Downloads`) and Chrome blocks rapid multi-file downloads, save each PDF cleanly with month and packet-ID prefixes (`YYYY-MM_owner_statement_<id>.pdf`) inside `<imports_dir>/manual/<portal_id>/`.
- **Save & Ingest:** Call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/<portal_id>", portal_id="<portal_id>")`. The parser verifies the reserve balance equation (`beginning + owner_contribution + rent - expenses - draw == ending`), flags any checksum discrepancy as a warning (`checksum_verified=False`), and queues any unmatched property into `needs_review`. After ingestion, verify `get_real_estate_summary()` shows the portal fresh (`portals[].last_sync_status: "ok"` with a current `last_synced_at`) and `pm_portal_id` linked to the property. If a `browser_fallback` institution shares the portal's id, `get_connections_status()` also shows it with `is_fresh_24h: true`.

### Propertyware Owner Portal (`https://app.propertyware.com/pw/index.html#/login/owner/<manager>`)
- **Portal & VPN (1-to-Many Properties):** One Propertyware login often manages **2 or more properties** under the same property manager. Save ONE `property_manager` portal (`platform: "propertyware"`, `parser_hint: "propertyware_pdf"`) and link ALL properties under that manager to it, adding each home's street address / unit name to `statement_match_aliases` so multi-property PDFs split accurately.
- **Read-Only Export:**
  1. Confirm US VPN, open the portal URL, and pause for manual sign-in / MFA until the Owner Portal loads.
  2. Navigate strictly read-only to **Statements** / **Documents** / **My Account → Statements**.
  3. Download monthly **Owner Statement Detail** PDFs (either consolidated multi-property PDFs or per-property PDFs) and/or **Owner Ledger / Income Statement CSV** exports for the target multi-year window.
- **Save & Ingest:** Save into `<imports_dir>/manual/<portal_id>/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/<portal_id>", portal_id="<portal_id>")`. Consolidated PDFs automatically split per property section; any unmatched section routes safely to `needs_review` for explicit confirmation via `record_parsed_statement(...)`.

### Mortgage Servicer Portals (Monthly Billing Statements, Payment History CSV & Year-End 1098)
- **Portal & VPN:** Save a `mortgage_servicer` portal (`parser_hint: "mortgage_pdf"`) and link each mortgage row (`portal_id`, masked `loan_suffix` last-4 digits) in the Real Estate tab (or via `manage_real_estate_asset(action="upsert_portal", ...)` / `action="upsert_mortgage"`). Confirm VPN matches `country_group`, then pause for manual sign-in / MFA.
- **Read-Only Export:**
  1. Navigate strictly read-only to **Statements / Documents**, **Payment History / Activity**, and **Tax Documents** (NEVER click Make a Payment, AutoPay, or Escrow Settings).
  2. Prefer downloading the multi-year **Payment History CSV** (containing Date, Total Payment, Principal, Interest, Escrow, and Ending Principal Balance) alongside recent **Monthly Mortgage Statement PDFs** and annual **Form 1098 PDFs**.
- **Save & Ingest:** Save into `<imports_dir>/manual/<portal_id>/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/<portal_id>", portal_id="<portal_id>")`. Historical statements never overwrite newer mortgage balances (monotonic `balance_as_of` guard) while still recording full multi-year `mortgage_payment` P/I/Escrow ledger history.

#### Rosegate / ServiceMac Mortgage Servicer Portals (Monthly Billing Statement PDFs & Form 1098)
- **Portal & Login:** Open the configured ServiceMac-powered portal (`https://www.rosegateservicing.com/`, `portal_kind: "mortgage_servicer"`, `platform: "servicemac"`, `parser_hint: "mortgage_pdf"`) and pause immediately for any bot verification (e.g., Vercel Security Checkpoint), manual sign-in, MFA, or CAPTCHA until `/dashboard` loads.
- **Read-Only Export:**
  1. Rosegate / ServiceMac portals do **not** expose CSV/OFX/QFX payment history exports; navigate strictly read-only to **`/mortgage`** (to inspect live principal/escrow balances and payment history), **`/escrow`** (disbursement status), and **`/documents`** (never click Make a Payment, AutoPay, Escrow Settings, or Account Settings).
  2. On **`/documents`**, download all available **Form 1098** PDFs (`*_707_*.pdf`) and recent **Monthly Billing Statement** PDFs (`*_96_*.pdf`).
- **Save & Ingest:** Save downloaded PDFs into `<imports_dir>/manual/<portal_id>/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/<portal_id>", property_id="<property_id>")`. Form 1098 PDFs parse automatically; any Monthly Billing Statement PDFs queued in `needs_review` should be previewed for the user and committed only after explicit confirmation via `record_parsed_statement(record_type="mortgage_update", ...)` with `monotonic_balance_date: true` and `payment_entry` P/I/Escrow breakdown.

#### Rocket Mortgage (`RKT-PaymentActivity-*.csv` & Monthly Billing Statement PDFs)
- **Portal & VPN:** Set `country_group: "US"` (`https://rocket.com/mortgage/servicing`), `portal_kind: "mortgage_servicer"`, `parser_hint: "mortgage_pdf"`. Confirm a US VPN is active if `require_vpn_match` is enabled before opening the portal in an external browser window, then pause for manual Turnstile verification, sign-in, and MFA (falling back to the user's own external desktop browser if an automated/embedded browser returns `"Unable to Process Request"`).
- **Read-Only Export:**
  1. Navigate strictly read-only to **`/mortgage/servicing/<loan_id>/transactions`** (never click Pay Extra, Make a Payment, Edit, or Cancel payment) and click **Download CSV transaction history** (`RKT-PaymentActivity-MMDDYY.csv`).
  2. Navigate strictly read-only to **`/mortgage/servicing/<loan_id>/documents`** and download recent **Monthly mortgage statement** PDFs (and **Form 1098** PDFs when available).
- **Save & Ingest:** Move the CSV and PDFs into `<imports_dir>/manual/rocket_mortgage/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/rocket_mortgage", portal_id="rocket_mortgage", property_id="<property_id>")`. Monthly statement PDFs (`mortgage_pdf`) parse automatically once the mortgage (`loan_suffix` / `portal_id`) is linked. `RKT-PaymentActivity-*.csv` goes through the generic `mortgage_csv` header profile (a date column plus at least two of principal/interest/escrow/balance); if its columns do not match, it queues in `needs_review` — preview it for the user and commit only after explicit confirmation. A parsed document marks the `property_portals` row fresh (and a same-id `browser_fallback` institution when the portal is configured). Verify freshness with `get_real_estate_summary()` (`portals[]`) and `get_connections_status()`; if a row still shows stale, report it to the user rather than editing `ledger.db` directly.

#### Provident Funding (Loan Summary, Payment History DOM & PDFs)
- **Portal & VPN:** Set `country_group: "US"` (`https://www.provident.com/`), `portal_kind: "mortgage_servicer"`, `parser_hint: "mortgage_pdf"`. Confirm a US VPN is active if `require_vpn_match` is enabled before opening the portal, then pause for manual sign-in (top-right customer login banner) and any MFA/security check until `Servicing/Account/LoanSummary.aspx` loads.
- **Export Constraint:** Provident Funding exposes **PDF-only** documents (`PaymentHistory_<loan>.pdf` on `Servicing/Payment/History.aspx`, Monthly Statement of Account PDFs on `Servicing/Letters/Letters.aspx`, and Form 1098 PDFs on `Servicing/Forms/AnnualStatements.aspx?letters=1`) with **no CSV/Excel/OFX export** and **no HTML statement view**. Because automated agent browsers block `application/pdf` downloads (`DOWNLOAD_BLOCKED`), use the read-only DOM extraction path below (or ask the user to download PDFs manually in their browser).
- **Read-Only DOM Extraction & Persistence (Recommended when PDF downloads are blocked):**
  1. Navigate strictly read-only to **Loan Summary** (`Servicing/Account/LoanSummary.aspx`) and read the masked `...last4` loan suffix, current principal balance, interest rate, monthly P&I, monthly escrow, escrow balance, and maturity date.
  2. Navigate strictly read-only to **Payment History** (`Servicing/Payment/History.aspx`), select the full date range (`Show All`), and expand each row's Details toggler to extract every `Loan Payment` (and any principal curtailment) row (`entry_date`, `amount_total`, `principal_amount`, `interest_amount`, `escrow_amount`, `ending_balance`).
  3. **Escrow Double-Count Guard:** Record **only** the monthly `mortgage_payment` rows (which already carry `escrow_amount`) and **omit** escrow-paid `Disbursement - County tax` / `School tax` / `Hazard insurance` / `Corp Adv` escrow-advance rows from `property_ledger_entries`, because `real_estate.py` sums `observed_escrow` plus direct `property_tax`/`insurance` entries. For partial escrow (e.g., tax-only or insurance-only), set `escrow_includes_tax` / `escrow_includes_insurance` accordingly on `upsert_mortgage` so non-escrowed items are still included.
  4. Review the extracted loan summary and payment count with the user, and **only after explicit confirmation**, persist via `manage_real_estate_asset`:
     - `action="upsert_portal"` (`id: "provident"`, `name: "Provident Funding"`, `portal_url: "https://www.provident.com/"`, `portal_kind: "mortgage_servicer"`, `parser_hint: "mortgage_pdf"`, `country_group: "US"`)
     - `action="upsert_mortgage"` (`id`, `property_id`, `servicer: "Provident Funding"`, `portal_id: "provident"`, `loan_suffix`, `principal_balance`, `interest_rate_pct`, `monthly_pi`, `monthly_escrow`, `escrow_balance`, `maturity_date`, `balance_as_of`)
     - `action="record_ledger_entries"` (`entries: [...]` containing `property_id`, `mortgage_id`, `entry_date`, `entry_type: "mortgage_payment"`, `amount_total`, `principal_amount`, `interest_amount`, `escrow_amount`, `ending_balance`, `source: "manual"` — priority 3 over `mortgage_pdf` and preserves same-month curtailments — and deterministic `external_ref: "provident_<last4>_<YYYY-MM-DD>_<amount_total>"` formatted to 2 decimals so same-day monthly payments and principal curtailments never overwrite each other)
  5. **Mark Fresh in Connections:** Because `manage_real_estate_asset` does not update `last_synced_at` (unlike `ingest_documents(source="browser_download", ...)`), update `institutions` and `property_portals` for `id="provident"` in the planner's local `ledger.db` (parent of `<imports_dir>`) to `last_synced_at=<UTC ISO>` and `last_sync_status="ok"` so **Connections** does not still show `"Never"` synced.
- **Manual PDF Fallback:** If the user downloads `PaymentHistory_*.pdf`, Monthly Statement PDFs, or Form 1098 PDFs manually into `<imports_dir>/manual/provident/`, call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/provident", portal_id="provident")`. Form 1098 and standard Monthly Statement PDFs auto-parse when matched, whereas `PaymentHistory_*.pdf` (and any unmatched PDF) queues in `needs_review` for preview and user-confirmed `record_parsed_statement(...)`.
- **Guardrails:** NEVER click `Make a Payment`, `AutoPay`, `Escrow Settings`, `Mortgage Assistance` modifications, or `Profile/Password` links.

#### NewRez (Monthly Statement PDFs, Form 1098 & Payment History DOM)
- **Portal & VPN:** Set `country_group: "US"` (`https://myaccount.newrez.com/dashboard`), `portal_kind: "mortgage_servicer"`, `parser_hint: "mortgage_pdf"`. Confirm a US VPN is active if `require_vpn_match` is enabled before opening the portal, then pause for manual sign-in / MFA / CAPTCHA until `servicing.newrez.com/servicing/<loan>/dashboard` loads.
- **Read-Only Export & DOM Inspection:**
  1. NewRez does **not** expose CSV/Excel/OFX exports on `/payments/payment-history`; navigate strictly read-only to **Statements → Monthly** (`/statements/monthly`), **Statements → Yearly** (`/statements/yearly` for Form 1098), **Loan Details** (`/loan-details`), and **Payment History** (`/payments/payment-history`) (never click Make a Payment, AutoPay, Escrow Settings, or Account Settings).
  2. Download recent **Monthly Statement** PDFs (`Monthly_Statement*.pdf`) and **Form 1098** PDFs (`Yearly_Statement*.pdf`), renaming them cleanly (e.g., `newrez_YYYY-MM_monthly_statement.pdf`, `newrez_YYYY_form_1098.pdf`) inside `<imports_dir>/manual/newrez/`.
  3. For full multi-year payment history beyond the latest monthly statements, read `/payments/payment-history` strictly read-only from the DOM, omit zero-dollar `Inv Loan Purchase` / `Investor Loan Sale` rows, cancelling reversal pairs, and escrow-paid tax/insurance disbursements (record only `mortgage_payment` rows and set `escrow_includes_tax`/`escrow_includes_insurance` on `upsert_mortgage` so `real_estate.py` never double-counts), and persist verified rows via `manage_real_estate_asset(action="record_ledger_entries", ...)` with deterministic `external_ref: "newrez_<last4>_<YYYY-MM-DD>_<amount_total>"` after explicit user confirmation.
- **Save & Ingest:** Call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/newrez", portal_id="newrez")`. Both NewRez Monthly Statement PDFs (`mortgage_pdf`, matched by masked `...last4` loan suffix) and Form 1098 PDFs (`tax_doc_pdf`) auto-parse; any unmatched statement routes safely to `needs_review` for confirmation via `record_parsed_statement(...)`. A parsed document marks the configured `newrez` portal (and a same-id `browser_fallback` institution) fresh. Verify freshness with `get_real_estate_summary()` (`portals[]`) and `get_connections_status()`; if a row still shows stale (for example after setting up history only via `manage_real_estate_asset`), report it to the user rather than editing `ledger.db` directly.

### HOA Owner Portals (Account Ledger CSV & Assessment Statements)
- **Portal & VPN:** Save an `hoa` portal (`parser_hint: "hoa_statement"`) and link the property (`hoa_portal_id`, `hoa_paid_by: "owner_direct"`, `hoa_billing_frequency`). Pause for manual sign-in / MFA.
- **Read-Only Export:**
  1. Navigate strictly read-only to **Account History / Ledger**, **Statements**, or **Billing History** (NEVER click Make a Payment or Auto-Draft).
  2. Export the multi-year **Account Ledger CSV** (preferred) or download **Assessment / Statement PDFs**.
- **Save & Ingest:** Save into `<imports_dir>/manual/<portal_id>/` and call `ingest_documents(source="browser_download", folder_path="<imports_dir>/manual/<portal_id>", portal_id="<portal_id>")`. The HOA CSV parser deduplicates paired Charge + Payment rows so dues are never double-counted and classifies special assessments separately as `hoa_assessment`.
