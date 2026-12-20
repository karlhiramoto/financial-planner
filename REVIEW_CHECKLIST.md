# Financial Planner — Code Review Checklist

Living, domain-specific review checklist used by both local pre-commit specialist reviewers (`feature-pr-workflow`) and automated GitHub PR reviews (`CLAUDE.md` / `claude-code-review.yml`). Whenever an external or post-push review catches a generalizable bug class, add a concise 1-line check here in the follow-up commit.

---

## 1. Strictly Read-Only, Privacy & Security

- [ ] **No write/execution surfaces:** Zero brokerage order placement/drafting, fund transfer, or payment initiation paths in `server/` or `ui/`; upstream MCP clients connect strictly on demand and enforce a read-only allowlist.
- [ ] **Hook integrity:** `hooks/readonly_guard.py`, `hooks.json`, and `.claude-plugin/plugin.json` (`--format claude`, `uv run --quiet --no-config --offline --no-sync --directory "${CLAUDE_PLUGIN_ROOT}/server" python -I` isolated from user `<cwd>/.venv`/`VIRTUAL_ENV`/`PYTHONPATH`, exact `plugin_financial-planner_planner` local-server isolation, silent allow, fail-closed `ask` on malformed/unknown payloads) still hard-`deny` trade/transfer tools and `force_ask` on `gsheets mutate` / `gdrive mutate` and malformed stdin.
- [ ] **Zero-leak hygiene:** No real names, IBANs, emails, Drive/Sheet IDs, OS user home paths, tokens, keys, `.db`, `.env`, or raw personal statements anywhere in tracked files, fixtures, logs, or error warnings; always redact secrets/PII *before* truncating error or preview strings (so truncation cannot slice a token or pull a half-sliced token inside the cut window), gate unstructured PII patterns (cards/spaced SSNs) with Luhn/label anchors against PDF table-row collisions, and scope repo scanners to `git ls-files`.
- [ ] **Hostile file/archive bounds:** CSV/XLSX/PDF/OFX/XML parsers enforce explicit size/entry/uncompressed/row/column/sheet caps, reject BOM-aware UTF-8/UTF-16/UTF-32/NUL `DOCTYPE`/`ENTITY`, reject ZIP/path traversal (`posixpath.normpath`), and isolate archive/file-read errors from SQLite write transactions.
- [ ] **Network & harness guards:** Remote HTTP clients pin allowed hosts/schemes (SSRF protection) and redact credentials from error messages; local harness enforces loopback `Host` pinning and CSRF guards on `POST /api/*`.

## 2. Downstream Blast-Radius & Database / State Lifecycle

> **Rule:** Never review a schema, enum, `tx_type`, `account_type`, or `institution_id` change in isolation. Grep for **all readers** across `server/src/financial_planner/`.

- [ ] **Transaction-type consumer audit:** Any new or remapped `tx_type` / `category` has been traced through `engines/analyst.py` (Modified Dietz TWR/XIRR external cashflow classification), `engines/spending.py` (burn rate & internal/FX transfer pairing), `engines/tax_planner.py` (wash-sale / DRIP / realized gains), and `engines/real_estate.py`.
- [ ] **Sync-safe user overrides & deactivation survival:** Newly imported or auto-attached accounts preserve `display_name`, `account_type_locked`, `institution_locked`, and `origin_institution_id` across `upsert_account()`, `deactivate_missing_institution_accounts()`, and `update_account_metadata(reset_overrides=True)` — including deleted non-`statement_imports` origins, legacy `origin_institution_id IS NULL` rows, and combined `reset_overrides=True` + explicit `institution_id`.
- [ ] **Idempotent schema migrations:** Any `schema.sql` change migrates cleanly and idempotently from v1 → v2 → v3 → current (including partial/early-version databases) with explicit migration tests.
- [ ] **Re-import & dedup safety:** Re-ingesting the same document (or re-running a sync) is idempotent; `ingested_documents` deduplication keys and `dedup_group` shadow-account exclusions do not double-count holdings, cash, or transactions.
- [ ] **Extended-history sync resilience & quota safety:** Multi-page / extended-lookback connectors backfill once per consent (switching to incremental overlap syncs thereafter and remembering bank-rejected lookback ceilings until SCA/config reset), preserve already-fetched booked pages on mid-pagination 429/5xx errors without sweeping pending rows, and match both `design/03` and `design/05` when exposing new UI form fields.

## 3. Parsers, Sniffers, Tickers & Adversarial Inputs

- [ ] **Negative-match isolation:** Every broker/bank header sniffer or filename/folder heuristic has negative tests proving generic CSVs/XLSXs and non-positions exports (e.g., dividend/cash CSVs sitting in the same broker folder) are **not** misclassified, and statement matchers keep inactive/sold entities in disambiguation pools before single-candidate fallbacks so deactivating 1 of 2 entities cannot collapse a 2 → 1 fallback onto the surviving active entity.
- [ ] **False-positive keyword & collision guards:** Free-text alias, ticker, or asset-class matchers reject bare surnames/ambiguous tokens (e.g., `"Roth"`, `"Ira"`, `"Retirement"`, `"ETR:xnys"`, `"BATS:LON"`, unmapped ETFs/ETNs/ETPs/CEFs defaulting safely to `"Uncategorized"` rather than `"Single Stock"`).
- [ ] **Numeric, currency & locale edge cases:** Number parsers handle EU vs. US separators, rounded EU-thousands text (`"25.000 EUR"` vs `"0.500 EUR"` vs `"1.250.000"`), Excel scientific notation, `-0.0` clamping to `+0.0`, and reject malformed or conflicting signs (`"(-2.000 EUR)"`, `"-(2.000 EUR)"`, `"--100"`, `"1.2.3"`).
- [ ] **Table & row anomalies:** Parsers handle preamble rows, duplicate headers (first-column-wins), blank rows, summary/total/placeholder rows (`"--"`, `"–"`), settlement vs. instrument currency precedence, and repeated same-account rows (summed rather than silently overwritten; mismatched-currency duplicates warned without PII).
- [ ] **Cross-OS portability:** Path and folder-name logic works identically on Windows (case-insensitive NTFS, backslashes, CamelCase folder names) and Linux/macOS.

## 4. Financial Math & Accounting Semantics

- [ ] **Cross-engine reconciliation:** `compute_accounts_overview()` broker, bank cash, credit-card debt, and standalone-loan totals match `compute_net_worth_summary()` to the exact cent, including `dedup_excluded_accounts` nickname parity (`display_name` → `name`); drawdown starting buckets never silently drop negative net cash / excess credit-card debt via `max(0.0, cash)` (cascade deficits across liquid/remaining buckets with pro-rata basis adjustment and never resurrect wiped-out assets via gross fallbacks).
- [ ] **Primary vs. rental isolation:** Primary residence equity and costs are strictly excluded from rental NOI, Cap Rate, Cash-on-Equity ROE, and DSCR.
- [ ] **Cross-engine reconciliation:** `compute_accounts_overview()` broker, bank cash, credit-card debt, and standalone-loan totals match `compute_net_worth_summary()` to the exact cent, including `dedup_excluded_accounts` nickname parity (`display_name` → `name`).
- [ ] **Primary vs. rental isolation & single-payer cashflow parity:** Primary residence equity and costs are strictly excluded from rental NOI, Cap Rate, Cash-on-Equity ROE, and DSCR; rental debt service/expenses must be modeled with a single payer across PM statements (`debt_service`/`owner_draw`), `property_ledger_entries`, and rental-tagged bank transactions (never deducted from `owner_draw` AND debited again from the owner's bank account).
- [ ] **Sign & lot conventions:** Liabilities, withdrawals, withholding taxes, same-day reversal/rebooking pairs, and contract-scaled instruments (options/bonds vs. bond ETFs) use consistent signs and carry-forward-safe prices.
- [ ] **Numerical & payload safety:** Zero `NaN`/`Infinity` leaks (`allow_nan=False`), `open_financial_dashboard` payload `< 200 KB`, `app_get_dashboard_state` payload `< 1 MiB`, and model-facing lists bounded (e.g., `holdings_limit_per_account`).
- [ ] **Fallback parity & residual-cash reconciliation:** Skipping live spot quotes on out-of-window/unquoteable holdings must still route them through bounded offline fallback (consistent with disabled/offline mode), and double-count guards must adjust inferred residual cash strictly by the newly priced delta rather than zeroing real uninvested cash.
- [ ] **Multi-currency FX fallback, migration & parameter-override hygiene:** Uncached fallback display-currency FX rates (`as_of == "fallback"`) must still surface transparent warnings in `convert_to_usd` (and never drive uncached cross-currency transfer pairing), primary-ticker FX fetches (e.g., `USDJPY=X`) must isolate exceptions before falling back (`JPYUSD=X`), single-sided legacy spend migrations must preserve exact currency/amount (so FX stress stays active), and currency-only overrides without an explicit amount must convert from the source currency rather than reusing the raw magnitude unconverted.

## 5. MCP Contracts, UI / CSP & Documentation Sync

- [ ] **API & UI parity:** `SERVER_API_VERSION == EXPECTED_SERVER_API_VERSION`, `REQUIRED_APP_TOOLS`, and `KNOWN_LOCAL_TOOL_RE` in `ui/src/lib/dashboardContract.ts` stay synchronized (`test_docs_integrity.py`), alongside `ui/src/types.ts` (`test_demo_harness_contract.py`) and `app_*` `visibility: ["app"]` metadata (`test_mcp_protocol.py`).
- [ ] **Single-file CSP & host surfaces:** Built `dashboard.html` stays `< 2 MiB` with zero external `http(s)` scripts/stylesheets, runs inside a `null`-origin sandboxed iframe, and gates chat/link buttons cleanly on `hostCapabilities` (`aux_pane` vs. `global`).
- [ ] **Async chat handoff hygiene:** `bridge.sendMessage` triggers pass integer/slug IDs rather than untrusted external filenames (or sanitize Unicode control/bidi/line-separator characters and validate `http:`/`https:` URLs), guard against re-entrant double-clicks (`aria-busy`/`aria-disabled`), stay synchronized with live enabled/disabled state, and drop late-settling status/error updates across `live` ↔ `demo` mode switches.
- [ ] **Sort-key & cell-label parity:** Client-side table comparators share normalization/timestamp/label helpers with the rendered table cells (avoiding raw-vs-normalized drift) and capture a single reference `nowMs` per sort pass when evaluating time-relative tiers.
- [ ] **UI-vs-backend rounding parity:** When a backend engine rounds a reported input (e.g., `round(fx_stress, 2)`) and the UI compares local/filter inputs against the returned report for staleness, compare parsed finite numbers with explicit rounding tolerance (and normalize on submit) rather than raw `String(...)` equality, guarding blank strings (`Number("") === 0`) and `-0`.
- [ ] **Spec & rule-size hygiene:** Matching `design/00`–`06` docs are updated in the same branch; root `AGENTS.md < 24 KB` and `rules/AGENTS.md < 6 KB`.

## 6. Test Quality & Mutation Mindset

- [ ] **Anti-tautology check:** For every critical guard, branch, or precedence rule added, verify that removing or inverting it causes at least one test to fail.
- [ ] **Property & metamorphic coverage:** Non-trivial parsers, normalizers, and stateful repository flows are backed by Hypothesis property-based tests (fuzzing, idempotency, row-order invariance, state-machine invariants) in addition to targeted unit regressions.
- [ ] **Deterministic verification clean:** `ruff check`, `mypy`, `pytest`, `vitest`, `npm run build`, `npx tsc -p e2e/tsconfig.json --noEmit`, and (when UI/harness is touched) Playwright `test:e2e` all pass offline with zero warnings/errors.
