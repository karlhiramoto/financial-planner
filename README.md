# Financial Planner — Antigravity Plugin

An open-source, **strictly read-only**, local-first personal wealth planner plugin for **Google Antigravity**.

It pairs a local Python MCP server + SQLite ledger with an interactive **Antigravity Side-Pane Dashboard (MCP App)** docked alongside your Antigravity chat window, letting you discuss asset allocation, rebalancing, benchmark performance, tax-loss harvesting, multi-currency spending, real estate, and retirement drawdown while keeping **100% of your financial data private on your machine**.

## Key Principles

1. **Strictly Read-Only (4-Layer Defense-in-Depth):**
   - Protocol/API read-only scopes (IBKR Flex, Enable Banking AIS-only, SimpleFIN, Schwab `GET`-only, read-only tool allowlists for official broker MCP clients).
   - Deterministic Antigravity `PreToolUse` safety hook (`hooks/readonly_guard.py`) that hard-blocks trade/order/payment/transfer tools and gates `gdrive mutate` / `gsheets mutate`.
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

## Quick Start

### 1. Build the MCP App UI and Install Server Dependencies

```powershell
# Install Python server dependencies
cd server
uv sync

# Build the single-file MCP App dashboard bundle
cd ..\ui
npm install
npm run build
```

### 2. Try Demo Mode (No Accounts Required)

Start the server with `--demo` or invoke `load_demo_data` from chat / the Connections tab to load an anonymized multi-currency sample portfolio (`USD` + `EUR`, brokers, banks, primary residence + rentals, and target allocation) and explore every tab immediately.

### 3. Register Globally in Antigravity

Add an entry to `~/.gemini/config/plugins.json` pointing at the parent folder of this repository with `include_only`:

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

[MIT](./LICENSE)
