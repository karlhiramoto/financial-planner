import React, { useEffect, useId, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Globe,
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

/** Connector types without an automated SyncOrchestrator driver (portal/manual/statement sync). */
const MANUAL_CONNECTOR_TYPES: ReadonlySet<string> = new Set([
  'browser_fallback',
  'manual',
  'sheets_bootstrap',
  'gdrive_folder',
]);

const NO_DRIVER_WARNING_RE = /connector driver\s+['"]?[^'"\s]+['"]?\s+is not yet active/i;

export function isManualConnectorType(connectorType?: string | null): boolean {
  return Boolean(connectorType && MANUAL_CONNECTOR_TYPES.has(connectorType.trim().toLowerCase()));
}

export function isManualOnlyResult(
  result: SyncSourceResult,
  connectorType?: string | null,
): boolean {
  return (
    result.status === 'needs_consent' &&
    !result.error &&
    (isManualConnectorType(connectorType) ||
      result.warnings.some((w) => NO_DRIVER_WARNING_RE.test(w)))
  );
}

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
      'Received an incomplete sync response from the MCP server (missing results). Check the refreshed tab or click Refresh to verify updated statuses.',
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

function resolveResultConnectorType(
  session: SyncSessionState,
  institutionId: string,
  institutionConnectors?: Readonly<Record<string, string>>,
): string | null {
  const fromTargets = session.targets.find((t) => t.institution_id === institutionId)?.connector_type;
  return fromTargets || institutionConnectors?.[institutionId] || null;
}

interface SyncOutcomeCounts {
  okCount: number;
  skippedCount: number;
  vpnCount: number;
  errorCount: number;
  authNeededCount: number;
  manualOnlyCount: number;
}

function countSyncOutcomes(
  session: SyncSessionState,
  institutionConnectors?: Readonly<Record<string, string>>,
): SyncOutcomeCounts {
  let okCount = 0;
  let skippedCount = 0;
  let vpnCount = 0;
  let errorCount = 0;
  let authNeededCount = 0;
  let manualOnlyCount = 0;

  for (const r of session.results) {
    switch (r.status) {
      case 'ok':
        okCount += 1;
        break;
      case 'skipped_fresh':
        skippedCount += 1;
        break;
      case 'vpn_mismatch':
        vpnCount += 1;
        break;
      case 'error':
        errorCount += 1;
        break;
      case 'needs_consent': {
        const connType = resolveResultConnectorType(session, r.institution_id, institutionConnectors);
        if (isManualOnlyResult(r, connType)) {
          manualOnlyCount += 1;
        } else {
          authNeededCount += 1;
        }
        break;
      }
    }
  }

  return { okCount, skippedCount, vpnCount, errorCount, authNeededCount, manualOnlyCount };
}

export function deriveSyncTone(
  session: SyncSessionState,
  institutionConnectors?: Readonly<Record<string, string>>,
): SyncDrawerTone {
  if (session.phase === 'running') return 'running';
  if (session.phase === 'error') return 'danger';

  const { results, overallStatus } = session;
  const { okCount, skippedCount, vpnCount, errorCount, authNeededCount, manualOnlyCount } =
    countSyncOutcomes(session, institutionConnectors);

  if (overallStatus === 'blocked_vpn' || (vpnCount > 0 && okCount === 0)) {
    return 'danger';
  }
  if (errorCount > 0 && okCount === 0) {
    return 'danger';
  }
  if (overallStatus === 'partial' || errorCount > 0 || vpnCount > 0 || authNeededCount > 0) {
    return 'warn';
  }
  if (results.length === 0) {
    return 'warn';
  }
  if (okCount === 0 && skippedCount + manualOnlyCount === results.length) {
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

function formatStatusLabel(status: SyncItemStatus, isManual: boolean): string {
  if (isManual) return 'Manual';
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

function badgeClassForStatus(status: SyncItemStatus, isManual: boolean): string {
  if (isManual) return 'fp-badge';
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

function previewManualLabel(connectorType: string): string {
  switch (connectorType.trim().toLowerCase()) {
    case 'browser_fallback':
      return 'Manual / portal download';
    case 'gdrive_folder':
      return 'Drive statement sync';
    default:
      return 'Manual import';
  }
}

interface SyncStatusDrawerProps {
  session: SyncSessionState;
  expanded: boolean;
  institutionNames: Readonly<Record<string, string>>;
  institutionConnectors?: Readonly<Record<string, string>>;
  browserSyncEligibleIds?: ReadonlySet<string>;
  browserSyncPendingId?: string | null;
  browserSyncNotice?: string | null;
  onStartBrowserSync?: (institutionId: string) => void | Promise<void>;
  onToggleExpanded: () => void;
  onDismiss: () => void;
}

export const SyncStatusDrawer: React.FC<SyncStatusDrawerProps> = ({
  session,
  expanded,
  institutionNames,
  institutionConnectors,
  browserSyncEligibleIds,
  browserSyncPendingId = null,
  browserSyncNotice = null,
  onStartBrowserSync,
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

  const tone = deriveSyncTone(session, institutionConnectors);
  const isRunning = session.phase === 'running';
  const isErrorTone = tone === 'danger';
  const elapsedMs = isRunning
    ? Math.max(0, nowMs - session.startedAtMs)
    : Math.max(0, (session.finishedAtMs ?? session.startedAtMs) - session.startedAtMs);
  const durationLabel = formatSyncDuration(elapsedMs, isRunning);

  const { okCount, skippedCount, vpnCount, errorCount, authNeededCount, manualOnlyCount } =
    countSyncOutcomes(session, institutionConnectors);
  const allSkippedFresh =
    session.phase === 'completed' && session.results.length > 0 && skippedCount === session.results.length;
  const allManualOnly =
    session.phase === 'completed' && session.results.length > 0 && manualOnlyCount === session.results.length;

  const isInstitutionScope = session.scopeType === 'institution';
  const scopeDisplay = isInstitutionScope
    ? session.institutionName || session.institutionId || session.country
    : session.country;

  let headline = '';
  let subSummary = '';
  if (isRunning) {
    if (isInstitutionScope) {
      headline = `Syncing ${scopeDisplay}`;
      subSummary =
        session.targets.length === 1
          ? `${session.country} · ${session.targets[0].connector_type}`
          : 'Checking enabled source…';
    } else {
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
    }
  } else if (session.phase === 'error') {
    headline = `Sync ${scopeDisplay} failed`;
    subSummary = '';
  } else {
    if (session.overallStatus === 'blocked_vpn' || (vpnCount > 0 && okCount === 0)) {
      headline = `Sync ${scopeDisplay} blocked by VPN`;
    } else if (errorCount > 0 && okCount === 0) {
      headline = `Sync ${scopeDisplay} failed`;
    } else if (session.overallStatus === 'partial' || errorCount > 0 || vpnCount > 0) {
      headline = `Sync ${scopeDisplay} completed with issues`;
    } else if (session.results.length === 0) {
      headline = `Sync ${scopeDisplay} — no enabled sources`;
    } else if (authNeededCount > 0) {
      headline = `Sync ${scopeDisplay} — action needed`;
    } else if (allSkippedFresh) {
      headline = isInstitutionScope
        ? `Sync ${scopeDisplay} — fresh (<24h)`
        : `Sync ${scopeDisplay} — all sources fresh (<24h)`;
    } else if (allManualOnly) {
      headline = isInstitutionScope
        ? `Sync ${scopeDisplay} — manual / portal source`
        : `Sync ${scopeDisplay} — manual / portal sources only`;
    } else if (okCount === 0 && skippedCount + manualOnlyCount === session.results.length) {
      headline = `Sync ${scopeDisplay} — up to date`;
    } else {
      headline = `Sync ${scopeDisplay} complete`;
    }

    const breakdown: string[] = [];
    if (okCount > 0) breakdown.push(`${okCount} synced`);
    if (skippedCount > 0) breakdown.push(`${skippedCount} skipped (<24h)`);
    if (manualOnlyCount > 0) breakdown.push(`${manualOnlyCount} manual`);
    if (authNeededCount > 0) breakdown.push(`${authNeededCount} needs auth`);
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
    if (isRunning) {
      if (!expanded) return;
      e.stopPropagation();
      onToggleExpanded();
      return;
    }
    e.stopPropagation();
    onDismiss();
  };

  const errorDetailText = session.errorMessage || 'Sync request failed.';

  return (
    <section
      aria-label="Sync Status"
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
          <div className="fp-sync-summary">
            {renderStatusIcon()}
            <div className="fp-sync-headline-group">
              <div
                key={isErrorTone ? 'alert' : 'status'}
                role={isErrorTone ? 'alert' : 'status'}
                aria-live={isErrorTone ? 'assertive' : 'polite'}
                aria-atomic="true"
                className="fp-sync-live"
              >
                <span className="fp-sync-headline">{headline}</span>
                {session.phase === 'error' ? (
                  <span className="fp-sr-only">: {errorDetailText}</span>
                ) : (
                  subSummary && <span className="fp-sync-sub">{subSummary}</span>
                )}
              </div>
              {session.phase === 'error' && !expanded && (
                <span className="fp-sync-sub" aria-hidden="true" data-testid="sync-error-collapsed">
                  {errorDetailText}
                </span>
              )}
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
            aria-busy={isRunning || undefined}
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
                    {isInstitutionScope
                      ? `No enabled institution matched ${scopeDisplay}.`
                      : `No enabled institutions are currently assigned to ${session.country}.`}
                  </p>
                ) : (
                  <ul className="fp-sync-list">
                    {session.targets.map((target, idx) => {
                      const willSkip = !session.force && target.is_fresh_24h;
                      const isManual = isManualConnectorType(target.connector_type);
                      const missingCreds =
                        !willSkip &&
                        !isManual &&
                        !target.has_credentials &&
                        target.connector_type !== 'market_data';
                      return (
                        <li key={`${target.institution_id}-${idx}`} className="fp-sync-row">
                          <div className="fp-sync-row-main">
                            <span className="fp-sync-row-title">
                              <strong>{target.name}</strong>{' '}
                              <code className="fp-sync-code">{target.connector_type}</code>
                            </span>
                            <span
                              className={`fp-badge ${
                                willSkip || isManual
                                  ? ''
                                  : missingCreds
                                    ? 'fp-badge--warn'
                                    : 'fp-badge--readonly'
                              }`}
                            >
                              {willSkip
                                ? 'Fresh (<24h) · will skip'
                                : isManual
                                  ? previewManualLabel(target.connector_type)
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
                {browserSyncNotice && (
                  <div
                    role="status"
                    aria-live="polite"
                    className="fp-kpi-sub fp-sync-lead"
                    data-testid="sync-drawer-browser-notice"
                  >
                    {browserSyncNotice}
                  </div>
                )}
                {allSkippedFresh && (
                  <p className="fp-kpi-sub fp-sync-lead">
                    All enabled sources were synced within their cadence window. Check &ldquo;Force refresh
                    (&lt;24h)&rdquo; on the Connections tab to override.
                  </p>
                )}
                {session.results.length === 0 ? (
                  <p className="fp-muted fp-sync-empty">
                    {isInstitutionScope
                      ? `No enabled institution matched ${scopeDisplay}.`
                      : `No enabled institutions matched country group ${session.country}.`}
                  </p>
                ) : (
                  <ul className="fp-sync-list">
                    {session.results.map((item, idx) => {
                      const displayName = resolveName(item.institution_id);
                      const connType = resolveResultConnectorType(
                        session,
                        item.institution_id,
                        institutionConnectors,
                      );
                      const manualResult = isManualOnlyResult(item, connType);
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
                            <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0 }}>
                              <span className={badgeClassForStatus(item.status, manualResult)}>
                                {formatStatusLabel(item.status, manualResult)}
                              </span>
                              {connType === 'browser_fallback' &&
                                onStartBrowserSync &&
                                (!browserSyncEligibleIds || browserSyncEligibleIds.has(item.institution_id)) && (() => {
                                  const isSendingThis = browserSyncPendingId === item.institution_id;
                                  const isAnySending = browserSyncPendingId !== null;
                                  return (
                                    <button
                                      type="button"
                                      className="fp-btn fp-btn--primary"
                                      aria-label={`Browser Sync for ${displayName}`}
                                      aria-busy={isSendingThis || undefined}
                                      aria-disabled={isAnySending || undefined}
                                      title={isAnySending ? 'Waiting for browser sync prompt to finish.' : undefined}
                                      onClick={() => {
                                        if (isAnySending) return;
                                        onStartBrowserSync(item.institution_id);
                                      }}
                                    >
                                      <Globe size={12} aria-hidden="true" />{' '}
                                      {isSendingThis ? 'Sending…' : 'Browser Sync'}
                                    </button>
                                  );
                                })()}
                            </div>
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
                {errorDetailText}
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  );
};
