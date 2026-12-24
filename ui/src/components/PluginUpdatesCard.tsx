import React, { useEffect, useId, useRef, useState } from 'react';
import {
  CheckCircle2,
  Download,
  ExternalLink,
  RefreshCw,
  ShieldCheck,
  X,
} from 'lucide-react';
import { RESTART_SERVER_GUIDANCE } from '../lib/dashboardContract';
import { errMsg } from '../lib/format';
import {
  HostBridge,
  PluginUpdateInstallResult,
  PluginUpdateStatus,
  isSafeHttpUrl,
} from '../types';

interface Props {
  pluginUpdate: PluginUpdateStatus | null | undefined;
  bridge: HostBridge;
  dataMode: 'demo' | 'live';
  dataModeResetSeq?: number;
  modeSwitching?: boolean;
  canCallServerTools: boolean;
  syncPending?: boolean;
  onOpenExternal?: (url: string) => Promise<void> | void;
  onUpdateStatusChange?: (next: PluginUpdateStatus) => void;
}

const INSTALL_MODE_LABELS: Record<PluginUpdateStatus['install_mode'], string> = {
  release_managed: 'Managed Release',
  git_checkout: 'Git Checkout',
  marketplace_readonly: 'Marketplace Managed',
  unknown: 'Custom Install',
};

function formatCheckedAt(iso: string | null): string {
  if (!iso) return 'Never checked';
  try {
    const parsed = new Date(iso);
    if (Number.isNaN(parsed.getTime())) return iso;
    return parsed.toLocaleString();
  } catch {
    return iso;
  }
}

export const PluginUpdatesCard: React.FC<Props> = ({
  pluginUpdate,
  bridge,
  dataMode,
  dataModeResetSeq = 0,
  modeSwitching = false,
  canCallServerTools,
  syncPending = false,
  onOpenExternal,
  onUpdateStatusChange,
}) => {
  const [localStatus, setLocalStatus] = useState<PluginUpdateStatus | null>(pluginUpdate ?? null);
  const [checking, setChecking] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [savingAutoCheck, setSavingAutoCheck] = useState(false);
  const [confirmInstallOpen, setConfirmInstallOpen] = useState(false);
  const [notice, setNotice] = useState<{ kind: 'ok' | 'err' | 'info'; text: string } | null>(null);
  const [showNotes, setShowNotes] = useState(false);

  const notesId = useId();
  const mountedRef = useRef(true);
  const modeEpochRef = useRef(dataModeResetSeq);
  const localStatusRef = useRef<PluginUpdateStatus | null>(pluginUpdate ?? null);
  const checkingRef = useRef(false);
  const installingRef = useRef(false);
  const savingToggleRef = useRef(false);
  const confirmHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const installTriggerRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    setLocalStatus(pluginUpdate ?? null);
    if (!pluginUpdate?.update_available || !pluginUpdate?.can_self_update || !pluginUpdate?.latest_version) {
      setConfirmInstallOpen(false);
    }
  }, [pluginUpdate]);

  useEffect(() => {
    modeEpochRef.current = dataModeResetSeq;
    setConfirmInstallOpen(false);
    setNotice(null);
  }, [dataModeResetSeq]);

  useEffect(() => {
    if (confirmInstallOpen) {
      confirmHeadingRef.current?.focus();
    }
  }, [confirmInstallOpen]);

  const status = localStatus ?? pluginUpdate ?? null;
  localStatusRef.current = status;
  if (!status) {
    return null;
  }

  const busy = checking || installing || savingAutoCheck || modeSwitching;
  const safeReleaseUrl =
    status.release_url && isSafeHttpUrl(status.release_url) ? status.release_url.trim() : null;
  const isDemo = dataMode === 'demo';
  const toggleDisabled = isDemo || !canCallServerTools || busy;
  const installDisabled = isDemo || !canCallServerTools || busy || syncPending;

  const isCurrentEpoch = (epoch: number): boolean => mountedRef.current && modeEpochRef.current === epoch;

  const applyStatus = (next: PluginUpdateStatus) => {
    setLocalStatus(next);
    onUpdateStatusChange?.(next);
  };

  const handleCheckUpdates = async () => {
    if (
      !canCallServerTools ||
      modeSwitching ||
      checkingRef.current ||
      installingRef.current ||
      savingToggleRef.current
    ) {
      return;
    }
    const epoch = modeEpochRef.current;
    checkingRef.current = true;
    setChecking(true);
    setNotice(null);
    try {
      const res = (await bridge.callServerTool('app_check_plugin_updates', { force: true })) as {
        plugin_update?: PluginUpdateStatus;
      };
      if (!isCurrentEpoch(epoch)) return;
      if (res?.plugin_update) {
        applyStatus(res.plugin_update);
        if (res.plugin_update.pending_restart_version) {
          setNotice(null);
        } else if (res.plugin_update.update_available && res.plugin_update.latest_version) {
          setNotice({
            kind: 'info',
            text: `Update available: v${res.plugin_update.latest_version} (installed v${res.plugin_update.current_version}).`,
          });
        } else if (res.plugin_update.message) {
          setNotice({ kind: 'info', text: res.plugin_update.message });
        } else {
          setNotice({
            kind: 'ok',
            text: `Financial Planner v${res.plugin_update.current_version} is up to date.`,
          });
        }
      }
    } catch (err) {
      if (!isCurrentEpoch(epoch)) return;
      setNotice({ kind: 'err', text: `Update check failed: ${errMsg(err)}` });
    } finally {
      checkingRef.current = false;
      if (mountedRef.current) {
        setChecking(false);
      }
    }
  };

  const handleConfirmInstall = async () => {
    if (
      isDemo ||
      !canCallServerTools ||
      modeSwitching ||
      syncPending ||
      installingRef.current ||
      checkingRef.current ||
      savingToggleRef.current
    ) {
      return;
    }
    const epoch = modeEpochRef.current;
    installingRef.current = true;
    setInstalling(true);
    setNotice(null);
    try {
      const args: Record<string, unknown> = {};
      if (status.install_mode === 'release_managed' && status.latest_version) {
        args.target_version = status.latest_version;
      }
      const res = (await bridge.callServerTool(
        'app_install_plugin_update',
        args,
      )) as unknown as PluginUpdateInstallResult;
      if (!isCurrentEpoch(epoch)) return;
      setConfirmInstallOpen(false);
      if (res?.plugin_update) {
        applyStatus(res.plugin_update);
      }
      if (res?.status === 'updated' && res?.plugin_update?.pending_restart_version) {
        // Restart banner already displays the authoritative post-update restart guidance.
        setNotice(null);
      } else if (res?.status === 'updated') {
        setNotice({
          kind: 'ok',
          text: res.message || `Updated to v${res.new_version}. ${RESTART_SERVER_GUIDANCE}`,
        });
      } else if (res?.message) {
        setNotice({ kind: 'info', text: res.message });
      }
    } catch (err) {
      if (!isCurrentEpoch(epoch)) return;
      setNotice({ kind: 'err', text: `Update installation failed: ${errMsg(err)}` });
    } finally {
      installingRef.current = false;
      if (mountedRef.current) {
        setInstalling(false);
      }
    }
  };

  const handleToggleAutoCheck = async (nextEnabled: boolean) => {
    if (
      isDemo ||
      !canCallServerTools ||
      modeSwitching ||
      checkingRef.current ||
      installingRef.current ||
      savingToggleRef.current
    ) {
      return;
    }
    const epoch = modeEpochRef.current;
    savingToggleRef.current = true;
    setSavingAutoCheck(true);
    setNotice(null);
    try {
      await bridge.callServerTool('app_save_profile_settings', {
        section: 'general',
        payload: { auto_check_updates: nextEnabled },
      });
      if (!isCurrentEpoch(epoch)) return;
      const base = localStatusRef.current ?? status;
      const next: PluginUpdateStatus = {
        ...base,
        auto_check_updates: nextEnabled,
        should_auto_check: false,
      };
      applyStatus(next);
      setNotice({
        kind: 'info',
        text: nextEnabled
          ? 'Automatic 24h update checks enabled (runs silently in the background after opening the dashboard; server startup remains zero-network).'
          : 'Automatic 24h update checks disabled. Updates will only be checked when you click Check for Updates.',
      });
    } catch (err) {
      if (!isCurrentEpoch(epoch)) return;
      setNotice({ kind: 'err', text: `Could not save update preference: ${errMsg(err)}` });
    } finally {
      savingToggleRef.current = false;
      if (mountedRef.current) {
        setSavingAutoCheck(false);
      }
    }
  };

  const handleOpenReleaseLink = () => {
    if (!safeReleaseUrl || !bridge.canOpenLinks) return;
    if (onOpenExternal) {
      void onOpenExternal(safeReleaseUrl);
    } else {
      void bridge.openLink(safeReleaseUrl);
    }
  };

  const closeConfirmPanel = () => {
    setConfirmInstallOpen(false);
    installTriggerRef.current?.focus();
  };

  return (
    <section
      className="fp-card"
      aria-label="Plugin Version and Updates"
      data-testid="plugin-updates-card"
    >
      <div className="fp-card-header">
        <div>
          <h3 className="fp-card-title">
            <ShieldCheck size={14} aria-hidden="true" /> Plugin Version &amp; Updates
          </h3>
          <p className="fp-kpi-sub" style={{ margin: '2px 0 0' }}>
            SHA-256-verified GitHub Releases · Zero outbound network calls at startup by default
          </p>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
          <span className="fp-badge" data-testid="plugin-version-badge">
            v{status.current_version}
          </span>
          <span className="fp-badge" data-testid="plugin-install-mode-badge">
            {INSTALL_MODE_LABELS[status.install_mode] ?? status.install_mode}
          </span>
          {status.pending_restart_version ? (
            <span className="fp-badge fp-badge--warn" data-testid="plugin-restart-badge">
              Restart to activate v{status.pending_restart_version}
            </span>
          ) : status.update_available && status.latest_version ? (
            <span className="fp-badge fp-badge--warn" data-testid="plugin-update-available-badge">
              Update available: v{status.latest_version}
            </span>
          ) : status.last_checked_at ? (
            <span className="fp-badge fp-badge--ok" data-testid="plugin-up-to-date-badge">
              <CheckCircle2 size={11} aria-hidden="true" /> Up to date
            </span>
          ) : null}
        </div>
      </div>

      {status.pending_restart_version && (
        <div
          role="status"
          aria-live="polite"
          className="fp-alert fp-alert--ok"
          style={{ marginBottom: 10 }}
          data-testid="plugin-restart-banner"
        >
          <strong>
            Updated to v{status.pending_restart_version} (running v{status.running_version}):
          </strong>{' '}
          {RESTART_SERVER_GUIDANCE}
        </div>
      )}

      {notice && (
        <div
          role={notice.kind === 'err' ? 'alert' : 'status'}
          aria-live={notice.kind === 'err' ? 'assertive' : 'polite'}
          className={`fp-alert ${
            notice.kind === 'err'
              ? 'fp-alert--danger'
              : notice.kind === 'ok'
                ? 'fp-alert--ok'
                : ''
          }`}
          style={{ marginBottom: 10 }}
          data-testid="plugin-update-notice"
        >
          {notice.text}
        </div>
      )}

      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          gap: 10,
          alignItems: 'center',
          justifyContent: 'space-between',
        }}
      >
        <div className="fp-muted" style={{ fontSize: 12 }}>
          Last checked: <strong>{formatCheckedAt(status.last_checked_at)}</strong>
          {status.latest_version ? ` · Latest release: v${status.latest_version}` : ''}
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
          <button
            type="button"
            className="fp-btn"
            disabled={!canCallServerTools || busy}
            aria-busy={checking || undefined}
            onClick={() => void handleCheckUpdates()}
          >
            <RefreshCw size={12} aria-hidden="true" className={checking ? 'fp-spin' : undefined} />{' '}
            {checking ? 'Checking…' : 'Check for Updates'}
          </button>

          {status.update_available && status.can_self_update && status.latest_version && (
            <button
              ref={installTriggerRef}
              type="button"
              className="fp-btn fp-btn--primary"
              disabled={installDisabled}
              aria-busy={installing || undefined}
              title={
                isDemo
                  ? 'Switch to Live Mode to install plugin updates.'
                  : syncPending
                    ? 'Wait for the active financial sync to finish before installing an update.'
                    : `Download and verify v${status.latest_version}`
              }
              onClick={() => setConfirmInstallOpen(true)}
            >
              <Download size={12} aria-hidden="true" />{' '}
              {installing ? 'Installing…' : `Install Update (v${status.latest_version})`}
            </button>
          )}

          {safeReleaseUrl && bridge.canOpenLinks && (
            <button
              type="button"
              className="fp-btn"
              onClick={handleOpenReleaseLink}
            >
              <ExternalLink size={12} aria-hidden="true" /> Release Notes
            </button>
          )}
        </div>
      </div>

      {status.install_mode === 'marketplace_readonly' && (
        <p className="fp-kpi-sub" style={{ margin: '8px 0 0' }} data-testid="marketplace-advisory-note">
          This installation is managed by its host app. Antigravity Marketplace plugins update automatically;
          in Claude Desktop, install the new extension file from the release page.
        </p>
      )}

      {status.release_notes && (
        <div style={{ marginTop: 8 }}>
          <button
            type="button"
            className="fp-btn"
            aria-expanded={showNotes}
            aria-controls={notesId}
            onClick={() => setShowNotes((prev) => !prev)}
          >
            {showNotes ? 'Hide Release Notes' : 'Show Release Notes'}
          </button>
          {showNotes && (
            <pre
              id={notesId}
              className="fp-subpanel"
              style={{
                marginTop: 6,
                whiteSpace: 'pre-wrap',
                fontSize: 11,
                maxHeight: 200,
                overflowY: 'auto',
              }}
              data-testid="plugin-release-notes"
            >
              {status.release_notes}
            </pre>
          )}
        </div>
      )}

      {confirmInstallOpen && status.update_available && status.can_self_update && status.latest_version && (
        <div
          role="region"
          aria-label="Confirm Plugin Update"
          className="fp-subpanel"
          style={{ marginTop: 10 }}
          data-testid="confirm-plugin-update-panel"
          onKeyDown={(e) => {
            if (e.key === 'Escape' && !installing) {
              e.stopPropagation();
              closeConfirmPanel();
            }
          }}
        >
          <div className="fp-card-header">
            <h4
              ref={confirmHeadingRef}
              tabIndex={-1}
              className="fp-card-title"
              style={{ margin: 0 }}
            >
              Install Financial Planner v{status.latest_version}?
            </h4>
            <button
              type="button"
              className="fp-btn"
              disabled={installing}
              aria-label="Cancel plugin update"
              onClick={closeConfirmPanel}
            >
              <X size={12} aria-hidden="true" /> Cancel
            </button>
          </div>
          <p className="fp-kpi-sub" style={{ margin: '4px 0 8px' }}>
            {status.install_mode === 'git_checkout' ? (
              <>
                Fast-forwards your clean main checkout (<code>git pull --ff-only</code>) and refreshes
                the dashboard UI bundle. Your private <code>ledger.db</code>, <code>profile.yaml</code>,
                and OS Keyring are never modified.
              </>
            ) : (
              <>
                Downloads the release bundle from GitHub Releases, verifies SHA-256 + CSP integrity, and
                updates plugin files with automatic rollback on failure. Your private{' '}
                <code>ledger.db</code>, <code>profile.yaml</code>, and OS Keyring are never modified.
              </>
            )}
          </p>
          <div className="fp-form-row">
            <button
              type="button"
              className="fp-btn fp-btn--primary"
              disabled={installDisabled}
              aria-busy={installing || undefined}
              onClick={() => void handleConfirmInstall()}
            >
              <Download size={12} aria-hidden="true" />{' '}
              {installing ? 'Verifying & Installing…' : `Confirm Install v${status.latest_version}`}
            </button>
            <button
              type="button"
              className="fp-btn"
              disabled={installing}
              onClick={closeConfirmPanel}
            >
              Keep v{status.current_version}
            </button>
          </div>
        </div>
      )}

      <div style={{ marginTop: 10, paddingTop: 8, borderTop: '1px solid var(--fp-border, #e2e8f0)' }}>
        <label
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 8,
            fontSize: 12,
            cursor: toggleDisabled ? 'not-allowed' : 'pointer',
          }}
          title={
            isDemo
              ? 'Switch to Live Mode to change update check preferences.'
              : 'When enabled, silently checks GitHub Releases at most once every 24h after the dashboard opens.'
          }
        >
          <input
            type="checkbox"
            checked={Boolean(status.auto_check_updates)}
            disabled={toggleDisabled}
            onChange={(e) => void handleToggleAutoCheck(e.target.checked)}
          />
          <span>
            Automatically check for updates every 24h (server startup stays zero-network)
          </span>
        </label>
      </div>
    </section>
  );
};
