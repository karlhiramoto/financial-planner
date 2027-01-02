import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Archive,
  CheckCircle2,
  Copy,
  Database,
  Download,
  Eye,
  EyeOff,
  FileArchive,
  KeyRound,
  Lock,
  RefreshCw,
  ShieldCheck,
  Unlock,
  Upload,
} from 'lucide-react';
import {
  BackupFileSummary,
  BackupImportResult,
  BackupInspectionReport,
  ConnectionsPayload,
  CredentialChecklistItem,
  CredentialChecklistStatus,
  CredentialChecklistSummary,
  HostBridge,
} from '../types';
import { copyTextToClipboard } from '../lib/clipboard';
import { errMsg, formatBytes } from '../lib/format';

const MAX_UPLOAD_ARCHIVE_BYTES = 5 * 1024 * 1024; // 5 MiB direct upload limit (matches server)
const MIN_PASSPHRASE_LEN = 12;

interface Props {
  connections: ConnectionsPayload;
  dataMode?: 'demo' | 'live';
  bridge: HostBridge;
  onRefresh: () => Promise<void>;
  onBackupImported?: (mode: 'full' | 'connections_only' | 'credentials_only') => Promise<void>;
  onChecklistAction: (item: CredentialChecklistItem) => void;
}

interface ExportFeedbackState {
  filename: string;
  backup_path: string;
  size_bytes: number;
  scope: 'full' | 'connections_config';
  schema_version: number;
  has_encrypted_credentials: boolean;
  encrypted_credentials_count: number;
  summary: Record<string, number>;
  required_credentials_summary?: CredentialChecklistSummary;
  warnings?: string[];
}

function bytesToBase64(bytes: Uint8Array): string {
  const chunkSize = 0x8000;
  const parts: string[] = [];
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const slice = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
    parts.push(String.fromCharCode(...slice));
  }
  return btoa(parts.join(''));
}

function readFileBytes(file: File): Promise<Uint8Array> {
  if (typeof file.arrayBuffer === 'function') {
    return file.arrayBuffer().then((buf) => new Uint8Array(buf));
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (reader.result instanceof ArrayBuffer) {
        resolve(new Uint8Array(reader.result));
      } else {
        reject(new Error('Could not read file bytes.'));
      }
    };
    reader.onerror = () => reject(reader.error ?? new Error('Could not read file.'));
    reader.readAsArrayBuffer(file);
  });
}

function statusBadgeInfo(
  status: CredentialChecklistStatus,
  keyringUnverified = false,
): { label: string; className: string } {
  if (keyringUnverified && status === 'missing') {
    return { label: 'Unverified', className: 'fp-badge fp-badge--warn' };
  }
  switch (status) {
    case 'ready':
      return { label: 'Ready', className: 'fp-badge fp-badge--ok' };
    case 'missing':
      return { label: 'Missing', className: 'fp-badge fp-badge--danger' };
    case 'invalid':
      return { label: 'Invalid Format', className: 'fp-badge fp-badge--danger' };
    case 'config_missing':
      return { label: 'Config Missing', className: 'fp-badge fp-badge--warn' };
    case 'info':
      return { label: 'Plugin Sign-In', className: 'fp-badge' };
    case 'optional':
      return { label: 'Optional', className: 'fp-badge' };
    case 'deprecated':
      return { label: 'Deprecated', className: 'fp-badge fp-badge--warn' };
    default:
      return { label: status, className: 'fp-badge' };
  }
}

function actionButtonLabel(item: CredentialChecklistItem): string | null {
  switch (item.action_type) {
    case 'prefill_keyring':
      return 'Pre-fill Keyring';
    case 'enable_banking_sca':
      return 'Authorize SCA';
    case 'robinhood_oauth':
      return 'Authorize OAuth';
    case 'plaid_link':
      return 'Connect Plaid';
    case 'edit_institution':
      return 'Edit Connection';
    default:
      return null;
  }
}

function computeChecklistActionCounts(
  items: CredentialChecklistItem[],
  summary: CredentialChecklistSummary | undefined,
  keyringUnavailable: boolean,
): { actionNeeded: number; keyringUnverifiedCount: number; otherActionNeeded: number } {
  const actionNeeded =
    summary?.action_required ??
    items.filter(
      (i) =>
        i.required &&
        i.institution_enabled &&
        (i.status === 'missing' || i.status === 'invalid' || i.status === 'config_missing'),
    ).length;
  const keyringUnverifiedCount = keyringUnavailable
    ? items.filter(
        (i) =>
          i.required &&
          i.institution_enabled &&
          (i.kind === 'keyring_key' || i.kind === 'oauth_or_sca_flow') &&
          i.status === 'missing',
      ).length
    : 0;
  return {
    actionNeeded,
    keyringUnverifiedCount,
    otherActionNeeded: Math.max(0, actionNeeded - keyringUnverifiedCount),
  };
}

function summarizeRecordCounts(summary: Record<string, number>): string {
  const parts: string[] = [];
  const keys: Array<[string, string]> = [
    ['institutions', 'institutions'],
    ['accounts', 'accounts'],
    ['holdings', 'holdings'],
    ['transactions', 'transactions'],
    ['properties', 'properties'],
    ['property_portals', 'portals'],
    ['gdrive_folders', 'Drive folders'],
    ['institutions_added', 'added'],
    ['institutions_updated', 'updated'],
  ];
  for (const [k, label] of keys) {
    const val = summary[k];
    if (typeof val === 'number' && val > 0) {
      parts.push(`${val} ${label}`);
    }
  }
  return parts.length > 0 ? parts.join(' · ') : '0 records';
}

export const BackupRestoreCard: React.FC<Props> = ({
  connections,
  dataMode,
  bridge,
  onRefresh,
  onBackupImported,
  onChecklistAction,
}) => {
  const mountedRef = useRef(true);
  const listSeqRef = useRef(0);
  const inspectSeqRef = useRef(0);
  const exportSeqRef = useRef(0);
  const importSeqRef = useRef(0);
  const exportingRef = useRef(false);
  const importingRef = useRef(false);

  // Saved backups list (hydrated from connections.backups; refreshed via app_list_backups on demand)
  const [backups, setBackups] = useState<BackupFileSummary[]>(connections.backups ?? []);
  const [loadingBackups, setLoadingBackups] = useState(false);
  const [backupsDir, setBackupsDir] = useState<string>(connections.backups_dir || '');
  const [copiedPathNotice, setCopiedPathNotice] = useState<string | null>(null);

  // Export panel state
  const [exportScope, setExportScope] = useState<'full' | 'connections_config'>('full');
  const [exportLabel, setExportLabel] = useState('');
  const [includeEncrypted, setIncludeEncrypted] = useState(false);
  const [exportPassphrase, setExportPassphrase] = useState('');
  const [exportPassphraseConfirm, setExportPassphraseConfirm] = useState('');
  const [showExportPass, setShowExportPass] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);
  const [lastExport, setLastExport] = useState<ExportFeedbackState | null>(null);

  // Import & Inspect panel state
  const [selectedSource, setSelectedSource] = useState<
    | { kind: 'disk'; path: string; filename: string }
    | { kind: 'upload'; base64: string; filename: string; sizeBytes: number }
    | null
  >(null);
  const [inspecting, setInspecting] = useState(false);
  const [inspectError, setInspectError] = useState<string | null>(null);
  const [inspection, setInspection] = useState<BackupInspectionReport | null>(null);
  const [importMode, setImportMode] = useState<'full' | 'connections_only' | 'credentials_only'>('full');
  const [importPassphrase, setImportPassphrase] = useState('');
  const [showImportPass, setShowImportPass] = useState(false);
  const [overwriteCreds, setOverwriteCreds] = useState(false);
  const [allowDemoIntoLive, setAllowDemoIntoLive] = useState(false);
  const [confirmingFullReplace, setConfirmingFullReplace] = useState(false);
  const [importing, setImporting] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  const [lastImport, setLastImport] = useState<BackupImportResult | null>(null);
  const [checklistRefAtImport, setChecklistRefAtImport] = useState<
    CredentialChecklistItem[] | undefined | null
  >(null);

  // Live keys checklist expander & full backups list toggle
  const [showLiveChecklist, setShowLiveChecklist] = useState(false);
  const [showAllBackups, setShowAllBackups] = useState(false);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const exportPassId = useId();
  const importPassId = useId();
  const importModeSelectId = useId();
  const headingId = useId();

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (connections.backups_dir) {
      setBackupsDir(connections.backups_dir);
    }
    if (Array.isArray(connections.backups)) {
      setBackups(connections.backups);
    }
  }, [connections.backups_dir, connections.backups]);

  const loadBackupsList = useCallback(async () => {
    const seq = ++listSeqRef.current;
    setLoadingBackups(true);
    try {
      const res = await bridge.callServerTool('app_list_backups', {});
      if (!mountedRef.current || listSeqRef.current !== seq) return;
      if (typeof res.backups_dir === 'string') {
        setBackupsDir(res.backups_dir);
      }
      if (Array.isArray(res.backups)) {
        setBackups(res.backups as BackupFileSummary[]);
      }
    } catch {
      // Non-fatal: list remains empty until server supports app_list_backups or user refreshes
    } finally {
      if (mountedRef.current && listSeqRef.current === seq) {
        setLoadingBackups(false);
      }
    }
  }, [bridge]);

  const effectiveMode = dataMode ?? connections.data_mode;

  // Reset mode-scoped state, invalidate in-flight RPCs & clear sensitive passphrases whenever Live <-> Demo toggles
  useEffect(() => {
    listSeqRef.current += 1;
    inspectSeqRef.current += 1;
    exportSeqRef.current += 1;
    importSeqRef.current += 1;
    exportingRef.current = false;
    importingRef.current = false;
    setLoadingBackups(false);
    setExporting(false);
    setInspecting(false);
    setImporting(false);
    setIncludeEncrypted(false);
    setImportMode('full');
    setOverwriteCreds(false);
    setShowAllBackups(false);
    setExportPassphrase('');
    setExportPassphraseConfirm('');
    setShowExportPass(false);
    setImportPassphrase('');
    setShowImportPass(false);
    setSelectedSource(null);
    setInspection(null);
    setInspectError(null);
    setImportError(null);
    setExportError(null);
    setLastExport(null);
    setLastImport(null);
    setChecklistRefAtImport(null);
    setCopiedPathNotice(null);
    setExportLabel('');
    setConfirmingFullReplace(false);
    setAllowDemoIntoLive(false);
  }, [effectiveMode]);

  const handleCopyPath = async (text: string, tag: string) => {
    if (!text) return;
    const copied = await copyTextToClipboard(text);
    if (!mountedRef.current) return;
    setCopiedPathNotice(
      copied
        ? `Copied ${tag} path to clipboard.`
        : `Clipboard restricted in sandbox — copy the ${tag} path from the selectable field.`,
    );
  };

  const handleExportSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (exportingRef.current || exporting) return;
    setExportError(null);
    setCopiedPathNotice(null);

    if (includeEncrypted) {
      if (exportPassphrase.length < MIN_PASSPHRASE_LEN) {
        setExportError(`Passphrase must be at least ${MIN_PASSPHRASE_LEN} characters long.`);
        return;
      }
      if (exportPassphrase !== exportPassphraseConfirm) {
        setExportError('Passphrase confirmation does not match.');
        return;
      }
    }

    const seq = ++exportSeqRef.current;
    exportingRef.current = true;
    setExporting(true);
    try {
      const res = await bridge.callServerTool('app_export_backup', {
        scope: exportScope,
        label: exportLabel.trim() || null,
        include_encrypted_credentials: includeEncrypted,
        passphrase: includeEncrypted ? exportPassphrase : null,
      });
      if (!mountedRef.current || exportSeqRef.current !== seq) return;
      setLastExport({
        filename: String(res.filename || ''),
        backup_path: String(res.backup_path || ''),
        size_bytes: Number(res.size_bytes || 0),
        scope: res.scope === 'connections_config' ? 'connections_config' : 'full',
        schema_version: Number(res.schema_version || connections.current_schema_version || 6),
        has_encrypted_credentials: Boolean(res.has_encrypted_credentials),
        encrypted_credentials_count: Number(res.encrypted_credentials_count || 0),
        summary: (res.summary as Record<string, number>) || {},
        required_credentials_summary: res.required_credentials_summary as CredentialChecklistSummary | undefined,
        warnings: Array.isArray(res.warnings) ? (res.warnings as unknown[]).map((w) => String(w)) : undefined,
      });
      if (Array.isArray(res.backups)) {
        setBackups(res.backups as BackupFileSummary[]);
      } else {
        void loadBackupsList();
      }
      // Always clear passphrases immediately after successful export
      setExportPassphrase('');
      setExportPassphraseConfirm('');
      setShowExportPass(false);
      setExportLabel('');
    } catch (err) {
      if (!mountedRef.current || exportSeqRef.current !== seq) return;
      setExportError(errMsg(err));
    } finally {
      if (exportSeqRef.current === seq) {
        exportingRef.current = false;
      }
      if (mountedRef.current && exportSeqRef.current === seq) {
        setExporting(false);
      }
    }
  };

  const runInspect = async (
    source:
      | { kind: 'disk'; path: string; filename: string }
      | { kind: 'upload'; base64: string; filename: string; sizeBytes: number },
  ) => {
    const seq = ++inspectSeqRef.current;
    setSelectedSource(source);
    setInspection(null);
    setInspectError(null);
    setImportError(null);
    setConfirmingFullReplace(false);
    setAllowDemoIntoLive(false);
    setOverwriteCreds(false);
    setImportPassphrase('');
    setShowImportPass(false);
    setInspecting(true);

    try {
      const args =
        source.kind === 'disk'
          ? { backup_path: source.path }
          : { archive_base64: source.base64, filename: source.filename };
      const res = await bridge.callServerTool('app_inspect_backup', args);
      if (!mountedRef.current || inspectSeqRef.current !== seq) return;
      const report = res as unknown as BackupInspectionReport;
      setInspection(report);
      if (report.can_full_restore) {
        setImportMode('full');
      } else {
        setImportMode('connections_only');
      }
    } catch (err) {
      if (!mountedRef.current || inspectSeqRef.current !== seq) return;
      setInspectError(errMsg(err));
    } finally {
      if (mountedRef.current && inspectSeqRef.current === seq) {
        setInspecting(false);
      }
    }
  };

  const handleFilePick = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;

    setInspectError(null);
    setImportError(null);
    if (file.size === 0) {
      setInspectError(`Selected file '${file.name}' is empty.`);
      return;
    }
    if (file.size > MAX_UPLOAD_ARCHIVE_BYTES) {
      setInspectError(
        `File '${file.name}' is ${formatBytes(file.size)}, which exceeds the 5 MB direct upload limit. ` +
          `Copy it into ${backupsDir || '${PLUGIN_DATA}/backups/'} and click Refresh List to inspect & import directly from disk (supports up to 100 MB).`,
      );
      return;
    }
    const pickSeq = ++inspectSeqRef.current;
    try {
      const bytes = await readFileBytes(file);
      if (!mountedRef.current || inspectSeqRef.current !== pickSeq) return;
      if (bytes.byteLength > MAX_UPLOAD_ARCHIVE_BYTES) {
        setInspectError(
          `File '${file.name}' is ${formatBytes(bytes.byteLength)}, which exceeds the 5 MB direct upload limit. ` +
            `Copy it into ${backupsDir || '${PLUGIN_DATA}/backups/'} and click Refresh List to inspect & import directly from disk (supports up to 100 MB).`,
        );
        return;
      }
      const b64 = bytesToBase64(bytes);
      await runInspect({ kind: 'upload', base64: b64, filename: file.name, sizeBytes: bytes.byteLength });
    } catch (err) {
      if (mountedRef.current && inspectSeqRef.current === pickSeq) {
        setInspectError(`Could not read '${file.name}': ${errMsg(err)}`);
      }
    }
  };

  const handleExecuteImport = async () => {
    if (!selectedSource || !inspection || importingRef.current || importing) return;
    setImportError(null);

    if (importMode === 'credentials_only' && !importPassphrase) {
      setImportError('Enter the backup passphrase to unlock encrypted credentials.');
      return;
    }
    if (importPassphrase && importPassphrase.length < MIN_PASSPHRASE_LEN) {
      setImportError(`Passphrase must be at least ${MIN_PASSPHRASE_LEN} characters long.`);
      return;
    }
    if (
      inspection.source_data_mode === 'demo' &&
      effectiveMode === 'live' &&
      !allowDemoIntoLive
    ) {
      setImportError('Confirm the Demo-into-Live checkbox above before importing a Demo export into Live mode.');
      return;
    }

    const seq = ++importSeqRef.current;
    const executedMode = importMode;
    importingRef.current = true;
    setImporting(true);
    try {
      const baseArgs =
        selectedSource.kind === 'disk'
          ? { backup_path: selectedSource.path }
          : { archive_base64: selectedSource.base64, filename: selectedSource.filename };

      const res = await bridge.callServerTool('app_import_backup', {
        ...baseArgs,
        import_mode: executedMode === 'credentials_only' ? 'connections_only' : executedMode,
        passphrase: importPassphrase || null,
        overwrite_existing_credentials: overwriteCreds,
        allow_demo_into_live: allowDemoIntoLive,
        credentials_only: executedMode === 'credentials_only',
      });
      if (!mountedRef.current || importSeqRef.current !== seq) return;
      const result = res as unknown as BackupImportResult;
      setLastImport(result);
      setChecklistRefAtImport(connections.credential_setup_checklist);
      // Clear stale pre-import preview and release any uploaded base64 payload immediately after import.
      setInspection(null);
      setSelectedSource(null);
      setConfirmingFullReplace(false);
      setAllowDemoIntoLive(false);
      setOverwriteCreds(false);
      setImportPassphrase('');
      setShowImportPass(false);
      if (Array.isArray(res.backups)) {
        setBackups(res.backups as BackupFileSummary[]);
      } else {
        void loadBackupsList();
      }
      if (onBackupImported) {
        await onBackupImported(executedMode);
      } else {
        await onRefresh();
      }
    } catch (err) {
      if (!mountedRef.current || importSeqRef.current !== seq) return;
      setImportError(errMsg(err));
    } finally {
      if (importSeqRef.current === seq) {
        importingRef.current = false;
      }
      if (mountedRef.current && importSeqRef.current === seq) {
        setImporting(false);
      }
    }
  };

  const liveChecklist = useMemo(
    () => connections.credential_setup_checklist ?? [],
    [connections.credential_setup_checklist],
  );
  const liveChecklistSummary = connections.credential_setup_summary;

  // Keep post-import checklist statuses synchronized with live `connections.credential_setup_checklist`:
  // use the import snapshot only until `connections.credential_setup_checklist` refreshes post-import,
  // then treat the refreshed live list as authoritative (removing resolved `config_missing`/deleted items
  // and reconciling SimpleFIN `access_url` <-> `setup_token`) while decorating source/encrypted metadata.
  const hasRefreshedLiveChecklist =
    Array.isArray(connections.credential_setup_checklist) &&
    connections.credential_setup_checklist !== checklistRefAtImport;

  const postImportChecklist = useMemo<CredentialChecklistItem[]>(() => {
    if (!lastImport) return [];
    const snap = lastImport.credential_setup_checklist ?? [];
    if (!hasRefreshedLiveChecklist) return snap;
    const snapByKey = new Map(snap.map((item) => [item.key_id, item]));
    const snapSimplefinBySecret = new Map(
      snap.filter((item) => item.connector_type === 'simplefin').map((item) => [item.secret_id, item]),
    );
    return liveChecklist.map((live) => {
      const meta =
        snapByKey.get(live.key_id) ??
        (live.connector_type === 'simplefin' ? snapSimplefinBySecret.get(live.secret_id) : undefined);
      if (!meta) return live;
      return {
        ...live,
        was_configured_on_source: meta.was_configured_on_source,
        included_in_encrypted_bundle: meta.included_in_encrypted_bundle,
      };
    });
  }, [lastImport, hasRefreshedLiveChecklist, liveChecklist]);

  const postImportSummary = useMemo<CredentialChecklistSummary | undefined>(() => {
    if (!lastImport) return undefined;
    if (!hasRefreshedLiveChecklist) return lastImport.credential_setup_summary;
    const missingCount = postImportChecklist.filter((i) => i.status === 'missing').length;
    const invalidCount = postImportChecklist.filter((i) => i.status === 'invalid').length;
    const configMissingCount = postImportChecklist.filter((i) => i.status === 'config_missing').length;
    const actionRequired = postImportChecklist.filter(
      (i) =>
        i.required &&
        i.institution_enabled &&
        (i.status === 'missing' || i.status === 'invalid' || i.status === 'config_missing'),
    ).length;
    const ready = postImportChecklist.filter((i) => i.status === 'ready').length;
    const optionalCount = postImportChecklist.filter((i) => i.status === 'optional').length;
    const infoCount = postImportChecklist.filter((i) => i.status === 'info').length;
    const deprecatedCount = postImportChecklist.filter((i) => i.status === 'deprecated').length;
    return {
      total: postImportChecklist.length,
      ready,
      missing: missingCount,
      invalid: invalidCount,
      config_missing: configMissingCount,
      action_required: actionRequired,
      optional: optionalCount,
      info: infoCount,
      deprecated: deprecatedCount,
    };
  }, [lastImport, hasRefreshedLiveChecklist, postImportChecklist]);

  const closePreview = () => {
    setInspection(null);
    setSelectedSource(null);
    setConfirmingFullReplace(false);
    setAllowDemoIntoLive(false);
    setOverwriteCreds(false);
    setImportPassphrase('');
    setShowImportPass(false);
    setImportError(null);
  };

  const renderChecklistTable = (
    items: CredentialChecklistItem[],
    summary: CredentialChecklistSummary | undefined,
    title: string,
    context: 'preview' | 'post_import' | 'live',
  ) => {
    if (items.length === 0) {
      return (
        <div className="fp-subpanel">
          <div className="fp-card-header" style={{ marginBottom: 4 }}>
            <h4 className="fp-guide-heading">
              <KeyRound size={13} aria-hidden="true" /> {title}
            </h4>
            <span className="fp-badge fp-badge--ok">No Keys Required</span>
          </div>
          <p className="fp-kpi-sub" style={{ margin: 0 }}>
            All connections in this configuration work without OS Keyring credentials.
          </p>
        </div>
      );
    }

    const readyCount = summary?.ready ?? items.filter((i) => i.status === 'ready').length;
    const keyringStatus =
      context === 'preview'
        ? (inspection?.keyring_status ?? connections.keyring_status)
        : context === 'post_import'
          ? ((hasRefreshedLiveChecklist ? connections.keyring_status : lastImport?.keyring_status) ??
            connections.keyring_status)
          : connections.keyring_status;
    const showKeyringLockedNote =
      effectiveMode !== 'demo' && Boolean(keyringStatus && !keyringStatus.available);
    const isKeyringLocked = keyringStatus?.state === 'locked';
    const { keyringUnverifiedCount, otherActionNeeded } = computeChecklistActionCounts(
      items,
      summary,
      showKeyringLockedNote,
    );

    return (
      <div className="fp-subpanel fp-backup-checklist" role="region" aria-label={title}>
        <div className="fp-card-header" style={{ marginBottom: 6 }}>
          <h4 className="fp-guide-heading">
            <KeyRound size={13} aria-hidden="true" /> {title}
          </h4>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
            <span className="fp-badge fp-badge--ok">{readyCount} ready</span>
            {keyringUnverifiedCount > 0 && (
              <span className="fp-badge fp-badge--warn">
                {keyringUnverifiedCount} unverified ({isKeyringLocked ? 'keyring locked' : 'keyring unavailable'})
              </span>
            )}
            {otherActionNeeded > 0 && (
              <span className="fp-badge fp-badge--danger">{otherActionNeeded} setup needed</span>
            )}
          </div>
        </div>
        {showKeyringLockedNote && keyringStatus && (
          <div
            role="status"
            data-testid="checklist-keyring-warning"
            className="fp-alert fp-alert--warn"
            style={{ marginBottom: 8 }}
          >
            OS Keyring ({keyringStatus.backend}) is{' '}
            {isKeyringLocked
              ? 'locked — keyring-backed entries cannot be verified until unlocked.'
              : 'unavailable — keyring-backed entries cannot be verified while the OS keyring service is unavailable.'}
          </div>
        )}
        <div className="fp-table-wrap">
          <table className="fp-table">
            <thead>
              <tr>
                <th>Key / Credential</th>
                <th>Used By</th>
                <th>Status</th>
                <th>Guidance</th>
                {context !== 'preview' && <th>Action</th>}
              </tr>
            </thead>
            <tbody>
              {items.map((item) => {
                const isKeyringUnverifiedRow =
                  showKeyringLockedNote &&
                  (item.kind === 'keyring_key' || item.kind === 'oauth_or_sca_flow');
                const badge = statusBadgeInfo(item.status, isKeyringUnverifiedRow);
                const btnLabel = actionButtonLabel(item);
                return (
                  <tr key={`${item.scope}:${item.key_id}:${item.connector_type}`}>
                    <td>
                      <div>
                        <code>
                          {item.secret_id}:{item.field}
                        </code>
                      </div>
                      <div className="fp-muted" style={{ fontSize: 10 }}>
                        {item.scope === 'shared' ? 'Shared provider' : item.connector_type}
                        {!item.institution_enabled && ' · disabled'}
                        {item.included_in_encrypted_bundle && ' · in encrypted bundle'}
                        {item.was_configured_on_source === true && ' · set on source'}
                      </div>
                    </td>
                    <td className="fp-muted" style={{ fontSize: 11 }}>
                      {item.used_by_institutions.join(', ')}
                    </td>
                    <td>
                      <span className={badge.className}>{badge.label}</span>
                    </td>
                    <td style={{ fontSize: 11 }}>
                      <div>{item.hint}</div>
                      {item.portability === 'session_or_rotating' && (
                        <div className="fp-muted" style={{ fontSize: 10, marginTop: 2 }}>
                          Session / rotating token: if syncing on multiple computers, re-authorize on the new machine.
                        </div>
                      )}
                    </td>
                    {context !== 'preview' && (
                      <td>
                        {btnLabel && item.status !== 'ready' && item.status !== 'deprecated' ? (
                          <button
                            type="button"
                            className="fp-btn"
                            onClick={() => onChecklistAction(item)}
                          >
                            {btnLabel}
                          </button>
                        ) : item.status === 'ready' ? (
                          <span className="fp-muted" style={{ fontSize: 11 }}>
                            <CheckCircle2 size={12} aria-hidden="true" /> Set
                          </span>
                        ) : (
                          '—'
                        )}
                      </td>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    );
  };

  const isDemoMode = effectiveMode === 'demo';
  const liveKeyringUnavailable =
    !isDemoMode && Boolean(connections.keyring_status && !connections.keyring_status.available);
  const {
    actionNeeded: liveTotalActionNeeded,
    keyringUnverifiedCount: liveKeyringUnverifiedCount,
    otherActionNeeded: liveOtherActionNeeded,
  } = computeChecklistActionCounts(liveChecklist, liveChecklistSummary, liveKeyringUnavailable);
  const liveChecklistToggleCountLabel =
    liveKeyringUnavailable && liveKeyringUnverifiedCount > 0
      ? liveOtherActionNeeded > 0
        ? `${liveKeyringUnverifiedCount} unverified, ${liveOtherActionNeeded} needed`
        : `${liveKeyringUnverifiedCount} unverified`
      : `${liveTotalActionNeeded} needed`;
  const demoIntoLiveBlocked =
    Boolean(inspection) &&
    inspection!.source_data_mode === 'demo' &&
    !isDemoMode &&
    !allowDemoIntoLive;
  const liveIntoDemoBlocked =
    Boolean(inspection) &&
    isDemoMode &&
    inspection!.source_data_mode !== 'demo';

  return (
    <section className="fp-card" aria-labelledby={headingId}>
      <div className="fp-card-header">
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <h3 id={headingId} className="fp-card-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            <Database size={15} aria-hidden="true" /> Database Backup, Export &amp; Import
          </h3>
          <span className={`fp-badge ${isDemoMode ? 'fp-badge--warn' : 'fp-badge--ok'}`}>
            {isDemoMode ? 'Demo Mode (Isolated demo_ledger.db)' : 'Live Ledger'}
          </span>
          <span className="fp-badge">Schema v{connections.current_schema_version ?? 6}</span>
        </div>
        <button
          type="button"
          className="fp-btn"
          onClick={() => setShowLiveChecklist((v) => !v)}
          aria-expanded={showLiveChecklist}
        >
          <KeyRound size={12} aria-hidden="true" />{' '}
          {showLiveChecklist ? 'Hide' : 'Show'} Current Machine Keys ({liveChecklistToggleCountLabel})
        </button>
      </div>

      <p className="fp-kpi-sub" style={{ margin: '0 0 8px' }}>
        Export portable <code>.zip</code> backups (full database + profile or connections config only) to move to another
        computer or keep backup copies. Older database exports (v0–v5 or raw legacy <code>.db</code>) auto-upgrade on
        import and show every OS Keyring key or OAuth/SCA flow needed on the target computer.
      </p>

      {backupsDir && (
        <div className="fp-form-row" style={{ marginBottom: 10 }}>
          <span className="fp-kpi-sub" style={{ whiteSpace: 'nowrap' }}>
            Backups folder:
          </span>
          <input
            type="text"
            readOnly
            aria-label="Backups Directory Path"
            className="fp-input fp-input--mono"
            style={{ flex: 1, fontSize: 11 }}
            value={backupsDir}
            onFocus={(e) => e.currentTarget.select()}
          />
          <button
            type="button"
            className="fp-btn"
            onClick={() => handleCopyPath(backupsDir, 'backups folder')}
          >
            <Copy size={12} aria-hidden="true" /> Copy Path
          </button>
        </div>
      )}

      {copiedPathNotice && (
        <div role="status" aria-atomic="true" className="fp-alert" style={{ marginBottom: 8 }}>
          {copiedPathNotice}
        </div>
      )}

      {showLiveChecklist && (
        <div style={{ marginBottom: 12 }}>
          {renderChecklistTable(
            liveChecklist,
            liveChecklistSummary,
            'Current Machine Credential Readiness',
            'live',
          )}
        </div>
      )}

      <div className="fp-grid-2">
        {/* ── Left: Export & Backup ── */}
        <form className="fp-subpanel" aria-label="Export Financial Planner Backup" onSubmit={handleExportSubmit}>
          <div className="fp-card-header" style={{ marginBottom: 6 }}>
            <h4 className="fp-guide-heading">
              <Download size={13} aria-hidden="true" /> Export &amp; Create Backup
            </h4>
            <span className="fp-badge fp-badge--readonly">
              {includeEncrypted ? 'Encrypted Keyring Opt-In' : 'Secret-Free Default'}
            </span>
          </div>

          <div className="fp-form-row">
            <select
              aria-label="Export Scope"
              className="fp-select"
              style={{ flex: 1 }}
              value={exportScope}
              onChange={(e) =>
                setExportScope(e.target.value === 'connections_config' ? 'connections_config' : 'full')
              }
            >
              <option value="full">Full Database + Connections &amp; Profile (ledger.db + profile.yaml)</option>
              <option value="connections_config">Connections &amp; Config Only (no balances or transactions)</option>
            </select>
          </div>

          <div className="fp-form-row">
            <input
              type="text"
              aria-label="Optional Backup Label"
              className="fp-input"
              style={{ flex: 1 }}
              maxLength={40}
              placeholder="Optional label (e.g. laptop-migration, before-sync)"
              value={exportLabel}
              onChange={(e) => setExportLabel(e.target.value)}
            />
          </div>

          <label
            className="fp-kpi-sub"
            style={{ display: 'flex', alignItems: 'flex-start', gap: 6, margin: '6px 0', cursor: 'pointer' }}
          >
            <input
              type="checkbox"
              checked={includeEncrypted}
              onChange={(e) => {
                const checked = e.target.checked;
                setIncludeEncrypted(checked);
                if (!checked) {
                  setExportPassphrase('');
                  setExportPassphraseConfirm('');
                  setShowExportPass(false);
                }
                setExportError(null);
              }}
            />
            <span>
              Include passphrase-encrypted OS Keyring credentials (<code>Scrypt + AES-256-GCM</code>, stays strictly
              between this UI and your local server — never sent to chat)
            </span>
          </label>

          {includeEncrypted && (
            <div className="fp-backup-pass-box">
              <div className="fp-form-row">
                <div className="fp-secret-input-wrap">
                  <input
                    id={exportPassId}
                    type={showExportPass ? 'text' : 'password'}
                    aria-label="Export Encryption Passphrase"
                    required
                    minLength={MIN_PASSPHRASE_LEN}
                    autoComplete="new-password"
                    spellCheck={false}
                    data-1p-ignore="true"
                    data-lpignore="true"
                    className="fp-input fp-input--mono"
                    style={{ flex: 1, minWidth: 0 }}
                    placeholder="Passphrase (min 12 characters)"
                    value={exportPassphrase}
                    onChange={(e) => setExportPassphrase(e.target.value)}
                  />
                  <button
                    type="button"
                    className="fp-btn fp-btn--icon"
                    aria-label={showExportPass ? 'Hide export passphrase' : 'Show export passphrase'}
                    aria-pressed={showExportPass}
                    aria-controls={exportPassId}
                    onClick={() => setShowExportPass((v) => !v)}
                  >
                    {showExportPass ? <EyeOff size={14} aria-hidden="true" /> : <Eye size={14} aria-hidden="true" />}
                  </button>
                </div>
              </div>
              <div className="fp-form-row">
                <input
                  type={showExportPass ? 'text' : 'password'}
                  aria-label="Confirm Export Passphrase"
                  required
                  minLength={MIN_PASSPHRASE_LEN}
                  autoComplete="new-password"
                  spellCheck={false}
                  data-1p-ignore="true"
                  data-lpignore="true"
                  className="fp-input fp-input--mono"
                  style={{ flex: 1 }}
                  placeholder="Confirm passphrase"
                  value={exportPassphraseConfirm}
                  onChange={(e) => setExportPassphraseConfirm(e.target.value)}
                />
              </div>
            </div>
          )}

          <div className="fp-form-row" style={{ marginTop: 8 }}>
            <button type="submit" className="fp-btn fp-btn--primary" disabled={exporting}>
              <Archive size={13} aria-hidden="true" />{' '}
              {exporting ? 'Creating Backup...' : 'Create Export Backup'}
            </button>
          </div>

          {exportError && (
            <div role="alert" className="fp-alert fp-alert--danger" style={{ marginTop: 8 }}>
              {exportError}
            </div>
          )}

          {lastExport && (
            <div role="status" aria-atomic="true" className="fp-alert" style={{ marginTop: 8 }}>
              <div style={{ fontWeight: 600 }}>
                <CheckCircle2 size={13} aria-hidden="true" /> Saved <code>{lastExport.filename}</code> (
                {formatBytes(lastExport.size_bytes)}, Schema v{lastExport.schema_version})
              </div>
              <div className="fp-muted" style={{ fontSize: 11, marginTop: 3 }}>
                {summarizeRecordCounts(lastExport.summary)} ·{' '}
                {lastExport.has_encrypted_credentials
                  ? `${lastExport.encrypted_credentials_count} encrypted key(s) bundled`
                  : 'Secret-free archive (zero credentials exported)'}
              </div>
              <div className="fp-form-row" style={{ marginTop: 6 }}>
                <input
                  type="text"
                  readOnly
                  aria-label="Exported Backup File Path"
                  className="fp-input fp-input--mono"
                  style={{ flex: 1, fontSize: 11 }}
                  value={lastExport.backup_path}
                  onFocus={(e) => e.currentTarget.select()}
                />
                <button
                  type="button"
                  className="fp-btn"
                  onClick={() => handleCopyPath(lastExport.backup_path, 'exported backup')}
                >
                  <Copy size={12} aria-hidden="true" /> Copy
                </button>
              </div>
              {lastExport.warnings && lastExport.warnings.length > 0 && (
                <ul
                  className="fp-alert fp-alert--warn"
                  style={{ display: 'block', marginTop: 6, marginBottom: 0, paddingLeft: 24, fontSize: 11 }}
                >
                  {lastExport.warnings.map((w, idx) => (
                    <li key={idx}>{w}</li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </form>

        {/* ── Right: Import & Restore ── */}
        <div className="fp-subpanel" role="region" aria-label="Import or Restore Financial Planner Backup">
          <div className="fp-card-header" style={{ marginBottom: 6 }}>
            <h4 className="fp-guide-heading">
              <Upload size={13} aria-hidden="true" /> Import / Restore Backup
            </h4>
            <button
              type="button"
              className="fp-btn"
              disabled={loadingBackups}
              onClick={() => void loadBackupsList()}
            >
              <RefreshCw size={12} aria-hidden="true" /> {loadingBackups ? 'Loading...' : 'Refresh List'}
            </button>
          </div>

          <div className="fp-form-row">
            <label className={`fp-btn fp-file-btn${inspecting || importing ? ' fp-file-btn--disabled' : ''}`}>
              <input
                ref={fileInputRef}
                type="file"
                accept=".zip,.db,.sqlite,.sqlite3"
                className="fp-sr-only"
                disabled={inspecting || importing}
                onChange={handleFilePick}
              />
              <FileArchive size={13} aria-hidden="true" />{' '}
              {inspecting ? 'Inspecting...' : 'Select Backup (.zip or .db)'}
            </label>
            <span className="fp-kpi-sub">
              Direct upload up to 5 MB; copy larger archives into <code>backups/</code>.
            </span>
          </div>

          {backups.length > 0 ? (
            <div className="fp-backup-list" role="region" aria-label="Saved Local Backups">
              {(showAllBackups ? backups : backups.slice(0, 8)).map((b) => (
                <div key={b.path} className="fp-backup-item">
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div style={{ fontSize: 12, fontWeight: 600, wordBreak: 'break-all' }}>{b.filename}</div>
                    <div className="fp-muted" style={{ fontSize: 10, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                      <span>{b.modified_at.slice(0, 16).replace('T', ' ')} UTC</span>
                      <span>{formatBytes(b.size_bytes)}</span>
                      {b.export_scope && (
                        <span>{b.export_scope === 'full' ? 'Full' : 'Connections'}</span>
                      )}
                      {b.kind === 'raw_sqlite' && <span>Raw SQLite</span>}
                      {b.schema_version != null && <span>v{b.schema_version}</span>}
                      {b.is_pre_import_backup && <span className="fp-badge">Safety</span>}
                      {b.has_encrypted_credentials && (
                        <span className="fp-badge">
                          <Lock size={10} aria-hidden="true" /> Encrypted Keys
                        </span>
                      )}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="fp-btn"
                    disabled={inspecting || importing}
                    onClick={() => void runInspect({ kind: 'disk', path: b.path, filename: b.filename })}
                  >
                    Inspect
                  </button>
                </div>
              ))}
              {backups.length > 8 && (
                <button
                  type="button"
                  className="fp-btn"
                  style={{ marginTop: 4 }}
                  onClick={() => setShowAllBackups((v) => !v)}
                >
                  {showAllBackups ? 'Show Fewer Backups' : `Show All Backups (${backups.length})`}
                </button>
              )}
            </div>
          ) : (
            <p className="fp-kpi-sub" style={{ marginTop: 8 }}>
              No saved backups found in <code>backups/</code> yet. Export one on the left or select a file above.
            </p>
          )}

          {inspectError && (
            <div role="alert" className="fp-alert fp-alert--danger" style={{ marginTop: 8 }}>
              {inspectError}
            </div>
          )}
        </div>
      </div>

      {/* ── Inspection Preview & Import Action Panel ── */}
      {inspection && selectedSource && (
        <div className="fp-subpanel" role="region" style={{ marginTop: 12 }} aria-label="Backup Inspection Preview">
          <div className="fp-card-header" style={{ marginBottom: 6 }}>
            <h4 className="fp-guide-heading">
              <ShieldCheck size={14} aria-hidden="true" /> Preview: <code>{inspection.filename}</code>
            </h4>
            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
              {inspection.needs_app_upgrade ? (
                <span className="fp-badge fp-badge--danger">
                  Unsupported Newer Schema (v{inspection.detected_schema_version} &gt; v
                  {inspection.current_schema_version})
                </span>
              ) : !inspection.compatible ? (
                <span className="fp-badge fp-badge--danger">Cannot Import (Integrity / FK Issue)</span>
              ) : inspection.migration_required ? (
                <span className="fp-badge fp-badge--warn">
                  Schema v{inspection.detected_schema_version} → v{inspection.current_schema_version} · Auto-Upgrade
                  Ready
                </span>
              ) : (
                <span className="fp-badge fp-badge--ok">
                  Schema v{inspection.detected_schema_version} (Current)
                </span>
              )}
              {inspection.has_encrypted_credentials && (
                <span className="fp-badge">
                  <Lock size={10} aria-hidden="true" /> {inspection.encrypted_credentials_count} Encrypted Key(s)
                </span>
              )}
              <button
                type="button"
                className="fp-btn"
                disabled={importing}
                onClick={closePreview}
              >
                Close Preview
              </button>
            </div>
          </div>

          <div className="fp-kpi-sub" style={{ marginBottom: 6 }}>
            {inspection.source_kind === 'raw_sqlite' ? 'Raw Legacy SQLite .db' : `Backup (${inspection.export_scope})`} ·{' '}
            {formatBytes(inspection.size_bytes)} · {summarizeRecordCounts(inspection.summary)}
            {inspection.exported_at && ` · Exported ${inspection.exported_at.slice(0, 16).replace('T', ' ')} UTC`}
          </div>

          {inspection.needs_app_upgrade && (
            <div role="alert" className="fp-alert fp-alert--danger" style={{ marginBottom: 8 }}>
              <AlertTriangle size={13} aria-hidden="true" /> This backup uses schema v
              {inspection.detected_schema_version}, which is newer than this Financial Planner build (v
              {inspection.current_schema_version}). Update Financial Planner before importing.
            </div>
          )}

          {!inspection.compatible && !inspection.needs_app_upgrade && (
            <div role="alert" className="fp-alert fp-alert--danger" style={{ marginBottom: 8 }}>
              <AlertTriangle size={13} aria-hidden="true" /> This backup failed compatibility or foreign-key integrity
              checks and cannot be imported. Review the warnings below.
            </div>
          )}

          {inspection.pending_migrations.length > 0 && (
            <div className="fp-alert fp-alert--warn" style={{ marginBottom: 8 }}>
              <strong>Automatic schema upgrade on import:</strong>
              <ul style={{ margin: '4px 0 0 18px', padding: 0 }}>
                {inspection.pending_migrations.map((step, idx) => (
                  <li key={idx}>{step}</li>
                ))}
              </ul>
            </div>
          )}

          {inspection.warnings.map((w, idx) => (
            <div key={idx} className="fp-alert fp-alert--warn" style={{ marginBottom: 6 }}>
              {w}
            </div>
          ))}

          {inspection.compatible && inspection.source_data_mode === 'demo' && !isDemoMode && (
            <label
              className="fp-alert fp-alert--warn"
              style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 8, cursor: 'pointer' }}
            >
              <input
                type="checkbox"
                checked={allowDemoIntoLive}
                onChange={(e) => setAllowDemoIntoLive(e.target.checked)}
              />
              <span>I understand this archive was exported from Demo Mode and want to import it into Live Mode.</span>
            </label>
          )}

          {inspection.compatible && liveIntoDemoBlocked && (
            <div role="alert" className="fp-alert fp-alert--danger" style={{ marginBottom: 8 }}>
              <AlertTriangle size={13} aria-hidden="true" /> Demo Mode only accepts Demo Mode backups to keep{' '}
              <code>demo_ledger.db</code> strictly synthetic. Switch to Live Ledger before importing this backup.
            </div>
          )}

          {/* Import mode & optional passphrase unlock */}
          {inspection.compatible && !liveIntoDemoBlocked && (
            <>
              <div className="fp-form-row" style={{ marginBottom: 8 }}>
                <label className="fp-kpi-sub" htmlFor={importModeSelectId}>
                  Import Mode:
                </label>
                <select
                  id={importModeSelectId}
                  aria-label="Import Mode"
                  className="fp-select"
                  style={{ flex: 1 }}
                  value={importMode}
                  onChange={(e) => {
                    const val = e.target.value;
                    if (val === 'full' || val === 'connections_only' || val === 'credentials_only') {
                      setImportMode(val);
                      setConfirmingFullReplace(false);
                      setImportError(null);
                    }
                  }}
                >
                  <option value="full" disabled={!inspection.can_full_restore}>
                    Full Restore — Replace local database &amp; profile (auto-saves pre-import safety backup)
                  </option>
                  <option value="connections_only">
                    Connections &amp; Config Only — Merge institutions, country groups &amp; Drive folders (keep local
                    accounts/history)
                  </option>
                  {inspection.has_encrypted_credentials && (
                    <option value="credentials_only">
                      Unlock Encrypted Keys Only — Restore keyring secrets without touching database
                    </option>
                  )}
                </select>
              </div>

              {inspection.has_encrypted_credentials && (
                <div className="fp-backup-pass-box" style={{ marginBottom: 8 }}>
                  <div className="fp-kpi-sub" style={{ marginBottom: 4 }}>
                    <Lock size={11} aria-hidden="true" /> Encrypted bundle contains{' '}
                    <strong>{inspection.encrypted_credentials_count}</strong> key(s):{' '}
                    <code>{inspection.encrypted_credential_keys.join(', ')}</code>
                  </div>
                  <div className="fp-form-row">
                    <div className="fp-secret-input-wrap">
                      <input
                        id={importPassId}
                        type={showImportPass ? 'text' : 'password'}
                        aria-label="Backup Decryption Passphrase"
                        autoComplete="new-password"
                        spellCheck={false}
                        data-1p-ignore="true"
                        data-lpignore="true"
                        className="fp-input fp-input--mono"
                        style={{ flex: 1, minWidth: 0 }}
                        placeholder={
                          importMode === 'credentials_only'
                            ? 'Enter passphrase to unlock encrypted keys (required)'
                            : 'Optional passphrase to also unlock encrypted keys (leave blank to set up keys manually)'
                        }
                        value={importPassphrase}
                        onChange={(e) => setImportPassphrase(e.target.value)}
                      />
                      <button
                        type="button"
                        className="fp-btn fp-btn--icon"
                        aria-label={showImportPass ? 'Hide import passphrase' : 'Show import passphrase'}
                        aria-pressed={showImportPass}
                        aria-controls={importPassId}
                        onClick={() => setShowImportPass((v) => !v)}
                      >
                        {showImportPass ? (
                          <EyeOff size={14} aria-hidden="true" />
                        ) : (
                          <Eye size={14} aria-hidden="true" />
                        )}
                      </button>
                    </div>
                  </div>
                  <label
                    className="fp-kpi-sub"
                    style={{ display: 'inline-flex', alignItems: 'center', gap: 6, marginTop: 4, cursor: 'pointer' }}
                  >
                    <input
                      type="checkbox"
                      checked={overwriteCreds}
                      onChange={(e) => setOverwriteCreds(e.target.checked)}
                    />
                    Overwrite credentials already configured on this computer (default: fill missing keys only)
                  </label>
                </div>
              )}

              {/* Inline 2-step confirmation for Full Restore (never window.confirm) */}
              {importMode === 'full' && confirmingFullReplace ? (
                <div className="fp-alert fp-alert--warn" style={{ marginBottom: 8 }}>
                  <div style={{ marginBottom: 6 }}>
                    <strong>Confirm Full Restore:</strong> This will replace your active{' '}
                    {isDemoMode ? 'Demo' : 'Live'} <code>ledger.db</code>
                    {inspection.source_kind === 'raw_sqlite' ? (
                      <>
                        {' '}
                        (your existing <code>profile.yaml</code> is preserved and allocation targets are synced)
                      </>
                    ) : (
                      <>
                        {' '}
                        and <code>profile.yaml</code>
                      </>
                    )}{' '}
                    (a safety backup <code>pre-import-*.zip</code> is saved automatically first).
                  </div>
                  <div className="fp-form-row">
                    <button
                      type="button"
                      className="fp-btn fp-btn--primary"
                      disabled={importing || demoIntoLiveBlocked}
                      onClick={() => void handleExecuteImport()}
                    >
                      {importing ? 'Restoring...' : 'Confirm & Restore Database'}
                    </button>
                    <button
                      type="button"
                      className="fp-btn"
                      disabled={importing}
                      onClick={() => setConfirmingFullReplace(false)}
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              ) : (
                <div className="fp-form-row" style={{ marginBottom: 8 }}>
                  <button
                    type="button"
                    className="fp-btn fp-btn--primary"
                    disabled={importing || demoIntoLiveBlocked}
                    onClick={() => {
                      if (importMode === 'full') {
                        setConfirmingFullReplace(true);
                      } else {
                        void handleExecuteImport();
                      }
                    }}
                  >
                    {importMode === 'credentials_only' ? (
                      <>
                        <Unlock size={13} aria-hidden="true" /> {importing ? 'Unlocking...' : 'Unlock Encrypted Keys'}
                      </>
                    ) : importMode === 'connections_only' ? (
                      <>
                        <Upload size={13} aria-hidden="true" />{' '}
                        {importing ? 'Importing...' : 'Import Connections & Config'}
                      </>
                    ) : (
                      <>
                        <Upload size={13} aria-hidden="true" /> {importing ? 'Restoring...' : 'Restore Full Backup...'}
                      </>
                    )}
                  </button>
                </div>
              )}

              {importError && (
                <div role="alert" className="fp-alert fp-alert--danger" style={{ marginBottom: 8 }}>
                  {importError}
                </div>
              )}
            </>
          )}

          {renderChecklistTable(
            inspection.credential_setup_checklist,
            inspection.credential_setup_summary,
            'Keys Required on This Computer (Preview)',
            'preview',
          )}
        </div>
      )}

      {/* ── Post-Import Result & Actionable Setup Checklist ── */}
      {lastImport && (
        <div role="region" style={{ marginTop: 12 }} aria-label="Import Result Summary">
          <div role="status" aria-atomic="true" className="fp-alert" style={{ marginBottom: 8 }}>
            <div style={{ fontWeight: 600 }}>
              <CheckCircle2 size={13} aria-hidden="true" /> Imported <code>{lastImport.filename}</code> (
              {lastImport.import_mode}) — {summarizeRecordCounts(lastImport.imported_summary)}
            </div>
            {lastImport.migrations_applied.length > 0 && (
              <div style={{ fontSize: 11, marginTop: 4 }}>
                Schema upgraded v{lastImport.from_schema_version} → v{lastImport.to_schema_version}:{' '}
                {lastImport.migrations_applied.join('; ')}
              </div>
            )}
            {lastImport.pre_import_backup_path && (
              <div className="fp-muted" style={{ fontSize: 11, marginTop: 4 }}>
                Pre-import safety backup saved to <code>{lastImport.pre_import_backup_path}</code>
              </div>
            )}
            {(lastImport.credentials_imported > 0 || lastImport.credentials_skipped_existing > 0) && (
              <div style={{ fontSize: 11, marginTop: 4 }}>
                OS Keyring: {lastImport.credentials_imported} key(s) imported
                {lastImport.credentials_skipped_existing > 0 &&
                  `, ${lastImport.credentials_skipped_existing} existing key(s) preserved`}
                .
              </div>
            )}
          </div>

          {lastImport.conflicts.map((c, idx) => (
            <div key={idx} className="fp-alert fp-alert--warn" style={{ marginBottom: 6 }}>
              {c}
            </div>
          ))}
          {lastImport.warnings.map((w, idx) => (
            <div key={idx} className="fp-alert fp-alert--warn" style={{ marginBottom: 6 }}>
              {w}
            </div>
          ))}

          {renderChecklistTable(
            postImportChecklist,
            postImportSummary,
            'Next Steps: Keys & Authorizations to Set Up on This Computer',
            'post_import',
          )}
        </div>
      )}
    </section>
  );
};
