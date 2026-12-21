# 01 — Security, Read-Only Enforcement & Privacy Specification

## 1. Threat Model & Core Guarantees

The Financial Planner handles sensitive personal wealth data and connects to live brokerage and banking ecosystems. Four invariants are **mandatory**:

1. **Zero Unauthorized Financial Action:** The agent MUST NEVER place, draft, modify, or cancel a trade, initiate a bank payment (PIS), transfer funds, or change account settings.
2. **Zero Credential Exposure:** Bank/broker passwords, MFA codes, API keys, and OAuth tokens MUST NEVER appear in git, chat prompts, tool logs, `ledger.db`, or `profile.yaml`.
3. **Zero Personal Data Leak in Open-Source Repo:** Real personal data (spreadsheet IDs, Drive folder IDs, account numbers, real balances, property addresses, private emails) MUST NEVER be tracked in git.
4. **Zero Bot/Access-Control Bypass:** Browser-assisted statement downloads require the human user to sign in and solve any MFA/CAPTCHA directly in a visible browser window.

## 2. Four-Layer Read-Only Defense-in-Depth

### Layer 1 — Upstream API & Scope Minimization
- **IBKR Flex Web Service:** Static read-only report token — zero trading endpoints exist.
- **IBKR Official MCP (`api.ibkr.com/v1/api/mcp-public`):** Never opt into Autonomous Trading; client enforces read-only tool allowlist.
- **Robinhood Official MCP (`agent.robinhood.com/mcp/trading`):** Client pins MCP and OAuth discovery/DCR/token URLs to official Robinhood hosts (`agent.robinhood.com`, `robinhood.com`, `api.robinhood.com`), validates loopback `redirect_uri` + PKCE (`S256`) + CSRF `state` + RFC 9207 `iss`, enforces a strict read-only tool allowlist (`get_*` only), and instructs the user to leave any Robinhood MCP / Agentic sub-account unfunded ($0) with Trade Approvals ON in the Robinhood app.
- **Charles Schwab:** Developer API connector implements only HTTP `GET` routes; Official MCP client enforces read-only tool allowlist.
- **Enable Banking (EU PSD2/XS2A):** Requests AIS (`Account Information Services`) permissions exclusively; never registers or calls PIS (`Payment Initiation Services`) endpoints.
- **SimpleFIN Bridge:** Protocol is structurally read-only.
- **Plaid (`plaid`):** Pins API calls strictly to canonical origin matching the selected environment (`production.plaid.com` for `production`, `sandbox.plaid.com` for `sandbox`, rejecting any path/query/fragment injection) and Hosted Link URLs to `hosted.plaid.com` / `*.plaid.com`; disables HTTP redirects (`follow_redirects=False`) and enforces an explicit read-only + Link endpoint allowlist (`/link/token/create`, `/link/token/get`, `/item/public_token/exchange`, `/accounts/get`, `/transactions/sync`, `/investments/holdings/get`) with zero `/transfer/*`, `/payment_initiation/*`, `/bank_transfer/*`, `/wallet/transaction/execute`, or `/item/remove` calls.
- **Google Drive & Google Sheets:** Uses strictly `gdrive readonly` and `gsheets readonly` commands (and `drive.readonly` OAuth scope if standalone mode is used).

### Layer 2 — Deterministic `PreToolUse` Hook for Antigravity & Claude Code (`hooks/readonly_guard.py`)

One script serves both hosts. `--format antigravity` (the default) speaks the Antigravity contract below; `--format claude` translates Claude Code's payload into the same shape, runs the identical evaluation rules, and translates the decision back (see **Claude Code Adapter** below).

Antigravity: configured in `hooks.json`:
```json
{
  "financial-readonly-guard": {
    "PreToolUse": [
      {
        "matcher": ".*",
        "hooks": [
          {
            "type": "command",
            "command": "python hooks/readonly_guard.py",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

#### Stdin / Stdout JSON Contract (Antigravity camelCase protojson)
- **Stdin input:**
  ```json
  {
    "hookEventName": "PreToolUse",
    "toolCall": {
      "id": "toolu_01",
      "name": "<tool_name>",
      "args": { "...": "..." }
    }
  }
  ```
- **Stdout output:**
  ```json
  {
    "decision": "allow" | "deny" | "force_ask",
    "reason": "Human-readable explanation"
  }
  ```

#### Exact Evaluation Rules (Evaluated in Strict Priority Order)
1. **Fail-Closed on Parse Error for Financial Tools:** If stdin is malformed JSON, return `{"decision": "force_ask", "reason": "readonly_guard could not parse hook payload"}` (never silently allow an unparsed payload).
2. **Hard `deny` — Financial Execution / Order / Transfer / Payment Tool Names:**
   When `toolCall.name` (case-insensitive) belongs to a financial/broker/bank MCP namespace (matches `ibkr|schwab|robinhood|broker|bank|financial[_-]?planner|enable[_-]?banking|simplefin|teller|plaid|lunchflow`) OR any MCP tool (`mcp_` / `call_mcp_tool` where `ServerName` or `ToolName` matches):
   - Extract effective tool name (`ToolName` when `name == "call_mcp_tool"`, else `name`), strip known financial server prefixes, and normalize to `snake_case`.
   - Always hard-`deny` any tool containing an explicit `pis` token (`(^|[_-])pis([_-]|$)`), even on local planner namespaces.
   - Verified local `financial-planner` tools (`is_local_planner` with strict `_local_tool_name(effective_tool) in LOCAL_SAFE_TOOLS`, including read-only and local UI tools such as `get_accounts_overview`, `app_update_account`, `app_set_ticker_category`, `app_import_ticker_categories`, `app_reclassify_holdings`, `manage_real_estate_asset`, `app_upsert_property`, `app_delete_property`, `app_upsert_mortgage`, `app_delete_mortgage`, `app_upsert_property_portal`, `app_delete_property_portal`, `app_upsert_property_ledger_entry`, `app_delete_property_ledger_entry`, `export_database_backup`, `inspect_database_backup`, `app_list_backups`, `app_export_backup`, `app_inspect_backup`, `check_plugin_updates`, and `app_check_plugin_updates`) are explicitly allowlisted, while local restore and plugin-update tools (`LOCAL_FORCE_ASK_TOOLS`: `import_database_backup`, `app_import_backup`, `update_plugin`, and `app_install_plugin_update`) are gated via segment-aware `_local_gate_candidates(effective_tool)` across financial-namespace calls (after forbidden-action `deny` checks so explicit trade/transfer actions are never downgraded to `force_ask`) and return **`force_ask`** to require host-level user approval before modifying local `ledger.db`/`profile.yaml` or plugin installation files (disjoint 1-to-1 parity with `create_server()` is enforced by `test_docs_integrity.py`). Additionally, if an agent/LLM `PreToolUse` invocation targeting `app_export_backup` or `app_import_backup` (likewise matched unconditionally via `_local_gate_candidates` across the financial namespace so whitespace/colon/`__`/look-alike server routing cannot fail open) passes `passphrase`, `include_encrypted_credentials=True` (on `app_export_backup`), or `credentials_only=True` (on `app_import_backup`), the hook returns **hard `deny`** to enforce the zero-LLM-keyring boundary; `app_` is **never** treated as a generic read-only prefix on remote broker/bank servers (so e.g. `mcp_robinhood_app_create_order`, `mcp_ibkr_app_buy_stock`, or remote broker `update_account` / `delete_account` are hard-denied).
   - Hard `deny` read-only-prefixed query tools (`get|list|read|fetch|describe|search|view|inspect|show|check|analyze|simulate|load`) if they contain any unambiguous mutating verb+noun (`place|submit|create|send|execute|confirm|modify|update|replace|cancel|draft|stage|preview|review|exercise|approve|decline|initiate|close|delete|remove|authorize|disable|buy|sell|short|cover|withdraw` + up to 2 qualifiers + `order|orders|trade|trades|approval|approvals|execution|instruction|option|position|positions|stock|stocks|share|shares|etf|funds|transfer|wire|ach|sepa|payment|payments|withdrawal|deposit|pis|account|item|wallet|transaction|transactions`), any noun-first mutation (`NOUN_VERB_MUTATION_RE`, including `update` — e.g. `item_remove`, `account_update`, `bank_transfer_create`, `payment_initiation_payment_create`, `wallet_transaction_execute`, `wallet_create`, `item_access_token_invalidate`), or any chained write verb (`(?:and|then)_(?:buy|sell|...|create|send|open|close|exercise|review|approve|decline|initiate|update|delete|remove|authorize|disable|invalidate)`), while preserving legitimate read queries like `get_open_positions`, `get_open_orders`, `accounts_get`, `transactions_sync`, and `item_get`.
   - Hard `deny` all other non-read-only-prefixed financial tools matching the broad verb+noun regex (including `update`, `open`, `review`, `exercise`, `approve`, `decline`, `remove`, `authorize`), noun-first mutation regex (`NOUN_VERB_MUTATION_RE`), chained write verbs, or start-anchored write verbs (`buy|sell|short|cover|trade|order|transfer|wire|withdraw|deposit|pay|initiate_pis|pis|exercise|approve|decline`, checked both directly and after stripping any leading `app_`).
   - Also inspect `args` values for non-allowlisted financial MCP calls (`action|side|order_action|order_type|operation|intent` in `FORBIDDEN_ACTION_VALUES`, including `buy`, `sell`, `place_order`, `modify_order`, `update_order`, `update_account`, `transfer`, `wire`, `withdraw`, `initiate_payment`, `initiate_pis`).
3. **`force_ask` — Google Drive & Google Sheets Mutations via `run_command`:**
   When `toolCall.name == "run_command"`, inspect `args.CommandLine` (case-insensitive):
   - If command invokes `\b(gsheets|gdrive)\b.*\bmutate\b`, return:
     `{"decision": "force_ask", "reason": "Financial Planner read-only guard: mutating Google Sheets/Drive requires explicit per-call user approval."}`
   - If command invokes `curl|wget|invoke-restmethod|invoke-webrequest|python` targeting known broker order or bank payment/transfer endpoints (`api\.ibkr\.com.*/iserver/account/.*/order|api\.schwabapi\.com/trader/v1/accounts/.*/orders|agent\.robinhood\.com.*order|api\.enablebanking\.com.*/payments|(?:production|sandbox|development)\.plaid\.com.*/(?:transfer|payment_initiation|bank_transfer|wallet/transaction/execute|wallet/create|item/remove|item/access_token/invalidate)`) with mutating HTTP methods (`-X\s*(POST|PUT|DELETE)|Method\s*(Post|Put|Delete)|requests\.(post|put|delete)`), return **hard `deny`**.
4. **Default `allow`:** All other tools (including all `financial-planner` read-only tools, `gsheets readonly`, `gdrive readonly`, standard workspace dev tools) return `{"decision": "allow"}`.

#### Claude Code Adapter (`--format claude`)
Configured inline in `.claude-plugin/plugin.json` (never `hooks/hooks.json`, which Antigravity warns about), anchored matcher `^(mcp__.*|Bash|PowerShell|Monitor)$`, command `uv run --quiet --no-config --offline --no-sync --directory "${CLAUDE_PLUGIN_ROOT}/server" python -I "${CLAUDE_PLUGIN_ROOT}/hooks/readonly_guard.py" --format claude` (Claude Code runs hooks in the user's project directory, so paths must be absolute; anchoring `uv` to `"${CLAUDE_PLUGIN_ROOT}/server"` with `--no-sync --no-config --offline --quiet` and running `python -I` avoids failing open with exit `127` on stock macOS/Linux without bare `python`, isolates hooks from any untrusted/broken `<cwd>/.venv`, `VIRTUAL_ENV`, or `PYTHONPATH` in the user's repo, and stays completely offline).
- **Stdin input (snake_case):** `{"hook_event_name": "PreToolUse", "tool_name": "<name>", "tool_input": {...}, ...}`.
- **Normalization (`normalize_claude_payload`) into the Antigravity shape before the rules above run:**
  - `mcp__<server>__<tool>` → `call_mcp_tool` with `ServerName`, `ToolName=<tool>`, `Arguments=tool_input`. Blank `server` or `tool` fails closed. Only this plugin's exact server key `plugin_financial-planner_planner` with a single-segment tool name (no `__`) maps to `financial-planner_planner`; every other server (including double-underscore look-alikes like `plugin_financial-planner_planner__ibkr`) is prefixed `external__<server>` so `_extract_mcp_target`'s Antigravity local-planner regex can never grant `is_local=True` to look-alikes (`financial-planner`, `financial-planner_planner`, `plugin_financial-planner_other`, `plugin_evil_financial-planner_planner`) while `FINANCIAL_NAMESPACE_RE` still matches financial server names.
  - `Bash` / `PowerShell` / `Monitor` → `run_command` with `CommandLine=tool_input.command` (non-string `command` fails closed).
  - A missing/blank `tool_name`, Unicode control/format/line-separator characters (`Cc`/`Cf`/`Zl`/`Zp`), non-dict `tool_input`, or literal `call_mcp_tool` normalizes to `{}`, which fails closed (`force_ask` → `"ask"`); non-`mcp__*` Antigravity local prefixes are routed with `external__` (`is_local=False`). Whitespace is normalized in `_camel_to_snake`, and `_local_tool_name` strips only our own local Antigravity prefix (never foreign broker prefixes or `:`/`__` segments).
- **Stdout output (`to_claude_output`):** `allow` → **no output at all** (exit 0); `deny` → `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "..."}}`; `force_ask` (including malformed JSON) or any unexpected/missing decision → fail closed with `permissionDecision: "ask"`. An explicit Claude Code `allow` would skip the user's normal permission prompt, so the guard must never emit it; `rebuild.py`'s smoke probes and `tests/test_rebuild.py` fail if it does.

### Layer 3 — Local MCP Server Read-Only Implementation
- `server/src/financial_planner/` contains zero HTTP `POST`/`PUT`/`DELETE` calls to trading or payment endpoints (only OAuth 2.0/2.1 token exchange & RFC 7591 Dynamic Client Registration, IBKR Flex read-only report request, Enable Banking AIS consent creation, and allowlisted Plaid Link / read-only data sync endpoints).
- `connectors/mcp_readonly_client.py` enforces a **positive allowlist** per upstream broker MCP server AND applies the mirrored denylist regexes (`UNAMBIGUOUS_WRITE_RE` / `START_WRITE_VERB_RE` including `update`, plus `FORBIDDEN_ACTION_PREFIXES` including `update_`) as a second check before calling any remote MCP tool.

### Layer 4 — Runtime Advisor Guardrails (`rules/AGENTS.md`)
- Antigravity loads `rules/AGENTS.md` itself. Claude Code has no plugin rules folder, so the `SessionStart` hook `hooks/session_rules.py` (stdlib-only) emits the same file as `hookSpecificOutput.additionalContext`. The file stays host-neutral (no `${PLUGIN_DATA}`) and well under Claude Code's 10,000-character inline context limit (`tests/test_session_rules.py`).
- Instructs the model to refuse trade execution requests, never solicit credentials in chat, check VPN/country group before syncing, always report data freshness + FX rate, and attach tax/investment planning disclaimers.

## 3. Secrets & Credential Storage (`server/src/financial_planner/secrets.py`)

- Uses Python `keyring` with service namespace `"antigravity-financial-planner"`.
- Key naming convention: `"{connector_id}:{field}"`, e.g.:
  - `ibkr_flex:token`
  - `ibkr_mcp:oauth_token_json`
  - `robinhood_mcp:oauth_token_json`, `robinhood_mcp:client_id` (or per-institution `<inst_id>:oauth_token_json` + `<inst_id>:client_id`)
  - `schwab_api:client_secret`, `schwab_api:oauth_token_json`
  - `enable_banking:private_key_pem`, `enable_banking:app_id`, `enable_banking:redirect_url` (shared app-level defaults across all EU PSD2 bank rows), plus per-bank `<inst_id>:session_id` (and optional per-bank overrides `<inst_id>:private_key_pem`, `<inst_id>:app_id`, `<inst_id>:redirect_url`)
  - `simplefin:access_url`
  - `plaid:client_id`, `plaid:secret`, `plaid:sandbox_secret` (shared app-level defaults across all US/CA Plaid bank rows), plus per-bank `<inst_id>:access_token` (and optional per-bank overrides `<inst_id>:client_id`, `<inst_id>:secret`, `<inst_id>:sandbox_secret`)
  - `teller:cert_pem`, `teller:key_pem`, `teller:access_token` *(legacy/deprecated — Teller.io shut down its API in July 2026)*
  - `gdrive_oauth:token_json`
- Fallback for CI / headless tests AND Demo Mode isolation: an injectable in-memory `MemorySecretStore` (never written to disk). Switching into Demo Mode (`--demo` or `load_demo_data`) swaps `runtime.secrets` to an isolated `MemorySecretStore` so demo credential saves, authorizations, or deletions NEVER touch the live OS Keyring.
- **Non-Blocking OS Keyring Lock Handling (`KeyringSecretStore` & `KeyringStatus`):**
  - Locked or uninitialized OS keyrings MUST never hang MCP tool calls waiting for invisible GUI password dialogs (e.g., Chrome Remote Desktop, SSH, headless/remote sessions, or locked desktop keychains).
  - `KeyringSecretStore.get_status()` (and the `get_secret_store_status()` / `non_blocking_read_view()` helpers) probe active OS backends non-interactively and return a secret-free `KeyringStatus` (`available`, `state: "unlocked" | "locked" | "unavailable" | "in_memory"`, `backend`, `reason`, `unlock_hint`, with host-neutral unlock hints safe for chat-only hosts):
    - **Linux `SecretService` (GNOME Keyring / KeePassXC):** Runs inside a bounded timeout/semaphore guard (`_run_secretservice_with_timeout`) so a hung `dbus-daemon` or Secret Service daemon fails fast as `unavailable` without spawning unbounded threads; opens D-Bus via `secretstorage.dbus_init()` (always closed on `BaseException`/`finally`) and resolves `preferred_collection` (missing explicit `preferred_collection` reports `unavailable`) or `get_collection_by_alias(bus, "default")` — never calling `get_default_collection()` (which falls back to an interactive `create_collection()` GUI prompt), `collection.unlock()`, or `item.unlock()`. Reads, writes, and deletes execute inside a single D-Bus connection, checking both `collection.is_locked()` and per-item `item.is_locked()` (including before `create_item(..., replace=True)`) and translating `LockedException` into `KeyringLocked`.
    - **Linux KDE `KWallet` (`DBusKeyring` / `DBusKeyringKWallet4`):** Serialized via `_KWALLET_LOCK`, checks `NameHasOwner` via timed `bus.call_blocking(..., timeout=...)` (with `bus.name_has_owner(...)` fallback, avoiding D-Bus auto-activation), calls `bus.get_object(..., introspect=False)` and `networkWallet()` / `isOpen(...)` with explicit D-Bus timeouts (treating empty `networkWallet()` as `unavailable`), uses open `handle >= 0` entries directly (accepting `dbus.Int32` subclasses and rejecting non-zero `writePassword`/`removeEntry` return codes without falling through in `ChainerBackend`) without calling `open(...)`, and maps cancelled set/delete errors (`PasswordSetError` / `PasswordDeleteError`) to `KeyringLocked` (note: `dbus-python`'s `SessionBus()` and initial `handle == -1` open calls do not support a per-call timeout kwarg).
    - **Linux `ChainerBackend`:** Flattens sub-backends in priority order (cycle-safe) without double-probing children; the highest-priority non-unavailable backend governs lock state consistently across `get_status()`, reads, writes, and deletes (preventing split-brain writes and avoiding masking a locked higher-priority store behind a lower-priority unlocked one), skips locked lower-priority secondary backends on reads so cache misses never hang, and preserves secondary `KeyringLocked` on deletes when no unlocked backend deleted the entry (preventing false "already deleted" success while a secret stays in a locked secondary store).
    - **macOS `Keychain` (`macOS.Keyring`):** On `sys.platform == "darwin"`, safely initializes `Security.framework` under `_MACOS_SECURITY_LIB_LOCK` (publishing `_MACOS_SECURITY_LIB` before `_MACOS_SECURITY_LIB_LOADED`) and calls `SecKeychainGetStatus(None, &status)` via `ctypes` (strictly fail-open when a custom `KEYCHAIN_PATH` / `backend.keychain` is set, if the symbol is absent, or if an unknown `OSStatus` is returned; only `rc == 0` with `kSecUnlockStateStatus` (`0x1`) unset reports `locked`, and `-25307` reports `unavailable`), and maps `errSecInteractionNotAllowed` (`-25308`) — plus `KeychainDenied` (`-128`) wrapped in `PasswordDeleteError` on delete — to `KeyringLocked` without disabling macOS user interaction for unlocked keychains.
    - **Windows (`WinVaultKeyring`):** Zero new Win32 calls; runs unchanged with UTF-16LE chunking preserved.
    - **`fail.Keyring` / `null.Keyring`:** Reported immediately as `state="unavailable"` and blocked on direct reads/writes/deletes (so direct `null.Keyring` never silently drops saved credentials).
  - **Fail-Closed Reads vs. Fail-Fast Writes:** `get_secret()` / `has_secret()` fail closed (`None` / `False`) in milliseconds so `open_financial_dashboard`, `get_connections_status`, and `AppRuntime.__init__` never hang (deferring legacy Enable Banking `session_id` migration until the live keyring unlocks and retrying automatically via `AppRuntime.retry_pending_live_session_migration()` on connections refresh or live sync); `set_secret()` / `delete_secret()` propagate `KeyringLocked` (with host-neutral OS unlock instructions) immediately so writes/rotations/deletes never corrupt chunks or hang. `SyncOrchestrator.run_sync()`, `backup.py`, `tools/auth_flows.py` (Enable Banking, Robinhood, Plaid), `tools/analytics.py` (`backfill_ibkr_flex`), `tools/institutions.py` (`app_delete_institution`), and `connectors/plaid.py` (mid-sync lock detection) surface the same actionable locked-keyring guidance rather than misleading missing-key errors, while credential-free sources (`market_data_global`, local statements, Demo Mode) continue working normally.
- **Large Secret Chunking:** Because Windows Credential Manager enforces a 2,560-byte UTF-16LE blob limit per entry (`CredWrite`), `KeyringSecretStore` transparently splits secrets exceeding 2,048 UTF-16LE bytes (such as 2048/4096-bit RSA `.pem` keys or certificate chains, capped at 256 KB) into generation-scoped OS Keyring chunks (`{connector_id}:{field}::chunk:{gen}:{i}`) indexed by a SHA-256 verified JSON manifest stored at `{connector_id}:{field}`. Writes and deletes are serialized in-process via a lock; readers rely on generation-scoped chunk keys and SHA-256 verification so half-written secrets are never returned (a concurrent reader may transiently see `None` during rotation), and post-swap old-generation cleanup is best-effort (an abrupt crash between manifest update and old-chunk deletion can leave unreachable chunks). Persistent secrets stay inside OS Keyring (Teller mTLS is the sole ephemeral exception, writing a temporary cert/key dir removed strictly in `finally:` for `ssl.load_cert_chain`).
- MCP tool responses MUST **redact** any secret value and return only boolean `has_credentials: true/false` and expiry metadata.
- **Portable Backups & Optional Encrypted Keyring Transfer (`server/src/financial_planner/backup.py`):**
  - Default exports and all model-facing chat tools (`export_database_backup`, `inspect_database_backup`, `import_database_backup`) are **strictly secret-free** (`contains_secrets: false`, legacy `config_json.session_id` scrubbed) and NEVER accept passphrases or read/write OS Keyring secrets.
  - Opt-in passphrase-encrypted credential transfer (`credentials.enc`) is available **exclusively via UI app-only tools** (`app_export_backup`, `app_import_backup`, `visibility: ["app"]`) so passphrases and secrets never enter chat history or model context. Uses `Scrypt(n=65536, r=8, p=1, dklen=32)` + `AES-256-GCM` (16-byte random salt, 12-byte random nonce, canonical header AAD), enforces strict passphrase length (`12..256` chars) and KDF parameter bounds on decrypt (anti-DoS), validates every decrypted key/format before any DB/keyring write, and defaults to `overwrite_existing_credentials=False`.
- **Plugin Self-Update Supply-Chain Guardrails (`server/src/financial_planner/updater.py` & `scripts/install_plugin.py`):**
  - **Origin & Redirect Pinning:** Only HTTPS requests to `api.github.com/repos/karlhiramoto/financial-planner/releases*`, `github.com/karlhiramoto/financial-planner/releases/download/*`, and GitHub's release asset CDNs (`objects.githubusercontent.com`, `release-assets.githubusercontent.com`) are permitted; every redirect hop is re-validated (`follow_redirects=False`).
  - **SHA-256 Integrity & Archive Safety:** Every release `.zip` or `dashboard.html` download must match `SHA256SUMS.txt` verbatim before extraction (verifying download integrity against corruption, truncation, or CDN mix-ups; note that because `SHA256SUMS.txt` is hosted on the same GitHub Release over TLS, this guarantees integrity rather than independent cryptographic authenticity beyond TLS and GitHub repository/release permissions). Zip extraction enforces entry count (`<= 500`), per-file (`<= 10 MiB`), and total uncompressed (`<= 25 MiB`) caps on actually streamed bytes, rejects symlinks, non-regular entries, case collisions, NTFS Alternate Data Streams (`:`), Windows reserved names, and path traversal (`..`, absolute/drive paths), and validates staged `plugin.json` version parity and single-file CSP compliance before modifying `${PLUGIN_ROOT}`. Only directories explicitly stamped with `install_source: "github_release_installer"` in `RELEASE_METADATA.json` are classified `release_managed` (raw release archives unpacked by Marketplace remain `marketplace_readonly`).
  - **Confirmation, Rollback & Data Isolation:** `update_plugin` requires both `confirm=True` and `hooks/readonly_guard.py` `force_ask` confirmation; updates acquire `runtime.plugin_update_lease()` under `_lifecycle_lock` (blocking Demo Mode, active financial syncs, mode switches, restores, and concurrent updates), call `runtime.mark_restart_required(...)` after a successful on-disk update so write-heavy sync/ingest/restore tools refuse mixed-version execution until restart, roll back cleanly on mid-swap errors (preserving the rollback backup directory under `${PLUGIN_DATA}/update_cache/failed-rollback-*` if rollback itself encounters errors), never overwrite dirty git working trees or non-`main` branches, and never touch `${PLUGIN_DATA}/ledger.db`, `profile.yaml`, `imports/`, `backups/`, or OS Keyring.
  - Hostile archive & SQLite import hardening: backup paths are strictly confined to `${PLUGIN_DATA}/backups/` or `${PLUGIN_DATA}/imports/` (blocking `.staging` and symlinks); ZIP extraction validates `manifest.json` first and enforces entry count (`<= 16`), allowlisted entry names, `posixpath.normpath`, regular POSIX modes only, no duplicates/symlinks/ZipCrypto, bounded streaming reads (including inside `list_available_backups()`), SQLite magic header check, compression-ratio safety cap, and SHA-256 verification against `manifest.json`; SQLite inspection sets `PRAGMA trusted_schema = OFF`, `PRAGMA query_only = ON`, and a read-only `set_authorizer` blocking `ATTACH`/writes, validates `sqlite_master` BEFORE `integrity_check` (rejecting triggers, views, virtual tables, unknown tables, non-canonical/expression indexes, `CHECK`/`GENERATED` DDL gadgets, generated/hidden columns via `PRAGMA table_xinfo`, broken FKs, and future unsupported schema versions), and re-validates every imported institution's canonical ID, reserved shared slug constraints, `portal_url`, and connector endpoint URLs through SSRF validators before committing.

## 4. Open-Source Zero-Leak Protection

1. `.gitignore` blocks all databases, `.env`, key files, `profile.yaml`, `credentials.enc`, `*.enc`, `imports/`, `backups/`, `*.fpbackup`, `financial-planner-backup-*.zip`, `financial-planner-connections-*.zip`, `pre-import-*.zip`, and raw statements (`.pdf`, `.csv`, `.ofx`, `.qfx`, `.xlsx`) except anonymized fixtures under `server/tests/fixtures/`.
2. Automated test `server/tests/test_zero_leak.py` scans all `git ls-files` tracked text files (`.py`, `.ts`, `.tsx`, `.js`, `.mjs`, `.cjs`, `.json`, `.md`, `.sql`, `.yaml`, `.yml`, `.toml`, `.css`, `.html`, `.svg`, `.csv`, `.xml`, `.txt`, `.sh`, `.ps1`) and fails if any tracked file contains:
   - Private keys (`-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----`)
   - Live API tokens / OAuth bearer secrets / JWTs (`eyJ...`) / AWS or LLM keys (`AKIA...`, `sk-...`) / Plaid live production access tokens (`access-production-<uuid>`) / SimpleFIN access URLs (`https://.*:.*@bridge\.simplefin\.org`)
   - Google Drive / Sheets IDs that appear outside obvious placeholder examples (`YOUR_SPREADSHEET_ID`, `DEMO_FOLDER_ID`)
   - Hardcoded real account numbers or personal email addresses outside Apache-2.0 / plugin author metadata.
3. All `profile.yaml` and `ledger.db` files live strictly inside `${PLUGIN_DATA}`, never inside `${PLUGIN_ROOT}`.
4. **Runtime PII & Secret Redaction:**
   - `connectors/broker_snapshot.py::resolve_broker_account_id` hashes new broker `external_id` values containing 5+ digits (normalized case-insensitively) into deterministic PII-free IDs (`<inst_id>_bh_<hash12>`) while preserving legacy rows on upgrade, and `mask_broker_account_name` masks any 5+ digit account number in fallback or echoed broker display names to `...<last4>` so raw brokerage account numbers never leak via `accounts.id` or `accounts.name`.
   - `connectors/gdrive_statements.py::_redact_sensitive_preview` redacts US SSNs (hyphenated or label-anchored space-separated), EINs, Spanish DNI/NIE/NIF, email addresses, IBANs, IIN+Luhn-valid 15/16-digit payment card numbers, labeled account/tax/card identifiers, and 7+ digit runs from `raw_preview_text` and ingestion error messages (`_read_bounded_text_preview`, `extract_pdf_preview`, and `_sanitize_ingestion_error`, redacting before final truncation).
   - `connectors/base.py::redact_secrets` scrubs URL userinfo, Bearer/Basic headers, OAuth/Plaid query params (`code`, `client_secret`, `session_id`, `token`, etc.), and both JSON double-quoted and Python single-quoted secret fields (`secret`, `sandbox_secret`, `public_token`, `link_token`, `session_id`, `id_token`, `access_token`, `refresh_token`, `client_secret`, `private_key`).
