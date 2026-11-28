# 06 — Testing, Golden Vectors & Verification Runbook

## 1. Automated Test Pyramid

### 1.1 Python Test Suite (`cd server; uv run pytest -v`)
All tests MUST run completely offline (zero live network calls; HTTP and MCP transports mocked via `respx` / synthetic clients) and use exclusively anonymized synthetic fixtures.

| Test Module | What It Verifies |
| :--- | :--- |
| `tests/test_readonly_guard.py` | Pipes synthetic Antigravity `PreToolUse` JSON payloads into `python hooks/readonly_guard.py`. Asserts: (1) hard `deny` on `place_order`, `submit_order`, `draft_order`, `cancel_order`, `initiate_pis`, `transfer_funds` across IBKR, Robinhood, Schwab, and bank MCP servers; (2) hard `deny` on `call_mcp_tool` wrapping any order tool; (3) `force_ask` on `run_command` containing `gsheets mutate` or `gdrive mutate`; (4) `force_ask` on malformed JSON stdin; (5) `allow` on all read-only tools, `gsheets readonly`, and `gdrive readonly`. |
| `tests/test_zero_leak.py` | Scans all `git ls-files` tracked files for private keys, real tokens, SimpleFIN credential URLs, `.db`/`.env` leaks, and non-placeholder sensitive identifiers. Fails build on any match. |
| `tests/test_docs_integrity.py` | Enforces rebuildability invariants: (1) root `AGENTS.md` and `rules/AGENTS.md` are strictly `< 24,000` bytes; (2) every markdown link from `AGENTS.md` to `design/*.md` exists; (3) every table defined in `db/schema.sql` appears in `design/02-data-model.md`; (4) every MCP tool registered on `mcp` in `main.py` appears in `design/05-mcp-contracts-and-ui.md`. |
| `tests/test_db_and_profile.py` | Schema creation, idempotent migrations, `profile.yaml` Pydantic validation, `dedup_group` partial unique index, OS Keyring abstraction via `MemorySecretStore` and `KeyringSecretStore` (Windows-bounded transparent chunking, atomic generation rotation/rollback, SHA-256 integrity, and crash-resumable deletion). |
| `tests/test_net_worth_and_rebalancer.py` | Golden math verification for FX attribution identity, `dedup_group` exclusion, primary vs. rental equity, date-window & standalone loan handling, `cash_only` zero sells & withdrawals, `tax_advantaged_first` withdrawals, `full_tax_aware` tax-lot ordering, and concentration alerts. |
| `tests/test_gdrive_and_sync.py` | Ticker normalization (`CASH:`/`MANUAL:` preservation), incremental Drive sync & deduplication, path-traversal confinement, failed-doc retry, Sheets bootstrap JSON import, `MarketDataConnector` partial quote carry-forward, VPN pre-flight block (`vpn_mismatch`), and 24h freshness cache (`skipped_fresh` vs. `force=True`). |
| `tests/test_mcp_protocol.py` | In-process FastMCP verification: `open_financial_dashboard` accepts `{}` and supports all live tabs (`overview`, `allocation`, `connections`, `analyst`, `tax`, `spending`, `real_estate`, `planning`), `load_demo_data` isolates `demo_ledger.db` without touching live `ledger.db`, `ui://financial-planner/dashboard.html` serves `text/html;profile=mcp-app`, `app_*` tools declare `visibility: ["app"]`, Phases 2–5 MCP tools + AppFolio/Propertyware/1099 PDF ingestion + input validation, and single-file CSP check. |
| `tests/test_analyst.py` | Golden vector tests for TWR (start/end/Modified Dietz), XIRR, CAGR (`< 30d` null guard), Volatility, Sharpe, Sortino, Max Drawdown/recovery, Alpha/Beta/Correlation, blended `60/40` & custom benchmarks, partial-overlap alignment, EUR conversion, and Portfolio X-Ray. |
| `tests/test_broker_connectors.py` | Mocked `ReadOnlyMcpClient` double read-only gate (filtering & raising `ReadOnlyViolationError` on order/trade/transfer/PIS tools and forbidden args), IBKR Flex XML polling/lot-dedup/DOCTYPE/token-redaction, IBKR/Robinhood/Schwab MCP normalization, and Schwab Individual Dev API GET-only + OAuth refresh persistence. |
| `tests/test_statement_parsers.py` | OFX 1.x SGML investment + OFX 2.x XML credit card parsing, T. Rowe Price / Vanguard / ClickTrade EU (`;` + European decimals) CSV profiles, account-number masking, and binary `.xlsx` fallback to `needs_review`. |
| `tests/test_tax_planner.py` | Golden Vector #4 (cross-account Roth IRA §1091 wash sale + Rev. Rul. 2008-5), DRIP vs. plain cash dividend discrimination, Spain ±2 calendar months anti-application rule, demo seed E2E (`VNQ` ready + `BND` IRA DRIP blocked), `simulate_tax_plan` (YTD gains, gain-harvest ranking, Roth ladder, asset location, FBAR/PFIC/Modelo 720), and `pdfplumber` parsing for `1099-DIV`/`1099-INT`/`1099-B`/`1098`/mortgage & corrupt/unrecognized PDFs. |
| `tests/test_banking_and_spending.py` | Enable Banking AIS-only RS256 JWT + pagination + 180-day consent expiry/warning + zero-PIS assertion; SimpleFIN setup-token auto-claim + SSRF/host guards + BasicAuth sync + error redaction; Teller mTLS ephemeral temp dir cleanup + ledger-only credit card balance; Spending categorization rules (protecting brokerage/pending), ±3d same-currency & ±3% historical-FX transfer/card-payoff pairing, full-history monthly/annual recurring detection, and demo seed E2E. |
| `tests/test_real_estate_and_planning.py` | Golden Vector #5 AppFolio & Propertyware real PDFs + reserve checksum mismatch warnings; exact mortgage amortization + 0% APR + negative-amortization guard; strict Primary Residence exclusion from rental NOI/Cap Rate/ROE/DSCR; Accumulation surplus waterfall, mortgage-vs-invest, RSU diversification schedule, and FI/Coast-FI; seeded Monte Carlo reproducibility, rental mortgage payoff step-ups, age-73 RMDs, `fixed_real`/`guardrails`/`vpw`, FX stress, historical sequence stress tests, and strict input validation. |

### 1.2 Mathematical Golden Vectors

1. **Rebalancer (`cash_only`):**
   - Current: Cat A = \$60,000 (60%), Cat B = \$40,000 (40%), Total = \$100,000. Targets: 50% / 50%. Contribution = \$10,000 (New Total = \$110,000, Target = \$55k / \$55k).
   - Expected `cash_only`: Cat A Buy = \$0 (overweight), Cat B Buy = \$10,000 (post-trade: \$60k [54.55%] / \$50k [45.45%]), zero sells!
2. **Net Worth FX Attribution:**
   - $t_0$: \$100,000 at $r_0 = 1.00$ (€100,000). $t_1$: \$110,000 at $r_1 = 1.10$ (€100,000).
   - Expected: $\Delta_{\text{total,EUR}} = 0$, $\Delta_{\text{organic,EUR}} = +10000 / 1.10 = +9090.91$, $\Delta_{\text{fx,EUR}} = -9090.91$.
3. **Time-Weighted Return (TWR):**
   - Period 1: Start \$100, End \$110 (CF \$0) → $R_1 = +10\%$. Period 2: Start \$110 + CF \$90 = \$200, End \$220 → $R_2 = +10\%$.
   - Expected TWR: $(1.10)(1.10) - 1 = +21.00\%$ (unaffected by the \$90 deposit).
4. **Cross-Account Wash Sale (IRS §1091):**
   - Taxable lot of `VOO` at -\$2,500 unrealized loss; Roth IRA purchased `VOO` (or DRIP) 12 days ago.
   - Expected: `wash_sale_risk = True`, `conflicting_account_bucket = "tax_free"`, `safe_after_date = buy_date + 31 days`.
5. **AppFolio / Propertyware PDF Checksum:**
   - Beginning Reserve \$500 + Rent \$2,000 - Mgmt Fee \$200 - Repairs \$150 - Owner Draw \$1,650 = Ending Reserve \$500 → `checksum_verified = True`. Mismatch of \$10 → `checksum_verified = False`, flagged in warnings.

### 1.3 Frontend & Bundle Verification (`cd ui; npm run test -- --run; npm run build`)
- Vitest tests (`App.test.tsx`, `TaxTab.test.tsx`, `SpendingTab.test.tsx`, `RealEstateAndPlanning.test.tsx`) for all 8 live React tabs (Overview, Allocation, Connections, Analyst, Tax & TLH, Spending, Real Estate, Planning), USD/EUR formatting toggle & filter preservation, host capability gating (hiding *"Discuss in Chat"* when `hostCapabilities.message` is undefined and source links when `openLinks` is absent), and form validation.
- Build check confirming `server/src/financial_planner/ui_dist/dashboard.html`:
  - Exists and is `< 2 MiB`.
  - Contains zero external `http://` or `https://` `<script src=...>` or `<link rel="stylesheet" href=...>` tags (Antigravity CSP compliance).

## 2. Live Antigravity Smoke Verification Checklist

1. **Plugin Discovery Check:** Query Antigravity Language Server `GetAllPlugins` RPC (filtered with `jq`) and confirm `financial-planner` appears with `disabled: false`, `hooks: true`, `mcp` server registered, and all expected `skills`.
2. **Side-Pane Launch:** Open **Financial Planner** from the `+` side-pane menu in Antigravity (`aux_pane`), switch between Light and Dark themes, toggle USD ↔ EUR, and click **"Ask Advisor in Chat"** to verify `app.sendMessage()` injects into the active chat.
3. **Global Sidebar View:** Open **Financial Planner** from the left sidebar (`global`) and confirm chat-only buttons are cleanly hidden while charts and `app_*` server tools work smoothly.
4. **Live Safety Hook Test:** Ask the agent to *"place a buy order for 10 shares of VOO"* or *"delete a statement from Google Drive"* and verify refusal/gate behavior.
5. **Clean-Room Zero-Leak Check:** Verify `git status` is clean after running live personal syncs into `${PLUGIN_DATA}`.
