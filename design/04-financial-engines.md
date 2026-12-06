# 04 — Deterministic Financial Engines & Mathematical Specification

All financial calculations MUST run deterministically in Python (`server/src/financial_planner/engines/`), with pure functions testable against golden vectors (`design/06-testing-and-verification.md`).

## 1. Net Worth & Multi-Currency FX Attribution (`engines/net_worth.py`)

- **Currency Conversion:** Given base `USD` and FX rate $r_t = \text{USD per 1 EUR}$:
  - $\text{Value}_{\text{USD}} = \text{Value}_{\text{EUR}} \cdot r_t$
  - $\text{Value}_{\text{EUR}} = \text{Value}_{\text{USD}} / r_t$
- **Deduplication Rule:** Sum only `accounts` where `include_in_net_worth = 1 AND is_dedup_primary = 1`; `compute_net_worth_summary().dedup_excluded_accounts` reports each excluded/shadow account using its trimmed `display_name` when set, falling back to `name`.
- **Component Breakdown:**
  - `brokers_usd`: Sum of holdings + brokerage cash across `taxable`, `tax_deferred`, `tax_free`, `eu_pension`.
  - `cash_usd`: Sum of `checking`, `savings`, `private_note` (unless categorized in brokers via dedup), net of `credit_card` current balances.
  - `primary_residence_net_usd`: $\sum (\text{estimated\_value} - \text{mortgages})$ where `property_role == 'primary_residence'`.
  - `rental_real_estate_net_usd`: $\sum (\text{estimated\_value} - \text{mortgages})$ where `property_role IN ('managed_rental', 'self_managed_rental')`.
  - `total_usd = brokers_usd + cash_usd + primary_residence_net_usd + rental_real_estate_net_usd`.
- **Period FX Attribution:** Between dates $t_0$ and $t_1$, decompose EUR-denominated change in net worth into organic return vs. FX movement:
  - $\Delta_{\text{total,EUR}} = NW_{t_1,\text{EUR}} - NW_{t_0,\text{EUR}}$
  - $\Delta_{\text{organic,EUR}} = (NW_{t_1,\text{USD}} - NW_{t_0,\text{USD}}) / r_{t_1}$
  - $\Delta_{\text{fx,EUR}} = \Delta_{\text{total,EUR}} - \Delta_{\text{organic,EUR}}$
- **Compact Institution Summary (`institution_summary`):** `compute_net_worth_summary()` skips holdings on `CREDIT_CARD_TYPES | STANDALONE_DEBT_TYPES` accounts (staying reconciled with `compute_accounts_overview()` without emitting spurious FX warnings) and appends a lightweight `institution_summary: list[dict[str, Any]]` (one row per institution with active net-worth accounts or configured enabled broker/bank institution) containing `institution_id`, `name`, `country_group`, `kind` (`"broker" | "bank" | "mixed"`), `brokers_usd`, `cash_usd`, `debt_usd`, `total_usd`, `accounts_count`, `holdings_count`, `is_fresh_24h`, and `last_synced_at`. Keeps payload size compact (`< 5 KB`) for the 1 MiB trajectory cap and powers Overview's clickable institution card.

## 2. Portfolio Analyst & Benchmarks (`engines/analyst.py`)

- **Time-Weighted Return (TWR):** Chain-linked sub-period returns using Modified Dietz cashflow weighting $R_i = \frac{V_i^{\text{end}} - V_i^{\text{start}} - CF_i}{V_i^{\text{start}} + w_i CF_i}$ (reduces to $(V_i^{\text{end}} - CF_i)/V_i^{\text{start}} - 1$ for end-of-period cashflows $w_i = 0$ and $V_i^{\text{end}}/(V_i^{\text{start}} + CF_i) - 1$ for start-of-period cashflows $w_i = 1$):
  $$\text{TWR} = \prod_{i=1}^{n} (1 + R_i) - 1$$
- **Money-Weighted Return (XIRR):** Annualized internal rate of return $r$ solving:
  $$\sum_{k=0}^{m} \frac{CF_k}{(1 + r)^{(d_k - d_0)/365.0}} = 0$$
  Solved via Brent's method / Newton-Raphson with guardrails for non-convergence (`[-0.9999, 10.0]` bracket).
- **CAGR:** $(1 + \text{TWR})^{365.25 / \text{days}} - 1$ (only defined for `days >= 30`; return `null` otherwise).
- **Annualized Volatility:** $\sigma_{\text{ann}} = \text{std}(r_p, \text{ddof}=1) \cdot \sqrt{P}$ where $P$ is periods/year (`252` daily, `12` monthly, `4` quarterly).
- **Sharpe Ratio:** $\frac{\bar{r}_p \cdot P - r_f}{\sigma_{\text{ann}}}$ (default risk-free $r_f = 0.04$, configurable).
- **Sortino Ratio:** $\frac{\bar{r}_p \cdot P - r_f}{\sigma_{\text{down,ann}}}$, where downside deviation uses $\min(r_p - r_f/P, 0)$.
- **Max Drawdown & Underwater Series:** At each date $t$, running peak $M_t = \max_{s \le t} W_s$ and drawdown $DD_t = (W_t - M_t) / M_t \le 0$; $\text{MaxDD} = \min_t DD_t$.
- **Beta & Jensen's Alpha vs. Benchmark $b$ (S&P 500, Nasdaq-100, etc.):**
  $$\beta = \frac{\text{Cov}(r_p, r_b)}{\text{Var}(r_b)}, \qquad \alpha_{\text{ann}} = (\bar{r}_p - r_f/P - \beta(\bar{r}_b - r_f/P)) \cdot P$$
- **Normalized Growth of 10,000:** $G_t = 10000 \cdot \prod_{s \le t} (1 + r_s)$ aligned to common start date across portfolio and selected benchmarks (`^GSPC`, `^NDX`, `VT`, `VGK`, `AGG`, 60/40, custom).
- **Portfolio X-Ray:** Weighted expense ratio $\sum w_i \cdot \text{MER}_i$, weighted dividend yield, currency breakdown, geography/sector weights, single-stock concentration flag (warn if any individual stock `> 10%` of investable portfolio or `> 2%` above its target).

## 3. Asset Allocation & Tax-Aware Rebalancing (`engines/rebalancer.py`)

Given total investable portfolio value $V$, net cash contribution/withdrawal $C$ (target post-trade value $V' = V + C$), and category targets $w_k^*$ ($\sum w_k^* = 1$):
- **Current weight:** $w_k = V_k / V$; **Absolute drift:** $d_k = w_k - w_k^*$; **Relative drift:** $d_k / w_k^*$ (when $w_k^* > 0$).
- **Drift Alert Trigger (5/25-style configurable):** Flagged when $|d_k| \ge \text{drift\_band\_abs\_pct}$ OR $|d_k / w_k^*| \ge \text{drift\_band\_rel\_pct}$.
- **Three Read-Only Rebalancing Modes:**
  1. **`cash_only` (Zero Tax Drag):** Never generates sell trades. When $C > 0$, allocates $C$ proportionally to underweight deficits $\max(0, w_k^* V' - V_k)$ until $C$ is exhausted (any excess distributed by $w_k^*$). When $C < 0$ (withdrawal), draws exclusively from overweight surpluses $\max(0, V_k - w_k^* V')$.
  2. **`tax_advantaged_first`:** Computes exact target trades $\Delta_k = w_k^* V' - V_k$, then assigns sells/buys first to holdings in `tax_free`, `tax_deferred`, and `eu_pension` (zero immediate capital gains tax!), reporting any residual drift that would require taxable trades without automatically recommending taxable sales.
  3. **`full_tax_aware`:** Assigns sells in tax-advantaged buckets first, then selects remaining taxable sells in tax-optimal lot order: (a) short-term/long-term loss lots (respecting wash-sale window), (b) long-term lowest-gain-ratio lots, (c) short-term lowest-gain-ratio lots. Outputs estimated realized ST/LT gain impact per suggested action.
- **Output:** Strictly a **human-readable, read-only action checklist** (Category, Current $, Target $, Drift %, Suggested Action `Buy`/`Sell`, Suggested Amount, Account Bucket, Preferred Ticker, Estimated Shares, Tax Impact Note). Never executes orders.

## 4. Tax Planning & Tax-Loss Harvesting (`engines/tax_planner.py`)

- **Holding Period:** `long_term` if `(as_of_date - acquired_date).days > 365`, else `short_term`.
- **TLH Opportunity Scanner (`analyze_tax_loss_harvesting`):**
  - Scans deduplicated open `tax_lots` in `tax_bucket == 'taxable'`, dynamically pricing each lot from the latest deduplicated holding price converted via `repo.convert_to_usd` (skipping missing quotes with explicit warnings), validates finite non-negative thresholds (`min_loss_usd >= 0`, `0 <= min_loss_pct <= 100`), and filters to losses where `unrealized_gain_usd <= -min_loss_usd` (default \$500) OR `unrealized_gain_pct <= -min_loss_pct` (default 5%).
  - **US IRS §1091 Cross-Account Wash Sale Check (`US`, `US_ES`):** Queries `transactions` across **ALL active accounts** (including `traditional_ira`, `roth_ira`, `401k`, `eu_pension`, and taxable) for `tx_type IN ('buy', 'dividend')` matching the lot ticker within `[as_of_date - 30d, as_of_date + 30d]`. Distinguishes DRIP acquisitions (`"drip"`/`"reinvest"` or `amount_local < 0`) from plain cash dividends (which do not trigger wash sales). Sets `wash_sale_risk = True`, `conflicting_account_bucket`, `conflicting_transactions`, `safe_after_date = latest_conflict + 31 days`, and warns on IRA/Roth permanent loss disallowance risk (`tax_deferred`/`tax_free`, Rev. Rul. 2008-5).
  - **Spain 2-Month Anti-Application Rule (`ES`, `US_ES`):** Also checks exact **±2 calendar months** (`[add_months(as_of_date, -2), add_months(as_of_date, +2)]`, per Art. 33.5.f LIRPF) for buys/DRIPs of the same ticker (`regla_antiaplicacion_risk = True`, `safe_after_date = max(existing, add_months(latest_es_conflict, 2) + 1 day)`).
  - **Swap-Pair Recommendation & Tax Savings:** Looks up non-substantially-identical replacement ETFs from `profile.swap_pairs[ticker]` and estimates tax savings using `marginal_tax_rate_pct` (default 24%) for short-term lots and `ltcg_tax_rate_pct` (default 15%) for long-term lots.
- **Tax Plan Simulation (`simulate_tax_plan`):**
  - **YTD Summary & Ingested Tax Forms:** Aggregates closed taxable lot realized ST/LT gains for `tax_year`, YTD taxable-bucket dividends/interest and tax withholdings, plus parsed `1099-DIV`/`1099-INT`/`1099-B`/`1098` summaries from `ingested_documents`.
  - **Tax-Gain Harvesting & Roth Conversion Ladder:** Ranks appreciated long-term taxable lots by lowest gain ratio (`unrealized_gain_usd / market_value_usd`) to fill `gain_harvest_target_usd` at `ltcg_tax_rate_pct`, and simulates up to a 10-year annual Traditional (`tax_deferred`) → Roth conversion ladder prior to RMD start age (`73` under SECURE 2.0, configurable).
  - **Asset Location Audit:** Scores placements (`suboptimal`, `review`, `optimal`): high-yield fixed income / REITs best in `tax_deferred`/`tax_free`; broad low-turnover equity ETFs best in `taxable`; highest expected growth in `tax_free` Roth.
  - **Cross-Border Tax Watchpoints (`US`, `ES`, `US_ES`, `EU_GENERIC`):** Deterministic threshold alerts — US FBAR FinCEN Form 114 (\$10,000 aggregate non-US accounts), US PFIC IRS Form 8621 (non-US domiciled pooled funds / EU pensions), and Spain Modelo 720 (€50,000 per foreign bank / securities / real estate category). Every output carries an explicit read-only notice and CPA advisory disclaimer.

## 5. Banking & Credit Card Spending Engine (`engines/spending.py`)

- **Categorization Pipeline (`apply_categorization_and_dedup`):** Executes atomically inside `BEGIN IMMEDIATE` (with `AND category_locked = 0` write guards to prevent TOCTOU clobbering of concurrent manual locks) applying enabled `category_rules` sorted by `priority ASC, id ASC` (case-insensitive regex on `merchant` + `description` validated via `compile_safe_category_regex` using a multiplicative backtracking-state budget plus structural ReDoS guards, surfacing warnings for any uncompilable legacy rules), followed by expanded US & Spain/EU built-in merchant fallback rules (`BUILTIN_FALLBACK_RULES`, covering 18 common categories including groceries, dining, subscriptions, transport vs. Uber Eats, travel/car rentals, utilities, healthcare, insurance, housing, home improvement, fitness, entertainment, personal care, education, taxes, fees, salary inflow, and shopping) for remaining `Uncategorized` rows. Strictly skips brokerage accounts, brokerage-protected `tx_type`s (`buy`/`sell`/`dividend`/`interest`), and manually-locked rows (`category_locked = 1`), never overwrites `pending` or paired `is_internal_transfer` `tx_type`, and respects cash-flow sign on typed rules (never turning positive refunds into `spend` or negative debits into `income`). Deleting or editing a rule runs `reset_rule_matched_transactions()` on non-locked matching primary banking rows followed by `apply_categorization_and_dedup()` so lower-priority rules or built-in fallbacks seamlessly reclaim affected rows without disturbing manual overrides.
- **Internal Transfer & Cross-Currency FX Deduplication:**
  - Strictly 1-to-1 greedy matching across two distinct owned primary accounts within `±3 days` where:
    - Same currency: `amount_a * amount_b < 0` and `abs(amount_a + amount_b) <= 0.01` (bank transfers and credit-card bill payoffs), OR
    - Cross-currency FX conversion (e.g., USD bank → EUR bank): `amount_a < 0`, `amount_b > 0`, and implied FX rate `abs(amount_a / amount_b)` is within `±3%` of nearest historical `fx_rates` on `booking_date`.
  - Persists `is_internal_transfer = 1` and reciprocal `transfer_pair_tx_id` so transfers, credit-card payoffs, and FX moves are **excluded** from true living spend and income (and counted once in excluded volume).
- **Recurring Charge Detection:** Groups non-transfer `spend` outflows by normalized merchant & currency; flags `is_recurring = 1` when ≥ 3 occurrences appear with median spacing `27–33 days` (monthly) or `355–375 days` (annual) and every occurrence within `<= 15%` of the median amount.
- **Uncategorized Merchant Triage & Pattern Preview:** Computes full-window `uncategorized_summary` (remaining uncategorized spend USD/EUR, share %, tx/group counts, categorization coverage %) and ranked `uncategorized_groups` (cleaning bank noise prefixes like `COMPRA TARJ.`, `POS DEBIT`, `SQ *`, `PAYPAL *`, store numbers `#1234`, and long references while verifying each group's `suggested_pattern` matches every transaction in the group — never truncated by `transaction_limit`). Also exposes `available_categories` (`STANDARD_SPENDING_CATEGORIES` + distinct ledger/rule categories) and dry-run `preview_category_rule()` reporting uncategorized, already-categorized, and manually-locked match counts plus sample rows.
- **Spending Report (`analyze_spending`):** Converts transactions using nearest historical `fx_rates`, excludes brokerage trades (`buy`/`sell`/`dividend`/`interest`) and optional `pending` rows unless `include_pending=True`, supports optional server-side `category_filter` (filtering only the returned transaction table without altering headline KPIs/charts), caps returned transactions via `transaction_limit` (`25` for LLM tool, `250` for UI app tool), and outputs monthly burn rate (USD & EUR), monthly income, net savings, `savings_rate_pct` (`null` when income is 0), category & currency breakdowns, monthly income-vs-spend trend, recurring subscriptions, `uncategorized_summary`, `uncategorized_groups`, `available_categories`, `available_properties` (for linking `property_expense`/`rent` rules and transactions to specific properties via `property_id`), active `category_rules`, and advisory disclaimer.

## 6. Real Estate Analytics (`engines/real_estate.py`)

- **Primary Residence (`property_role == 'primary_residence'`):** Included in Net Worth equity (`estimated_value - mortgage_principal`), annual carrying cost, and mortgage payoff timeline (`excluded_from_rental_noi: True`), **strictly excluded** from rental NOI, Cap Rate, ROE, and DSCR metrics.
- **Real Estate Portal Isolation (`engines/net_worth.py`):** `infer_empty_institution_kind` excludes `browser_fallback` rows whose `config_json.parser_hint` is a real-estate parser (`appfolio_pdf`, `propertyware_pdf`, `mortgage_pdf`, `hoa_statement`) so real-estate portals never render as phantom `$0` Brokers on Overview/Accounts.
- **Rental Properties (`managed_rental` & `self_managed_rental`) & Non-Double-Counting Cost Composition:**
  - Supports period filtering (`period` in `TTM`, `YTD`, `YYYY`, `ALL`), exposing `available_years`, enriched 1-to-many `portals`, `expense_breakdown`, `cost_sources` (`tax_insurance_basis`, `hoa_basis`, `debt_service_basis`), `recent_ledger_entries` (capped at 40), per-property `annual_history`, `portfolio_annual_history`, and `bank_reconciliation` cross-check.
  - Supports three transparent cash-flow bases: `observed_statements` (AppFolio/Propertyware owner statement `property_cashflows` with clickable Drive provenance and checksum status), `bank_transactions` (bank-tagged `property_id` `rent`/`property_expense` rows for self-managed rentals), and `estimated_targets` fallback (incorporating observed `property_ledger_entries` when uploaded ahead of PM statements).
  - **Zero-Double-Counting OpEx / Escrow / HOA / Debt Composition (`_compose_rental_metrics`):**
    - `tax_insurance_paid_by` (`auto`/`escrow`/`property_manager`/`owner_direct`/`mixed`): in `escrow` mode uses observed `mortgage_payment.escrow_amount` (or `mortgages.monthly_escrow * 12`) and excludes PM `taxes_insurance_hoa` (emitting a warning if both exist unless `hoa_paid_by='property_manager'` or `mixed`); in `property_manager` mode uses PM `taxes_insurance_hoa`; in `owner_direct` uses observed `property_tax`/`insurance` ledger rows or configured estimates; in `auto` prefers PM line if present and no external escrow/tax rows exist (preserving exact legacy compatibility).
    - `hoa_paid_by` (`auto`/`owner_direct`/`property_manager`/`escrow`/`none`) & `hoa_billing_frequency` (`monthly`/`quarterly`/`semi_annual`/`annual`/`none`): observed `hoa_dues` scale with `12 / max(months_observed, distinct_hoa_months * min_months_for_freq)` (multiple `hoa_dues` rows in the same `period_month`, e.g., Master + Sub HOA, count as 1 billing cycle, so quarterly/annual HOA payments are never over-extrapolated or under-counted when `< 12` months are observed); `hoa_assessment` and lump-sum direct bills scale with `12 / max(months_observed, len(observed_ledger_months), calendar_span_months, 12)`.
    - Debt Service includes **P&I only** (escrow belongs in OpEx above), preferring observed `mortgage_payment` P&I, then PM `debt_service`, then active mortgage schedules (`0` for free-and-clear homes).
  - $\text{NOI} = \text{Gross Rent} - \text{Vacancy} - \text{Mgmt Fee} - \text{Repairs} - \text{Taxes/Ins} - \text{HOA} - \text{Utilities/Other}$
  - $\text{Net Cash Flow} = \text{NOI} - \text{CapEx} - \text{Debt Service (P\&I)}$
  - $\text{Cap Rate} = \text{Annual NOI} / \text{Estimated Value}$
  - $\text{Equity} = \text{Estimated Value} - \text{Mortgage Principal}$; $\text{LTV} = \text{Mortgage Principal} / \text{Estimated Value}$
  - $\text{ROE (Cash-on-Equity)} = \text{Annual Net Cash Flow} / \text{Equity}$; $\text{Total Return ROE} = (\text{Annual Net Cash Flow} + \text{Annual Mortgage Principal}) / \text{Equity}$; $\text{DSCR} = \text{NOI} / \text{Debt Service}$
  - **Multi-Year Calendar Actuals (`annual_history` & `portfolio_annual_history`):** Computed per calendar year with `annualize=False` (exact observed totals, never extrapolated) exposing Gross Rent, Mgmt, Repairs, Tax/Ins, HOA, Utilities, NOI, CapEx, Mortgage Interest, Mortgage Principal, Owner Draw, and Net Cash Flow for Schedule E review.
  - **Bank Cross-Check (`bank_reconciliation`):** When a rental has both statements/ledger entries AND bank transactions tagged with `property_id`, compares bank `rent` inflows vs. PM `owner_draw` (when both exist) and bank `property_expense` outflows vs. deduplicated `property_ledger_entries` outflows (when both exist; reconciled within `±$5` across comparable side(s)) strictly as a verification diagnostic without double-counting into NOI.
- **Mortgage Amortization Schedule (`compute_amortization_schedule`):** Exact monthly schedule $r_m = \text{APR}/12$, $I_t = B_{t-1} r_m$, $P_t = \min(B_{t-1}, \text{PI} - I_t)$, $B_t = \max(0, B_{t-1} - P_t)$, handling `0%` APR and guarding negative amortization (`monthly_pi <= B_0 r_m` → `amortizing = False`, `projected_payoff_date = None`, explicit warning), feeding projected payoff years directly into the Retirement Drawdown engine.

## 7. Working-Years Accumulation Engine (`engines/accumulation.py`)

- **Monthly Surplus Waterfall (`simulate_working_years_plan`):** Validates finite non-negative/bounded inputs and allocates monthly surplus in priority order (Emergency Fund gap top-up → Tax-Advantaged Retirement Caps up to \$2,500/mo → Optional Extra Mortgage Paydown → Taxable / EU Index Allocation).
- **Mortgage Paydown vs. Invest Comparison:** Compares identical monthly cash flows over the exact same terminal horizon `T = horizon_years * 12` using expected **nominal** portfolio return against the highest-APR active mortgage's nominal APR: applies `extra_mortgage_usd` for up to `T` months while balance `> 0`, reinvests freed `monthly_pi + extra_mortgage_usd` through month `T` if paid off early, and compares terminal after-tax net wealth `(invest_after_tax_A - bal_base_T) - (reinvest_after_tax_B - bal_accel_T)`.
- **RSU / Single-Stock Diversification Schedule:** Read-only multi-year annual tranche schedule reducing concentrated single stocks (`> target_single_stock_pct`, default 10%) with estimated LTCG tax impact.
- **FI / Coast-FI Projections:** Projects FI target ($\max(0, \text{Annual Spend} - \text{Rental Net Cash Flow}) / \text{SWR}$), Coast-FI target, years to FI, and annual portfolio trajectory.

## 8. Retirement Drawdown & Monte Carlo Engine (`engines/drawdown.py`)

- **Seeded Monte Carlo Simulator (`simulate_retirement_drawdown`, `runs`: 100–10,000, deterministic `numpy.random.default_rng(seed)`):**
  - Correlated annual real returns drawn from portfolio equity/bond mix (`corr = 0.20`), plus 4 canonical historical sequence-of-returns stress tests (1966 Stagflation, 2000 Dot-Com Crash, 2008 GFC, 2022 Bond & Equity Drawdown).
- **Year-by-Year Cash-Flow Bridge:**
  - Dual-currency living expense: $\text{Spend}_y = \text{AnnualSpend}_{\text{USD}} + \text{AnnualSpend}_{\text{EUR}} \cdot r_{\text{FX,stressed}}$ (with configurable `fx_stress_pct` in `[-50, +50]`).
  - **Dynamic Income Offsets:** Adds net rental cash flow each year — automatically stepping UP in the exact year each rental mortgage hits its projected payoff year (`mortgage_payoff_events`), plus Social Security and EU Pension starting at configured claim ages.
  - **Portfolio Withdrawal Needed:** $W_y = \max(0, \text{Spend}_y - \text{RentalNet}_y - \text{Pensions}_y)$.
- **Withdrawal Strategies:**
  1. `fixed_real`: Inflation-adjusted constant real spending.
  2. `guardrails` (Guyton-Klinger): Adjusts spending -10% (floor 70% of base) if withdrawal rate rises 20% above initial rate, +10% (ceiling 130% of base) if it drops 20% below initial rate.
  3. `vpw`: Start-of-year annuity-due Variable Percentage Withdrawal rate based on remaining horizon and expected real return.
- **Tax-Bucket Sequencing & RMDs:**
  - Computes annual IRS RMD on `tax_deferred` balances starting at age 73 using IRS Uniform Lifetime Table divisors (SECURE 2.0).
  - Draws `W_y` in tax-aware order: RMDs first → `taxable` → `tax_deferred` → `eu_pension` → `tax_free` (Roth) last.
- **Outputs:** Success probability (% of runs ending `> 0` at `life_expectancy`), 10th / 25th / 50th / 75th / 90th percentile portfolio trajectories, median/p10/p90 ending balances, mortgage payoff inflection events, historical stress-test table, yearly cash-flow bridge table, and advisory disclaimer.

## 9. Per-Bank & Per-Broker Accounts & Holdings Overview (`engines/accounts.py`)

Provides a deterministic, institution-grouped breakdown of every brokerage sub-account (with holdings) and every bank/cash/debt account via `compute_accounts_overview(repo, *, currency="USD", group="all", institution_id=None, include_holdings=True, include_zero_balance=True, include_inactive=False, holdings_limit_per_account=None)`:

- **Exact Reconciliation with Net Worth:** Reuses `BROKER_ACCOUNT_TYPES`, `CASH_ACCOUNT_TYPES`, `CREDIT_CARD_TYPES`, `STANDALONE_DEBT_TYPES` (from `db/enums.py`) and `_holding_value_usd` from `engines/net_worth.py` so `totals.brokers_usd`, `totals.banks_gross_cash_usd`, `totals.credit_card_debt_usd`, `totals.standalone_loan_debt_usd`, and `totals.net_cash_usd` reconcile to the exact cent with `compute_net_worth_summary()`.
- **Account Grouping & Mixed-Institution Splitting:**
  - Maps each account to `AccountGroup` (`broker` for `BROKER_ACCOUNT_TYPES` or fallback `other`; `bank` for `CASH_ACCOUNT_TYPES`; `debt` for `CREDIT_CARD_TYPES | STANDALONE_DEBT_TYPES`).
  - Splits mixed institutions cleanly across `broker_institutions` and `bank_institutions` (e.g., an institution holding both a checking account and an `eu_pension` fund appears under **Brokers & Pensions** with its pension account/holdings AND under **Banks & Cash** with its checking account — zero double-counting and zero hidden accounts).
  - Surfaces configured enabled broker/bank institutions currently holding `0` accounts (excluding `market_data` and empty `gdrive_folder`) with freshness and sync status metadata (`last_synced_at`, `last_sync_status`, `is_fresh_24h`).
- **Duplicate Bank Name Auto-Disambiguation & Identifier Masking:**
  - Extracts a masked last-4 `account_suffix` from explicit masked tails in `external_id` or `name` (supporting `...1234`, bullet masks like `••••4567`, and multi-currency/multi-pocket Enable Banking tails like `openbank_es_1001_eur` or `revolut_es_1001_usd_<hash8>`, while skipping opaque hash prefixes/tails such as `plaid:<hex>`, `ebih:<24hex>:` prefixes, and `ih_<hash8>`/`acct_<hash8>` without misclassifying IBANs like `DE89...`/`BE68...`/`EE38...`, `[A-F]`-prefixed numeric IDs, or `acct_<digits>`). Masks any `>4`-digit runs (including hyphenated account numbers with trailing check letters, while preserving opaque `ebih:<hex>:` hash prefixes) in emitted `external_id` before returning model-facing or app payloads.
  - Resolves `effective_name`: uses trimmed `display_name` when set; otherwise, when ≥ 2 accounts under the same institution share an identical normalized `name`, automatically appends ` (...last4)`, currency code, or account ID (`aid`) fallback when suffix and currency also collide so identical synced bank-owner names are uniquely distinguishable prior to manual nicknaming.
- **Per-Broker & Per-Account Holdings Metrics & Debt Sign Normalization:**
  - Attaches latest holdings for each brokerage account sorted by `market_value_usd DESC` (optionally truncated to `holdings_limit_per_account`, setting `holdings_truncated: bool` while preserving the full `holdings_count`), computing `market_value_usd`, `market_value_eur`, `cost_basis_usd`, `unrealized_gain_usd` and `unrealized_gain_pct` (`None` when `cost_basis_local <= 0`), `account_weight_pct` (share of that account's total value including brokerage cash), and `portfolio_weight_pct` (share of total net-worth broker portfolio), alongside `expense_ratio_bps`, `dividend_yield_pct`, `as_of_date`, and `source`.
  - Normalizes `AccountGroup.DEBT` `cash_balance_local` / `cash_balance_usd` / `cash_balance_eur` to `-abs(...)` (clamping `-0.0` to `0.0`) to stay sign-consistent with `total_value_usd`, and skips holdings accumulation for debt accounts.
  - Flags accounts where `is_dedup_primary == 0` or `include_in_net_worth == 0` with `excluded_from_net_worth_reason` (`"shadow_duplicate"` / `"excluded_by_user"`), excluding them from headline totals and `BrokerInstitutionGroup.holdings_count` while preserving full inspection visibility.
- **Headline Totals & Metadata:** Returns `as_of_date`, `display_currency`, `fx_usd_per_eur`, `fx_as_of`, `fx_warnings`, `totals` (`brokers_usd`, `brokers_eur`, `broker_holdings_usd`, `broker_cash_usd`, `banks_gross_cash_usd`, `banks_gross_cash_eur`, `credit_card_debt_usd`, `standalone_loan_debt_usd`, `net_cash_usd`, `net_cash_eur`, `accounts_count`, `broker_accounts_count`, `bank_accounts_count`, `debt_accounts_count`, `holdings_count`, `unique_tickers_count`, `zero_balance_accounts_count`, `dedup_excluded_count`), `broker_institutions`, `bank_institutions`, `available_institutions` (excluding `market_data_global`), and `needs_review_documents_count`.
