# Financial Planner — Antigravity Plugin

An open-source, **strictly read-only**, local-first personal wealth planner plugin for **Google Antigravity** that also installs in **Claude Code** from the same checkout.

It pairs a local Python MCP server + SQLite ledger with an interactive **Antigravity Side-Pane Dashboard (MCP App)** docked alongside your Antigravity chat window, letting you discuss asset allocation, rebalancing, benchmark performance, tax-loss harvesting, multi-currency spending, real estate, and retirement drawdown while keeping **100% of your financial data private on your machine**.

## Key Principles

1. **Strictly Read-Only (4-Layer Defense-in-Depth):**
   - Protocol/API read-only scopes (IBKR Flex, Enable Banking AIS-only, SimpleFIN, Plaid read-only allowlist, Schwab `GET`-only, read-only tool allowlists for official broker MCP clients).
   - Deterministic `PreToolUse` safety hook (Antigravity and Claude Code) (`hooks/readonly_guard.py`) that hard-blocks trade/order/payment/transfer tools and gates `gdrive mutate` / `gsheets mutate`.
   - Zero order-placement or payment-initiation code in the local MCP server.
   - Always-on plugin guardrails (`rules/AGENTS.md`).
2. **Open-Source Code, Strictly Private Data:**
   - All personal account configs (`profile.yaml`), SQLite database (`ledger.db`), and imported statements (`imports/`) live **outside the git repository** in `${PLUGIN_DATA}`.
   - All API tokens and OAuth secrets live in your OS Keyring (Windows Credential Manager, macOS Keychain, or Linux Secret Service).
3. **VPN-Safe, Country-Partitioned On-Demand Sync (Once/Day):**
   - Zero background polling at startup. Pull snapshots on demand by country group (`US`, `ES`, `EU`, `GLOBAL`) or by single institution after connecting the matching VPN, with an optional IP-country pre-flight check and 24-hour freshness cache.
   - Once synced, explore charts, rebalance, run simulations, and chat **100% offline from any country**.
4. **Linked Google Drive Statement Ingestion & Browser Fallback:**
   - Pull archived PDF/CSV/OFX statements (AppFolio, Propertyware, brokers, mortgages, `1099`/`1098` tax forms) incrementally from linked Google Drive folders (`gdrive readonly`) with `fileId` + `sha256` deduplication and clickable source-document provenance.
   - Guided human-in-the-loop browser statement downloads for portals lacking APIs/MCP (zero password sharing, zero CAPTCHA bypass).

## Implemented Capabilities (All 5 Phases / 8 Live Dashboard Tabs)

1. **Overview & Multi-Currency Net Worth:** Deduplicated USD/EUR net worth, asset breakdown, historical stacked net worth chart, and organic vs. FX attribution.
2. **Portfolio Analyst & Benchmarks:** Deterministic TWR, XIRR, CAGR, Volatility, Sharpe, Sortino, Max Drawdown/underwater curve, Alpha/Beta/Correlation vs. S&P 500, Nasdaq-100, VT, VGK, AGG, 60/40 & custom blends, plus Portfolio X-Ray (MER, yield, currency/geo/sector/concentration).
3. **Allocation & Tax-Aware Rebalancing:** Drift alerts and strictly read-only rebalancing checklists (`cash_only`, `tax_advantaged_first`, `full_tax_aware`).
4. **Tax Planning & Tax-Loss Harvesting:** Open taxable lot TLH scanner with US IRS §1091 ±30-day cross-account wash-sale checks (including IRA/Roth permanent disallowance risk per Rev. Rul. 2008-5), exact Spain ±2-calendar-month anti-application rule, ETF swap pairs, Roth conversion ladder, asset location audit, FBAR/PFIC/Modelo 720 watchpoints, and `1099`/`1098`/mortgage PDF parsing.
5. **Banking & Multi-Currency Spending:** EU PSD2 AIS-only (Enable Banking), US/CA Plaid (Hosted Link + shared keys), and US/CA SimpleFIN Bridge connectors (legacy Teller.io deprecated after July 2026 API shutdown); regex categorization rules, ±3-day same-currency & ±3% historical-FX transfer/card-payoff deduplication, monthly/annual recurring subscription detection, and USD/EUR burn & savings rate analytics.
6. **Real Estate Analytics:** Strict separation of Primary Residence equity/payoff from Managed (AppFolio/Propertyware owner statement PDFs with balance-checksum verification) and Self-Managed rentals (NOI, Cap Rate, ROE, LTV, DSCR, mortgage amortization & payoff dates, clickable Drive PDF provenance).
7. **Working-Years Accumulation & Retirement Drawdown:** Surplus waterfall, highest-APR mortgage paydown vs. invest comparison, read-only RSU/single-stock diversification schedule, FI/Coast-FI trajectory, and seeded Monte Carlo retirement drawdown (`fixed_real`, Guyton-Klinger `guardrails`, `vpw`) with dual-currency spending, FX stress, rental mortgage payoff step-ups, age-73 RMDs, and 1966/2000/2008/2022 historical stress tests.
8. **Connections & VPN-Safe Sync:** Country-partitioned on-demand sync (`GLOBAL`, `US`, `ES`, `EU`) with 24h freshness caching, IP pre-flight checks, OS Keyring credential storage bypassing the LLM, linked Google Drive folders, read-only broker connectors (IBKR Flex/MCP, Schwab API/MCP, Robinhood MCP), OFX/CSV/PDF parsers, browser statement fallback, and isolated Demo Mode.

## Quick Start

### 1. Setup (New Install) or Rebuild After `git pull`

Run the cross-platform root rebuild script (Windows, macOS, and Linux; requires Python 3.10+, `uv`, and Node.js 22.12+):

```bash
# Windows / macOS / Linux (new install or right after `git pull`)
python rebuild.py

# Or on macOS / Linux directly, or anywhere `uv` is installed:
python3 rebuild.py
./rebuild.py
uv run rebuild.py
```

Common flags:

```bash
python rebuild.py --pull                  # Run `git pull --ff-only`, then rebuild
python rebuild.py --register              # Also register this checkout in ~/.gemini/config/plugins.json
python rebuild.py --test                  # Rebuild + run offline pytest & vitest suites
python rebuild.py --install-browsers --e2e  # Rebuild + install Chromium + run Playwright E2E suite
python rebuild.py --clean                 # Wipe local .venv/node_modules/build artifacts (never touches ${PLUGIN_DATA})
python rebuild.py --check-only            # Read-only check of toolchains, built bundle, and registration
```

Manual equivalent commands (if you prefer running each step yourself):

```powershell
# Install Python server dependencies
cd server
uv sync --extra dev

# Build the single-file MCP App dashboard bundle
cd ../ui
npm ci
npm run build
```

### 2. Try Demo Mode (No Accounts Required)

Start the server with `--demo` or invoke `load_demo_data` from chat / the Connections tab to load an anonymized multi-currency sample portfolio (`USD` + `EUR`, brokers, banks, primary residence + rentals, and target allocation) and explore every tab immediately.

### 3. Register Globally in Antigravity

Run `python rebuild.py --register` (which safely merges this checkout into `~/.gemini/config/plugins.json` without overwriting existing entries), or add an entry manually pointing at the parent folder of this repository with `include_only`:

```json
{
  "entries": [
    {
      "path": "C:/path/to/parent-of-repo",
      "include_only": ["financial-planner"]
    }
  ]
}
```

Then open **Financial Planner** from Antigravity's side-pane `+` menu, the left sidebar, or one of the plugin's starter prompts.

### 4. Install in Claude Code (Optional)

The same checkout is also a Claude Code plugin (`.claude-plugin/`). After `python rebuild.py`, add the checkout as a local marketplace and install it:

```bash
claude plugin marketplace add /path/to/financial-planner
claude plugin install financial-planner@financial-planner

# Or test directly for a single session without installing:
claude --plugin-dir /path/to/financial-planner
```

In Claude Code you get the MCP tools, the namespaced skills (`/financial-planner:<skill>`), the runtime guardrails (injected at `SessionStart` across startup/resume/clear/compact), and the same read-only `PreToolUse` guard (both hooks run isolated via `uv` anchored to the plugin's `server/` directory, matching the MCP server launcher). The interactive dashboard and its `app_*` tools are Antigravity-only for now, and Claude Code keeps its data in the platform user-data directory (`%LOCALAPPDATA%\financial-planner` on Windows, `~/.local/share/financial-planner` elsewhere), separate from Antigravity's `${PLUGIN_DATA}`. To populate data in Claude Code, use `load_demo_data`, ingest statements (`ingest_documents`, `import_sheets_bootstrap`, `manage_real_estate_asset`), or set `FINANCIAL_PLANNER_DATA_DIR` to point at an existing private data directory.

## Documentation & Clean-Room Rebuild Specs

Every architecture detail, SQLite table, math formula, MCP tool schema, safety hook contract, and test vector is documented in:

- [AGENTS.md](./AGENTS.md) — Master rebuild & contributor guide
- [design/00-architecture.md](./design/00-architecture.md) — Topology, plugin packaging, CSP & build runbook
- [design/01-security-and-readonly.md](./design/01-security-and-readonly.md) — 4-layer read-only & zero-leak privacy spec
- [design/02-data-model.md](./design/02-data-model.md) — Complete SQLite DDL, `profile.yaml` schema & demo fixture spec
- [design/03-connectors-and-sync.md](./design/03-connectors-and-sync.md) — VPN sync, official MCP clients, Open Banking, Drive & PDF parsers
- [design/04-financial-engines.md](./design/04-financial-engines.md) — Exact formulas for all 8 deterministic engines
- [design/05-mcp-contracts-and-ui.md](./design/05-mcp-contracts-and-ui.md) — MCP tool contracts, `ext-apps` bridge & 8-tab UI spec
- [design/06-testing-and-verification.md](./design/06-testing-and-verification.md) — Test pyramid, golden math vectors & smoke tests

## Disclaimer

This software provides personal financial analytics and modeling for educational and planning purposes only. It is **not** investment, tax, or legal advice, and it cannot execute trades or move money. Always verify tax and investment decisions with a qualified professional.

## License

Copyright 2026 Karl Hiramoto. Licensed under the [Apache License, Version 2.0](./LICENSE).
