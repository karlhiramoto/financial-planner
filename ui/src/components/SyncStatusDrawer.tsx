import React, { useEffect, useId, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  RefreshCw,
  ShieldAlert,
  X,
} from 'lucide-react';
import {
  SyncItemStatus,
  SyncOverallStatus,
  SyncSessionState,
  SyncSourceResult,
} from '../types';

export type SyncDrawerTone = 'running' | 'ok' | 'info' | 'warn' | 'danger';

export interface ParsedSyncResponse {
  overallStatus: SyncOverallStatus;
  detectedIpCountry: string | null;
  results: SyncSourceResult[];
}

const VALID_ITEM_STATUSES: ReadonlySet<SyncItemStatus> = new Set([
  'ok',
  'skipped_fresh',
  'needs_consent',
  'vpn_mismatch',
  'error',
]);

const VALID_OVERALL_STATUSES: ReadonlySet<SyncOverallStatus> = new Set([
  'ok',
  'partial',
  'blocked_vpn',
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function toSafeCount(value: unknown): number {
  const n = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(n) && n > 0 ? Math.trunc(n) : 0;
}

export function parseSyncResponse(raw: Record<string, unknown>): ParsedSyncResponse {
  if (!isRecord(raw) || !Array.isArray(raw.results)) {
    throw new Error(
      'Received an incomplete sync response from the MCP server (missing results). Refresh the tab to inspect updated statuses.',
    );
  }

  const results: SyncSourceResult[] = [];
  for (const entry of raw.results) {
    if (!isRecord(entry)) continue;
    const instId = String(entry.institution_id ?? '').trim() || 'unknown';
    const rawError = typeof entry.error === 'string' && entry.error.trim() ? entry.error.trim() : null;
    const rawStatus = typeof entry.status === 'string' ? entry.status.trim() : '';
    const isKnownStatus = VALID_ITEM_STATUSES.has(rawStatus as SyncItemStatus);
    const status: SyncItemStatus = isKnownStatus ? (rawStatus as SyncItemStatus) : 'error';
    const error = isKnownStatus
      ? rawError
      : rawError ??
        (rawStatus
          ? `Unrecognized sync status: "${rawStatus}".`
          : 'Missing sync status in server response.');
    const warnings = Array.isArray(entry.warnings)
      ? entry.warnings
          .map((w) => (typeof w === 'string' ? w.trim() : String(w ?? '').trim()))
          .filter(Boolean)
      : [];
    results.push({
      institution_id: instId,
      status,
      accounts_updated: toSafeCount(entry.accounts_updated),
      holdings_updated: toSafeCount(entry.holdings_updated),
      transactions_added: toSafeCount(entry.transactions_added),
      documents_ingested: toSafeCount(entry.documents_ingested),
      warnings,
      error,
      synced_at: typeof entry.synced_at === 'string' ? entry.synced_at : '',
    });
  }

  const rawOverall = typeof raw.overall_status === 'string' ? raw.overall_status.trim() : '';
  let overallStatus: SyncOverallStatus;
  if (VALID_OVERALL_STATUSES.has(rawOverall as SyncOverallStatus)) {
    overallStatus = rawOverall as SyncOverallStatus;
  } else {
    const hasOk = results.some((r) => r.status === 'ok');
    const hasVpn = results.some((r) => r.status === 'vpn_mismatch');
    const hasErr = results.some((r) => r.status === 'error');
    if (hasVpn && !hasOk) {
      overallStatus = 'blocked_vpn';
    } else if (hasErr || hasVpn) {
      overallStatus = 'partial';
    } else {
      overallStatus = 'ok';
    }
  }

  const detectedIpCountry =
    typeof raw.detected_ip_country === 'string' && raw.detected_ip_country.trim()
      ? raw.detected_ip_country.trim().toUpperCase()
      : null;

  return { overallStatus, detectedIpCountry, results };
}

export function deriveSyncTone(session: SyncSessionState): SyncDrawerTone {
  if (session.phase === 'running') return 'running';
  if (session.phase === 'error') return 'danger';

  const { results, overallStatus } = session;
  const okCount = results.filter((r) => r.status === 'ok').length;
  const errorCount = results.filter((r) => r.status === 'error').length;
  const vpnCount = results.filter((r) => r.status === 'vpn_mismatch').length;
  const consentCount = results.filter((r) => r.status === 'needs_consent').length;
  const skippedCount = results.filter((r) => r.status === 'skipped_fresh').length;

  if (overallStatus === 'blocked_vpn' || (vpnCount > 0 && okCount === 0)) {
    return 'danger';
  }
  if (errorCount > 0 && okCount === 0) {
    return 'danger';
  }
  if (overallStatus === 'partial' || errorCount > 0 || vpnCount > 0 || consentCount > 0) {
    return 'warn';
  }
  if (results.length === 0) {
    return 'warn';
  }
  if (okCount === 0 && skippedCount === results.length) {
    return 'info';
  }
  return 'ok';
}

export function formatSyncDuration(elapsedMs: number, isLive: boolean): string {
  const safeMs = Number.isFinite(elapsedMs) && elapsedMs > 0 ? elapsedMs : 0;
  if (isLive) {
    const totalSec = Math.floor(safeMs / 1000);
    if (totalSec < 60) return `${totalSec}s`;
    const mins = Math.floor(totalSec / 60);
    const secs = totalSec % 60;
    return `${mins}m ${String(secs).padStart(2, '0')}s`;
  }
  if (safeMs < 100) return '<0.1s';
  if (safeMs < 59_950) return `${(safeMs / 1000).toFixed(1)}s`;
  const totalSec = Math.round(safeMs / 1000);
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${mins}m ${String(secs).padStart(2, '0')}s`;
}

function formatResultCounts(r: SyncSourceResult): string | null {
  const parts: string[] = [];
  if (r.accounts_updated > 0) {
    parts.push(`${r.accounts_updated} acct${r.accounts_updated === 1 ? '' : 's'}`);
  }
  if (r.holdings_updated > 0) {
    parts.push(`${r.holdings_updated} holding${r.holdings_updated === 1 ? '' : 's'}`);
  }
  if (r.transactions_added > 0) {
    parts.push(`${r.transactions_added} txn${r.transactions_added === 1 ? '' : 's'}`);
  }
  if (r.documents_ingested > 0) {
    parts.push(`${r.documents_ingested} doc${r.documents_ingested === 1 ? '' : 's'}`);
  }
  if (parts.length > 0) return parts.join(' · ');
  if (r.status === 'ok') return 'Up to date (0 changes)';
  return null;
}

function formatStatusLabel(status: SyncItemStatus): string {
  switch (status) {
    case 'ok':
      return 'Synced';
    case 'skipped_fresh':
      return 'Skipped (<24h)';
    case 'needs_consent':
      return 'Needs Auth';
    case 'vpn_mismatch':
      return 'VPN Blocked';
    case 'error':
      return 'Error';
  }
}

function badgeClassForStatus(status: SyncItemStatus): string {
  switch (status) {
    case 'ok':
      return 'fp-badge fp-badge--ok';
    case 'needs_consent':
      return 'fp-badge fp-badge--warn';
    case 'vpn_mismatch':
    case 'error':
      return 'fp-badge fp-badge--danger';
    case 'skipped_fresh':
    default:
      return 'fp-badge';
  }
}

interface SyncStatusDrawerProps {
  session: SyncSessionState;
  expanded: boolean;
  institutionNames: Readonly<Record<string, string>>;
  onToggleExpanded: () => void;
  onDismiss: () => void;
}

export const SyncStatusDrawer: React.FC<SyncStatusDrawerProps> = ({
  session,
  expanded,
  institutionNames,
  onToggleExpanded,
  onDismiss,
}) => {
  const bodyId = useId();
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  useEffect(() => {
    if (session.phase !== 'running') return;
    setNowMs(Date.now());
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => {
      window.clearInterval(timer);
    };
  }, [session.id, session.phase]);

  const tone = deriveSyncTone(session);
  const isRunning = session.phase === 'running';
  const isErrorTone = tone === 'danger';
  const elapsedMs = isRunning
    ? Math.max(0, nowMs - session.startedAtMs)
    : Math.max(0, (session.finishedAtMs ?? session.startedAtMs) - session.startedAtMs);
  const durationLabel = formatSyncDuration(elapsedMs, isRunning);

  const okCount = session.results.filter((r) => r.status === 'ok').length;
  const skippedCount = session.results.filter((r) => r.status === 'skipped_fresh').length;
  const consentCount = session.results.filter((r) => r.status === 'needs_consent').length;
  const vpnCount = session.results.filter((r) => r.status === 'vpn_mismatch').length;
  const errorCount = session.results.filter((r) => r.status === 'error').length;
  const allSkippedFresh =
    session.phase === 'completed' && session.results.length > 0 && skippedCount === session.results.length;

  let headline = '';
  let subSummary = '';
  if (isRunning) {
    const trimmedLabel = session.countryLabel.trim();
    const hasDistinctLabel =
      Boolean(trimmedLabel) && trimmedLabel.toUpperCase() !== session.country.trim().toUpperCase();
    headline = hasDistinctLabel
      ? `Syncing ${session.country} (${trimmedLabel})`
      : `Syncing ${session.country}`;
    subSummary =
      session.targets.length === 0
        ? 'Checking enabled sources…'
        : `${session.targets.length} enabled source${session.targets.length === 1 ? '' : 's'}`;
  } else if (session.phase === 'error') {
    headline = `Sync ${session.country} failed`;
    subSummary = expanded
      ? 'See error details below.'
      : session.errorMessage || 'Sync request failed.';
  } else {
    if (session.overallStatus === 'blocked_vpn' || (vpnCount > 0 && okCount === 0)) {
      headline = `Sync ${session.country} blocked by VPN`;
    } else if (errorCount > 0 && okCount === 0) {
      headline = `Sync ${session.country} failed`;
    } else if (session.overallStatus === 'partial' || errorCount > 0 || vpnCount > 0) {
      headline = `Sync ${session.country} completed with issues`;
    } else if (session.results.length === 0) {
      headline = `Sync ${session.country} — no enabled sources`;
    } else if (consentCount > 0) {
      headline = `Sync ${session.country} — action needed`;
    } else if (allSkippedFresh) {
      headline = `Sync ${session.country} — all sources fresh (<24h)`;
    } else {
      headline = `Sync ${session.country} complete`;
    }

    const breakdown: string[] = [];
    if (okCount > 0) breakdown.push(`${okCount} synced`);
    if (skippedCount > 0) breakdown.push(`${skippedCount} skipped (<24h)`);
    if (consentCount > 0) breakdown.push(`${consentCount} needs auth`);
    if (vpnCount > 0) breakdown.push(`${vpnCount} VPN blocked`);
    if (errorCount > 0) breakdown.push(`${errorCount} error${errorCount === 1 ? '' : 's'}`);
    subSummary = breakdown.join(' · ');
  }

  const totalAccounts = session.results.reduce((acc, r) => acc + r.accounts_updated, 0);
  const totalHoldings = session.results.reduce((acc, r) => acc + r.holdings_updated, 0);
  const totalTxns = session.results.reduce((acc, r) => acc + r.transactions_added, 0);
  const totalDocs = session.results.reduce((acc, r) => acc + r.documents_ingested, 0);
  const totalParts: string[] = [];
  if (totalAccounts > 0) totalParts.push(`${totalAccounts} account${totalAccounts === 1 ? '' : 's'}`);
  if (totalHoldings > 0) totalParts.push(`${totalHoldings} holding${totalHoldings === 1 ? '' : 's'}`);
  if (totalTxns > 0) totalParts.push(`${totalTxns} transaction${totalTxns === 1 ? '' : 's'}`);
  if (totalDocs > 0) totalParts.push(`${totalDocs} document${totalDocs === 1 ? '' : 's'}`);

  const requiresVpnPreflight =
    session.ipPreflightEnabled && session.targets.some((t) => t.require_vpn_match);

  const resolveName = (instId: string): string => {
    const fromTargets = session.targets.find((t) => t.institution_id === instId)?.name;
    return fromTargets || institutionNames[instId] || instId;
  };

  const renderStatusIcon = () => {
    if (isRunning) {
      return <RefreshCw size={14} aria-hidden="true" className="fp-spin fp-sync-icon fp-sync-icon--running" />;
    }
    if (tone === 'danger') {
      return <ShieldAlert size={14} aria-hidden="true" className="fp-sync-icon fp-sync-icon--danger" />;
    }
    if (tone === 'warn') {
      return <AlertTriangle size={14} aria-hidden="true" className="fp-sync-icon fp-sync-icon--warn" />;
    }
    if (tone === 'info') {
      return <Clock size={14} aria-hidden="true" className="fp-sync-icon fp-sync-icon--info" />;
    }
    return <CheckCircle2 size={14} aria-hidden="true" className="fp-sync-icon fp-sync-icon--ok" />;
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLElement>) => {
    if (e.key !== 'Escape') return;
    e.stopPropagation();
    if (isRunning) {
      if (expanded) onToggleExpanded();
    } else {
      onDismiss();
    }
  };

  return (
    <section
      aria-label="Sync Status"
      aria-busy={isRunning || undefined}
      data-testid="sync-status-drawer"
      data-sync-phase={session.phase}
      data-sync-tone={tone}
      className={`fp-sync-drawer fp-sync-drawer--${tone}`}
      onKeyDown={handleKeyDown}
    >
      <div className="fp-sync-progress" aria-hidden="true">
        <div
          className={`fp-sync-progress-bar ${
            isRunning ? 'fp-sync-progress-bar--indeterminate' : `fp-sync-progress-bar--${tone}`
          }`}
        />
      </div>

      <div className="fp-sync-drawer-inner">
        <div className="fp-sync-drawer-header">
          <div
            key={isErrorTone ? 'alert' : 'status'}
            role={isErrorTone ? 'alert' : 'status'}
            aria-live={isErrorTone ? 'assertive' : 'polite'}
            aria-atomic="true"
            className="fp-sync-summary"
          >
            {renderStatusIcon()}
            <div className="fp-sync-headline-group">
              <span className="fp-sync-headline">{headline}</span>
              {subSummary && <span className="fp-sync-sub">{subSummary}</span>}
            </div>
          </div>

          <div className="fp-sync-meta">
            {session.detectedIpCountry && (
              <span className="fp-badge" data-testid="sync-detected-ip">
                IP: {session.detectedIpCountry}
              </span>
            )}
            {isRunning && requiresVpnPreflight && (
              <span className="fp-badge fp-badge--readonly">VPN pre-flight</span>
            )}
            {session.force && <span className="fp-badge">Force</span>}
            <span className="fp-badge fp-sync-duration" data-testid="sync-duration">
              {durationLabel}
            </span>
          </div>

          <div className="fp-sync-actions">
            <button
              type="button"
              className="fp-btn fp-sync-toggle-btn"
              aria-expanded={expanded}
              aria-controls={bodyId}
              aria-label={expanded ? 'Collapse sync details' : 'Expand sync details'}
              onClick={onToggleExpanded}
            >
              {expanded ? (
                <>
                  <ChevronDown size={13} aria-hidden="true" /> Hide details
                </>
              ) : (
                <>
                  <ChevronUp size={13} aria-hidden="true" /> Details
                </>
              )}
            </button>
            {!isRunning && (
              <button
                type="button"
                className="fp-btn fp-btn--icon"
                aria-label="Dismiss sync status"
                title="Dismiss sync status"
                onClick={onDismiss}
              >
                <X size={13} aria-hidden="true" />
              </button>
            )}
          </div>
        </div>

        {expanded && (
          <div
            id={bodyId}
            role="region"
            aria-label="Sync details"
            tabIndex={0}
            className="fp-sync-drawer-body"
            data-testid="sync-drawer-body"
          >
            {isRunning && (
              <>
                <p className="fp-kpi-sub fp-sync-lead">
                  {requiresVpnPreflight
                    ? 'Verifying IP country pre-flight and contacting enabled read-only connectors…'
                    : 'Contacting enabled read-only connectors…'}
                </p>
                {session.targets.length === 0 ? (
                  <p className="fp-muted fp-sync-empty">
                    No enabled institutions are currently assigned to {session.country}.
                  </p>
                ) : (
                  <ul className="fp-sync-list">
                    {session.targets.map((target, idx) => {
                      const willSkip = !session.force && target.is_fresh_24h;
                      const missingCreds =
                        !willSkip && !target.has_credentials && target.connector_type !== 'market_data';
                      return (
                        <li key={`${target.institution_id}-${idx}`} className="fp-sync-row">
                          <div className="fp-sync-row-main">
                            <span className="fp-sync-row-title">
                              <strong>{target.name}</strong>{' '}
                              <code className="fp-sync-code">{target.connector_type}</code>
                            </span>
                            <span
                              className={`fp-badge ${
                                willSkip
                                  ? ''
                                  : missingCreds
                                    ? 'fp-badge--warn'
                                    : 'fp-badge--readonly'
                              }`}
                            >
                              {willSkip
                                ? 'Fresh (<24h) · will skip'
                                : missingCreds
                                  ? 'Needs setup'
                                  : 'Syncing…'}
                            </span>
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </>
            )}

            {session.phase === 'completed' && (
              <>
                {totalParts.length > 0 && (
                  <p className="fp-kpi-sub fp-sync-lead">
                    Updated: {totalParts.join(' · ')}
                  </p>
                )}
                {allSkippedFresh && (
                  <p className="fp-kpi-sub fp-sync-lead">
                    All enabled sources were synced within their cadence window. Check &ldquo;Force refresh
                    (&lt;24h)&rdquo; on the Connections tab to override.
                  </p>
                )}
                {session.results.length === 0 ? (
                  <p className="fp-muted fp-sync-empty">
                    No enabled institutions matched country group {session.country}.
                  </p>
                ) : (
                  <ul className="fp-sync-list">
                    {session.results.map((item, idx) => {
                      const displayName = resolveName(item.institution_id);
                      const countsText = formatResultCounts(item);
                      return (
                        <li
                          key={`${item.institution_id}-${idx}`}
                          className="fp-sync-row"
                          data-testid={`sync-result-${item.institution_id}`}
                        >
                          <div className="fp-sync-row-main">
                            <span className="fp-sync-row-title">
                              <strong>{displayName}</strong>
                              {displayName !== item.institution_id && (
                                <>
                                  {' '}
                                  <code className="fp-sync-code">{item.institution_id}</code>
                                </>
                              )}
                            </span>
                            <span className={badgeClassForStatus(item.status)}>
                              {formatStatusLabel(item.status)}
                            </span>
                          </div>
                          {countsText && <div className="fp-sync-row-counts">{countsText}</div>}
                          {item.warnings.map((w, wIdx) => (
                            <div key={wIdx} className="fp-sync-row-note">
                              {w}
                            </div>
                          ))}
                          {item.error && <div className="fp-sync-row-error">{item.error}</div>}
                        </li>
                      );
                    })}
                  </ul>
                )}
              </>
            )}

            {session.phase === 'error' && (
              <div className="fp-sync-row-error" data-testid="sync-error-detail">
                {session.errorMessage || 'Sync request failed.'}
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  );
};
