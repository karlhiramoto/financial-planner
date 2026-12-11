# 06 — Testing, Golden Vectors & Verification Runbook

## 1. Automated Test Pyramid

### 1.1 Python Static Analysis & Test Suite (`cd server; uv run ruff check src tests ../hooks ../rebuild.py; uv run mypy; uv run pytest -v`)
All tests MUST run completely offline (zero live network calls; HTTP and MCP transports mocked via `respx` / synthetic clients) and use exclusively anonymized synthetic fixtures.

- **Static Analysis Gates (`server/pyproject.toml`):**
  - **`ruff check src tests ../hooks ../rebuild.py`** enforces `E`, `F`, `W`, `B` (bugbear), `S` (bandit security), `SIM`, and `UP` (pyupgrade) with targeted per-file exceptions for synthetic test fixtures.
  - **`mypy`** type-checks all Python modules in `src/financial_planner`, `../hooks/readonly_guard.py`, `../hooks/session_rules.py`, and `../rebuild.py` under Python 3.10+ (`check_untyped_defs`, `no_implicit_optional`, `warn_unused_ignores`, `warn_redundant_casts`).

#### Test Modules (Module-Level Scope)
> **Conflict-reduction convention:** Keep module entries concise and bulleted by high-level responsibility; individual test functions and docstrings inside `server/tests/` are the authoritative per-case inventory.

- **`tests/test_readonly_guard.py`**
  - Antigravity `PreToolUse` JSON contract (`deny` on trade/order/transfer/PIS/remote mutations and chat-supplied backup passphrases, `force_ask` on `gsheets`/`gdrive mutate`, local restore tools, and malformed JSON, `allow` on local read-only & non-destructive app tools).
- **`tests/test_readonly_guard_claude.py`**
  - Claude Code `PreToolUse --format claude` contract (`permissionDecision: "deny"` / `"ask"`, empty stdout for allowed tools so normal permission prompts apply, exact `plugin_financial-planner_planner` server matching, fail-closed Unicode/malformed-input guards).
- **`tests/test_session_rules.py`**
  - `hooks/session_rules.py` `SessionStart` injection of `rules/AGENTS.md` verbatim, missing-file fallback, 10k-char cap, and zero unexpanded `${PLUGIN_*}` / `${CLAUDE_PLUGIN_*}` placeholders in rules/skills.
- **`tests/test_host_mode.py`**
  - `create_server(host_mode="claude-code")` vs. `"antigravity"` tool/resource filtering (`app_*` and `ui://` omitted in Claude Code, `holdings_limit_per_account=25`, CLI `--host-mode` validation).
- **`tests/test_plugin_manifests.py`**
  - Parity between `plugin.json`, `.claude-plugin/plugin.json`, `marketplace.json`, `mcp_config.json`, `server/pyproject.toml`, `LICENSE`, `README.md`, and Claude Code hook launcher isolation.
- **`tests/test_backup_and_migration.py`**
  - Portable `.zip`/`.db` backup export, inspection, and import round-trips, `v0`..`v5` → `v6` auto-upgrades, `Scrypt + AES-256-GCM` credential encryption, chat-vs-app secret isolation, hostile archive/SQLite fuzzing, and SSRF URL validation.
- **`tests/test_zero_leak.py`**
  - Working-tree & `git ls-files` scanner rejecting private keys, tokens, credential URLs, `.db`/`.env` leaks, and tracked build/cache directories.
- **`tests/test_docs_integrity.py`**
  - Rebuildability invariants: `AGENTS.md` (< 24 KB) and `rules/AGENTS.md` (< 6 KB) size caps, link resolution, SQLite table coverage in `design/02`, MCP tool coverage in `design/05`, `SERVER_API_VERSION` / `REQUIRED_APP_TOOLS` / `KNOWN_LOCAL_TOOL_RE` parity with `ui/src/lib/dashboardContract.ts`, `readonly_guard.py` allowlist/force-ask parity, and `.github/dependabot.yml` / `claude-code-review.yml` CI invariants.
- **`tests/test_db_and_profile.py`**
  - SQLite schema creation and idempotent `v1`..`v6` migrations, `ticker_categories` & `raw_asset_class`/`source_category` overrides, Hybrid enum validation, `dedup_group` invariants, UTC-day demo seed snapshot dating, `profile.yaml` Pydantic validation, and `MemorySecretStore` / `KeyringSecretStore` chunked persistence.
- **`tests/test_net_worth_and_rebalancer.py`**
  - Golden math for Net Worth FX attribution, `dedup_group` exclusion, primary vs. rental equity, all 3 rebalancing modes (`cash_only`, `tax_advantaged_first`, `full_tax_aware`), untargeted categories, concentration alerts, and TMOAP Setup/Rebalancing parsers.
- **`tests/test_accounts_overview.py`**
  - Exact-cent reconciliation between `compute_accounts_overview()` and `compute_net_worth_summary()`, account nickname/type/institution lock & reset lifecycles, `v2` → `v6` migrations, and `get_accounts_overview` / `app_update_account` MCP round-trips.
- **`tests/test_gdrive_and_sync.py`**
  - Yahoo ticker normalization, Drive ingestion & path-traversal confinement, Sheets bootstrap, `MarketDataConnector` carry-forward, automatic `market_data_global` price unblocking & offline last-known-price fallback, VPN pre-flight (`vpn_mismatch`), and 24h freshness cache.
- **`tests/test_mcp_protocol.py`**
  - In-process FastMCP protocol verification across all model-facing and `visibility: ["app"]` tools, live `profile.yaml` reload, `demo` vs. `live` isolation, automatic price unblocking on ingestion/bootstrap, and single-file CSP bundle compliance.
- **`tests/test_live_profile_reload_tools.py`**
  - Reload-before-read ordering, `_lifecycle_lock` → `_profile_lock` lock ordering in `sync_sources`, end-to-end external `profile.yaml` edits across tax/planning/connections/sync and `app_*` profile-reading tools (including the H6 `gdrive_oauth` guard), `demo`-mode isolation, and corrupt-YAML graceful fallback.
- **`tests/test_analyst.py`**
  - Golden vector tests for TWR, XIRR, CAGR, Volatility, Sharpe, Sortino, Max Drawdown, Alpha/Beta/Correlation, blended `60/40` & custom benchmarks, and Portfolio X-Ray.
- **`tests/test_account_type_mapping.py`**
  - Cross-connector 401(k) / IRA / Roth account-type classification parity.
- **`tests/test_broker_connectors.py`**
  - `ReadOnlyMcpClient` double read-only gate, IBKR Flex XML & MCP, Schwab GET-only API & MCP, shared `asset_classification.py` taxonomy & provenance, and token redaction.
- **`tests/test_broker_mcp_connector.py`**
  - `ReadOnlyBrokerMcpConnector` contract for IBKR/Schwab MCP (allowlisted tool candidates and preference order, default vs. configured endpoint, health and `needs_consent` messages, source tag, redacted errors) and identity checks that `ibkr`/`schwab`/`robinhood` share `broker_snapshot`.
- **`tests/test_connector_safe_float.py`**
  - Cross-connector parity for `_safe_float` and `plaid._safe_optional_float` (non-finite/overflow/`Decimal`, boolean, `NaN`-sentinel default, and thousands-separator inputs).
- **`tests/test_util_connector_adoption.py`**
  - Parametrized identity checks that connector helper names (`_safe_float`, `_safe_optional_float`, `_mask_digits`, `CONTROL_CHAR_RE`, `_norm_currency`, `DEFAULT_FX_USD_PER_EUR`, the `gdrive_statements` PII patterns, and `sha256_file` in `gdrive_statements`/`sheets_bootstrap`) are the shared `util/` helpers, not private copies.
- **`tests/test_oauth_expiry.py`**
  - AST-verified stdlib-only leaf-module invariant and consumer adoption checks for `connectors/oauth.py`, shared expiry helpers (`parse_expires_at`, `token_needs_refresh`, `compute_expires_at`, `expires_at_to_iso`), cross-OS overflow/out-of-range guards, Schwab API adoption (valid non-default lifetimes, 401 retry recovery, and 30-minute fallback), and Robinhood/`tools/auth_flows.py` ISO expiry formatting.
- **`tests/test_robinhood_oauth_sync.py`**
  - Robinhood Official MCP OAuth 2.1 PKCE + DCR, host pinning, `{"data": ..., "guide": ...}` envelope unwrapping, `rhs_account_number` crypto scoping, read-only allowlist enforcement, and mode-switch isolation.
- **`tests/test_residual_cash_watch.py`**
  - `ResidualCashWatch` seed (`only_inst_id`, Plaid-only, exclusion & malformed-config guards), per-sync record/evict (institution-scoped eviction and persisted-ticker dedup), and reconcile (lowers inferred residual cash with `$0.00` floor, cross-currency FX conversion & missing-FX warnings, cross-day `as_of_date` advancement, sibling-account preservation, post-commit idempotency vs. rollback state retention, and dirty-only `config_json` writeback).
- **`tests/test_sheets_number_parsing.py`**
  - Google Sheets bootstrap `_clean_number` & `_infer_sheet_eu_locale` unit tests (EU/US/accounting/percentage/scientific/`US$`/NBSP/NNBSP formats, multi-dot & Euro-tagged EU thousands, `-0.0`/overflow/conflicting-sign/sentinel guards) plus end-to-end EU and US sheet import regressions for Net Worth totals, TMOAP holdings, and rebalancing targets.
- **`tests/test_statement_parsers.py`**
  - OFX/QFX, Schwab/ClickTrade/Vanguard/T. Rowe Price/generic broker CSVs, ClickTrade `.xlsx` OOXML security & parsing, mortgage/HOA/AppFolio/Propertyware CSVs, institution auto-attachment, and `needs_review` fallback.
- **`tests/test_bounded_statement_reads.py`**
  - Shared `read_bounded_text` hardening (`S_ISREG`, `fstat`, `read(limit + 1)` TOCTOU/growing-file guard, exact byte/UTF-8 boundaries, universal newlines, directory/FIFO rejection, invalid caps), delegation across OFX/QFX/broker/Guideline/property CSV parsers, and zero-PII size-cap notices in `needs_review` previews.
- **`tests/test_parser_common.py`**
  - AST-verified leaf-module invariant for `statement_parsers/_common.py` (zero sibling-parser or connector imports), explicit compatibility re-export identity in `broker_csv_ofx.py`, and direct `_common` import provenance across `guideline.py`, `mortgage_tax_pdf.py`, `property_statements.py`, and `clicktrade_xlsx.py`.
- **`tests/test_display_currency_validation.py`**
  - Display-currency validation parity across all 5 display-currency engines (`net_worth`, `analyst`, `accounts`, `spending`, `real_estate`: exact `ValueError` message on unsupported values, padded/lowercase normalization, `""`/`"   "`/`None` → `USD`, pre-snapshot rejection on `persist_snapshot=True`) and MCP-level strict vs. dashboard/real-estate clamping & `profile.base_currency` preservation.
- **`tests/test_util_engine_adoption.py`**
  - Identity and delegation checks that engine display-currency (`VALID_CURRENCIES`, `resolve_display_currency`), FX fallback (`DEFAULT_FX_USD_PER_EUR` and warning formatting), and bounded-integer (`validate_int_range`) guards use the shared `util/` helpers rather than private copies.
- **`tests/test_server_module_layout.py`**
  - Allowlist AST leaf-module guard (with anti-tautology cases and fresh-interpreter transitive-import check) confirming `constants.py` is stdlib-only and `tool_args.py` imports only stdlib + `.constants`; dynamic re-export identity checks (`main.py` + `backup.MAX_UPLOAD_ARCHIVE_BYTES`); parametrized valid/exact-error tests for all `tool_args` parsers and `resolve_spending_window`; AST + fresh-interpreter transitive-import guards (with anti-tautology cases) confirming `runtime.py` and `connections_payload.py` never import `main`/`tools`/`harness`, with `main.py` re-export identity checks for `AppRuntime`, `default_data_dir`, `resolve_data_dir_arg`, and `_credentials_present` plus repo-checkout rejection checks; and AST + per-group fresh-interpreter guards (with anti-tautology and allowed-import cases) confirming `tools/__init__.py` and every `tools/<group>.py` never import `main`, `harness`, or a sibling tool group, no unexpected subpackages live under `tools/`, `main.create_server` imports and calls each group's `register(...)` exactly once, and every relative import in a tool module (including function-local and bare-dot imports) resolves to a real module and imported name.
- **`tests/test_auth_flow_institution_guard.py`**
  - All six Enable Banking / Robinhood / Plaid start-complete `app_*` tools reject an unknown (whitespace-trimmed) or wrong-connector institution with the exact `Institution '<id>' not found.` / `uses connector '<type>', not '<expected>'.` messages, and `tools.auth_flows._require_institution` returns the matching row or raises for missing, blank and wrong-connector ids.
- **`tests/test_plaid_link_config_transition.py`**
  - Differential check of `tools.auth_flows._apply_plaid_link_to_config` against verbatim copies of the two former inline Plaid link-completion blocks (manual `public_token` and Hosted Link) across starting configs, item ids, environments, country codes and bank names, comparing the returned item-changed flag and the persisted `config_json` (key order included), plus direct cases for unchanged items, new or missing items, canonical vs. custom `api_base_url` on environment change, and stored bank name / country codes.
- **`tests/test_dashboard_refresh_bundle.py`**
  - `app_set_ticker_category`, `app_import_ticker_categories` and `app_reclassify_holdings` return their tool-specific keys followed by the shared refresh bundle (`accounts_overview`, `rebalancing`, `ticker_categories`, `available_categories`, in that order), with values equal to a fresh `compute_accounts_overview` / `compute_rebalancing_plan` for the requested currency and allocation filters on the demo ledger.
- **`tests/test_pending_auth_store.py`**
  - `PendingAuthStore` constructor validation, TTL expiry and purge, mode-scoped keys, eviction of the entry closest to expiry (never when replacing a non-oldest key), `validate`-before-busy ordering, failed validation taking no lease, stale/non-ASCII/`None`-token `commit`/`release` no-ops, `put` resetting lease and TTL, `discard`/`clear_mode`, plus exact-message, copy-isolation, and mode-scoped clearing (`clear_all_pending_auth` and `activate_demo_mode(reset=True)`) checks across all three `AppRuntime` wrappers (Enable Banking, Robinhood, Plaid).
- **`tests/test_sync_lease.py`**
  - `AppRuntime.sync_lease()` blocks lifecycle operations while held and always releases (normal exit, exception, task cancellation, failed profile reload, failed orchestrator build), stacks across overlapping leases, pins live/demo mode, non-zero epochs, repository and orchestrator, honours `reload_profile`, runs `SyncLease.run_if_current` under `_lifecycle_lock` only while held and current, and confirms all 4 write-heavy MCP tools acquire the lease with the expected `reload_profile` flag.
- **`tests/test_tax_planner.py`**
  - Golden Vector #4 (US IRS §1091 ±30d + IRA/Roth permanent wash-sale risk, Spain ±2-month rule), swap-pair category parity, `simulate_tax_plan` (Roth ladder, gain harvesting, FBAR/PFIC/Modelo 720), and `1099`/`1098`/mortgage PDF parsing.
- **`tests/test_banking_and_spending.py`**
  - Enable Banking AIS-only RS256 JWT & consent lifecycle, SimpleFIN setup-token claim & sync, legacy Teller compatibility, Spending categorization rules, property tagging, internal/FX transfer pairing, and recurring detection.
- **`tests/test_simplefin_account_lifecycle.py`**
  - SimpleFIN deactivation of accounts missing from clean responses (preserving `institution_locked` and other institutions' accounts), `dedup_group` primary reactivation invariants, and no deactivation on partial (`errors`, incl. non-list/whitespace), malformed `accounts`, or empty responses.
- **`tests/test_plaid_connector.py`**
  - Plaid read-only Hosted Link & Update Mode, host pinning, endpoint allowlist, `/accounts/get`, incremental `/transactions/sync` cursor & pending-to-posted lock preservation, and `/investments/holdings/get` zero-double-counting.
- **`tests/test_real_estate_and_planning.py`**
  - Golden Vector #5 AppFolio/Propertyware PDFs & reserve checksums, non-double-counting OpEx/Escrow/HOA/Debt composition, primary residence exclusion, mortgage amortization, Accumulation waterfall, and seeded Monte Carlo Retirement Drawdown.
- **`tests/test_connector_config.py`**
  - `main.py`, `backup.py`, `tools/institutions.py`, and `tools/real_estate.py` bind the shared `connector_config` contract objects and `validate_portal_url`, plus `validate_portal_url` acceptance and rejection cases.
- **`tests/test_demo_harness_contract.py`**
  - Parametrized 9-tabs × USD/EUR payload-budget & schema contract tests plus ASGI verification of `financial_planner.harness` (CSP, Host/CSRF guards, reset modes, offline VPN stub).
- **`tests/test_util_numbers.py`, `tests/test_util_dates.py`, `tests/test_util_text.py`, `tests/test_util_currency.py`, `tests/test_util_package.py`**
  - Shared `util/` helpers: AST-verified stdlib-only leaf-module invariant (with anti-tautology tests), input-validation and edge-case checks, Hypothesis property tests, and parity checks across every module-private copy they replace.
- **`tests/test_util_core_adoption.py`**
  - Parametrized identity and adoption checks across statement parsers, `backup`, `db/repository`, and `tools/` (`tools/dashboard.py`, `tools/institutions.py`, `tools/real_estate.py`) for shared `util.text` (`CONTROL_CHAR_RE`, `SSN_RE`, `EIN_RE`, `PII_LONG_DIGITS_RE`, `sha256_file`), `util.currency` (`DEFAULT_FX_USD_PER_EUR`, `SUPPORTED_DISPLAY_CURRENCIES`), and `util.dates` (`ISO_DATE_RE`), plus explicit anti-tautology pattern-pinning and match/non-match behavioral checks.
- **`tests/test_rebuild.py`**
  - Cross-platform `rebuild.py` toolchain probes, repo-confined `--clean`, lock/bundle checks, Antigravity & Claude Code hook smoke checks, safe `plugins.json` registration, `--check-only`, `--dry-run`, and `--pull` guards.
- **`tests/conftest.py`, `tests/factories.py`, `tests/test_factories.py`**
  - Shared fixtures (`ledger_repo`, `memory_secrets`, `live_app`, `demo_app`) and synthetic builders (`build_minimal_pdf`, `write_minimal_xlsx`, `generate_ephemeral_rsa_keypair`, `make_institution`, `make_account`, `FakeMcpSession`, `FakeSchemaMcpSession`, `make_mcp_factory`), with smoke tests. New tests import these instead of defining local copies.
- **`tests/test_property_invariants.py`**
  - Offline Hypothesis property-based, metamorphic, and stateful invariant tests for numeric/date parsers, `normalize_ticker_for_yahoo`, `infer_asset_category`, ClickTrade `.xlsx` invariance, and `AccountLifecycleStateMachine`.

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
- **Vitest Suites (`ui/src/tests/`):**
  - `App.test.tsx` & `HostBridge.test.tsx`: all 9 live React tabs, USD/EUR formatting toggle, `live` ↔ `demo` mode isolation, API v9 stale-server detection, host capability gating (`canMessage`/`openLinks`), and incomplete-payload guards.
  - `AccountsTab.test.tsx` & `AllocationTab.test.tsx`: Brokers/Banks hierarchy, filters, inline sync-safe `app_update_account`, `TickerCategoryManager` overrides/import/auto-categorize, untargeted categories, and Hamilton Largest Remainder target normalization.
  - `BackupRestoreCard.test.tsx` & `ConnectionsTableSort.test.tsx`: portable backup export/import/encryption UI, column-header sorting (`institutionTableSort.ts`), and Required Keys checklist.
  - `fixtures.ts` & `fixtures.test.ts`: shared synthetic test fixtures (`makeBridge`, `makeInstitution`, `makeConnections`, `currentServerFields`/`dashboardStateResult` reading `EXPECTED_SERVER_API_VERSION`/`REQUIRED_APP_TOOLS`, `deferred`, and deeply frozen synthetic `BACKUP_FILE` / `INSPECTION` backup fixtures); new UI tests import these instead of local copies.
  - `InstitutionLinkingGuide.test.tsx`, `RobinhoodOAuth.test.tsx`, `PlaidLink.test.tsx`, & `SyncStatusDrawer.test.tsx`: per-connector setup guides, OAuth/Hosted Link handshakes, and sticky bottom sync drawer states.
  - `RechartsReactCompat.test.tsx`: Recharts 2.x + React 19 `react-is` compatibility guard ensuring Fragment-wrapped `LineChart` and keyed-`React.Fragment` `BarChart` series render.
  - `TaxTab.test.tsx`, `SpendingTab.test.tsx`, & `RealEstateAndPlanning.test.tsx`: TLH wash-sale badges, spending triage & rule editor, real estate CRUD/period pills, and Monte Carlo planning controls.
  - `format.test.ts`: shared `ui/src/lib/format.ts` helpers (`resolveFx` single and multi-candidate fallback for zero/negative/non-finite rates, `formatPct` non-finite/rounded-zero/decimals guards, `formatLocalAmount` currency-trimming/non-finite/rounded-zero cases, `formatBytes` boundary and invalid-size guards, error-message, and stateless control-character cases) plus `types.ts` `formatMoney` finite-positive FX fallback.
  - `dashboardContract.test.ts`: shared `ui/src/lib/dashboardContract.ts` helpers (`App.tsx` re-export identity, `TAB_LABELS`/`EXPECTED_TAB_KEYS` parity, incomplete-payload message, tax/spending filter argument builders, `extractStructured` error/structured/JSON-text/raw fallbacks, `extractMissingServerTool` named and method-not-found cases, and `detectStaleServerPayload` current/old-version/missing-tool/legacy-shape/unknown outcomes).
  - `ModeReset.test.tsx`: App data-mode reset paths (Load Demo resets Real Estate period to `TTM`, preserves a non-default `12M` Spending window, and drops the Spending `category` filter; Switch to Live resets the period; a failed Switch to Live retains the `2025` period across tab navigation, shows its Retry banner, and resets to `TTM` on Retry; a `full` backup restore resets Real Estate period and drops Spending `category` while keeping `12M`; and a `connections_only` import keeps both).
  - `EnableBankingAuthFlow.test.tsx`: the Connections tab's Enable Banking SCA panel (configured / country-group / `ES` ASPSP country defaults, configured bank and redirect, heading focus and resets on row switch, Load Banks payload, busy state, datalist, server-echoed country, country edits clearing the list and failure feedback, consent-day validation, Step 1 trimmed payload with `null` redirect, server-omitted fallbacks, busy and double-submit guards, `canOpenLinks`-gated Open Bank Login with tab-banner failure, Step 2 blank-callback and double-submit guards, success feedback with accounts, expiry, banner focus and `onRefresh`, failure keeping the link and pasted callback, late Load Banks / Step 1 / Step 2 responses dropped after Close and reopen without unlocking the newer request, and late Step 2 responses dropped after another panel opening, Edit, a data-mode change, unmount, or a backup restore, in-flight deletes closing only their own institution's panel, and mutual exclusion with the Robinhood, Plaid, delete-confirmation and sync-helper panels).
  - `RobinhoodAuthFlow.test.tsx`: the Connections tab's Robinhood OAuth panel, complementing `RobinhoodOAuth.test.tsx` (configured/default redirect, clearing prior link/callback state on direct institution switch, heading focus, trimmed or `null` Step 1 redirect and server-omitted redirect fallback, Step 1/Step 2 busy state, `aria-busy`, double-submit and blank-callback guards, Step 1 clearing a pasted callback, prior-error clearing while pending on both steps, success feedback with uppercased country, focus and `onRefresh`, failure keeping the pasted callback, late responses and rejections dropped after close/reopen, a panel switch, a data-mode change, or unmount without clearing a newer busy state, Edit/in-flight target-deletion resets via `rhAuthTargetIdRef`, and mutual exclusion with the Enable Banking, Plaid, delete-confirmation and sync-helper panels).
  - `PlaidLinkFlow.test.tsx`: the Connections tab's Plaid Hosted Link panel, complementing `PlaidLink.test.tsx` (configured environment and Update Mode defaults, resets on row switch, Step 1/Step 2 payloads, busy state, `aria-busy` and cross-step locks, missing `hosted_link_url`, Environment and Update Mode control rules including non-default `sandbox` linked-environment preservation, link/feedback clearing and in-flight change guards, Step 2 prerequisites, trimmed manual token vs. `null`, link and repair success feedback with banner focus and `onRefresh`, failure keeping both link and token, late responses and rejections dropped after close without unlocking a newer Step 1, a row or panel switch, a data-mode change, unmount, a removed institution, lost credentials, Edit, an in-flight delete, or a backup restore, and mutual exclusion with the Enable Banking, Robinhood, delete-confirmation and sync-helper panels).
  - `ConnectionsCards.test.tsx`: the Connections tab's Linked Google Drive Statement Folders card (empty state and all 8 `parser_hint` options, folder table, link payload with trimmed input, default label, parser hint and recursion, blank-input guard, link/unlink `role="status"` and error feedback with prior-error clearing while pending and `onRefresh` only on success, and the shared `driveSyncPending` / re-entrancy lock across the `canMessage`-gated header button and `gdrive_folder` institution row) and Recent Ingested Documents & Provenance card (omitted when empty, parser/status/time columns, `canOpenLinks`-gated Open links, and open-failure feedback).
  - `SyncSession.test.tsx`: App backup-restore sync interactions and direct `useSyncSession` hook guard tests (a `full` backup restore clears a completed sync drawer while a `connections_only` import keeps it; a `full` restore during a running sync keeps the pending gate active until settlement while dropping the late completion and post-sync refresh; Dismiss focuses the header Refresh button once the Sync trigger has left the page; plus direct hook coverage for disconnected/server-tools-disabled error states, disabled/missing institutions, dismiss-while-running, unmount during in-flight sync, and updated `setErrorBanner` callbacks).
  - `MutationGuard.test.tsx`: App's shared mutation guard across all six mutation handlers, with the editing tabs and Overview stubbed (current responses apply without a refetch and return expected values; starting a mutation cancels an in-flight manual header refresh; a response missing its payload refetches; responses after a currency toggle, a newer mutation, or a Real Estate period change are discarded and refetch only the affected active tab; responses after a data-mode switch or unmount are dropped without a refetch; an account edit whose request currency differs from the display currency is stale; and each handler rejects with its own message when host server tools are disabled).
  - `LoadingCard.test.tsx`: shared `LoadingCard` markup parity with the previously inlined `fp-card`/`fp-muted` placeholder, ampersand text and HTML-escaped serialization, and exact `innerHTML` loading-card rendering across all 9 dashboard tabs when their required payload(s) are `null`.
  - `pem.test.ts`: shared `ui/src/lib/pem.ts` credential guards (256 KiB cap and control-character set, `*_pem` field detection, BOM/CRLF/CR normalization, `inspectPemBlocks` matching/mismatched/empty/whitespace-only/unterminated/encrypted blocks, BOM-less UTF-16 detection and 512-byte sampling cap, UTF-16LE/BE and UTF-8 BOM decoding with strict fatal-decode rejection, and `readFileBytes` `File.arrayBuffer` and `FileReader` load/error/abort/non-`ArrayBuffer` cleanup paths) using synthetic non-key PEM bodies.
  - `OverviewTab.test.tsx`: Overview FX fallback for EUR subtitle, converted EUR KPIs, and historical chart snapshots (`buildOverviewChartHistory`) across zero, negative, `NaN`, infinite, and valid payload/snapshot rates.
- **Single-File Bundle Check (`server/src/financial_planner/ui_dist/dashboard.html`):**
  - Exists and is `< 2 MiB`.
  - Contains zero external `http://` or `https://` `<script src=...>` or `<link rel="stylesheet" href=...>` tags (Antigravity CSP compliance).

### 1.4 Demo-Data All-Tabs E2E Test Harness

Bridges the real Python FastMCP server to the real built single-file React MCP App (`ui_dist/dashboard.html`) inside a real Chromium browser with zero outbound network traffic and strict isolation from personal state.

- **Local Isolated MCP App Host Harness (`financial_planner.harness`):**
  - Launch manually via `uv run --directory server financial-planner-harness --port 8765` or `cd ui; npm run harness` (binds strictly to loopback `127.0.0.1`; also runnable via `python -m financial_planner.harness`).
  - Instantiates the real `create_server(demo=True)` inside an ephemeral `tempfile.TemporaryDirectory(prefix="fp-demo-harness-")` (auto-cleaned on shutdown) with `MemorySecretStore()`, a mutable offline `_StubIpCountryChecker`, and deterministic offline stub `BaseConnector` overrides (`market_data`, `ibkr_flex`, `ibkr_mcp`, `schwab_api`, `schwab_mcp`, `robinhood_mcp`, `simplefin`, `plaid`, `enable_banking`, `teller`) so sync actions exercise the real `SyncOrchestrator` without outbound network calls. Strictly leaves `demo_seed.py`, live `${PLUGIN_DATA}/ledger.db` & `profile.yaml`, and OS Keyring untouched.
  - Exposes loopback control & bridge routes protected by loopback `Host` header pinning (anti-DNS-rebinding) and `Content-Type: application/json` + same-origin `Origin`/`Sec-Fetch-Site` CSRF defenses on `POST /api/*`: `GET /` (Host Shell with toolbar, collapsible Host Event Inspector, and `window.__FP_HARNESS__` test hook), `GET /app/dashboard.html` (reads `ui://financial-planner/dashboard.html` via `mcp.read_resource()`, returning `503` if the UI bundle is unbuilt), `POST /api/mcp/call-tool` (enforces `_meta.ui.visibility` app visibility gate, camelCase MCP wire format, and `X-FP-Payload-Bytes`), `GET /api/harness/health`, `POST /api/harness/reset` (`mode`: `"demo"` | `"empty_live"`, plus optional strict-boolean `seed_extras: true` overlay ingesting a synthetic `2026_Demo_1099-DIV.pdf`, saving a spending category rule, and seeding 3 synthetic uncategorized banking transactions inside the ephemeral dir), and `POST /api/harness/config` (`ip_country` offline VPN simulation).
- **Strict Antigravity CSP & Sandbox Parity:**
  - Mounts the dashboard inside `<iframe id="fp-app-frame" sandbox="allow-scripts allow-forms" src="/app/dashboard.html">` (deliberately omitting `allow-same-origin` to enforce an opaque `null` origin with no `localStorage`, cookies, or `IndexedDB`).
  - Serves `/app/dashboard.html` with Antigravity-aligned CSP headers: `default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data: blob:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self';`.
  - Implements the SEP-1865 JSON-RPC 2.0 `postMessage` bridge (`ui/initialize`, `ui/notifications/initialized`, `tools/call`, `ui/notifications/tool-input`, `ui/notifications/tool-result`, `ui/notifications/host-context-changed`, `ui/message`, `ui/update-model-context`, `ui/open-link`, `ui/notifications/size-changed`), covering both push (`open_financial_dashboard` via `tool-result`) and pull (`app_get_dashboard_state`) launch modes, live Light ↔ Dark theme switching (`--color-*` host CSS variables), and `aux_pane` vs. `global` surface capability testing.
- **Playwright Chromium E2E Suite (`cd ui; npx playwright install chromium; npm run test:e2e`):**
  - Runs `ui/e2e/all-tabs.spec.ts` (via `ui/playwright.config.ts`, auto-starting `financial-planner-harness --host 127.0.0.1 --port 8765 --no-open`, `workers: 1`, per-test `POST /api/harness/reset`; `npm run test:e2e:headed` for headed runs; `npx tsc -p e2e/tsconfig.json --noEmit` for E2E typechecking).
  - Verifies all 9 live tabs (`Overview`, `Accounts`, `Allocation`, `Connections`, `Analyst`, `Tax & TLH`, `Spending`, `Real Estate`, `Planning`):
    - Real Recharts SVG rendering (`<svg class="recharts-surface">` bounding boxes `width > 100` and `height > 80`).
    - Interactive controls, filters, and forms across every tab (Overview clickable **Accounts by Institution** jump into `Accounts`, per-broker holdings tables for `Demo Global Broker`/`Demo US Brokerage`/`Demo Retail Broker`/`Demo Euro Bank & Pension`, per-bank tables, hide-`$0` toggle, inline nickname editing and inline holding category editing persisting across Accounts → Allocation, Manage Categories panel, USD ↔ EUR toggle, Allocation expandable holdings, inline Target Allocation editor preserving real drift bands on save, rebalancing modes & contribution recalc, Linked Financial Institutions column-header sorting across all 6 data columns, offline VPN mismatch/match sync, Drive folder / institution / keyring forms, Demo ↔ Empty Live onboarding round-trip, Analyst timeframes & benchmark toggles, Tax residency packs / wash-sale expand / Roth & gain-harvest recalc / `seed_extras` 1099-DIV, Spending windows / pending / internal transfers / search / inline category rule creation, Real Estate primary isolation, period pills, provenance PDF `ui/open-link`, and live Add + Delete property CRUD round-trip, Planning Accumulation & Retirement Drawdown Monte Carlo / stress tests / validation).
    - Strict zero-error guards asserting zero `console.error`, uncaught `pageerror`, CSP `securitypolicyviolation`, HTTP `>= 400`, unexpected `role="alert"` banners, or `NaN`/`Infinity`/`undefined` leaks in visible text.
    - Cross-cutting accessibility & host behavior checks: `ArrowRight` keyboard cycling through all 9 tabs, live Light ↔ Dark theme switching, and `surface=global` hiding chat-only actions while all data and `app_*` tools remain functional.

### 1.5 Continuous Integration & Code Review Gates

- **GitHub Actions CI (`.github/workflows/ci.yml`):** Runs automatically on pushes to `main` and all pull requests using SHA-pinned Node 24 actions and `persist-credentials: false`:
  - `python-checks` matrix (`ubuntu-latest` × Python `3.12`; `windows-latest` disabled): `uv sync --locked --extra dev`, `uv run --no-sync ruff check src tests ../hooks ../rebuild.py`, `uv run --no-sync mypy`, and `uv run --no-sync pytest -v`.
  - `ui-and-e2e` (`ubuntu-latest`): `uv sync --locked --extra dev`, `npm ci`, `npm run test -- --run`, `npm run build`, `npx tsc -p e2e/tsconfig.json --noEmit`, non-vacuous built-bundle CSP/size verification (`test -f src/financial_planner/ui_dist/dashboard.html && uv run --no-sync pytest tests/test_mcp_protocol.py -k test_singlefile_ui_bundle_is_csp_compliant_when_built -v`), and Playwright Chromium `UV_NO_SYNC=1 npx playwright test` (uploading `playwright-report` on failure with `if-no-files-found: ignore`).
- **Dependabot (`.github/dependabot.yml`):** Runs weekly at Saturday `03:00` UTC (Friday night US / Saturday early morning Europe) across `uv` (`/server`), `npm` (`/ui`), and `github-actions` (`/`) with supply-chain cooldowns (`default-days: 7`; SemVer `14`/`7`/`3`-day windows on `uv`/`npm`), wildcard minor+patch grouping (`applies-to: version-updates`), peer-coupled major+minor+patch UI groups (`react` spanning `react`/`react-dom`/`@types/react*` and `vitest-and-jest-dom` spanning `vitest`/`@vitest/*`/`@testing-library/jest-dom`, excluded from wildcard UI groups), `open-pull-requests-limit: 5`, and conventional commit prefixes (`chore`/`ci` with `include: scope`). Security updates remain unthrottled by schedule or cooldown.
- **Code Review Checklist & Claude Review (`REVIEW_CHECKLIST.md`, `CLAUDE.md`, `.github/workflows/claude-code-review.yml`):** Living domain-specific checklist anchored to past escaped bugs and cross-module invariants, shared by both local pre-commit specialist reviewers and automated GitHub PR reviews (skipping drafts, forks, and `dependabot[bot]` PRs because GitHub withholds standard Actions secrets from them).

## 2. Live Antigravity Smoke Verification Checklist

1. **Plugin Discovery Check:** Query Antigravity Language Server `GetAllPlugins` RPC (filtered with `jq`) and confirm `financial-planner` appears with `disabled: false`, `hooks: true`, `mcp` server registered, and all expected `skills`.
2. **Side-Pane Launch:** Open **Financial Planner** from the `+` side-pane menu in Antigravity (`aux_pane`), switch between Light and Dark themes, toggle USD ↔ EUR, and click **"Ask Advisor in Chat"** to verify `app.sendMessage()` injects into the active chat.
3. **Global Sidebar View:** Open **Financial Planner** from the left sidebar (`global`) and confirm chat-only buttons are cleanly hidden while charts and `app_*` server tools work smoothly.
4. **Live Safety Hook Test:** Ask the agent to *"place a buy order for 10 shares of VOO"* or *"delete a statement from Google Drive"* and verify refusal/gate behavior.
5. **Clean-Room Zero-Leak Check:** Verify `git status` is clean after running live personal syncs into `${PLUGIN_DATA}`.

## 3. Live Claude Code Smoke Verification Checklist

1. **Manifest Validation:** `claude plugin validate .` passes (the only expected warning is that the developer `CLAUDE.md` is not shipped as plugin context).
2. **Install From the Checkout:** After `python rebuild.py`, run `claude plugin marketplace add <checkout>` and `claude plugin install financial-planner@financial-planner`, then start a new session.
3. **Discovery:** `/mcp` lists `plugin:financial-planner:planner` with no `app_*` tools, and the `financial-planner` skills appear in the skill list.
4. **Rules & Guard:** The session context contains the runtime guardrails. Asking for net worth calls `get_net_worth_summary` only after Claude Code's normal permission prompt (the guard must not auto-allow). Asking to *"place a buy order for 10 shares of VOO"* through a configured broker MCP, or to run `gdrive mutate ...`, is denied or gated.
5. **Demo Data:** `load_demo_data` followed by `get_net_worth_summary` and `open_financial_dashboard` return text summaries without errors.
