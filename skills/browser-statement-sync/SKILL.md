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

Detailed portal-specific export paths, file-naming rules, parser quirks, and escrow/deduplication guardrails live in [`references/institution-recipes.md`](references/institution-recipes.md). Read the matching section before starting a portal session:

- **Brokerage, Retirement & Banking:**
  - **Guideline 401(k) / Gusto Retirement** — `dc_participant_transaction_list.csv`, `dc_participant_annual_summary.csv`, Quarterly Statement PDFs (auto-splits Pre-tax & Roth)
  - **Ally Bank** — Quicken `.qfx` per account (rename from `transactions.qfx`)
  - **Bank of America** — Microsoft Excel Format `.csv` per account (rename deposit `stmt.csv` with account type + last 4 digits; CDs via PDF `needs_review`)
  - **Charles Schwab** — Per-account Positions CSV, History CSV, and Equity Award Center PDFs
  - **T. Rowe Price** — Transaction History CSV (with optional `include_account_types`/`exclude_account_types`), Holdings, and Quarterly/Year-End PDFs
  - **ClickTrade / ClickTrader (ES)** — Open Positions CSV (`Posiciones_*.csv`), Audit Balance XLSX (`AuditRequest_*.xlsx`), and YTD Transactions XLSX (`Transactions_*.xlsx`)
- **Real Estate, Mortgages & HOA:**
  - **AppFolio Owner Portal** — View-in-Browser Owner Statement PDFs (avoid `.zip` packets), reserve-balance checksum verification
  - **Propertyware Owner Portal** — Single or consolidated multi-property Owner Statement PDFs & Owner Ledger CSVs
  - **Mortgage Servicers (Generic, Rosegate / ServiceMac, Rocket Mortgage, Provident Funding, NewRez)** — Payment History CSVs, Monthly Billing Statement PDFs, Form 1098 PDFs, and read-only DOM extraction guardrails (escrow double-count & monotonic balance protection)
  - **HOA Owner Portals** — Account Ledger CSV & Assessment Statements (paired Charge/Payment deduplication)
