# Financial Planner — Master Rebuild & Contributor Guide (`AGENTS.md`)

> **Authority & Scope:** This root `AGENTS.md` and the specifications in [`design/`](./design/) are the **complete, authoritative blueprint** for the `financial-planner` Antigravity plugin (also packaged for Claude Code via `.claude-plugin/`). An engineer or AI agent with no prior context MUST be able to rebuild the entire application from scratch solely from this file and `design/00`–`06`.
>
> **Separation from Runtime Plugin Rules:** [`rules/AGENTS.md`](./rules/AGENTS.md) is loaded globally by Antigravity whenever the plugin is enabled and contains **only lean runtime advisor guardrails** (strictly under 6 KB). Do NOT copy engineering build docs into `rules/AGENTS.md`. Keep both `AGENTS.md` and `rules/AGENTS.md` strictly under Antigravity's 24 KB per-file rule cap.

## 1. Non-Negotiable Architectural Invariants

1. **Strictly Read-Only (4-Layer Defense-in-Depth):**
   - Never implement brokerage order placement, order drafting, fund transfer, or payment initiation code in `server/`.
   - Any upstream official broker MCP client (IBKR, Robinhood, Schwab) MUST connect strictly **on demand** (never at startup) and enforce a **read-only tool allowlist**.
   - [`hooks/readonly_guard.py`](./hooks/readonly_guard.py) (registered in [`hooks.json`](./hooks.json)) MUST hard-`deny` any trade/order/transfer/payment tool call and `force_ask` any `gsheets mutate` or `gdrive mutate` shell call.
2. **Open-Source Zero-Leak Privacy:**
   - **Never** commit real user account names, balances, property addresses, spreadsheet IDs, Google Drive folder IDs, emails, OS user home paths, API keys, tokens, `.db`, `.env`, `.pem`, `.pdf`, or personal `profile.yaml` into git.
   - All personal state lives strictly outside the repo in `${PLUGIN_DATA}` (`profile.yaml`, `ledger.db`, `imports/`).
   - All API tokens, OAuth refresh tokens, and private keys live strictly in the OS Keyring via `financial_planner.secrets` (`keyring`).
   - All tests and demo mode (`--demo`) use strictly anonymized synthetic fixtures.
3. **VPN-Safe, Country-Partitioned, Once-Per-Day On-Demand Sync:**
   - The MCP server MUST start cleanly with **zero outbound network requests** so offline and international travel exploration works reliably.
   - Every institution belongs to a user-configured `country_group` (`US`, `ES`, `EU`, `GLOBAL`, etc.). Sync runs strictly on demand per country or per institution, supports an opt-in IP-country pre-flight check, and skips institutions synced within the last 24 hours unless `force=True`.
4. **Local-First Deterministic Analytics:**
   - All math (net worth, FX attribution, TWR/XIRR, Sharpe/Sortino/Beta/Alpha, rebalancing, wash-sale checks, amortization, Monte Carlo) executes deterministically in Python (`server/src/financial_planner/engines/`), never via LLM mental arithmetic.
5. **Doc-Synchronized Changes (No Drift):**
   - Every PR that adds or modifies a SQLite table, `profile.yaml` field, MCP tool, hook pattern, connector, financial formula, or UI tab MUST update the matching `design/*.md` file in the same branch.
   - **Merge-conflict-friendly Markdown style:** Prefer `###`/`####` subsections with nested bulleted lists (one behavior/item per line) over wide single-line Markdown table cells in `design/*.md`, and keep `design/06-testing-and-verification.md` at module-level scope (pytest docstrings are the authoritative per-test inventory).
   - Automated tests (`server/tests/test_docs_integrity.py`) verify rule-size budgets, broken links, table coverage, and MCP tool coverage on every run.

## 2. Clean-Room Specification Map (`design/`)

Read the relevant spec(s) before designing, implementing, or rebuilding any component:

| Spec Document | Authoritative Contents |
| :--- | :--- |
| [`design/00-architecture.md`](./design/00-architecture.md) | System topology, Antigravity plugin layout (`plugin.json`, `mcp_config.json`, `hooks.json`), `${PLUGIN_ROOT}`/`${PLUGIN_DATA}` paths, single-file MCP App CSP rules, global registration (`~/.gemini/config/plugins.json`), and clean-room rebuild sequence. |
| [`design/01-security-and-readonly.md`](./design/01-security-and-readonly.md) | Exact `PreToolUse` JSON stdin/stdout contract, denylist/gate regexes, OS Keyring namespace contract, zero-leak repo scanner rules, and human-in-the-loop browser-fallback security invariants. |
| [`design/02-data-model.md`](./design/02-data-model.md) | Complete canonical SQLite DDL (`schema.sql`), migration strategy, `${PLUGIN_DATA}/profile.yaml` Pydantic schema, `ingested_documents` deduplication keys (`external_id` + `modified_time` + `sha256`), account deduplication groups, and `--demo` seed data spec. |
| [`design/03-connectors-and-sync.md`](./design/03-connectors-and-sync.md) | `BaseConnector` interface, VPN/country sync orchestrator & IP pre-flight check, 24h cache semantics, On-Demand Read-Only MCP Client (IBKR, Robinhood, Schwab), IBKR Flex XML, Schwab `GET`-only Dev API, Enable Banking PSD2/XS2A AIS, SimpleFIN/Plaid (and deprecated Teller), Linked Google Drive (`gdrive readonly` + standalone OAuth), PDF/CSV/OFX parsers (AppFolio, Propertyware, Broker, Mortgage, `1099`/`1098`), browser fallback, market data/benchmarks, and one-time Sheets bootstrap. |
| [`design/04-financial-engines.md`](./design/04-financial-engines.md) | Exact mathematical equations, edge cases, and algorithms for all 9 engines: Net Worth, Accounts & Holdings Overview, Portfolio Analyst & Benchmarks, Tax-Aware Rebalancer, Tax Planning & TLH, Spending & Cash Flow, Real Estate, Accumulation, and Retirement Drawdown. |
| [`design/05-mcp-contracts-and-ui.md`](./design/05-mcp-contracts-and-ui.md) | Complete MCP tool catalog (names, Pydantic args/returns, `content` vs. `structuredContent`, `visibility: ["app"]` tools, 1 MiB trajectory cap), `ui://financial-planner/dashboard.html` resource spec, `@modelcontextprotocol/ext-apps` host bridge, and 9-tab UI wireframe/state specs. |
| [`design/06-testing-and-verification.md`](./design/06-testing-and-verification.md) | Test pyramid, mathematical golden test vectors, mocked connector/MCP/PDF contracts, hook test matrix, CSP bundle assertions, zero-leak scan, and live Antigravity verification runbook. |

## 3. Repository Layout

```text
financial-planner/
├── AGENTS.md                   # This file (Master rebuild & contributor guide)
├── CLAUDE.md                   # Claude Code-only notes (imports this file)
├── REVIEW_CHECKLIST.md         # Living domain-specific code review checklist
├── .github/dependabot.yml      # Weekly Dependabot updates (uv, npm, github-actions)
├── .github/workflows/          # GitHub Actions CI (`ci.yml`), Visual-diffs cleanup (`visual-diffs-cleanup.yml`), Release (`release.yml`), & Claude Review (`claude-code-review.yml`)
├── rebuild.py                  # Cross-platform setup & post-pull rebuild script (Windows/macOS/Linux)
├── scripts/                    # Stdlib MCP launcher (`launch_mcp.py`), CI visual-diff helper (`ci_visual_diffs.py`), release packager (`build_release_bundle.py`) & installer (`install_plugin.py`)
├── design/                     # Complete clean-room rebuild specs (00..06)
├── .claude-plugin/             # Claude Code manifest + marketplace (inline MCP server & hooks; see design/00 §2.5)
├── plugin.json                 # Antigravity plugin manifest (name, logo, 3 suggestedPrompts)
├── mcp_config.json             # Local stdio MCP server launcher (uses ${PLUGIN_ROOT}, ${PLUGIN_DATA})
├── hooks.json                  # PreToolUse safety gate wiring
├── assets/logo.svg             # 128x128+ square icon with ~10% margin
├── rules/AGENTS.md             # Lean global runtime advisor guardrails (<= 6 KB)
├── hooks/readonly_guard.py     # Deterministic PreToolUse safety gate (Antigravity default; `--format claude`)
├── hooks/session_rules.py      # Claude Code SessionStart hook injecting rules/AGENTS.md
├── skills/<skill>/SKILL.md     # Progressive-disclosure advisor & sync workflows
├── server/                     # Python 3.12+ FastMCP server, SQLite ledger, connectors, engines, pytest suite
└── ui/                         # React + Vite + @modelcontextprotocol/ext-apps single-file MCP App + vitest suite
```

## 4. Exact Build, Test & Verification Commands (Windows, macOS, Linux)

### Prerequisites
- Python 3.12+ and `uv` (`uv --version`)
- Node.js 24.15+ and `npm` (`node --version`)

### One-Command Cross-Platform Setup & Post-Pull Rebuild
```bash
# New install or post-git-pull rebuild (Windows / macOS / Linux; also works via `python3 rebuild.py`, `./rebuild.py`, or `uv run rebuild.py`)
python rebuild.py

# Common workflows
python rebuild.py --pull                    # `git pull --ff-only` then rebuild
python rebuild.py --test                    # Rebuild + offline pytest & vitest suites
python rebuild.py --install-browsers --e2e  # Rebuild + Playwright Chromium all-tabs E2E suite
python rebuild.py --clean                   # Clean local .venv/node_modules/build outputs (never touches ${PLUGIN_DATA})
python rebuild.py --register                # Safely register checkout in ~/.gemini/config/plugins.json
python rebuild.py --check-only              # Read-only toolchain, bundle & registration check
```

### Manual Install & Build Commands
```powershell
# 1. Python server environment
cd server
uv sync --extra dev

# 2. Build single-file MCP App HTML -> server/src/financial_planner/ui_dist/dashboard.html
cd ..\ui
npm ci
npm run build
```

### Verify Everything (Run Before Every Review & Commit)
```powershell
# Python static analysis (ruff + mypy) and offline pytest suite (incl. Hypothesis, hook, docs-integrity & zero-leak)
cd server
uv run ruff check src tests ../hooks ../rebuild.py ../scripts
uv run mypy
uv run pytest -v

# UI unit tests, TypeScript check, CSP single-file bundle build, and Playwright Chromium E2E all-tabs suite
cd ..\ui
npm run test -- --run
npm run build
npx tsc -p e2e/tsconfig.json --noEmit
npx playwright install chromium   # one-time browser binary install
npm run test:e2e
```

### Interactive Local Demo-Data Harness
Launch the isolated loopback-only MCP App Host Harness (`http://127.0.0.1:8765/`) to inspect all 9 tabs, Light/Dark themes, `aux_pane`/`global` surfaces, and SEP-1865 JSON-RPC traffic against synthetic demo data without touching `${PLUGIN_DATA}` or OS Keyring:
```powershell
cd ui
npm run harness
```

### Fast UI Iteration (Dev Mode)
Set `FINANCIAL_PLANNER_UI_HTML` in `mcp_config.json` (or environment) to point at `server/src/financial_planner/ui_dist/dashboard.html` (or a custom dev build output) so reopening the side pane loads UI edits without restarting the MCP server.

### Verify Antigravity Plugin Discovery
Run `GetAllPlugins` against the local Antigravity Language Server (see `design/00-architecture.md#global-registration`) and verify `financial-planner` appears with `hooks: true`, `mcp: ["financial-planner_planner"]` (or configured key), expected skills, and zero collisions.

## 5. Development Workflow

- Develop every phase/feature in an isolated git worktree (`.worktrees/<slug>` on branch `feat/<slug>`), never directly on `main`.
- Update matching `design/*.md` docs alongside every code change.
- Run the full verification suite (`ruff`, `mypy`, `pytest`, `vitest`, `npm run build`, zero-leak check) — also enforced on every PR via [`.github/workflows/ci.yml`](./.github/workflows/ci.yml).
- Run a fresh independent pre-commit code review against [`REVIEW_CHECKLIST.md`](./REVIEW_CHECKLIST.md) before committing and opening a GitHub PR.
- When reviewing any PR (local or automated), audit the diff **and its downstream consumers** against [`REVIEW_CHECKLIST.md`](./REVIEW_CHECKLIST.md):
  - Trace changed DB columns, enums, `tx_type`, `account_type`, and `institution_id` values through every engine (`net_worth`, `accounts`, `analyst`, `spending`, `rebalancer`, `tax_planner`, `real_estate`) and the sync lifecycle (`deactivate_missing_institution_accounts`, `reset_overrides`).
  - Probe parsers, sniffers, regexes, and archive/file readers for negative-match isolation, keyword/surname collisions, EU/US numeric edge cases, OOM/XXE/traversal bounds, and idempotent re-import of blank or repeated rows.
  - Verify sign conventions, cent-level cross-engine reconciliation, primary-residence exclusion from rental NOI, and `NaN`/payload-budget guards.
  - Confirm tests genuinely fail if a new guard or condition is inverted.
- Every non-draft, non-Dependabot PR is also reviewed automatically by Claude Code via [`.github/workflows/claude-code-review.yml`](./.github/workflows/claude-code-review.yml) (`anthropics/claude-code-action@v1` + `code-review` plugin, anchored by [`CLAUDE.md`](./CLAUDE.md) & [`REVIEW_CHECKLIST.md`](./REVIEW_CHECKLIST.md)). It needs the Claude GitHub App installed and a `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` repository secret; it is advisory and does not replace the local verification suite.

## 6. Cutting a Release

[`.github/workflows/release.yml`](./.github/workflows/release.yml) builds, tests, and publishes an immutable GitHub Release on every 3-part semver tag `vX.Y.Z` (never 2-part tags like `v1.0` — both the workflow trigger `v*.*.*` and `parse_semver` require `MAJOR.MINOR.PATCH`):

1. **Bump version in lockstep (`X.Y.Z`) across all 7 files** on a clean branch from `origin/main`:
   - `plugin.json` (`"version"`)
   - `.claude-plugin/plugin.json` (`"version"`)
   - `server/pyproject.toml` (`[project].version`)
   - `server/src/financial_planner/__init__.py` (`__version__`)
   - `server/uv.lock` — run `cd server && uv lock` (do **not** pass `--offline` so locked dependency pins don't regress, and verify `git diff server/uv.lock` only bumps `financial-planner-mcp`)
   - `ui/package.json` (`"version"`) and `ui/package-lock.json` (root `"version"` and `packages[""].version`)
2. **Verify locally before tagging:**
   - Build UI and verify bundle parity: `cd ui && npm run build`, then `python scripts/build_release_bundle.py --expect-tag vX.Y.Z --output-dir release-dist`.
   - Validate the generated zip: `agy plugin validate --strict release-dist/financial-planner-vX.Y.Z-plugin.zip` (must pass with 0 errors, 0 warnings), then delete temporary `release-dist/`.
   - Run `ruff`, `mypy`, and `pytest` (`test_plugin_manifests.py`, `test_updater.py`, `test_release_bundle.py`, `test_docs_integrity.py`, `test_zero_leak.py`).
3. **Commit, push `main`, and push the annotated tag:**
   - Commit (`chore(release): bump version to X.Y.Z`), merge/push to `main`, then create and push an annotated tag: `git tag -a vX.Y.Z -m "Release vX.Y.Z" && git push origin vX.Y.Z`.
4. **Verify GitHub Release:** Confirm the `Release Plugin Bundle` workflow succeeds and publishes all 5 assets (`financial-planner-vX.Y.Z-plugin.zip`, `financial-planner-vX.Y.Z.mcpb`, `dashboard-vX.Y.Z.html`, `install_plugin.py`, and `SHA256SUMS.txt`).
