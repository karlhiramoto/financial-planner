# CLAUDE.md — Claude Code & Automated PR Review Guide

This repository's authoritative architecture, build, and rebuild specifications live in [`AGENTS.md`](./AGENTS.md) and [`design/00`–`06`](./design/). Read `AGENTS.md` and [`REVIEW_CHECKLIST.md`](./REVIEW_CHECKLIST.md) before authoring changes or reviewing pull requests.

> **Runtime vs. Engineering Rules:** [`rules/AGENTS.md`](./rules/AGENTS.md) contains lean runtime advisor guardrails (`< 6 KB`). Do not copy engineering/build documentation into `rules/AGENTS.md`. Root `AGENTS.md` must stay strictly under `24,000` bytes.

## Non-Negotiable Invariants

1. **Strictly Read-Only:** Never add brokerage order placement/drafting, fund transfer, or payment initiation code. Any upstream broker MCP client must connect on demand and enforce a read-only allowlist. `hooks/readonly_guard.py` must remain intact.
2. **Zero-Leak Privacy:** Never commit real account names, balances, addresses, spreadsheet/Drive IDs, emails, OS user home paths, tokens, keys, `.db`, `.env`, `.pem`, `.pdf`, or personal `profile.yaml`. All tests and demo mode use strictly anonymized synthetic fixtures.
3. **VPN-Safe, Local-First Offline Startup:** MCP server startup and the entire test suite must make zero outbound network requests.
4. **Deterministic Python Analytics:** All financial math runs deterministically in `server/src/financial_planner/engines/`.
5. **Doc-Synchronized PRs:** Every schema, profile, MCP tool, hook, connector, formula, or UI tab change must update the matching `design/*.md` spec in the same branch (`test_docs_integrity.py` enforces table, tool, and API-version parity).

## PR Review Criteria

When reviewing a pull request (including via `.github/workflows/claude-code-review.yml`), systematically audit the diff **and downstream consumers across the codebase** against [`REVIEW_CHECKLIST.md`](./REVIEW_CHECKLIST.md):

- Trace modified DB columns, enums, `tx_type`, `account_type`, and `institution_id` values through all downstream engines (`net_worth`, `accounts`, `analyst`, `spending`, `rebalancer`, `tax_planner`, `real_estate`) and sync lifecycles (`deactivate_missing_institution_accounts`, `reset_overrides`).
- Probe parsers, sniffers, regexes, and archive/file readers for negative-match isolation (generic/non-target files must not be misclassified), false-positive keyword/surname collisions, EU/US numeric edge cases, OOM/XXE/traversal bounds, and idempotency on re-import or blank/repeated rows.
- Verify financial sign conventions, cross-engine cent-level reconciliation, primary-residence exclusion from rental NOI, and `NaN`/payload-budget guards.
- Check that tests genuinely fail if new guards or conditions are inverted.

## Verification Commands

```bash
# Python static analysis + tests (offline, including Hypothesis property tests, docs integrity & zero-leak)
cd server
uv sync --extra dev
uv run ruff check src tests ../hooks ../rebuild.py
uv run mypy
uv run pytest -v

# UI unit tests, TypeScript check, single-file CSP bundle build & Playwright E2E
cd ../ui
npm ci
npm run test -- --run
npm run build
npx tsc -p e2e/tsconfig.json --noEmit
npm run test:e2e
```
