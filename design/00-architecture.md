# 00 — System Architecture, Packaging & Rebuild Runbook

## 1. High-Level Topology

`financial-planner` is a native **Google Antigravity Plugin** that also installs as a **Claude Code plugin** from the same checkout (see §2.5), combining:
1. **Local Python MCP Server (`financial-planner-mcp`)**: Exposes read-only portfolio/planning tools over `stdio` (MCP protocol via `fastmcp.FastMCP`), stores normalized state in a private local SQLite database (`${PLUGIN_DATA}/ledger.db`), runs deterministic analytics engines, and serves the interactive MCP App UI at `ui://financial-planner/dashboard.html`.
2. **Single-File React MCP App (`ui/`)**: Bundled via Vite + `vite-plugin-singlefile` into a self-contained HTML file (`server/src/financial_planner/ui_dist/dashboard.html`) with zero external network script/CSS dependencies. Communicates with Antigravity using `@modelcontextprotocol/ext-apps` and renders in:
   - **Auxiliary Side Pane (`aux_pane`)** docked right next to the Antigravity Chat Canvas (with bidirectional `sendMessage` and `updateModelContext` integration).
   - **Global Full-Page Sidebar (`global`)** for wide-screen exploration (gracefully hiding conversation-only buttons when `hostCapabilities.message` is absent).
   - **Inline Conversation Cards** when invoked directly from chat tools that declare `_meta.ui.resourceUri`.
3. **Antigravity Lifecycle Hook (`hooks.json` → `hooks/readonly_guard.py`)**: Runs synchronously on `PreToolUse` to enforce read-only invariants before any broker, bank, or Drive/Sheets write action can execute.
4. **Progressive-Disclosure Skills (`skills/*/SKILL.md`) & Lean Runtime Rules (`rules/AGENTS.md`)**: Teach the Antigravity agent how to run VPN-partitioned syncs, incremental Google Drive statement imports, browser statement downloads, rebalancing reviews, tax-loss harvesting audits, spending analysis, and retirement simulations.

```mermaid
flowchart LR
    AGY["Antigravity Host<br/>(Chat Canvas + aux_pane + global)"]
    Hook["hooks/readonly_guard.py<br/>(PreToolUse Gate)"]
    MCP["Python FastMCP Server<br/>(stdio transport)"]
    UI["MCP App Single-File HTML<br/>(ui://financial-planner/dashboard.html)"]
    Data["Private ${PLUGIN_DATA}<br/>• profile.yaml<br/>• ledger.db (SQLite)<br/>• imports/"]
    Keyring["OS Keyring<br/>(Credentials / OAuth Tokens)"]
    Ext["External Read-Only Sources<br/>(On-Demand Sync Only)"]

    AGY -->|PreToolUse stdin/stdout| Hook
    AGY <-->|MCP stdio JSON-RPC| MCP
    AGY <-->|postMessage ext-apps| UI
    MCP -->|serves resource| UI
    MCP <--> Data
    MCP <--> Keyring
    MCP -.->|explicit user-triggered sync| Ext
```

## 2. Antigravity Plugin Packaging Specification

### 2.1 `plugin.json`
Strict allowlist of Antigravity manifest fields (unknown top-level keys are silently ignored by Antigravity):
```json
{
  "name": "financial-planner",
  "displayName": "Financial Planner",
  "version": "0.1.0",
  "description": "Strictly read-only personal wealth planner: VPN-safe broker, EU PSD2/XS2A & US bank sync, linked Google Drive statements, portfolio benchmarks, tax-loss harvesting, real estate, and retirement drawdown.",
  "logo": "assets/logo.svg",
  "author": {
    "name": "Karl Hiramoto",
    "url": "https://github.com/karlhiramoto"
  },
  "repository": {
    "type": "git",
    "url": "https://github.com/karlhiramoto/financial-planner"
  },
  "suggestedPrompts": [
    "Open my Financial Planner dashboard and review my net worth and allocation drift",
    "Sync new financial statements from my linked Google Drive folders and summarize updates",
    "Compare my portfolio performance against S&P 500 and Nasdaq-100 and check tax-loss harvesting opportunities"
  ]
}
```
- `logo`: Relative path `assets/logo.svg`, square aspect ratio (≥ 128x128 viewBox), transparent background, high contrast for light & dark themes, ~10% visual margin baked in.
- `suggestedPrompts`: Exactly 3 non-empty strings.

### 2.2 `mcp_config.json`
Antigravity expands `${PLUGIN_ROOT}` (read-only unpacked plugin directory) and `${PLUGIN_DATA}` (persistent per-plugin data directory outside git for installed plugins; expands to `""` for checkouts loaded via `~/.gemini/config/plugins.json`). Server keys are globally namespaced `<plugin>_<server>` by Antigravity (`financial-planner_planner`):
```json
{
  "mcpServers": {
    "planner": {
      "command": "uv",
      "args": [
        "run",
        "--no-project",
        "--no-config",
        "--quiet",
        "python",
        "-I",
        "${PLUGIN_ROOT}/scripts/launch_mcp.py",
        "--plugin-root",
        "${PLUGIN_ROOT}",
        "--data-dir",
        "${PLUGIN_DATA}"
      ],
      "env": {
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "UV_COMPILE_BYTECODE": "1",
        "UV_NO_PROGRESS": "1",
        "VIRTUAL_ENV": ""
      }
    }
  }
}
```
Delegating startup to the Python 3.9+-compatible stdlib-only [`scripts/launch_mcp.py`](../scripts/launch_mcp.py) avoids hardcoding `UV_PROJECT_ENVIRONMENT="${PLUGIN_DATA}/venv"` (which becomes `"/venv"` on read-only root filesystems when Antigravity expands `${PLUGIN_DATA}` to `""` under `plugins.json`), while setting `"VIRTUAL_ENV": ""` prevents the outer `uv run` from inspecting an inherited broken or untrusted `VIRTUAL_ENV`. Both `scripts/launch_mcp.py` (via `importlib`) and `financial_planner.runtime` load the single shared stdlib validator `server/src/financial_planner/_data_dir.py` so venv and ledger resolution never drift apart. Absent, blank, leading unexpanded placeholder (`${...}`, `$PLUGIN_DATA/...`, `$PLUGIN_ROOT/...`), or in-repo paths fall back (checking `FINANCIAL_PLANNER_DATA_DIR`, then `PLUGIN_DATA`, then `~/.local/share/financial-planner` or `%LOCALAPPDATA%\financial-planner`), emitting a stderr notice in `scripts/launch_mcp.py` (and a warning log for in-repo fallbacks in `runtime.py`); explicit non-placeholder invalid or unresolvable paths (relative/drive-relative, dangling/unmounted symlinks, symlink loops, `..` under missing segments, control chars, filesystem roots, bare `$HOME`, or bad `~user`) **fail loudly** instead of silently switching to the user's real default ledger. Pre-existing valid symlinks resolve to their target directory, while symlink swaps during creation/chmod fail closed with `ELOOP`. The launcher prefers `$UV` (when absolute and executable) before absolute `PATH` segments and standard install locations, strips inherited `VIRTUAL_ENV`, `UV_PROJECT`, `UV_LOCKED`, `UV_ACTIVE`, `UV_NO_SYNC`, `UV_NO_PROJECT`, `PYTHONPATH`, and `PYTHONHOME`, creates the data directory with mode `0700` on POSIX (using `O_NOFOLLOW` + `fchmod`), sets `UV_PROJECT_ENVIRONMENT=<data_dir>/venv` (keeping `${PLUGIN_ROOT}` 100% read-only safe and preventing Windows `.exe` lock collisions against `server/.venv`), and launches `uv --directory <plugin_root>/server run --frozen financial-planner-mcp --data-dir <data_dir>` (using `os.execve` on POSIX so no intermediate Python wrapper process remains; `subprocess.run` on Windows, returning `130` on `KeyboardInterrupt`). `financial_planner.main:cli` sets `allow_abbrev=False` on all platforms, and on POSIX installs a clean `SIGTERM` handler that exits `0` so host plugin toggles/reloads do not report `exit status 143`. Passing `--frozen` alongside `UV_NO_PROGRESS=1` and `PYTHONDONTWRITEBYTECODE=1` trusts the SHA-256-verified `server/uv.lock` without re-resolving against custom/corporate `uv.toml` default indexes or failing offline (while GitHub Actions CI keeps `--locked` to catch lockfile drift), and keeps MCP stderr clean.
> **Design Choice — No Auto-Connecting Remote Broker MCPs in `mcp_config.json`:** Remote broker MCP endpoints (IBKR, Robinhood, Schwab) are **never** configured directly in `mcp_config.json`, because Antigravity connects to configured servers on every startup regardless of the user's current VPN/country. Instead, `financial-planner-mcp` invokes official remote MCP endpoints strictly on demand inside `connectors/mcp_readonly_client.py` (see `design/03-connectors-and-sync.md`).

### 2.3 `hooks.json`
Must reside directly at the plugin root (`hooks.json`). Working directory for hook commands is the plugin root; `PLUGIN_ROOT` and `PLUGIN_DATA` are passed as environment variables. Exact contract is defined in `design/01-security-and-readonly.md`.

### 2.4 Global Registration (`~/.gemini/config/plugins.json`)
Because Antigravity's `plugins.json` `entries[].path` scans **one level deep**, registering this repository from a source checkout uses its parent directory with `include_only`:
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
Alternatively, open-source users may copy or clone the repo directly into `~/.gemini/config/plugins/financial-planner/`.

### 2.5 Claude Code Packaging (Dual-Host)
The same checkout is also a Claude Code plugin. Each host reads only its own files, so neither layout disturbs the other:

| Component | Antigravity | Claude Code |
| :--- | :--- | :--- |
| Manifest | root `plugin.json` | `.claude-plugin/plugin.json` (identity fields mirror the root manifest) |
| Marketplace | `~/.gemini/config/plugins.json` registration | `.claude-plugin/marketplace.json` (`source: "./"`) |
| MCP server | `mcp_config.json` (`scripts/launch_mcp.py`, `${PLUGIN_ROOT}`, `--data-dir ${PLUGIN_DATA}`) | inline `mcpServers.planner` (`${CLAUDE_PLUGIN_ROOT}`, `--host-mode claude-code`, no `--data-dir`) |
| PreToolUse guard | root `hooks.json` → `python hooks/readonly_guard.py` | inline `hooks` → `uv run --quiet --no-config --offline --no-sync --directory "${CLAUDE_PLUGIN_ROOT}/server" python -I "${CLAUDE_PLUGIN_ROOT}/hooks/readonly_guard.py" --format claude` |
| Runtime rules | `rules/AGENTS.md` (loaded by Antigravity) | `SessionStart` → `uv run --quiet --no-config --offline --no-sync --directory "${CLAUDE_PLUGIN_ROOT}/server" python -I "${CLAUDE_PLUGIN_ROOT}/hooks/session_rules.py"` emits `rules/AGENTS.md` |
| Skills | `skills/<name>/SKILL.md` | same files |
| Dashboard | MCP App (`aux_pane` / `global`) | not rendered from the plugin (see §2.5.1); `app_*` tools, `ui://` resource, and `DASHBOARD_META` are not registered (`design/05` host modes) |

Rules:
- Never add `hooks/hooks.json` (Antigravity warns about it) or `.antigravity-plugin/plugin.json` (it shadows the root manifest in Antigravity). `tests/test_plugin_manifests.py` enforces both and the manifest parity.
- Claude Code omits `--data-dir`, so `resolve_data_dir_arg()` falls back to the platform user-data dir. `${CLAUDE_PLUGIN_DATA}` is deliberately not used because Claude Code deletes it when the plugin is uninstalled.
- Skill and rule text stays host-neutral: refer to `imports_dir` (reported by `get_connections_status`) rather than `${PLUGIN_DATA}`, which Claude Code does not expand.
- Install from a local checkout (reads files in place, so the built `ui_dist/` and `.venv` are used): `claude plugin marketplace add <checkout>` then `claude plugin install financial-planner@financial-planner` (or test for a single session with `claude --plugin-dir <checkout>`). Run `python rebuild.py` first. Skills are auto-discovered under `/financial-planner:<skill>`.

#### 2.5.1 Claude Desktop Extension (`.mcpb`)
Claude Desktop renders MCP Apps from extensions but not from plugins, so releases also ship `financial-planner-vX.Y.Z.mcpb`:
- **Same files, different wrapper:** It holds exactly the plugin zip's files plus `manifest.json`. `scripts/build_release_bundle.py` writes both archives with one function and generates the manifest from `plugin.json`, so there is no committed manifest and no extra version to bump.
- **Launch:** `server.type: "uv"` runs `uv --directory ${__dirname}/server --project ${__dirname}/server run --frozen --no-config financial-planner-mcp --host-mode claude-desktop`. It does not use `scripts/launch_mcp.py`: the virtualenv stays inside the extension folder, so it is removed on uninstall and never shared with another install of a different version. The manifest sets `PYTHONDONTWRITEBYTECODE="1"`, `UV_COMPILE_BYTECODE="1"`, `UV_NO_SYNC="0"`, `UV_NO_PROJECT="0"`, `UV_LOCKED="0"`, `UV_ACTIVE="0"`, and blanks inherited `UV_PROJECT_ENVIRONMENT`, `VIRTUAL_ENV`, `PYTHONPATH`, `PYTHONHOME`, `PLUGIN_ROOT`, and `PLUGIN_DATA` (`--project` overrides inherited `UV_PROJECT`, which uv rejects when empty).
- **Data folder:** The optional `data_dir` setting fills `FINANCIAL_PLANNER_DATA_DIR`. Blank or unexpanded values use the platform default, which the Claude Code plugin also uses. Antigravity's `${PLUGIN_DATA}` is a different folder, so its users must select it to see the same ledger.
- **Two processes:** Claude Desktop starts two server processes per extension. Both use the same SQLite ledger (WAL, 15 s busy timeout), but Live/Demo mode is held in each process's memory, so switching it in Chat does not switch it in the Code tab. Syncs, exports, profile mutations, auth completions, demo seeds/resets, and restores in different processes are kept apart by `util/ledger_lock.py` (§2.6).
- **Updates:** `detect_install_mode()` reports `marketplace_readonly`, and `HostProfile.allow_self_update=False` enforces check-only advisory behaviour even if `PLUGIN_ROOT` were set externally, so the self-updater never writes to disk in `claude-desktop` mode. Users install the new `.mcpb`.
- **Not included:** Skills, the `PreToolUse` guard, and the `SessionStart` rules come only from the plugin (see `design/01` Layer 2).

### 2.6 Private Data Directory Layout (`${PLUGIN_DATA}`)
Created lazily on first server run (mode `0700` on Unix; standard user-profile ACL on Windows):
```text
${PLUGIN_DATA}/
├── profile.yaml                # User-private institutions, country groups, Drive folders, targets, properties
├── ledger.db                   # SQLite database (WAL mode)
├── ledger.db.lock              # Empty cross-process lock file (also demo_ledger.db.lock)
├── venv/                       # Isolated uv runtime virtualenv (keeps ${PLUGIN_ROOT} read-only)
├── update_state.json           # Cached GitHub Releases check metadata & ETag (mode 0600 on POSIX)
├── update_cache/               # Ephemeral staging & rollback temp directories during verified updates
├── backups/                    # Portable .zip backups, connections exports, and automatic pre-import-*.zip snapshots (0700 dir / 0600 files)
└── imports/
    ├── gdrive/                 # Incremental downloads from linked Google Drive folders
    └── manual/                 # User drop-folder or browser-assisted statement downloads
```
If `--data-dir` is omitted, empty/blank (e.g., if a host expands `${PLUGIN_DATA}` to `""`), unexpanded (e.g., `"${PLUGIN_DATA}"`, `"$PLUGIN_DATA/..."`, `"$PLUGIN_ROOT/..."`), or inside the plugin repository root, `resolve_data_dir_arg()` automatically falls back to the platform user-data dir (`%LOCALAPPDATA%\financial-planner` on Windows, `~/.local/share/financial-planner` on Linux/macOS) so personal state can never land inside git. Explicit non-placeholder invalid paths (relative/drive-relative, dangling/unmounted symlinks, symlink loops, `..` under missing segments, control chars, filesystem roots, bare `$HOME`, or invalid `~user`) fail loudly with `ValueError` (CLI exit `2`, launcher exit `1`) instead of silently switching to the user's real default ledger. If `--demo` is passed, seed an isolated `demo_ledger.db` (never touching real `ledger.db`).

## 3. MCP App Bundling & CSP Requirements

Antigravity enforces strict iframe CSP (`default-src 'none'`; inline scripts/styles + `data:`/`blob:` media allowed; external CDNs and `fetch`/WebSocket blocked by default):
1. `ui/vite.config.ts` uses Vite 8 (Rolldown `build.rolldownOptions`) and `vite-plugin-singlefile` to inline all JS, CSS, React, Recharts, and `@modelcontextprotocol/ext-apps` into one HTML file: `server/src/financial_planner/ui_dist/dashboard.html`.
2. Bundle size MUST remain well under Antigravity's 10 MiB resource limit (target: `< 2 MiB`).
3. Do NOT rely on `localStorage`, `IndexedDB`, or cookies inside the MCP App iframe (Antigravity isolates each view on a unique ephemeral origin). Persist all user edits eagerly through `app.callServerTool("app_*", ...)` into `${PLUGIN_DATA}`.
4. Override HTML path via `FINANCIAL_PLANNER_UI_HTML` env var for live UI iteration without rebuilding Python packaging.
5. Recharts 3.x declares `react-is` as a peer dependency supporting React 19: `ui/package.json` pins `react-is` alongside `react`/`react-dom` (grouped together in `.github/dependabot.yml`) so npm never falls back to a transitive devDependency `react-is@17`, and passes slice colors directly via data `fill` attributes rather than deprecated `<Cell>` children. `ui/src/tests/RechartsReactCompat.test.tsx` guards Fragment-wrapped series, Fragment-wrapped `<Cell>` children (the only case that fails on a mismatched `react-is`), and data-driven `PieChart` slice colors under React 19.
6. Recharts 3.x sorts `<Legend>` and `<Tooltip>` entries alphabetically by default. Every multi-series chart MUST pass `itemSorter={keepSeriesOrder}` (`ui/src/lib/charts.ts`) to both, so labels keep the order the series are declared in (percentile bands top to bottom, bars left to right).

## 4. Clean-Room Rebuild Procedure & Root `rebuild.py`

### 4.1 Cross-Platform Setup & Post-Pull Script (`rebuild.py`)
The repository root provides a stdlib-only Python 3.12+ script ([`rebuild.py`](../rebuild.py), committed executable with LF line endings enforced via `.gitattributes`) for Windows, macOS, and Linux (runnable via `python rebuild.py`, `python3 rebuild.py`, `./rebuild.py`, or `uv run rebuild.py` using PEP 723 inline metadata):
- **Preflight Checks:** Validates Python 3.12+, `uv`, Node.js 24.15+ (jsdom 30+'s Node 24 minimum), and `npm` (plus `git --version` for `--pull` and `npx --version` for `--install-browsers`) with OS-specific install hints, and checks `python --version` on `PATH` across all platforms to warn if `hooks.json`'s `python hooks/readonly_guard.py` would fail.
- **Server Sync (`server/`):** Runs `uv sync --frozen --extra dev` (when `server/uv.lock` exists, preventing custom/corporate `uv.toml` indexes from rewriting tracked `server/uv.lock`; or runtime-only with `--no-dev`). On Windows, if Antigravity holds an active `os error 32` file lock on a declared `[project.scripts]` launcher (`financial-planner-mcp.exe` / `financial-planner-harness.exe`) while the editable package and all declared launchers are already intact, falls back transparently to `uv sync --frozen --inexact --no-install-project` and emits a clear restart warning (failing loudly if launchers are missing, editable linking is broken, or the fallback sync fails). `--fetch-ui` also falls back to `/etc/ssl/cert.pem` on macOS when Homebrew/custom Python reports `ssl.get_default_verify_paths().cafile is None` and `SSL_CERT_FILE`/`SSL_CERT_DIR` are unset.
- **UI Install & Single-File Build (`ui/`):** Runs `npm ci --include=dev` (resilient to `NODE_ENV=production`) when `ui/node_modules` is missing, incomplete, or the SHA-256 fingerprint over `package.json`, `package-lock.json`, OS, CPU arch, and Node major version changed (or when `--force-npm`/`--clean` is passed), safely unlinking any worktree symlink or NTFS junction (strictly checking `IO_REPARSE_TAG_MOUNT_POINT`/`IO_REPARSE_TAG_SYMLINK` so Windows OneDrive cloud directories are never misclassified) without touching its target. Then runs `npm run build` and parses `ui_dist/dashboard.html` with `html.parser.HTMLParser` to verify it exists, meets Antigravity's size limits (`< 2 MiB` target / `< 10 MiB` hard limit), and contains zero non-inlined `<script src>` or `<link href>` tags.
- **Offline Smoke, Verification & Registration:** Verifies `financial-planner-mcp --help` (`--no-sync`), `hooks/readonly_guard.py` with both Antigravity (`allow` + `deny`) and Claude Code (`--format claude`, enforcing empty stdout on allow + `permissionDecision: "deny"` on `mcp__ibkr__place_order`) `PreToolUse` JSON probes, and `hooks/session_rules.py` (`SessionStart` JSON containing `additionalContext`); optionally runs `--pull` (`git pull --ff-only` verified against `git rev-parse --show-toplevel`, self-re-executing if `rebuild.py` itself changed), `--fetch-ui` (downloads SHA-256-verified prebuilt `dashboard-vX.Y.Z.html` from GitHub Releases so git-checkout users without Node.js 24.15+ can refresh the UI), `--clean` (confined strictly inside repo build/venv dirs with read-only retry on Windows, never touching `${PLUGIN_DATA}` or OS Keyring), `--test` (`pytest` + `vitest`), `--install-browsers`, `--e2e` (offline `npm exec --no -- playwright test` with `UV_NO_SYNC=1`), `--check-only` (exiting non-zero on hard bundle/JSON/collision defects), `--dry-run`, and opt-in `--register` (atomic merge into `~/.gemini/config/plugins.json`, detecting duplicate plugin collisions, BOM-encoded files, and refusing temporary git worktrees or conflicting paths unless `--force-register`).

### 4.1.1 Zero-Build GitHub Releases, Installer & Built-In Updater
- **Release Packaging (`scripts/build_release_bundle.py` & `.github/workflows/release.yml`):** On every semver tag `vX.Y.Z`, CI verifies manifest version parity (`plugin.json`, `.claude-plugin/plugin.json`, `server/pyproject.toml`, `server/src/financial_planner/__init__.py`), runs the full Python + UI test suites, builds & CSP-verifies `ui_dist/dashboard.html`, smoke-tests the unpacked bundle inside a strictly `chmod -R a-w` read-only `${PLUGIN_ROOT}` via `scripts/launch_mcp.py` in both installed (`${PLUGIN_DATA}/venv`) and empty `${PLUGIN_DATA}` modes (including under a hostile `UV_CONFIG_FILE` declaring an unreachable default index and `exclude-newer`), and publishes `financial-planner-vX.Y.Z-plugin.zip` (embedding `RELEASE_METADATA.json` + `managed_files` + `scripts/launch_mcp.py`, excluding dev/test files and root `AGENTS.md`), the matching `financial-planner-vX.Y.Z.mcpb` (§2.5.1), standalone `dashboard-vX.Y.Z.html`, `install_plugin.py`, and `SHA256SUMS.txt` to GitHub Releases.
- **Zero-Node First-Time Installer (`scripts/install_plugin.py`):** Stdlib-only Python 3.12+ installer (with automatic macOS `/etc/ssl/cert.pem` CA fallback when Homebrew Python has `cafile=None`) that downloads and SHA-256-verifies the latest GitHub Release zip directly into `~/.gemini/config/plugins/financial-planner/` (zero `git` and zero Node.js required), probes standard `uv` install locations with PATH warnings if needed, and proactively pre-warms `${PLUGIN_DATA}/venv` via `uv sync --frozen --no-dev` (with Windows locked-`.exe` `--inexact --no-install-project` fallback, `--skip-venv-sync`, and opt-in `--use-system-uv-index` for strictly firewalled enterprise mirrors that block `files.pythonhosted.org`, without touching `ledger.db`, `profile.yaml`, `imports/`, `backups/`, or OS Keyring).
- **Deterministic In-Plugin Updater (`server/src/financial_planner/updater.py` & `tools/updates.py`):** Supports `release_managed` (SHA-256 + zip-slip + CSP verification, staging, rollback snapshot, and Windows-safe in-place atomic file sync), `git_checkout` (clean `main` fast-forward + local Vite build or prebuilt release `dashboard.html` fetch), and `marketplace_readonly` (strictly advisory). After updating `release_managed` or `git_checkout` files and persisting `update_state.json`, runs a best-effort `uv sync --frozen --no-dev --inexact --no-install-project` dependency pre-warm against an already-initialized runtime venv (preserving existing editable/dev packages and unlocked Windows launchers) so restarting the MCP server completes in milliseconds with zero downloads. Honors zero outbound network at MCP server startup and in Demo Mode; in Live Mode, new `profile.yaml` files default `auto_check_updates: true` (existing profiles with `auto_check_updates: false` are preserved; toggleable anytime in **Connections**) so the dashboard performs at most one silent 24h ETag-cached GitHub Releases check after initial render.

### 4.2 Clean-Room Rebuild From Zero
To rebuild the entire application from zero using only `AGENTS.md` and `design/00`–`06`:
1. Initialize repo with `LICENSE` (Apache-2.0), `.gitignore` (blocking all private data/artifacts), `plugin.json`, `mcp_config.json`, `hooks.json`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `assets/logo.svg`, and `rules/AGENTS.md`.
2. Implement `hooks/readonly_guard.py` (Antigravity + `--format claude`) and `hooks/session_rules.py` per `design/01-security-and-readonly.md` and verify with the full hook security test matrix.
3. Implement `server/` (`pyproject.toml`, `db/schema.sql`, `db/repository.py`, `profile.py`, `secrets.py`, `demo_seed.py`) per `design/02-data-model.md`.
   - `util/` holds stdlib-only leaf helpers shared across layers, so any module can import them without cycles:
     - `util/numbers.py`: `safe_float`/`safe_optional_float` (reject `bool`, `NaN`, `±inf`), `round2`, `validate_finite`, `validate_int_range`.
     - `util/dates.py`: `utc_today` (the UTC calendar day that ledger snapshots are dated on), `add_months`, `month_shift`, `parse_iso_date_lenient`, `parse_iso_date_strict`, `ISO_DATE_RE`.
     - `util/text.py`: `CONTROL_CHAR_RE`, `LONG_DIGITS_RE`, `SSN_RE`, `EIN_RE`, `PII_LONG_DIGITS_RE`, `mask_digits`, `sha256_file` (positive `chunk_size`), `stable_id` (non-empty parts, integer `length` 1..64; reproduces existing `sha256(...)[:24]` ledger IDs).
     - `util/currency.py`: `SUPPORTED_DISPLAY_CURRENCIES`, `norm_currency`, `resolve_display_currency`, `DEFAULT_FX_USD_PER_EUR`.
     - `util/ledger_lock.py` (stdlib-only leaf module): `acquire_ledger_lock(db_path, exclusive, busy_message)` rejects symlinks/non-regular files, creates absent `<db>.lock` files with `0o600` (`O_CREAT | O_EXCL | O_NOFOLLOW`) on POSIX without opening/closing an existing lock inode, and locks that empty lock file beside the SQLite ledger. `AppRuntime.sync_lease()`, `AppRuntime.auth_ledger_lease()` (atomic mode/repo/secrets/epoch + shared lock for async OAuth/Plaid/PSD2 flows), and `AppRuntime.shared_ledger()` (used by backup exports, `credentials_only` imports, profile mutations/reloads, legacy session migration, spending pipeline runs, write tools, and non-seeding demo switches) hold it shared so concurrent operations still overlap. `AppRuntime.exclusive_ledger()` holds it exclusively around full/`connections_only` backup imports and demo resets/reseeds (`activate_demo_mode`). Neither waits: a conflict raises `LedgerBusyError`. The OS releases the lock if a process dies.
     - New code uses these instead of private copies; existing modules move over one area per PR and keep their old private names as re-exports.
4. Implement read-only connectors and statement parsers (`connectors/`) per `design/03-connectors-and-sync.md`.
   - `connector_config.py` is the single source of truth for `ALLOWED_CONNECTOR_TYPES`, `ALLOWED_CONFIG_KEYS_BY_CONNECTOR`, `SLUG_RE`, `RESERVED_SHARED_CREDENTIAL_SLUGS`, the property-portal parser hints and country-group pattern, and `validate_portal_url`. `tools/institutions.py` (institution slugs, config-key allowlist, reserved shared slugs, portal URL), `tools/real_estate.py` (property-portal validation), and `backup.py` (import/export) import these instead of keeping private copies, while `main.py` keeps re-exporting them for existing importers.
5. Implement all 9 deterministic engines (`engines/`, with `engines/_analyst_metrics.py` backing `engines/analyst.py`) per `design/04-financial-engines.md` and verify against the golden vectors in `design/06-testing-and-verification.md`.
6. Implement `main.py` (the composition root: re-exports, the `ui://` dashboard resource and `_load_dashboard_html`, `create_server` and `cli`), `app_capability_gate.py` (`AppCapabilityGate` FastMCP middleware withholding `app_*` tools and `APP_URI` from sessions without `UI_EXTENSION_ID`), and the `tools/` FastMCP tool registrations per `design/05-mcp-contracts-and-ui.md`.
   - `constants.py` (stdlib-only leaf module) holds the app identity and tool contract constants: `APP_URI`, `SERVER_API_VERSION`, `DASHBOARD_META`, `APP_ONLY_META`, `HostProfile`, `HOST_PROFILES`, `HOST_MODES`, pending-auth TTL/size caps, upload (`MAX_UPLOAD_ARCHIVE_BYTES`, `MAX_UPLOAD_ARCHIVE_B64_CHARS`), ticker-import, and Analyst validation limits (`RESERVED_ANALYST_SERIES_KEYS`, `MAX_ANALYST_BENCHMARKS`, `MAX_ANALYST_CUSTOM_COMPONENTS`, `MAX_ANALYST_SYMBOL_LEN`), config-key sets, `KNOWN_INSTITUTION_SECRET_FIELDS`, `SPENDING_WINDOW_DAYS`, `SQLITE_MAX_INT64`, `FALLBACK_HTML`.
   - `tool_args.py` (leaf module importing only stdlib + `.constants`) holds the strict tool-argument parsers (`parse_non_negative_float`, `parse_signed_float`, `parse_optional_tax_year`, `parse_finite_float`, `parse_int_range`, `parse_strict_bool`, `parse_analyst_benchmarks`, `parse_analyst_primary_benchmark`, `parse_analyst_custom_benchmark`) and `resolve_spending_window`.
   - Neither leaf module may import third-party packages or other `financial_planner` modules (`main`, `runtime`, `tools`, `harness`, `backup`, etc.); `main.py` re-exports all moved names (the parsers under their old `_parse_*` / `_resolve_spending_window` names) and `backup.py` re-exports `MAX_UPLOAD_ARCHIVE_BYTES` for existing importers.
   - `runtime.py` holds `AppRuntime` (live and isolated demo repositories, active profile, OS Keyring secret store, sync orchestrator, lifecycle lock and restore epochs, pending Enable Banking/Robinhood/Plaid authorization sessions) plus `default_data_dir` and `resolve_data_dir_arg`. `AppRuntime.sync_lease(reload_profile=False)` is the one way a write-heavy tool (`sync_sources`, `import_sheets_bootstrap`, `ingest_documents`, `record_parsed_statement`) marks a sync active: it pins the mode, restore epoch, repository and orchestrator, blocks mode switches, restores, and plugin updates (`assert_no_active_sync`) until released in `finally`, and `SyncLease.run_if_current(action)` drops late writes (net-worth snapshot, document status) once a restore or demo reset has bumped the epoch. Symmetrically, `AppRuntime.plugin_update_lease()` enforces Live Mode (`not self.demo`) and mutual exclusion against syncs, mode switches, restores, and concurrent plugin updates under `_lifecycle_lock`, and `AppRuntime.mark_restart_required(version)` blocks subsequent write-heavy sync/ingest/restore operations until the MCP server restarts after an on-disk plugin update. It may import connectors, `db`, `profile`, `secrets`, `demo_seed` and `constants`, but never `main`, `tools` or `harness`; `main.py` re-exports `AppRuntime`, `default_data_dir` and `resolve_data_dir_arg`.
   - `pending_auth.py` (stdlib-only leaf module) holds `PendingAuthStore[T]`, the thread-safe `(demo_mode, institution_id)` store behind the Enable Banking, Robinhood and Plaid pending authorization sessions: TTL purge on every `put`/`acquire` (monotonic clock), size cap evicting the entry closest to expiry, `acquire` leasing an entry after a caller-supplied `validate` (CSRF `state`, RFC 9207 `iss`) and before the in-flight check, `commit`/`release` honouring only the current lease token, and mode-scoped `clear_mode`. `AppRuntime.store_/acquire_/commit_/release_/clear_pending_{eb,rh,plaid}_auth` are thin wrappers that keep the provider-specific payloads and error messages.
   - `tools/` holds the MCP tool groups moved out of `create_server`. `tools/__init__.py` defines the frozen `ToolContext(mcp, runtime, app_tool, host, build_connections_payload, registered_app_tools)` (`eq=False, slots=True`, with `ConnectionsPayloadBuilder` protocol typing and `HostProfile` in `host`; `registered_app_tools` is a live read-only view of the `app_*` names registered so far, read at call time by `app_get_dashboard_state`); each `tools/<group>.py` exposes `register(ctx)` and defines its tools as closures over `ctx`, exactly as they were inside `create_server`. A tool group may import any non-composition layer (`runtime`, `constants`, `tool_args`, `connector_config`, `util/*`, engines, connectors, storage), but never `main`, `harness` or another tool group; `create_server` builds one `ToolContext` and calls each group's `register` once. Groups: `tools/dashboard.py`, `tools/sync.py`, `tools/auth_flows.py`, `tools/institutions.py`, `tools/analytics.py`, `tools/categories.py`, `tools/backup.py`, `tools/real_estate.py` and `tools/updates.py`. Every relative import in a tool module, including function-local ones, must climb from `financial_planner.tools` (`from ..connectors… import …`). Row-id bounds use `constants.SQLITE_MAX_INT64`.
   - `connections_payload.py` holds `ConnectionsPayloadBuilder` (protocol, re-exported by `tools/__init__.py`), `_credentials_present`, and `make_connections_payload_builder(runtime)`, which returns the `_build_connections_payload(country=None, *, include_ui_config=False)` closure that `create_server` passes to every group as `ToolContext.build_connections_payload` (used by `tools/dashboard.py`, `tools/sync.py` and `tools/backup.py`). It sits at the `runtime.py` layer and never imports `main`, `tools` or `harness`; `main.py` re-exports `_credentials_present`.
   - `dashboard_tabs.py` holds the per-tab dashboard payloads:
     - `build_dashboard_tab(...)` is the only definition of each tab's keys, filter validation and default engine arguments. Both `open_financial_dashboard` and `app_get_dashboard_state` call it.
     - Intended differences between the two tools are explicit arguments: `filters`, `include_category_lists`, `holdings_limit_per_account`, `transaction_limit` and `uncategorized_group_limit`.
     - `connections` returns UI-only config (`include_ui_config=True`). Only App-only tools pass the connections builder; `open_financial_dashboard` passes `None`, so that tab raises instead of exposing it to the model.
     - The `spending` tab runs its writing pipeline under `_lifecycle_lock` and `shared_ledger(operation)`; `operation` is the calling tool's name, used in the busy message.
     - `parse_allocation_filters` is also used by the allocation and ticker-category tools in `tools/dashboard.py`.
     - It sits at the `connections_payload.py` layer and never imports `main`, `tools` or `harness`.
7. Implement the 9-tab single-file React MCP App in `ui/` per `design/05-mcp-contracts-and-ui.md`, run `npm run build`, and verify zero external CDN URLs in the generated `dashboard.html`.
8. Write all `skills/*/SKILL.md` runbooks referencing the exact MCP tools and read-only guardrails.
9. Run `pytest`, `vitest`, zero-leak repo check, docs-integrity check, and Antigravity `GetAllPlugins` + live `aux_pane` smoke verification per `design/06-testing-and-verification.md`.
