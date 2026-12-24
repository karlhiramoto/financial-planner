"""Process-wide runtime state for the Financial Planner MCP server.

`AppRuntime` owns the live and isolated demo SQLite repositories, the active `profile.yaml`, the OS
Keyring secret store, the sync orchestrator, lifecycle locks and restore epochs, and the
short-lived pending OAuth/PSD2 authorization sessions (Enable Banking, Robinhood, Plaid).
`default_data_dir` / `resolve_data_dir_arg` pick `${PLUGIN_DATA}` safely. Moved out of `main.py`
(which re-exports these names); must never import `main`, `tools` or `harness`.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

from .connectors.base import BaseConnector, IpCountryChecker, SyncOrchestrator, redact_secrets
from .connectors.enable_banking import EnableBankingConnector
from .connectors.ibkr import IbkrFlexConnector, IbkrMcpConnector
from .connectors.market_data import (
    KnownPriceSnapshot,
    MarketDataConnector,
    apply_last_known_price_fallback,
    is_market_quoteable_holding,
    is_unpriced_holding,
)
from .connectors.plaid import PlaidConnector
from .connectors.robinhood import RobinhoodMcpConnector
from .connectors.schwab import SchwabApiConnector, SchwabMcpConnector
from .connectors.simplefin import SimpleFinConnector
from .connectors.teller import TellerConnector
from .constants import (
    MAX_PENDING_EB_AUTH_ENTRIES,
    MAX_PENDING_PLAID_AUTH_ENTRIES,
    MAX_PENDING_RH_AUTH_ENTRIES,
    PENDING_EB_AUTH_TTL_SECONDS,
    PENDING_PLAID_AUTH_TTL_SECONDS,
    PENDING_RH_AUTH_TTL_SECONDS,
)
from .db.repository import LedgerRepository
from .demo_seed import ensure_demo_profile_defaults, is_demo_seed_current, seed_demo_data
from .engines.net_worth import compute_net_worth_summary
from .pending_auth import PendingAuthStore
from .profile import (
    UserProfile,
    ensure_private_dir,
    load_profile,
    parse_profile_bytes,
    save_profile_with_bytes,
)
from .secrets import KeyringSecretStore, MemorySecretStore, SecretStore, get_secret_store_status
from .util.currency import SUPPORTED_DISPLAY_CURRENCIES


_INVALID_DATA_DIR_LITERALS = frozenset(
    {".", "./", ".\\", "~", "~/", "${PLUGIN_DATA}", "$PLUGIN_DATA", "${PLUGIN_ROOT}", "$PLUGIN_ROOT"}
)
_UNEXPANDED_VAR_PREFIXES = ("$PLUGIN_DATA", "$PLUGIN_ROOT")
_WIN_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")


def _validate_data_dir_candidate(raw: str | Path | None, *, plugin_root: Path) -> Path | None:
    """Return a safe resolved absolute data dir, or `None` if unsafe/unusable."""
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if (
        not cleaned
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
        or cleaned in _INVALID_DATA_DIR_LITERALS
        or "${" in cleaned
        or any(cleaned == p or cleaned.startswith((f"{p}/", f"{p}\\")) for p in _UNEXPANDED_VAR_PREFIXES)
    ):
        return None
    try:
        expanded = Path(cleaned).expanduser()
    except (OSError, ValueError, RuntimeError):
        return None
    if _WIN_DRIVE_REL_RE.match(cleaned) or not expanded.is_absolute():
        return None
    try:
        ancestor = expanded
        missing_parts: list[str] = []
        while not os.path.lexists(ancestor) and ancestor != ancestor.parent:
            missing_parts.append(ancestor.name)
            ancestor = ancestor.parent
        if ".." in missing_parts:
            return None
        resolved_base = ancestor.resolve(strict=True)
        resolved = resolved_base.joinpath(*reversed(missing_parts)) if missing_parts else resolved_base
        resolved_root = plugin_root.resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    if resolved == resolved.parent:
        return None
    if resolved == resolved_root or resolved.is_relative_to(resolved_root):
        return None
    if os.path.exists(resolved_root):
        for cur in (resolved, *resolved.parents):
            try:
                if os.path.exists(cur) and os.path.samefile(cur, resolved_root):
                    return None
            except OSError:
                continue
    try:
        resolved_home = Path.home().resolve()
    except (OSError, ValueError, RuntimeError):
        resolved_home = None
    if resolved_home is not None:
        if resolved == resolved_home:
            return None
        try:
            if os.path.exists(resolved) and os.path.exists(resolved_home) and os.path.samefile(resolved, resolved_home):
                return None
        except OSError:
            pass
    return resolved


def default_data_dir() -> Path:
    plugin_root = Path(__file__).resolve().parents[3]
    for var in ("FINANCIAL_PLANNER_DATA_DIR", "PLUGIN_DATA"):
        candidate = _validate_data_dir_candidate(os.environ.get(var), plugin_root=plugin_root)
        if candidate is not None:
            return candidate
    if sys.platform == "win32":
        local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app_data:
            valid_local = _validate_data_dir_candidate(local_app_data, plugin_root=plugin_root)
            if valid_local is not None:
                win_candidate = _validate_data_dir_candidate(
                    valid_local / "financial-planner", plugin_root=plugin_root
                )
                if win_candidate is not None:
                    return win_candidate
        fallback = Path.home() / "AppData" / "Local" / "financial-planner"
    else:
        fallback = Path.home() / ".local" / "share" / "financial-planner"
    validated = _validate_data_dir_candidate(fallback, plugin_root=plugin_root)
    if validated is None:
        raise ValueError(
            f"Default data directory '{fallback}' resolves to an unsafe location "
            "(root, bare home, symlink loop, or inside plugin root)."
        )
    return validated


def resolve_data_dir_arg(raw: str | Path | None) -> Path:
    """Resolve `--data-dir` safely, falling back to `default_data_dir()` if invalid or inside the plugin repo.

    Guards against host environments where `${PLUGIN_DATA}` expands to `""`, unexpanded
    `"${PLUGIN_DATA}"`, `"$PLUGIN_DATA/..."`, relative paths, filesystem roots, bare home,
    control chars, symlink loops, or `"."` (which resolves to `plugin_root/server`).
    """
    plugin_root = Path(__file__).resolve().parents[3]
    candidate = _validate_data_dir_candidate(raw, plugin_root=plugin_root)
    if candidate is not None:
        return candidate
    return default_data_dir()


def _read_profile_bytes(data_dir: Path) -> bytes | None:
    path = data_dir / "profile.yaml"
    try:
        return path.read_bytes()
    except OSError:
        return None


_T = TypeVar("_T")


@dataclass(frozen=True, eq=False)
class SyncLease:
    """Mode, restore epoch, repository and orchestrator pinned when a sync lease was taken."""

    runtime: AppRuntime
    demo: bool
    start_epoch: int
    repo: LedgerRepository
    orchestrator: SyncOrchestrator
    _released: bool = field(default=False, init=False, repr=False)

    def run_if_current(self, action: Callable[[], _T]) -> _T | None:
        """Run `action` under the lifecycle lock only while held and this mode's epoch is unchanged.

        Returns `action()`'s result, or `None` (without calling it) when the lease is stale.
        Raises `RuntimeError` if invoked after the `with runtime.sync_lease():` block has exited.
        """
        with self.runtime._lifecycle_lock:
            if self._released:
                raise RuntimeError("SyncLease has already been released.")
            if self.runtime._restore_epoch[self.demo] == self.start_epoch:
                return action()
        return None


class AppRuntime:
    """Holds live + isolated demo SQLite repos, profile, and OS Keyring secret store."""

    def __init__(
        self,
        *,
        data_dir: Path,
        demo: bool = False,
        secret_store: SecretStore | None = None,
        ip_checker: IpCountryChecker | None = None,
        connector_overrides: Sequence[BaseConnector] | None = None,
    ) -> None:
        self.data_dir = ensure_private_dir(Path(data_dir))
        self.imports_dir = ensure_private_dir(self.data_dir / "imports")
        self.backups_dir = ensure_private_dir(self.data_dir / "backups")
        self.live_secrets: SecretStore = secret_store or KeyringSecretStore()
        # Demo mode uses an isolated in-memory SecretStore so demo actions NEVER mutate live OS Keyring.
        # When tests explicitly instantiate demo=True with a MemorySecretStore, reuse that injected store.
        self._demo_secrets: SecretStore = (
            secret_store if (demo and isinstance(secret_store, MemorySecretStore)) else MemorySecretStore()
        )
        self._ip_checker = ip_checker
        self._connector_overrides = list(connector_overrides or [])
        self._lifecycle_lock = threading.RLock()
        self._profile_lock = threading.Lock()
        # Mode-scoped DB restore/reset epoch (False=live, True=demo): incremented on DB restore or Demo reset
        # so in-flight async auth/sync tasks abort stale writes if their target DB was replaced underneath them,
        # without breaking Demo <-> Live mode-switch isolation.
        self._restore_epoch: dict[bool, int] = {False: 0, True: 0}
        self._active_sync_count = 0
        self._active_update_count = 0
        self._restart_required_version: str | None = None
        # (demo_mode, institution_id) -> (state, valid_until) of a pending Enable Banking PSD2 redirect
        self._pending_eb_auth: PendingAuthStore[tuple[str, str | None]] = PendingAuthStore(
            ttl_seconds=PENDING_EB_AUTH_TTL_SECONDS, max_entries=MAX_PENDING_EB_AUTH_ENTRIES
        )
        # (demo_mode, institution_id) -> pending Robinhood OAuth PKCE/DCR state dict
        self._pending_rh_auth: PendingAuthStore[dict[str, Any]] = PendingAuthStore(
            ttl_seconds=PENDING_RH_AUTH_TTL_SECONDS, max_entries=MAX_PENDING_RH_AUTH_ENTRIES
        )
        # (demo_mode, institution_id) -> pending Plaid Hosted Link state dict
        self._pending_plaid_auth: PendingAuthStore[dict[str, Any]] = PendingAuthStore(
            ttl_seconds=PENDING_PLAID_AUTH_TTL_SECONDS, max_entries=MAX_PENDING_PLAID_AUTH_ENTRIES
        )

        # Live storage (never wiped by demo mode!)
        self.live_repo = LedgerRepository(self.data_dir / "ledger.db")
        live_fx_rates, _ = self.live_repo.get_display_fx_rates()
        self.live_profile: UserProfile = load_profile(self.data_dir, fx_rates_usd=live_fx_rates)
        self._live_profile_bytes: bytes | None = _read_profile_bytes(self.data_dir)
        self._last_profile_reload_warning: str | None = None
        if not self.live_repo.list_allocation_targets() and self.live_profile.allocation_targets:
            self.live_repo.replace_allocation_targets([t.model_dump() for t in self.live_profile.allocation_targets])

        # Isolated demo storage (created lazily when demo mode is entered)
        self._demo_repo: LedgerRepository | None = None
        self._demo_profile: UserProfile | None = None
        self._live_sessions_migrated = False
        self.demo = False

        self.ensure_default_global_sources(self.live_repo)

        if demo:
            self.activate_demo_mode(reset=False)
        else:
            self._live_sessions_migrated = self._migrate_legacy_eb_sessions(self.live_repo, self.live_secrets)

    @property
    def secrets(self) -> SecretStore:
        if self.demo:
            return self._demo_secrets
        return self.live_secrets

    @property
    def repo(self) -> LedgerRepository:
        if self.demo and self._demo_repo is not None:
            return self._demo_repo
        return self.live_repo

    @property
    def profile(self) -> UserProfile:
        if self.demo and self._demo_profile is not None:
            return self._demo_profile
        return self.live_profile

    @property
    def orchestrator(self) -> SyncOrchestrator:
        orch = SyncOrchestrator(
            self.repo,
            self.profile,
            ip_checker=self._ip_checker,
            is_demo=self.demo,
        )
        orch.register(MarketDataConnector())
        orch.register(IbkrFlexConnector(self.secrets))
        orch.register(IbkrMcpConnector(self.secrets))
        orch.register(RobinhoodMcpConnector(self.secrets))
        orch.register(SchwabApiConnector(self.secrets))
        orch.register(SchwabMcpConnector(self.secrets))
        orch.register(EnableBankingConnector(self.secrets))
        orch.register(SimpleFinConnector(self.secrets))
        orch.register(PlaidConnector(self.secrets))
        orch.register(TellerConnector(self.secrets))
        for custom_conn in self._connector_overrides:
            orch.register(custom_conn)
        return orch

    async def resolve_unpriced_holdings_after_write(
        self,
        *,
        repo: LedgerRepository,
        orchestrator: SyncOrchestrator,
        is_demo: bool,
        pre_snapshot: KnownPriceSnapshot,
        pre_unpriced_keys: set[tuple[str, str, str]],
        explicit_keys: set[tuple[str, str, str]] | None = None,
        explicit_account_ids: set[str] | None = None,
        explicit_sources: set[str] | None = None,
        strict_explicit: bool = False,
    ) -> dict[str, Any] | None:
        """Unblock newly or explicitly written unpriced holdings via `market_data_global` or offline fallback.

        Uses the caller-pinned `repo`, `orchestrator`, and `is_demo` throughout async execution so
        concurrent mode switches or restores can never contaminate the wrong ledger. Never invokes
        the live Yahoo Finance network fetcher while in Demo Mode.
        """
        current_unpriced = [
            h
            for h in repo.list_latest_holdings(primary_only=False)
            if is_unpriced_holding(h)
        ]

        def _is_in_scope(h: dict[str, Any]) -> bool:
            key = (str(h["account_id"]), str(h["as_of_date"]), str(h["normalized_ticker"]))
            if strict_explicit:
                return bool(explicit_keys and key in explicit_keys)
            if explicit_keys and key in explicit_keys:
                return True
            if explicit_account_ids and str(h["account_id"]) in explicit_account_ids:
                return True
            if explicit_sources and str(h.get("source") or "") in explicit_sources:
                return True
            return key not in pre_unpriced_keys

        target_unpriced = [h for h in current_unpriced if _is_in_scope(h)]
        if not target_unpriced:
            return None

        has_quoteable = any(is_market_quoteable_holding(h) for h in target_unpriced)
        all_insts = repo.list_institutions(enabled_only=False)
        md_inst = next(
            (i for i in all_insts if i["id"] == "market_data_global"),
            next((i for i in all_insts if i["connector_type"] == "market_data"), None),
        )
        md_connector = orchestrator.connectors.get("market_data")
        demo_blocks_live_network = bool(is_demo and getattr(md_connector, "uses_live_network", False))
        if (
            has_quoteable
            and md_inst
            and bool(md_inst.get("enabled", True))
            and md_connector is not None
            and not demo_blocks_live_network
        ):
            md_id = str(md_inst["id"])
            try:
                if hasattr(md_connector, "resolve_unpriced_holdings"):
                    md_res = await md_connector.resolve_unpriced_holdings(
                        md_inst,
                        repo,
                        unpriced_holdings=target_unpriced,
                        fallback_prices=pre_snapshot,
                    )
                else:
                    md_res = await md_connector.sync(md_inst, repo, force=True)
                    still_unpriced_keys = {
                        (str(h["account_id"]), str(h["normalized_ticker"]))
                        for h in target_unpriced
                    }
                    still_unpriced = [
                        h
                        for h in repo.list_latest_holdings(primary_only=False)
                        if is_unpriced_holding(h)
                        and (str(h["account_id"]), str(h["normalized_ticker"])) in still_unpriced_keys
                    ]
                    if still_unpriced:
                        fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                            repo,
                            still_unpriced,
                            pre_snapshot=pre_snapshot,
                            reason="market_data_global returned no quote",
                        )
                        merged_warnings = list(md_res.warnings)
                        for w in fb_warnings:
                            if w not in merged_warnings:
                                merged_warnings.append(w)
                        md_res = md_res.model_copy(
                            update={
                                "holdings_updated": md_res.holdings_updated + fb_updated,
                                "warnings": merged_warnings,
                            }
                        )
                payload: dict[str, Any] = {
                    "source": md_id,
                    "status": md_res.status,
                    "holdings_updated": md_res.holdings_updated,
                    "warnings": [redact_secrets(w) or w for w in md_res.warnings],
                }
                if md_res.error:
                    payload["error"] = redact_secrets(md_res.error)
                return payload
            except Exception as exc:  # noqa: BLE001
                err_msg = redact_secrets(f"{type(exc).__name__}: {exc}") or "market_data_global error"
                # Re-query SQLite so holdings already priced before the exception are never overwritten
                # with stale fallback prices from the pre-call `target_unpriced` list.
                target_keys = {
                    (str(h["account_id"]), str(h["normalized_ticker"]))
                    for h in target_unpriced
                }
                still_unpriced_after_crash = [
                    h
                    for h in repo.list_latest_holdings(primary_only=False)
                    if (str(h["account_id"]), str(h["normalized_ticker"])) in target_keys
                    and is_unpriced_holding(h)
                ]
                fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
                    repo,
                    still_unpriced_after_crash,
                    pre_snapshot=pre_snapshot,
                    reason=f"market_data_global error: {err_msg}",
                )
                fully_recovered = bool(still_unpriced_after_crash and fb_updated >= len(still_unpriced_after_crash))
                err_payload: dict[str, Any] = {
                    "source": "last_known_price",
                    "status": "ok" if fully_recovered else "error",
                    "holdings_updated": fb_updated,
                    "warnings": [f"market_data_global failed ({err_msg}); fell back to last known prices.", *fb_warnings],
                }
                if not fully_recovered:
                    err_payload["error"] = err_msg
                return err_payload

        reason = (
            "non-market holding"
            if not has_quoteable
            else (
                "demo mode offline fallback"
                if demo_blocks_live_network
                else (
                    "market_data_global disabled"
                    if md_inst and not bool(md_inst.get("enabled", True))
                    else "market_data_global unavailable"
                )
            )
        )
        fb_updated, fb_warnings, _ = apply_last_known_price_fallback(
            repo,
            target_unpriced,
            pre_snapshot=pre_snapshot,
            reason=reason,
        )
        return {
            "source": "last_known_price",
            "status": "ok",
            "holdings_updated": fb_updated,
            "warnings": fb_warnings,
        }

    def activate_demo_mode(self, *, reset: bool = True) -> dict[str, int]:
        """Switch active view to isolated `demo_ledger.db` without touching live data or OS Keyring."""
        demo_repo = self._demo_repo or LedgerRepository(self.data_dir / "demo_ledger.db")
        created_profile = self._demo_profile is None
        existing_targets: list[dict[str, Any]] | None = None
        with demo_repo.immediate_transaction():
            needs_seed = reset or not is_demo_seed_current(demo_repo)
            demo_profile = UserProfile() if (created_profile or needs_seed or self._demo_profile is None) else self._demo_profile
            if needs_seed:
                counts = seed_demo_data(demo_repo, None)
                self.ensure_default_global_sources(demo_repo, target_profile=demo_profile)
                # Persist current-date snapshot immediately so --demo boot, switch_data_mode("demo"),
                # and load_demo_data(reset=True) all leave demo_ledger.db in an identical state.
                compute_net_worth_summary(demo_repo, persist_snapshot=True)
            else:
                self.ensure_default_global_sources(demo_repo, target_profile=demo_profile)
                if created_profile:
                    existing_targets = demo_repo.list_allocation_targets()
                counts = {"institutions": len(demo_repo.list_institutions())}
        # Attach in-memory demo profile defaults strictly after SQLite commits
        if needs_seed:
            ensure_demo_profile_defaults(demo_profile)
        elif created_profile:
            ensure_demo_profile_defaults(demo_profile, existing_targets=existing_targets)
        if reset:
            self._demo_secrets = MemorySecretStore()
            self._pending_eb_auth.clear_mode(True)
            self._pending_rh_auth.clear_mode(True)
            self._pending_plaid_auth.clear_mode(True)
        self._demo_repo = demo_repo
        self._demo_profile = demo_profile
        self.demo = True
        if reset:
            self._restore_epoch[True] += 1
        return counts

    def activate_live_mode(self) -> None:
        """Switch active view back to the user's private live `ledger.db`."""
        self.demo = False
        self.retry_pending_live_session_migration()

    def retry_pending_live_session_migration(self, *, keyring_available: bool | None = None) -> bool:
        """Retry deferred legacy Enable Banking `session_id` migration once the live OS Keyring unlocks.

        Returns True only when a pending migration attempt actually ran (so callers can refresh cached rows).
        """
        if self.demo or self._live_sessions_migrated:
            return False
        if keyring_available is False:
            return False
        with self._lifecycle_lock:
            if self.demo or self._live_sessions_migrated:
                return False
            self._live_sessions_migrated = self._migrate_legacy_eb_sessions(
                self.live_repo,
                self.live_secrets,
                prechecked_available=keyring_available,
            )
            return True

    def mark_restart_required(self, version: str) -> None:
        """Record that updated plugin code was written to disk so write-heavy tools wait for an MCP restart."""
        with self._lifecycle_lock:
            self._restart_required_version = version.strip() or "updated"

    def assert_no_active_sync(self, operation: str) -> None:
        """Reject mode switches, restores, or updates while a sync, update, or pending MCP restart is active."""
        with self._lifecycle_lock:
            if self._restart_required_version is not None:
                raise RuntimeError(
                    f"Cannot run {operation}: Financial Planner v{self._restart_required_version} was installed on disk. "
                    "Restart 'financial-planner_planner' in Antigravity MCP Servers settings to activate it first."
                )
            if self._active_sync_count > 0:
                raise RuntimeError(
                    f"Cannot run {operation} while an institution sync is in progress. "
                    "Wait for sync_sources to finish and try again."
                )
            if self._active_update_count > 0:
                raise RuntimeError(
                    f"Cannot run {operation} while a plugin update is in progress. "
                    "Wait for the update to finish and try again."
                )

    @contextmanager
    def plugin_update_lease(self) -> Iterator[None]:
        """Hold an exclusive plugin-update lease under `_lifecycle_lock` (blocks demo mode, syncs, restores, and updates)."""
        with self._lifecycle_lock:
            if self.demo:
                raise ValueError(
                    "Cannot install plugin updates while in isolated Demo Mode. Switch to Live Mode first."
                )
            if self._restart_required_version is not None:
                raise RuntimeError(
                    f"Financial Planner v{self._restart_required_version} was already installed on disk. "
                    "Restart 'financial-planner_planner' in Antigravity MCP Servers settings before updating again."
                )
            if self._active_sync_count > 0:
                raise RuntimeError(
                    "Cannot update the Financial Planner plugin while an institution sync is in progress. "
                    "Wait for sync_sources to finish and try again."
                )
            if self._active_update_count > 0:
                raise RuntimeError("Another plugin update is already in progress.")
            self._active_update_count += 1
        try:
            yield
        finally:
            with self._lifecycle_lock:
                self._active_update_count = max(0, self._active_update_count - 1)

    @contextmanager
    def sync_lease(self, *, reload_profile: bool = False) -> Iterator[SyncLease]:
        """Hold a sync lease for a write-heavy tool (sync, Sheets bootstrap, document ingest/commit).

        Under the lifecycle lock: optionally reload a changed live `profile.yaml`, count the sync as
        active (so `assert_no_active_sync` blocks mode switches and restores), and pin the current
        mode, restore epoch, repository and orchestrator. The count is released in `finally`, even
        on error or cancellation. Late writes go through `SyncLease.run_if_current` so they are
        dropped if a restore or mode reset bumped the epoch meanwhile.
        """
        with self._lifecycle_lock:
            if self._restart_required_version is not None:
                raise RuntimeError(
                    f"Cannot run a sync or write operation: Financial Planner v{self._restart_required_version} "
                    "was installed on disk. Restart 'financial-planner_planner' in Antigravity MCP Servers settings first."
                )
            if self._active_update_count > 0:
                raise RuntimeError(
                    "Cannot run a sync while a plugin update is in progress. "
                    "Wait for the update to finish and try again."
                )
            if reload_profile:
                self.reload_live_profile_if_changed()
            mode_demo = self.demo
            lease = SyncLease(
                runtime=self,
                demo=mode_demo,
                start_epoch=self._restore_epoch[mode_demo],
                repo=self.repo,
                orchestrator=self.orchestrator,
            )
            # Count the sync only once the lease is fully built, so a failure above leaks no count.
            self._active_sync_count += 1
        try:
            yield lease
        finally:
            with self._lifecycle_lock:
                object.__setattr__(lease, "_released", True)
                self._active_sync_count = max(0, self._active_sync_count - 1)

    @property
    def data_mode(self) -> Literal["live", "demo"]:
        return "demo" if self.demo else "live"

    def resolve_display_currency(self, currency: Any, *, strict: bool = True) -> str:
        """Validate/normalize a display currency, falling back to `profile.base_currency` when blank."""
        allowed = sorted(SUPPORTED_DISPLAY_CURRENCIES)
        if currency is not None and not isinstance(currency, str):
            raise ValueError(f"currency must be one of {allowed}.")
        clean_ccy = currency.strip().upper() if isinstance(currency, str) else ""
        req_ccy = clean_ccy or (self.profile.base_currency or "USD").strip().upper()
        if req_ccy not in SUPPORTED_DISPLAY_CURRENCIES:
            if strict:
                raise ValueError(f"Unsupported currency '{req_ccy}'. Expected one of {allowed}.")
            return "USD"
        return req_ccy

    def _parse_live_profile_bytes(self, raw_bytes: bytes, *, allow_empty: bool = False) -> UserProfile:
        live_fx_rates, _ = self.live_repo.get_display_fx_rates()
        return parse_profile_bytes(raw_bytes, allow_empty=allow_empty, fx_rates_usd=live_fx_rates)

    @property
    def last_profile_reload_warning(self) -> str | None:
        if self.demo:
            return None
        return self._last_profile_reload_warning

    def _reload_live_profile_locked(self, *, strict: bool = False) -> bool:
        """Reload live profile.yaml inside `_profile_lock` if modified externally."""
        raw_bytes = _read_profile_bytes(self.data_dir)
        if raw_bytes is None:
            return False
        if raw_bytes == self._live_profile_bytes:
            self._last_profile_reload_warning = None
            return False
        try:
            reloaded = self._parse_live_profile_bytes(raw_bytes, allow_empty=False)
        except Exception as exc:  # noqa: BLE001
            self._last_profile_reload_warning = (
                f"Could not reload profile.yaml ({type(exc).__name__}: {exc}); keeping last valid profile."
            )
            if strict:
                raise ValueError(
                    f"profile.yaml on disk was modified but is currently invalid or empty ({exc}). "
                    "Fix or finish saving profile.yaml before updating settings from the UI."
                ) from exc
            return False

        prev_targets = [t.model_dump() for t in self.live_profile.allocation_targets]
        new_targets = [t.model_dump() for t in reloaded.allocation_targets]
        self.live_profile = reloaded
        self._live_profile_bytes = raw_bytes
        self._last_profile_reload_warning = None
        if new_targets != prev_targets and new_targets:
            self.live_repo.replace_allocation_targets(new_targets)
        return True

    def replace_active_profile(self, new_profile: UserProfile) -> UserProfile:
        """Atomically replace the active profile (live disk + memory, or demo in-memory)."""
        validated = UserProfile.model_validate(new_profile.model_dump(mode="json"))
        with self._profile_lock:
            if self.demo:
                self._demo_profile = validated
                return validated
            _, written_bytes = save_profile_with_bytes(self.data_dir, validated)
            self.live_profile = validated
            self._live_profile_bytes = written_bytes
            self._last_profile_reload_warning = None
            return validated

    def clear_all_pending_auth(self, *, demo: bool | None = None) -> None:
        """Clear all pending OAuth/SCA/Plaid auth leases for the specified mode."""
        mode_demo = self.demo if demo is None else demo
        self._pending_eb_auth.clear_mode(mode_demo)
        self._pending_rh_auth.clear_mode(mode_demo)
        self._pending_plaid_auth.clear_mode(mode_demo)

    def save_active_profile(self) -> None:
        """Persist live profile.yaml (demo profile remains strictly in-memory)."""
        if not self.demo:
            with self._profile_lock:
                _, written_bytes = save_profile_with_bytes(self.data_dir, self.live_profile)
                self._live_profile_bytes = written_bytes
                self._last_profile_reload_warning = None

    def validate_live_profile_on_disk(self) -> None:
        """Validate live profile.yaml readability/schema without mutating memory, disk, or SQLite."""
        with self._profile_lock:
            if self.demo:
                return
            path = self.data_dir / "profile.yaml"
            try:
                raw_bytes = path.read_bytes()
            except FileNotFoundError:
                return
            except OSError as exc:
                raise ValueError(
                    f"profile.yaml on disk is currently unreadable ({exc}). "
                    "Fix file permissions before updating settings."
                ) from exc
            if raw_bytes == self._live_profile_bytes:
                return
            try:
                self._parse_live_profile_bytes(raw_bytes, allow_empty=False)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(
                    f"profile.yaml on disk was modified but is currently invalid or empty ({exc}). "
                    "Fix or finish saving profile.yaml before updating settings."
                ) from exc

    def reload_live_profile_if_changed(self) -> bool:
        """Reload live profile.yaml from disk if modified externally (strictly local)."""
        if self.demo:
            return False
        with self._profile_lock:
            return self._reload_live_profile_locked(strict=False)

    def mutate_active_profile(
        self,
        mutator: Callable[[UserProfile], UserProfile],
        *,
        force_sync_targets: bool = False,
    ) -> UserProfile:
        """Atomically reload (in live mode), apply mutator, sync targets inside lock, and persist."""
        with self._profile_lock:
            if self.demo:
                current = self._demo_profile or UserProfile()
            else:
                self._reload_live_profile_locked(strict=True)
                current = self.live_profile
            prev_targets = [t.model_dump() for t in current.allocation_targets]
            prev_cadence = int(current.default_sync_cadence_hours)
            updated = mutator(current)
            new_targets = [t.model_dump() for t in updated.allocation_targets]
            new_cadence = int(updated.default_sync_cadence_hours)
            if self.demo:
                self._demo_profile = updated
                target_repo = self.repo
                should_sync_targets = force_sync_targets or new_targets != prev_targets
            else:
                _, written_bytes = save_profile_with_bytes(self.data_dir, updated)
                self.live_profile = updated
                self._live_profile_bytes = written_bytes
                self._last_profile_reload_warning = None
                target_repo = self.live_repo
                should_sync_targets = force_sync_targets or (new_targets != prev_targets and bool(new_targets))
            if should_sync_targets:
                target_repo.replace_allocation_targets(new_targets)
            if new_cadence != prev_cadence:
                target_repo.update_default_institution_sync_cadence(prev_cadence, new_cadence)
            return updated

    def _migrate_legacy_eb_sessions(
        self,
        target_repo: LedgerRepository,
        target_secrets: SecretStore,
        *,
        prechecked_available: bool | None = None,
    ) -> bool:
        """Best-effort one-time migration of legacy SQLite `config.session_id` into OS Keyring.

        Returns True when all legacy sessions (if any) were migrated or none existed, and False if
        skipped because the OS Keyring was locked/unavailable or a secret write failed.
        """
        candidates: list[tuple[str, dict[str, Any], str]] = []
        for inst in target_repo.list_institutions(enabled_only=False):
            if inst.get("connector_type") != "enable_banking":
                continue
            cfg = dict(inst.get("config") or {})
            legacy_sess = str(cfg.get("session_id") or "").strip()
            if not legacy_sess:
                continue
            candidates.append((str(inst["id"]), cfg, legacy_sess))
        if not candidates:
            return True
        if prechecked_available is False:
            return False
        if prechecked_available is None and not get_secret_store_status(target_secrets)["available"]:
            return False

        all_migrated = True
        for inst_id, cfg, legacy_sess in candidates:
            try:
                if not target_secrets.has_secret(inst_id, "session_id"):
                    target_secrets.set_secret(inst_id, "session_id", legacy_sess)
            except Exception:  # noqa: BLE001, S112
                # Leave legacy config_json intact if OS Keyring is unavailable on this host.
                all_migrated = False
                continue
            cfg.pop("session_id", None)
            with target_repo.connect() as conn:
                conn.execute(
                    "UPDATE institutions SET config_json = ? WHERE id = ?",
                    (json.dumps(cfg), inst_id),
                )
        return all_migrated

    def reset_live_state(self) -> None:
        """Clear live ledger, profile.yaml, and live pending auth cleanly under locks (harness/tests)."""
        with self._lifecycle_lock:
            self._restore_epoch[False] += 1
            self.clear_all_pending_auth(demo=False)
            with self._profile_lock:
                self.live_repo.clear_all_data()
                profile_path = self.data_dir / "profile.yaml"
                if profile_path.exists():
                    try:
                        profile_path.unlink()
                    except OSError:
                        pass
                live_fx_rates, _ = self.live_repo.get_display_fx_rates()
                self.live_profile = UserProfile.model_validate({}, context={"fx_rates_usd": live_fx_rates})
                self._live_profile_bytes = None
                self._last_profile_reload_warning = None
                if self.live_profile.allocation_targets:
                    self.live_repo.replace_allocation_targets(
                        [t.model_dump() for t in self.live_profile.allocation_targets]
                    )
                self.ensure_default_global_sources(self.live_repo)

    def get_enable_banking_transport(self) -> Any | None:
        for custom_conn in self._connector_overrides:
            if isinstance(custom_conn, EnableBankingConnector) and custom_conn.http_transport is not None:
                return custom_conn.http_transport
        return None

    def store_pending_eb_auth(
        self,
        institution_id: str,
        state: str,
        valid_until: str | None = None,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_eb_auth.put((mode_demo, institution_id), (state, valid_until))

    def acquire_pending_eb_auth(
        self,
        institution_id: str,
        received_state: str,
        *,
        demo: bool | None = None,
    ) -> tuple[str | None, str]:
        """Verify CSRF state and lease the pending auth entry in-flight (blocks concurrent replay while allowing retry on timeout)."""
        mode_demo = self.demo if demo is None else demo

        def _check_state(payload: tuple[str, str | None]) -> None:
            if not received_state or not hmac.compare_digest(received_state, payload[0]):
                raise ValueError(
                    "Callback 'state' mismatch — make sure you pasted the redirect URL for this institution."
                )

        (_, valid_until), lease_token = self._pending_eb_auth.acquire(
            (mode_demo, institution_id),
            missing_message=(
                "No active Enable Banking authorization session found for this institution "
                "(or it expired after 30 minutes). Generate a fresh bank login link and try again."
            ),
            busy_message="Authorization completion is already in progress for this institution.",
            validate=_check_state,
        )
        return valid_until, lease_token

    def commit_pending_eb_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_eb_auth.commit((mode_demo, institution_id), lease_token)

    def release_pending_eb_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_eb_auth.release((mode_demo, institution_id), lease_token)

    def consume_pending_eb_auth(
        self,
        institution_id: str,
        received_state: str,
        *,
        demo: bool | None = None,
    ) -> str | None:
        valid_until, lease = self.acquire_pending_eb_auth(institution_id, received_state, demo=demo)
        self.commit_pending_eb_auth(institution_id, lease, demo=demo)
        return valid_until

    def clear_pending_eb_auth(self, institution_id: str, *, demo: bool | None = None) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_eb_auth.discard((mode_demo, institution_id))

    def get_robinhood_http_transport(self) -> Any | None:
        for custom_conn in self._connector_overrides:
            if isinstance(custom_conn, RobinhoodMcpConnector) and custom_conn._http_transport is not None:
                return custom_conn._http_transport
        return None

    def store_pending_rh_auth(
        self,
        institution_id: str,
        *,
        state: str,
        code_verifier: str,
        client_id: str,
        redirect_uri: str,
        token_endpoint: str,
        issuer: str,
        resource: str,
        iss_supported: bool = False,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_rh_auth.put(
            (mode_demo, institution_id),
            {
                "state": state,
                "code_verifier": code_verifier,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "token_endpoint": token_endpoint,
                "issuer": issuer,
                "resource": resource,
                "iss_supported": bool(iss_supported),
            },
        )

    def acquire_pending_rh_auth(
        self,
        institution_id: str,
        received_state: str,
        received_iss: str | None = None,
        *,
        demo: bool | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Verify CSRF state + RFC 9207 issuer and lease the pending Robinhood OAuth session."""
        mode_demo = self.demo if demo is None else demo

        def _check_state_and_issuer(entry: dict[str, Any]) -> None:
            if not received_state or not hmac.compare_digest(received_state, str(entry["state"])):
                raise ValueError(
                    "Callback 'state' mismatch — make sure you pasted the redirect URL from this Robinhood login session."
                )
            expected_iss = str(entry.get("issuer") or "").rstrip("/")
            if entry.get("iss_supported") and expected_iss and not received_iss:
                raise ValueError(
                    "Callback URL is missing required 'iss' parameter advertised by Robinhood OAuth metadata. "
                    "Make sure you copied the full redirect URL without truncating query parameters."
                )
            if received_iss and expected_iss:
                if not hmac.compare_digest(received_iss.rstrip("/"), expected_iss):
                    raise ValueError(
                        "Callback 'iss' (issuer) mismatch — refusing authorization response from unexpected issuer."
                    )

        entry, lease_token = self._pending_rh_auth.acquire(
            (mode_demo, institution_id),
            missing_message=(
                "No active Robinhood OAuth session found for this institution "
                "(or it expired after 30 minutes). Generate a fresh Robinhood login link and try again."
            ),
            busy_message="Robinhood authorization completion is already in progress for this institution.",
            validate=_check_state_and_issuer,
        )
        return dict(entry), lease_token

    def commit_pending_rh_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_rh_auth.commit((mode_demo, institution_id), lease_token)

    def release_pending_rh_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_rh_auth.release((mode_demo, institution_id), lease_token)

    def clear_pending_rh_auth(self, institution_id: str, *, demo: bool | None = None) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_rh_auth.discard((mode_demo, institution_id))

    def get_plaid_http_transport(self) -> Any | None:
        for custom_conn in self._connector_overrides:
            if isinstance(custom_conn, PlaidConnector) and custom_conn.http_transport is not None:
                return custom_conn.http_transport
        return None

    def store_pending_plaid_auth(
        self,
        institution_id: str,
        *,
        link_token: str,
        environment: str,
        api_base: str,
        country_codes: list[str],
        update_mode: bool,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_plaid_auth.put(
            (mode_demo, institution_id),
            {
                "link_token": link_token,
                "environment": environment,
                "api_base": api_base,
                "country_codes": list(country_codes),
                "update_mode": bool(update_mode),
            },
        )

    def acquire_pending_plaid_auth(
        self,
        institution_id: str,
        *,
        demo: bool | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Lease an active Plaid Hosted Link session in-flight (prevents double-completion while staying retryable)."""
        mode_demo = self.demo if demo is None else demo
        entry, lease_token = self._pending_plaid_auth.acquire(
            (mode_demo, institution_id),
            missing_message=(
                "No active Plaid Hosted Link session found for this institution "
                "(or it expired after 30 minutes). Click '1. Generate Plaid Link' and try again."
            ),
            busy_message="Plaid Link completion is already in progress for this institution.",
        )
        return {**entry, "country_codes": list(entry["country_codes"])}, lease_token

    def commit_pending_plaid_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_plaid_auth.commit((mode_demo, institution_id), lease_token)

    def release_pending_plaid_auth(
        self,
        institution_id: str,
        lease_token: str,
        *,
        demo: bool | None = None,
    ) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_plaid_auth.release((mode_demo, institution_id), lease_token)

    def clear_pending_plaid_auth(self, institution_id: str, *, demo: bool | None = None) -> None:
        mode_demo = self.demo if demo is None else demo
        self._pending_plaid_auth.discard((mode_demo, institution_id))

    def ensure_default_global_sources(
        self,
        target_repo: LedgerRepository | None = None,
        *,
        target_profile: UserProfile | None = None,
    ) -> None:
        r = target_repo or self.repo
        prof = target_profile if target_profile is not None else self.profile
        existing_ids = {i["id"] for i in r.list_institutions(enabled_only=False)}
        if "market_data_global" not in existing_ids:
            r.upsert_institution(
                {
                    "id": "market_data_global",
                    "name": "Daily Market Prices, FX & Benchmarks",
                    "connector_type": "market_data",
                    "country_group": "GLOBAL",
                    "require_vpn_match": False,
                    "sync_cadence_hours": int(prof.default_sync_cadence_hours),
                }
            )
