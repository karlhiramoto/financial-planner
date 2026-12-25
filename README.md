<div align="center">
  <img src="./assets/logo.svg" alt="Financial Planner" width="88" height="88" />
  <h1>Financial Planner</h1>
  <p><strong>Your Private, Strictly Read-Only AI Wealth Planner</strong></p>
  <p>
    Unify all your US &amp; EU brokers, banks, credit cards, real estate, and tax lots in one local SQLite ledger —
    paired with a <strong>9-tab interactive dashboard</strong> and <strong>deterministic Python analytics</strong>
    inside <strong>Google Antigravity</strong>, <strong>Claude Desktop</strong>, and <strong>Claude Code</strong>.
  </p>
  <p>
    <em>Zero cloud uploads. Zero trade permissions. 100% open-source.</em>
  </p>

  <p>
    <a href="./LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-0D9488?style=flat-square" alt="Apache 2.0 License" /></a>
    <img src="https://img.shields.io/badge/Posture-Strictly_Read--Only_(4--Layer)-0F766E?style=flat-square" alt="Strictly Read-Only" />
    <img src="https://img.shields.io/badge/Privacy-100%25_Local_SQLite_+_OS_Keyring-1E293B?style=flat-square" alt="100% Local Privacy" />
    <img src="https://img.shields.io/badge/Works_With-Antigravity_%7C_Claude_Desktop_%7C_Claude_Code-334155?style=flat-square" alt="Works with Antigravity, Claude Desktop, and Claude Code" />
    <img src="https://img.shields.io/badge/Try_Now-Zero--Account_Demo_Mode-D97706?style=flat-square" alt="Zero-Account Demo Mode" />
  </p>

  <p>
    <a href="#why-financial-planner">Why Financial Planner?</a> ·
    <a href="#visual-tour-9-interactive-dashboard-tabs">Screenshots</a> ·
    <a href="#what-you-can-ask-your-ai">Example Prompts</a> ·
    <a href="#supported-connectors--statement-parsers">Supported Connectors</a> ·
    <a href="#try-it-in-60-seconds">Quick Start</a> ·
    <a href="#documentation--clean-room-rebuild-specs">Architecture</a>
  </p>
</div>

<br />

<p align="center">
  <img src="./assets/screenshots/overview.png" alt="Financial Planner — Multi-Currency Net Worth & Overview Dashboard (Demo Mode)" width="100%" />
  <br />
  <sub><em>Multi-currency USD/EUR Net Worth, stacked history, organic vs. FX attribution, and institution drill-downs — rendered locally from built-in anonymized Demo Mode data.</em></sub>
</p>

---

## Why Financial Planner?

Cloud wealth trackers charge $100+/year, upload your entire financial life to third-party servers, or shut down overnight. Spreadsheets collapse the moment you juggle USD &amp; EUR accounts, tax lots, wash-sale windows, and rental properties. And handing an AI agent live brokerage credentials is terrifying without hard technical guardrails.

**Financial Planner fixes all three:**

- **Mathematically Deterministic — Never LLM Mental Math:** Every TWR, XIRR, Sharpe/Sortino ratio, drawdown curve, wash-sale window, mortgage amortization schedule, and Monte Carlo retirement path runs in **9 audited Python engines**. The AI explains tradeoffs, flags blind spots, and models *"what if?"* scenarios — without ever hallucinating a number.
- **4-Layer Strictly Read-Only Security:**
  1. **Protocol Read-Only Scopes:** IBKR Flex XML, Enable Banking PSD2 AIS-only, Schwab `GET`-only API, Plaid read-only endpoint allowlist, SimpleFIN read-only bridge, and strict read-only tool allowlists for official remote broker MCPs.
  2. **Deterministic `PreToolUse` Safety Hook:** [`hooks/readonly_guard.py`](./hooks/readonly_guard.py) hard-denies any trade, order, transfer, or payment tool call and gates `gdrive mutate` / `gsheets mutate` in both Antigravity and Claude Code.
  3. **Zero Execution Code:** No order-placement, transfer, or payment-initiation code exists anywhere in the local MCP server.
  4. **Always-On Advisor Guardrails:** [`rules/AGENTS.md`](./rules/AGENTS.md) frames every rebalancing, TLH, and withdrawal plan strictly as a **human-executable checklist**.
- **100% Local &amp; Zero-Leak by Design:** Your SQLite ledger (`ledger.db`), config (`profile.yaml`), and imported statements (`imports/`) live **outside git** in `${PLUGIN_DATA}`. All API tokens, OAuth refresh tokens, and private keys live exclusively in your **OS Keyring** (macOS Keychain, Windows Credential Manager, or Linux Secret Service) — never in chat, never in `.env`, never in git.
- **Built for Global &amp; Cross-Border Wealth:**
  - Instant **USD / EUR** toggle with organic growth vs. FX attribution.
  - **VPN-Safe, Country-Partitioned On-Demand Sync:** Zero background polling at startup. Sync `US`, `ES`, `EU`, or `GLOBAL` on demand with an optional IP-country pre-flight check and 24-hour freshness cache, then explore everything **100% offline from anywhere in the world**.
  - **Cross-Border Tax Awareness:** US IRS §1091 ±30-day wash-sale checks (including IRA/Roth permanent disallowance risk per Rev. Rul. 2008-5), exact Spain ±2-calendar-month anti-application rule, plus FBAR, PFIC (Form 8621), and Modelo 720 watchpoints.

---

## Visual Tour (9 Interactive Dashboard Tabs)

Every tab below runs as a single-file, zero-external-request MCP App docked right beside your Antigravity or Claude Desktop chat window — or standalone in your browser via `npm run harness`. *(All screenshots use built-in synthetic Demo Mode data.)*

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="./assets/screenshots/analyst.png" alt="Portfolio Analyst & Benchmarks" width="100%" />
      <br />
      <strong>Portfolio Analyst &amp; Benchmarks</strong> — TWR, XIRR, CAGR, Volatility, Sharpe, Sortino, Max Drawdown &amp; underwater curve, Alpha/Beta/Correlation vs. S&amp;P 500, Nasdaq-100, MSCI World, MSCI Europe, AGG &amp; 60/40, plus Portfolio X-Ray (weighted MER fee drag, dividend yield &amp; single-stock concentration alerts).
    </td>
    <td width="50%" valign="top">
      <img src="./assets/screenshots/tax.png" alt="Tax Planning & Tax-Loss Harvesting" width="100%" />
      <br />
      <strong>Tax Planning &amp; Tax-Loss Harvesting</strong> — Open taxable lot TLH scanner with cross-account US IRS §1091 (±30d, incl. IRA/Roth permanent disallowance risk) and Spain (±2-month) wash-sale checks, non-substantially-identical ETF swap pairs, Roth conversion ladder, tax-gain harvesting, and ingested <code>1099</code>/<code>1098</code> summaries.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="./assets/screenshots/real_estate.png" alt="Real Estate Portfolio & Mortgages" width="100%" />
      <br />
      <strong>Real Estate &amp; Mortgages</strong> — Strictly isolates Primary Residence equity from income-producing rentals. Tracks NOI, Cap Rate, Cash-on-Equity ROE, LTV, DSCR, mortgage amortization &amp; payoff dates, and AppFolio/Propertyware owner PDFs with reserve-balance checksum verification and clickable Google Drive provenance.
    </td>
    <td width="50%" valign="top">
      <img src="./assets/screenshots/planning.png" alt="Financial Independence & Retirement Drawdown" width="100%" />
      <br />
      <strong>Accumulation &amp; Retirement Drawdown</strong> — Monthly surplus priority waterfall, mortgage paydown vs. invest comparison, RSU/single-stock diversification schedules, FI/Coast-FI trajectory, and seeded Monte Carlo retirement drawdown (<code>fixed_real</code>, Guyton-Klinger <code>guardrails</code>, <code>vpw</code>) with dual-currency spending, rental payoff step-ups, age-73 RMDs &amp; 1966/2000/2008/2022 crash stress tests.
    </td>
  </tr>
</table>

<details>
<summary><strong>Explore the other 4 dashboard tabs (Accounts &amp; Holdings, Allocation &amp; Rebalancing, Multi-Currency Spending, Connections &amp; VPN Sync)</strong></summary>
<br />
<table>
  <tr>
    <td width="50%" valign="top">
      <img src="./assets/screenshots/accounts.png" alt="Accounts & Holdings Overview" width="100%" />
      <br />
      <strong>Accounts &amp; Holdings</strong> — Unified search and filter across brokers, retirement, banks, and debt with inline category overrides, account-type locks, unrealized P&amp;L, and shadow-account deduplication.
    </td>
    <td width="50%" valign="top">
      <img src="./assets/screenshots/allocation.png" alt="Allocation & Tax-Aware Rebalancing" width="100%" />
      <br />
      <strong>Allocation &amp; Tax-Aware Rebalancing</strong> — Target vs. actual drift alerts and strictly read-only rebalancing checklists across <code>cash_only</code>, <code>tax_advantaged_first</code>, and <code>full_tax_aware</code> modes.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="./assets/screenshots/spending.png" alt="Banking & Multi-Currency Spending" width="100%" />
      <br />
      <strong>Multi-Currency Spending</strong> — USD/EUR monthly burn rate, savings rate, recurring subscription detection, ±3-day same-currency &amp; ±3% FX transfer/card-payoff deduplication, and one-click regex categorization triage.
    </td>
    <td width="50%" valign="top">
      <img src="./assets/screenshots/connections.png" alt="Connections & VPN-Safe Sync" width="100%" />
      <br />
      <strong>Connections &amp; VPN-Safe Sync</strong> — Country-partitioned on-demand sync buttons (<code>US</code>, <code>ES</code>, <code>GLOBAL</code>), IP pre-flight indicator, linked Google Drive folders, 180-day EU PSD2 SCA consent tracking, and one-click isolated Demo Mode toggle.
    </td>
  </tr>
</table>
</details>

---

## What You Can Ask Your AI

Financial Planner ships with **10 progressive-disclosure advisor &amp; sync skills** (`portfolio-analyst`, `portfolio-rebalancing`, `tax-planning`, `spending-analysis`, `real-estate-review`, `investment-planning`, `retirement-drawdown`, `sync-and-reconcile`, `gdrive-statement-sync`, `browser-statement-sync`). Try prompts like:

> *"Open my Financial Planner dashboard, summarize my net worth in EUR, and show how much of this quarter's change was market growth vs. EUR/USD FX."*
>
> *"Compare my portfolio against S&amp;P 500, Nasdaq-100, and 60/40 over 3 years, flag fee drag and single-stock concentration, and give me a cash-only rebalancing checklist for $15,000."*
>
> *"Scan my taxable lots for tax-loss harvesting opportunities under both US IRS §1091 and Spain's 2-month rule — flag any IRA/Roth DRIP wash-sale traps and suggest ETF swap pairs."*
>
> *"Sync new AppFolio owner statements and mortgage PDFs from my linked Google Drive folders, verify reserve checksums, and update my rental Cap Rate and ROE."*
>
> *"Model retiring at 52 with $5,500/mo + €3,200/mo living expenses, rental mortgage payoffs, Social Security at 67, age-73 RMDs, and stress-test against 1966, 2000, 2008, and 2022."*

---

## Supported Connectors &amp; Statement Parsers

### Live Brokerage Connectors (Strictly Read-Only)

| Institution / Provider | Region | Protocol / Mode | Read-Only Guarantee | Data Synced |
| :--- | :---: | :--- | :--- | :--- |
| **Interactive Brokers (IBKR)** | US / EU / Global | Flex Web Service XML (`ibkr_flex`) &amp; Official Remote MCP (`ibkr_mcp`) | Zero order endpoints in Flex; allowlisted read-only tools in MCP | Accounts, multi-currency cash, positions, tax lots, equity history, trades &amp; dividends |
| **Charles Schwab** | US | Individual Developer API (`schwab_api`, OAuth 2.0 PKCE) &amp; Official Remote MCP (`schwab_mcp`) | Strictly HTTP `GET`-only endpoints; zero `POST`/`PUT`/`DELETE` code | Brokerage &amp; IRA accounts, positions, cash balances, transactions &amp; quotes |
| **Robinhood** | US | Official Remote MCP (`robinhood_mcp`, built-in OAuth 2.1 PKCE + RFC 7591 DCR) | Hard-refuses every order/trade/preview/exercise tool | Equities, crypto &amp; options positions, tax lots, realized P&amp;L, banking &amp; credit card |

### Live Banking &amp; Credit Card Connectors (Strictly Read-Only)

| Provider | Region | Protocol / Tier | Read-Only Guarantee | Data Synced |
| :--- | :---: | :--- | :--- | :--- |
| **Enable Banking** | EU / EEA (2,500+ banks) | PSD2 / XS2A AIS (free Restricted Production tier for personal use) | Strictly AIS-only (`GET` balances/transactions + consent); zero PIS/payments code | Multi-currency checking/savings, credit cards, up to 730-day transaction history &amp; 180-day SCA tracking |
| **Plaid** | US / Canada | Hosted Link + Update Mode (free Trial tier up to 10 live connections) | Strict read-only endpoint allowlist; zero transfer or payment APIs | Checking, savings, credit cards, incremental `/transactions/sync`, investments &amp; liabilities |
| **SimpleFIN Bridge** | US / Canada | Read-only Bridge (`simplefin`) | Read-only Access URL (`GET /accounts` only) | Checking, savings, credit cards, brokerage holdings &amp; pending transactions |

<sub><em>Note: Legacy Teller.io (<code>teller</code>) is retained read-only for existing ledgers and marked discontinued following Teller's July 2026 API shutdown — use Plaid or SimpleFIN Bridge for US/CA connections.</em></sub>

### Cloud Documents, Market Data &amp; Fallback Workflows

| Source | VPN / Region | How It Works |
| :--- | :---: | :--- |
| **Linked Google Drive Folders** (`gdrive_folder`) | `GLOBAL` (No VPN) | Incremental `gdrive readonly` sync (zero-config via Antigravity's `gdrive` plugin, or standalone `drive.readonly` OAuth) with `fileId` + `sha256` deduplication and clickable source-document provenance links. |
| **Yahoo Finance Market Data &amp; FX** (`market_data`) | `GLOBAL` (No VPN) | Daily holding prices, multi-currency FX rates, and historical benchmarks (S&amp;P 500, Nasdaq-100, MSCI World, MSCI Europe, AGG, 60/40) with offline last-known-price fallback. |
| **Google Sheets Bootstrap** (`sheets_bootstrap`) | `GLOBAL` (No VPN) | Optional one-time read-only import of historical net worth &amp; holdings spreadsheets (including TMOAP-style layouts). |
| **Guided Browser Statement Sync** (`browser_fallback`) | Per-portal | Human-in-the-loop workflow for portals without APIs/MCP (pauses strictly for manual login/MFA/CAPTCHA; ingests downloaded statements locally). |

### Built-in Offline Deterministic Statement Parsers

Drop files into `${PLUGIN_DATA}/imports/` or link a Google Drive folder — Financial Planner auto-detects and parses them locally with zero cloud OCR:

- **Brokers, Retirement &amp; Equity Awards:**
  - **Interactive Brokers** — Activity Statement CSV &amp; Flex Query XML
  - **Charles Schwab** — Positions CSV, Transaction History CSV &amp; **Equity Award Center (EAC)** RSU/ESPP PDF &amp; CSV
  - **ClickTrade / Saxo** — Positions CSV (Spanish &amp; English) + Audit Balance &amp; Transactions `.xlsx` workbooks
  - **T. Rowe Price** — Holdings &amp; Transaction History CSV (with automatic IRA/Roth/401k account grouping)
  - **Guideline 401(k)** — Statement PDF &amp; Transaction/Holdings CSV
  - **Santander Pension** — Pension Plan Statement PDF
  - **Vanguard &amp; Generic US/EU Brokers / Banks** — CSV, TSV, and OFX/QFX (SGML 1.x &amp; XML 2.x)
- **Real Estate, Property Managers, Mortgages &amp; HOA:**
  - **AppFolio** — Single-property &amp; consolidated multi-property Owner Statement PDFs (summary &amp; ledger layouts) + CSV, with automatic reserve-balance checksum verification
  - **Propertyware** — Single-property &amp; consolidated multi-property Owner Statement PDFs + CSV
  - **Mortgage Servicers** — Monthly Mortgage Statement PDFs &amp; multi-year Payment History CSVs (monotonic principal updates)
  - **HOA Portals** — HOA Statement PDFs &amp; Account Ledger CSVs (charge/payment deduplication &amp; special assessment detection)
- **Tax Forms:**
  - **IRS Tax PDFs** — `1099-DIV`, `1099-INT`, `1099-B`, `1099-CONSOLIDATED`, and `1098` (SSN/TIN stripped automatically)

---

## Try It in 60 Seconds

Works on **macOS, Windows, and Linux**.

### Option A: Zero-Build Install for Google Antigravity (Recommended — No Node.js or Git Required)

Requires only **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/). Downloads a SHA-256-verified pre-built plugin bundle (with the single-file dashboard UI already compiled) straight from GitHub Releases into `~/.gemini/config/plugins/financial-planner/` (auto-discovered by Antigravity — no manual `plugins.json` edit required):

**macOS / Linux:**
```bash
curl -fsSLO https://github.com/karlhiramoto/financial-planner/releases/latest/download/install_plugin.py
python3 install_plugin.py
rm -f install_plugin.py
```

**Windows (PowerShell):**
```powershell
Invoke-WebRequest -Uri https://github.com/karlhiramoto/financial-planner/releases/latest/download/install_plugin.py -OutFile install_plugin.py
python install_plugin.py
Remove-Item install_plugin.py
```

*(Every published GitHub Release also lists `install_plugin.py` in `SHA256SUMS.txt`. The installer automatically pre-warms `${PLUGIN_DATA}/venv` with `uv sync --frozen --no-dev` so first Antigravity startup connects cleanly without download timeouts; behind a strict corporate firewall that blocks `files.pythonhosted.org` and requires a configured `uv.toml` mirror, pass `--use-system-uv-index`. Ensure `uv` is on your system `PATH` — e.g. `/opt/homebrew/bin` or `~/.local/bin` — and on macOS/Linux ensure `python` is also on `PATH` for Antigravity's `PreToolUse` safety hook, e.g., `python-is-python3` on Debian/Ubuntu or a `python -> python3` symlink on macOS.)*

**After installing:** reload/restart Google Antigravity (or toggle the plugin on under **Customizations → Plugins**), then open **Financial Planner** from the side-pane `+` menu or left sidebar and click **Load Isolated Demo Data** to explore. Future updates are **one click** in **Connections → Plugin Version & Updates** (with automatic 24h GitHub Releases checks in Live Mode that can be toggled off anytime; server startup and Demo Mode stay zero-network).

### Option B: Clone &amp; Build Locally (Contributors / Custom Builds)

Requires **Python 3.12+**, [`uv`](https://docs.astral.sh/uv/), and **Node.js 24.15+** (or pass `--fetch-ui` to download the verified pre-built dashboard HTML without Node.js).

> **Runtime virtualenv note:** Antigravity launches the MCP server through the stdlib-only [`scripts/launch_mcp.py`](./scripts/launch_mcp.py) (sharing validation with `financial_planner.runtime` via `server/src/financial_planner/_data_dir.py`), which points `UV_PROJECT_ENVIRONMENT` at `${PLUGIN_DATA}/venv` (keeping `${PLUGIN_ROOT}` read-only) for installed plugins and falls back safely to `~/.local/share/financial-planner/venv` (or `%LOCALAPPDATA%\financial-planner\venv`) with a stderr notice when `${PLUGIN_DATA}` expands to `""` (e.g., checkouts loaded via `~/.gemini/config/plugins.json`, avoiding `/venv` errors), while `rebuild.py` manages `server/.venv` for local tests and Claude Code. Explicit non-placeholder invalid data paths (relative paths, dangling/unmounted symlinks, filesystem roots, bare `$HOME`) fail loudly instead of silently redirecting to the default ledger. On first Antigravity launch in `plugins.json` mode (or after upgrading from an older checkout), `uv` will populate `<data_dir>/venv` once from its cache (or PyPI if uncached), so the first connect may take longer on a cold cache. Deleting `<data_dir>/venv` safely resets only the runtime virtualenv without touching `ledger.db` or `profile.yaml`.

#### 1. Clone &amp; Build

```bash
git clone https://github.com/karlhiramoto/financial-planner.git
cd financial-planner
python3 rebuild.py   # or `python rebuild.py` on Windows
```

#### 2. Preview Demo Mode Instantly in Your Browser (No Accounts Needed)

Launch the isolated local demo harness to click through all 9 tabs with realistic anonymized multi-currency data — zero API keys, zero setup:

```bash
cd ui && npm run harness
# Opens http://127.0.0.1:8765/ with isolated synthetic Demo Mode data
```

#### 3. Register Globally in Google Antigravity

Safely merge this checkout into `~/.gemini/config/plugins.json` without overwriting existing plugins:

```bash
python3 rebuild.py --register   # or `python rebuild.py --register` on Windows
```

Then open **Financial Planner** from Antigravity's side-pane `+` menu, the left sidebar, or one of the plugin's starter prompts — and click **Load Isolated Demo Data** (or ask *"load demo data"*) to start exploring with your AI advisor.

<details>
<summary><strong>Common <code>rebuild.py</code> flags &amp; manual build commands</strong></summary>

```bash
python3 rebuild.py --pull                   # Run `git pull --ff-only`, then rebuild
python3 rebuild.py --fetch-ui               # Download SHA-256-verified prebuilt UI (no Node.js needed)
python3 rebuild.py --register               # Register checkout in ~/.gemini/config/plugins.json
python3 rebuild.py --test                   # Rebuild + run offline pytest & vitest suites
python3 rebuild.py --install-browsers --e2e # Rebuild + install Chromium + run Playwright E2E suite
python3 rebuild.py --clean                  # Clean local .venv/node_modules/build outputs (never touches ${PLUGIN_DATA})
python3 rebuild.py --check-only             # Read-only check of toolchains, built bundle & registration
```

Manual equivalent commands:

```bash
cd server && uv sync --frozen --extra dev
cd ../ui && npm ci && npm run build
```

</details>

### Option C: Install in Claude Code

Requires **Python 3.12+**, [`uv`](https://docs.astral.sh/uv/), and `git` (no Node.js required; the Claude Code plugin uses chat tools without the dashboard). Clone the repository, sync the Python environment for the offline safety hooks (skip `uv sync` if you already ran `python3 rebuild.py` in Option B), and register its native Claude Code plugin (`.claude-plugin/`):

```bash
git clone https://github.com/karlhiramoto/financial-planner.git
uv --directory ./financial-planner/server sync --frozen
claude plugin marketplace add ./financial-planner
claude plugin install financial-planner@financial-planner

# Or test directly for a single session without installing:
claude --plugin-dir ./financial-planner
```

In Claude Code you get all MCP tools, all 10 namespaced skills (`/financial-planner:<skill>`), runtime guardrails (injected via `SessionStart`), and the exact same deterministic `PreToolUse` read-only safety gate. The interactive dashboard does not appear from the plugin; use Option D for it. In Claude Code, start with `load_demo_data`, ingest statements (`ingest_documents`, `import_sheets_bootstrap`, `manage_real_estate_asset`), or point `FINANCIAL_PLANNER_DATA_DIR` at an existing private data directory.

### Option D: Install in Claude Desktop (With the Dashboard)

See the full 9-tab dashboard beside your conversation, in both the **Chat** and **Code** tabs of the Claude Desktop app. Requires [`uv`](https://docs.astral.sh/uv/); no Git or Node.js needed.

#### 1. Install

1. Download `financial-planner-vX.Y.Z.mcpb` from the [latest release](https://github.com/karlhiramoto/financial-planner/releases/latest).
2. In Claude Desktop, open **Settings → Extensions** and drag the file in.
3. Leave **Private data folder** empty to use the default folder, which the Claude Code plugin also uses. To see the data you already have in Antigravity, choose its data folder instead.

The first start downloads Python packages, so it can take a minute.

#### 2. Try it with demo data

In a new chat, send these one at a time:

1. *"Load the Financial Planner demo data"*
2. *"Open my Financial Planner dashboard"*

The dashboard opens beside the chat. If you see a small net worth card instead, click **Open dashboard**. If you only get text, ask again: Claude can miss the dashboard on the first request of a new chat.

Check for the **Demo Mode** badge at the top. Demo data is turned on separately in the Chat and Code tabs, and turns off when you restart Claude Desktop.

#### 3. Use your own data

1. Ask *"Switch Financial Planner to live data"*.
2. Open the dashboard's **Connections** tab to add banks, brokers, or a Google Drive folder. Enter credentials there, **never in the chat**; they go to your OS Keyring.
3. Ask questions such as *"How far am I from my target allocation?"*, or use the buttons in the dashboard to send a question to the chat.

Your ledger and credentials stay on your computer. The figures Claude reads to answer you, including the totals when it opens the dashboard, are sent to Claude as part of the conversation.

#### Good to know

- **Safety:** the server has no trading, transfer, or payment code. The extra `PreToolUse` safety hook and the advisor skills come only with the Claude Code plugin (Option C), and the hook never runs in the Chat tab.
- **Using Options C and D together** works on the same data, but the Code tab lists the tools twice.
- **Updating:** download the new `.mcpb` and install it the same way. Your data is kept.
- **Restoring a backup** is refused while another Financial Planner window is syncing. Wait for the sync to finish and try again.
- **Not supported:** the terminal and VS Code versions of Claude Code cannot show the dashboard. Use Option C there for text answers.

---

## Documentation &amp; Clean-Room Rebuild Specs

Every architecture detail, SQLite table, math formula, MCP tool schema, safety hook contract, and test vector is documented in:

- [AGENTS.md](./AGENTS.md) — Master rebuild &amp; contributor guide
- [design/00-architecture.md](./design/00-architecture.md) — Topology, plugin packaging, CSP &amp; build runbook
- [design/01-security-and-readonly.md](./design/01-security-and-readonly.md) — 4-layer read-only &amp; zero-leak privacy spec
- [design/02-data-model.md](./design/02-data-model.md) — Complete SQLite DDL, `profile.yaml` schema &amp; demo fixture spec
- [design/03-connectors-and-sync.md](./design/03-connectors-and-sync.md) — VPN sync, official MCP clients, Open Banking, Drive &amp; PDF parsers
- [design/04-financial-engines.md](./design/04-financial-engines.md) — Exact formulas for all 9 deterministic engines
- [design/05-mcp-contracts-and-ui.md](./design/05-mcp-contracts-and-ui.md) — MCP tool contracts, `ext-apps` bridge &amp; 9-tab UI spec
- [design/06-testing-and-verification.md](./design/06-testing-and-verification.md) — Test pyramid, golden math vectors &amp; smoke tests

## Disclaimer

This software provides personal financial analytics and modeling for educational and planning purposes only. It is **not** investment, tax, or legal advice, and it cannot execute trades or move money. Always verify material tax, investment, or cross-border filing decisions with a qualified professional.

## License

Copyright 2026 Karl Hiramoto. Licensed under the [Apache License, Version 2.0](./LICENSE).
