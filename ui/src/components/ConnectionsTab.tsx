import React, { useEffect, useRef, useState } from 'react';
import {
  ExternalLink,
  FileText,
  FolderPlus,
  Globe,
  KeyRound,
  Plus,
  RefreshCw,
  Shield,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { ConnectionsPayload, HostBridge } from '../types';

const MAX_PEM_FILE_BYTES = 256 * 1024;
const PEM_BLOCK_RE = /-----BEGIN ([A-Z0-9][A-Z0-9 .-]*)-----[\s\S]+?-----END \1-----/;
const DISALLOWED_CONTROL_RE = /[\u0000-\u0008\u000B\u000C\u000E-\u001F\uFFFD]/;
const CREDENTIAL_FIELD_SUGGESTIONS = [
  'token',
  'private_key_pem',
  'app_id',
  'session_id',
  'cert_pem',
  'key_pem',
  'access_token',
  'access_url',
  'setup_token',
  'client_secret',
  'oauth_token_json',
  'token_json',
] as const;

function isPemCredentialField(field: string): boolean {
  return field.trim().toLowerCase().endsWith('_pem');
}

function normalizePemText(raw: string): string {
  return raw.replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n');
}

function formatByteSize(bytes: number): string {
  return bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KB`;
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

function decodePemBytes(bytes: Uint8Array): string {
  // Handle UTF-16LE/BE BOMs (e.g. PowerShell Out-File defaults on Windows) and UTF-8 strictly.
  if (bytes.length >= 2 && bytes[0] === 0xff && bytes[1] === 0xfe) {
    return new TextDecoder('utf-16le', { fatal: true }).decode(bytes.subarray(2));
  }
  if (bytes.length >= 2 && bytes[0] === 0xfe && bytes[1] === 0xff) {
    return new TextDecoder('utf-16be', { fatal: true }).decode(bytes.subarray(2));
  }
  const utf8Bytes =
    bytes.length >= 3 && bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf
      ? bytes.subarray(3)
      : bytes;
  return new TextDecoder('utf-8', { fatal: true }).decode(utf8Bytes);
}

interface Props {
  connections: ConnectionsPayload | null;
  bridge: HostBridge;
  onRefresh: () => Promise<void>;
  onLoadDemo: () => Promise<void>;
  onSwitchToLive: () => Promise<void>;
}

function daysUntil(iso: string | null): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso) - Date.now();
  if (Number.isNaN(ms)) return null;
  return Math.ceil(ms / (1000 * 60 * 60 * 24));
}

export const ConnectionsTab: React.FC<Props> = ({
  connections,
  bridge,
  onRefresh,
  onLoadDemo,
  onSwitchToLive,
}) => {
  const [feedback, setFeedback] = useState<{ kind: 'status' | 'error'; text: string } | null>(null);
  const [forceSync, setForceSync] = useState(false);
  const [syncingScope, setSyncingScope] = useState<string | null>(null);
  const [busyAction, setBusyAction] = useState(false);

  // Add Google Drive Folder form state
  const [folderInput, setFolderInput] = useState('');
  const [folderLabel, setFolderLabel] = useState('');
  const [parserHint, setParserHint] = useState('auto');

  // Add Institution form state
  const [instId, setInstId] = useState('');
  const [instName, setInstName] = useState('');
  const [instConnector, setInstConnector] = useState('ibkr_flex');
  const [instCountry, setInstCountry] = useState('US');
  const [instVpn, setInstVpn] = useState(true);
  const [instPortal, setInstPortal] = useState('');
  const [instExtraConfig, setInstExtraConfig] = useState('');
  const [instEnableAppId, setInstEnableAppId] = useState('');
  const [instEnableSessionId, setInstEnableSessionId] = useState('');

  // OS Keyring secret form state (goes directly via app-only tool, never via LLM)
  const [credInst, setCredInst] = useState('');
  const [credField, setCredField] = useState('token');
  const [credValue, setCredValue] = useState('');
  const [pemFileMeta, setPemFileMeta] = useState<{ name: string; bytes: number } | null>(null);
  const [readingPemFile, setReadingPemFile] = useState(false);
  const [savingCredential, setSavingCredential] = useState(false);
  const [credFeedback, setCredFeedback] = useState<{ kind: 'status' | 'warn' | 'error'; text: string } | null>(null);
  const pemFileInputRef = useRef<HTMLInputElement | null>(null);
  const pemReadSeqRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      pemReadSeqRef.current += 1;
    };
  }, []);

  if (!connections) {
    return (
      <div className="fp-card">
        <p className="fp-muted">Loading connections & sync status...</p>
      </div>
    );
  }

  const errMsg = (err: unknown) => (err instanceof Error ? err.message : String(err));

  const runCountrySync = async (country: string) => {
    setSyncingScope(country);
    setFeedback(null);
    try {
      const res = await bridge.callServerTool('sync_sources', {
        country,
        force: forceSync,
      });
      setFeedback({
        kind: 'status',
        text:
          `Sync (${country}) finished with status: ${String(res.overall_status || 'ok')}` +
          (res.detected_ip_country ? ` (Detected IP: ${String(res.detected_ip_country)})` : ''),
      });
      await onRefresh();
    } catch (err) {
      setFeedback({ kind: 'error', text: `Sync failed: ${errMsg(err)}` });
    } finally {
      setSyncingScope(null);
    }
  };

  const handleAddDriveFolder = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!folderInput.trim()) return;
    setFeedback(null);
    try {
      await bridge.callServerTool('app_add_gdrive_folder', {
        folder_url_or_id: folderInput.trim(),
        label: folderLabel.trim() || 'Financial Statements',
        parser_hint: parserHint,
        recursive: true,
      });
      setFolderInput('');
      setFolderLabel('');
      setFeedback({ kind: 'status', text: 'Google Drive statement folder linked privately in profile.yaml.' });
      await onRefresh();
    } catch (err) {
      setFeedback({ kind: 'error', text: `Could not link Drive folder: ${errMsg(err)}` });
    }
  };

  const handleRemoveDriveFolder = async (folderId: string) => {
    setFeedback(null);
    try {
      await bridge.callServerTool('app_remove_gdrive_folder', { folder_id: folderId });
      setFeedback({ kind: 'status', text: `Unlinked Google Drive folder '${folderId}'.` });
      await onRefresh();
    } catch (err) {
      setFeedback({ kind: 'error', text: `Could not unlink Drive folder: ${errMsg(err)}` });
    }
  };

  const handleAddInstitution = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!instId.trim() || !instName.trim()) return;
    setFeedback(null);
    try {
      const extraCfg: Record<string, string> = {};
      if (instConnector === 'enable_banking') {
        if (instEnableAppId.trim()) extraCfg.application_id = instEnableAppId.trim();
        if (instEnableSessionId.trim()) extraCfg.session_id = instEnableSessionId.trim();
      } else if (instExtraConfig.trim()) {
        if (instConnector === 'ibkr_flex') {
          extraCfg.query_id = instExtraConfig.trim();
        } else if (instConnector.endsWith('_mcp')) {
          extraCfg.mcp_url = instExtraConfig.trim();
        }
      }
      await bridge.callServerTool('app_add_institution', {
        payload: {
          id: instId.trim(),
          name: instName.trim(),
          connector_type: instConnector,
          country_group: instCountry,
          require_vpn_match: instCountry === 'GLOBAL' ? false : instVpn,
          portal_url: instPortal.trim() || null,
          config: extraCfg,
        },
      });
      setInstId('');
      setInstName('');
      setInstPortal('');
      setInstExtraConfig('');
      setInstEnableAppId('');
      setInstEnableSessionId('');
      setFeedback({ kind: 'status', text: 'Institution saved to local ledger.' });
      await onRefresh();
    } catch (err) {
      setFeedback({ kind: 'error', text: `Could not save institution: ${errMsg(err)}` });
    }
  };

  const isPemField = isPemCredentialField(credField);

  const handleCredFieldChange = (nextField: string) => {
    const wasPem = isPemCredentialField(credField);
    const nextIsPem = isPemCredentialField(nextField);
    setCredField(nextField);

    // Always cancel any in-flight PEM file read and detach loaded file metadata when changing field.
    pemReadSeqRef.current += 1;
    setReadingPemFile(false);
    setPemFileMeta(null);
    setCredFeedback(null);
    if (pemFileInputRef.current) {
      pemFileInputRef.current.value = '';
    }

    // Clear secret value when crossing masked/plaintext boundaries (prevents revealing a password
    // token in plaintext textarea or hiding a private key inside password dots) or detaching a loaded file.
    if (wasPem !== nextIsPem || pemFileMeta !== null) {
      setCredValue('');
    }
  };

  const handlePemFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    // Reset input immediately so re-selecting the same file still fires onChange.
    e.target.value = '';
    if (!file) return;

    if (file.size === 0) {
      setCredFeedback({ kind: 'error', text: `Selected file '${file.name}' is empty.` });
      return;
    }
    if (file.size > MAX_PEM_FILE_BYTES) {
      setCredFeedback({
        kind: 'error',
        text: `Selected file '${file.name}' exceeds the 256 KB limit for PEM credentials.`,
      });
      return;
    }

    const seq = ++pemReadSeqRef.current;
    setReadingPemFile(true);
    setCredFeedback(null);
    try {
      const bytes = await readFileBytes(file);
      if (!mountedRef.current || pemReadSeqRef.current !== seq) return;

      let decodedText: string;
      try {
        decodedText = decodePemBytes(bytes);
      } catch {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' appears to be binary or invalid text (not a UTF-8/UTF-16 PEM file).`,
        });
        return;
      }

      if (DISALLOWED_CONTROL_RE.test(decodedText)) {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' appears to be binary (not a text PEM file).`,
        });
        return;
      }

      const normalized = normalizePemText(decodedText);
      if (!normalized.trim()) {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' contains only whitespace.`,
        });
        return;
      }

      setCredValue(normalized);
      setPemFileMeta({ name: file.name, bytes: file.size });
      const hasPemBlock = PEM_BLOCK_RE.test(normalized);
      if (!hasPemBlock) {
        setCredFeedback({
          kind: 'warn',
          text: `Loaded '${file.name}', but it does not contain matching -----BEGIN ...----- / -----END ...----- PEM markers. Verify the contents before saving.`,
        });
      } else {
        setCredFeedback({
          kind: 'status',
          text: `Loaded '${file.name}' (${formatByteSize(file.size)}) locally. Click Save to Keyring to store it securely.`,
        });
      }
    } catch (err) {
      if (!mountedRef.current || pemReadSeqRef.current !== seq) return;
      setCredFeedback({
        kind: 'error',
        text: `Could not read PEM file '${file.name}': ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current && pemReadSeqRef.current === seq) {
        setReadingPemFile(false);
      }
    }
  };

  const handlePemTextChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    pemReadSeqRef.current += 1;
    setReadingPemFile(false);
    setCredValue(e.target.value);
    if (pemFileMeta) setPemFileMeta(null);
    if (credFeedback) setCredFeedback(null);
  };

  const handleClearPem = () => {
    pemReadSeqRef.current += 1;
    setReadingPemFile(false);
    setCredValue('');
    setPemFileMeta(null);
    setCredFeedback(null);
    if (pemFileInputRef.current) {
      pemFileInputRef.current.value = '';
    }
  };

  const handleStoreCredential = async (e: React.FormEvent) => {
    e.preventDefault();
    if (readingPemFile || savingCredential) return;
    const trimmedInst = credInst.trim();
    const trimmedField = credField.trim();
    const normalizedValue = isPemCredentialField(trimmedField)
      ? normalizePemText(credValue).trim()
      : credValue.trim();
    if (!trimmedInst || !trimmedField || !normalizedValue) {
      setCredFeedback({
        kind: 'error',
        text: 'Institution slug, field name, and a non-empty secret value are all required.',
      });
      return;
    }
    if (new TextEncoder().encode(normalizedValue).length > MAX_PEM_FILE_BYTES) {
      setCredFeedback({
        kind: 'error',
        text: 'Secret value exceeds the 256 KB maximum supported size.',
      });
      return;
    }

    pemReadSeqRef.current += 1;
    setSavingCredential(true);
    setFeedback(null);
    setCredFeedback(null);
    let stored = false;
    try {
      await bridge.callServerTool('app_store_credential', {
        connector_id: trimmedInst,
        field: trimmedField,
        value: normalizedValue,
      });
      stored = true;
      if (!mountedRef.current) return;
      setCredValue('');
      setPemFileMeta(null);
      if (pemFileInputRef.current) {
        pemFileInputRef.current.value = '';
      }
      setCredFeedback({
        kind: 'status',
        text: `Credential saved securely to OS Keyring for '${trimmedInst}' (${trimmedField}) — never sent to chat or git.`,
      });
    } catch (err) {
      if (!mountedRef.current) return;
      setCredFeedback({ kind: 'error', text: `Could not store credential: ${errMsg(err)}` });
    }

    if (stored) {
      try {
        await onRefresh();
      } catch (err) {
        if (mountedRef.current) {
          setCredFeedback({
            kind: 'warn',
            text: `Credential saved securely to OS Keyring for '${trimmedInst}' (${trimmedField}), but refreshing connection status failed: ${errMsg(err)}`,
          });
        }
      }
    }

    if (mountedRef.current) {
      setSavingCredential(false);
    }
  };

  const handleToggleInst = async (id: string, enabled: boolean) => {
    setFeedback(null);
    try {
      await bridge.callServerTool('app_toggle_institution', { institution_id: id, enabled });
      await onRefresh();
    } catch (err) {
      setFeedback({ kind: 'error', text: `Could not update institution: ${errMsg(err)}` });
    }
  };

  const handleDemoSwitch = async () => {
    setBusyAction(true);
    setFeedback(null);
    try {
      await onLoadDemo();
      setFeedback({
        kind: 'status',
        text: 'Switched to isolated Demo Dataset (your live ledger.db and profile.yaml were not modified).',
      });
    } catch (err) {
      setFeedback({ kind: 'error', text: `Demo switch failed: ${errMsg(err)}` });
    } finally {
      setBusyAction(false);
    }
  };

  const handleLiveSwitch = async () => {
    setBusyAction(true);
    setFeedback(null);
    try {
      await onSwitchToLive();
      setFeedback({ kind: 'status', text: 'Switched back to your private live ledger.' });
    } catch (err) {
      setFeedback({ kind: 'error', text: `Live switch failed: ${errMsg(err)}` });
    } finally {
      setBusyAction(false);
    }
  };

  const handleOpenExternal = async (url: string) => {
    try {
      await bridge.openLink(url);
    } catch (err) {
      setFeedback({ kind: 'error', text: `Could not open link: ${errMsg(err)}` });
    }
  };

  const handleTriggerDriveSyncChat = async () => {
    if (!bridge.canMessage) return;
    try {
      await bridge.sendMessage(
        'Sync new financial statements from my linked Google Drive folders using `gdrive readonly` and ingest them into my local ledger.',
      );
    } catch (err) {
      setFeedback({ kind: 'error', text: `Could not trigger chat sync: ${errMsg(err)}` });
    }
  };

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">VPN-Safe On-Demand Sync (Once/Day Cache)</h3>
          <span className="fp-badge fp-badge--readonly">
            <Shield size={12} aria-hidden="true" /> IP Pre-Flight: {connections.ip_preflight_enabled ? 'ON' : 'OFF'}
          </span>
        </div>
        <p className="fp-muted" style={{ margin: 0 }}>
          Zero automatic startup polling. Connect your VPN to the matching country first, then sync that country group on demand.
        </p>
        <div className="fp-form-row">
          {Object.entries(connections.country_groups).map(([code, grp]) => (
            <button
              key={code}
              type="button"
              className={`fp-btn ${code === 'GLOBAL' ? 'fp-btn--primary' : ''}`}
              disabled={syncingScope !== null}
              onClick={() => runCountrySync(code)}
            >
              <Globe size={13} aria-hidden="true" />{' '}
              {syncingScope === code ? `Syncing ${code}...` : `Sync ${code} (${grp.label})`}
            </button>
          ))}
          <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <input type="checkbox" checked={forceSync} onChange={(e) => setForceSync(e.target.checked)} />
            Force refresh (&lt;24h)
          </label>
        </div>
        {feedback && (
          <div
            role={feedback.kind === 'error' ? 'alert' : 'status'}
            aria-live="polite"
            className={`fp-alert ${feedback.kind === 'error' ? 'fp-alert--danger' : ''}`}
          >
            {feedback.text}
          </div>
        )}
      </div>

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">Linked Google Drive Statement Folders (GLOBAL — No VPN)</h3>
          {bridge.canMessage && (
            <button type="button" className="fp-btn fp-btn--primary" onClick={handleTriggerDriveSyncChat}>
              <RefreshCw size={13} aria-hidden="true" /> Sync Drive Statements
            </button>
          )}
        </div>
        <form className="fp-form-row" onSubmit={handleAddDriveFolder}>
          <input
            type="text"
            aria-label="Google Drive folder URL or ID"
            required
            className="fp-input"
            style={{ flex: '1 1 220px' }}
            placeholder="Paste Google Drive folder URL or ID"
            value={folderInput}
            onChange={(e) => setFolderInput(e.target.value)}
          />
          <input
            type="text"
            aria-label="Folder Label"
            className="fp-input"
            style={{ flex: '1 1 140px' }}
            placeholder="Label (e.g. Rental Statements)"
            value={folderLabel}
            onChange={(e) => setFolderLabel(e.target.value)}
          />
          <select
            aria-label="Statement Parser Hint"
            className="fp-select"
            value={parserHint}
            onChange={(e) => setParserHint(e.target.value)}
          >
            <option value="auto">Parser: Auto-Detect</option>
            <option value="appfolio_pdf">AppFolio Owner PDF</option>
            <option value="propertyware_pdf">Propertyware Owner PDF</option>
            <option value="broker_csv_ofx">Broker CSV / OFX</option>
            <option value="bank_csv_ofx">Bank / Card CSV / OFX</option>
            <option value="mortgage_pdf">Mortgage Statement PDF</option>
            <option value="tax_doc_pdf">Tax Forms (1099 / 1098)</option>
          </select>
          <button type="submit" className="fp-btn">
            <FolderPlus size={13} aria-hidden="true" /> Link Folder
          </button>
        </form>
        {connections.gdrive_folders.length === 0 ? (
          <p className="fp-kpi-sub" style={{ margin: 0 }}>
            No Google Drive folders linked yet. Linked folder IDs stay privately in <code>profile.yaml</code> (never committed to git).
          </p>
        ) : (
          <div className="fp-table-wrap">
            <table className="fp-table">
              <thead>
                <tr>
                  <th>Label</th>
                  <th>Folder ID</th>
                  <th>Parser</th>
                  <th>Last Synced</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {connections.gdrive_folders.map((f) => (
                  <tr key={f.folder_id}>
                    <td><strong>{f.label}</strong></td>
                    <td><code>{f.folder_id}</code></td>
                    <td>{f.parser_hint}</td>
                    <td className="fp-muted">{f.last_synced_at ? f.last_synced_at.slice(0, 16) : 'Never'}</td>
                    <td>
                      <button type="button" className="fp-btn" onClick={() => handleRemoveDriveFolder(f.folder_id)}>
                        <Trash2 size={12} aria-hidden="true" /> Unlink
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">Linked Financial Institutions ({connections.institutions.length})</h3>
          <div className="fp-form-row">
            {connections.data_mode === 'demo' && (
              <button type="button" className="fp-btn fp-btn--primary" disabled={busyAction} onClick={handleLiveSwitch}>
                Switch to Live Ledger
              </button>
            )}
            <button type="button" className="fp-btn" disabled={busyAction} onClick={handleDemoSwitch}>
              {busyAction ? 'Switching...' : 'Load Isolated Demo Data'}
            </button>
          </div>
        </div>
        <div className="fp-table-wrap">
          <table className="fp-table">
            <thead>
              <tr>
                <th>Country</th>
                <th>Institution</th>
                <th>Connector</th>
                <th>Status</th>
                <th>Freshness / Consent</th>
                <th>Auth</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {connections.institutions.map((inst) => {
                const consentDays = daysUntil(inst.consent_expires_at);
                return (
                  <tr key={inst.id}>
                    <td><span className="fp-badge">{inst.country_group}</span></td>
                    <td>
                      <strong>{inst.name}</strong>
                      {inst.last_sync_error && <div className="fp-error-inline">{inst.last_sync_error}</div>}
                    </td>
                    <td><code>{inst.connector_type}</code></td>
                    <td>
                      <span
                        className={`fp-badge ${
                          inst.last_sync_status === 'ok'
                            ? 'fp-badge--ok'
                            : inst.last_sync_status === 'error' || inst.last_sync_status === 'vpn_mismatch'
                              ? 'fp-badge--danger'
                              : ''
                        }`}
                      >
                        {inst.last_sync_status || 'pending'}
                      </span>
                    </td>
                    <td className="fp-muted">
                      <div>
                        {inst.is_fresh_24h ? 'Fresh (<24h)' : inst.last_synced_at ? inst.last_synced_at.slice(0, 10) : 'Never'}
                      </div>
                      {consentDays !== null && (
                        <span className={`fp-badge ${consentDays < 14 ? 'fp-badge--warn' : ''}`}>
                          Consent: {consentDays > 0 ? `${consentDays}d left` : 'Expired'}
                        </span>
                      )}
                    </td>
                    <td>
                      <span className={`fp-badge ${inst.has_credentials ? 'fp-badge--ok' : 'fp-badge--warn'}`}>
                        {inst.has_credentials ? 'Ready' : 'Needs Setup'}
                      </span>
                    </td>
                    <td style={{ display: 'flex', gap: 4 }}>
                      <button type="button" className="fp-btn" onClick={() => handleToggleInst(inst.id, !inst.enabled)}>
                        {inst.enabled ? 'Disable' : 'Enable'}
                      </button>
                      {inst.portal_url && bridge.canOpenLinks && (
                        <button type="button" className="fp-btn" onClick={() => handleOpenExternal(inst.portal_url!)}>
                          <ExternalLink size={12} aria-hidden="true" /> Portal
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      <div className="fp-grid-2">
        <form className="fp-card" onSubmit={handleAddInstitution}>
          <h3 className="fp-card-title">Add Institution</h3>
          <div className="fp-form-row">
            <input
              aria-label="Institution Slug"
              required
              className="fp-input"
              placeholder="Slug (e.g. my_ibkr)"
              value={instId}
              onChange={(e) => setInstId(e.target.value)}
            />
            <input
              aria-label="Institution Display Name"
              required
              className="fp-input"
              style={{ flex: 1 }}
              placeholder="Display Name"
              value={instName}
              onChange={(e) => setInstName(e.target.value)}
            />
          </div>
          <div className="fp-form-row">
            <select
              aria-label="Connector Type"
              className="fp-select"
              value={instConnector}
              onChange={(e) => {
                setInstConnector(e.target.value);
                setInstExtraConfig('');
                setInstEnableAppId('');
                setInstEnableSessionId('');
              }}
            >
              <option value="ibkr_flex">IBKR Flex Web Service (Read-Only)</option>
              <option value="ibkr_mcp">IBKR Official MCP (Read-Only Client)</option>
              <option value="schwab_api">Schwab Dev API (GET-Only)</option>
              <option value="schwab_mcp">Schwab Official MCP (Read-Only Client)</option>
              <option value="robinhood_mcp">Robinhood Official MCP (Read-Only Client)</option>
              <option value="enable_banking">Enable Banking (EU PSD2/XS2A AIS)</option>
              <option value="simplefin">SimpleFIN Bridge (US Banks & Cards)</option>
              <option value="teller">Teller.io (US Banks mTLS)</option>
              <option value="browser_fallback">Browser Statement Download Portal</option>
            </select>
            <select
              aria-label="Country / VPN Group"
              className="fp-select"
              value={instCountry}
              onChange={(e) => {
                const next = e.target.value;
                setInstCountry(next);
                setInstVpn(next !== 'GLOBAL');
              }}
            >
              <option value="US">Country: US</option>
              <option value="ES">Country: ES</option>
              <option value="EU">Country: EU</option>
              <option value="GLOBAL">Country: GLOBAL</option>
            </select>
          </div>
          {(instConnector === 'ibkr_flex' || instConnector.endsWith('_mcp')) && (
            <div className="fp-form-row">
              <input
                aria-label={instConnector === 'ibkr_flex' ? 'IBKR Flex Query ID' : 'Optional Custom MCP Endpoint URL'}
                className="fp-input"
                style={{ flex: 1 }}
                placeholder={
                  instConnector === 'ibkr_flex'
                    ? 'IBKR Flex Query ID (e.g. 123456)'
                    : 'Optional Remote MCP URL (required for schwab_mcp pilot)'
                }
                value={instExtraConfig}
                onChange={(e) => setInstExtraConfig(e.target.value)}
              />
            </div>
          )}
          {instConnector === 'enable_banking' && (
            <div className="fp-form-row">
              <input
                aria-label="Enable Banking Application ID"
                className="fp-input"
                style={{ flex: 1 }}
                placeholder="Optional Enable Banking Application ID (UUID)"
                value={instEnableAppId}
                onChange={(e) => setInstEnableAppId(e.target.value)}
              />
              <input
                aria-label="Enable Banking Session ID"
                className="fp-input"
                style={{ flex: 1 }}
                placeholder="Optional Enable Banking Session ID"
                value={instEnableSessionId}
                onChange={(e) => setInstEnableSessionId(e.target.value)}
              />
            </div>
          )}
          <div className="fp-form-row">
            <input
              aria-label="Optional Portal URL"
              className="fp-input"
              style={{ flex: 1 }}
              placeholder="Optional Portal URL (https://...)"
              value={instPortal}
              onChange={(e) => setInstPortal(e.target.value)}
            />
            <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
              <input
                type="checkbox"
                checked={instVpn}
                disabled={instCountry === 'GLOBAL'}
                onChange={(e) => setInstVpn(e.target.checked)}
              />
              Require VPN match
            </label>
            <button type="submit" className="fp-btn fp-btn--primary">
              <Plus size={13} aria-hidden="true" /> Save
            </button>
          </div>
        </form>

        <form className="fp-card" onSubmit={handleStoreCredential}>
          <h3 className="fp-card-title">Store API Token in OS Keyring (Bypasses LLM)</h3>
          <p className="fp-kpi-sub" style={{ margin: 0 }}>
            Tokens and PEM keys entered or selected here go straight from this UI to your local OS Keyring via an app-only tool. The AI model never sees them. Use a <code>*_pem</code> field (e.g. <code>private_key_pem</code>) to paste PEM text or select a <code>.pem</code> file.
          </p>
          <div className="fp-form-row">
            <input
              aria-label="Credential Institution Slug"
              required
              disabled={savingCredential}
              className="fp-input"
              placeholder="Institution slug (e.g. openbank_es)"
              value={credInst}
              onChange={(e) => setCredInst(e.target.value)}
            />
            <input
              aria-label="Credential Field Name"
              list="fp-cred-field-suggestions"
              required
              disabled={savingCredential}
              className="fp-input"
              placeholder="Field (token / private_key_pem / cert_pem / key_pem / access_url / setup_token)"
              value={credField}
              onChange={(e) => handleCredFieldChange(e.target.value)}
            />
            <datalist id="fp-cred-field-suggestions">
              {CREDENTIAL_FIELD_SUGGESTIONS.map((fieldOpt) => (
                <option key={fieldOpt} value={fieldOpt} />
              ))}
            </datalist>
          </div>
          {isPemField ? (
            <>
              <div className="fp-form-row">
                <label
                  className={`fp-btn fp-file-btn${readingPemFile || savingCredential ? ' fp-file-btn--disabled' : ''}`}
                >
                  <input
                    ref={pemFileInputRef}
                    type="file"
                    accept=".pem,.key,.crt,.cer,.txt"
                    className="fp-sr-only"
                    disabled={readingPemFile || savingCredential}
                    onChange={handlePemFileChange}
                  />
                  <Upload size={13} aria-hidden="true" />{' '}
                  {readingPemFile ? 'Reading PEM file...' : 'Select PEM File'}
                </label>
                {pemFileMeta ? (
                  <span className="fp-badge fp-badge--ok">
                    <FileText size={12} aria-hidden="true" /> {pemFileMeta.name} ({formatByteSize(pemFileMeta.bytes)})
                  </span>
                ) : (
                  <span className="fp-kpi-sub">
                    Choose a local <code>.pem</code>/<code>.key</code>/<code>.crt</code> file or paste PEM contents below.
                  </span>
                )}
                {(credValue || pemFileMeta) && (
                  <button
                    type="button"
                    className="fp-btn"
                    disabled={savingCredential}
                    onClick={handleClearPem}
                  >
                    <X size={12} aria-hidden="true" /> Clear
                  </button>
                )}
              </div>
              <div className="fp-form-row">
                <textarea
                  aria-label="Secret Value"
                  required
                  disabled={savingCredential}
                  rows={4}
                  autoComplete="off"
                  spellCheck={false}
                  className="fp-input"
                  style={{ flex: 1, fontFamily: 'monospace' }}
                  placeholder="Paste multi-line PEM block here, or click Select PEM File above (newlines preserved)"
                  value={credValue}
                  onChange={handlePemTextChange}
                />
                <button
                  type="submit"
                  className="fp-btn fp-btn--primary"
                  disabled={readingPemFile || savingCredential}
                >
                  <KeyRound size={13} aria-hidden="true" /> {savingCredential ? 'Saving...' : 'Save to Keyring'}
                </button>
              </div>
            </>
          ) : (
            <div className="fp-form-row">
              <input
                type="password"
                aria-label="Secret Value"
                required
                disabled={savingCredential}
                className="fp-input"
                style={{ flex: 1 }}
                placeholder="Secret token / URL"
                value={credValue}
                onChange={(e) => {
                  setCredValue(e.target.value);
                  if (credFeedback) setCredFeedback(null);
                }}
              />
              <button type="submit" className="fp-btn fp-btn--primary" disabled={savingCredential}>
                <KeyRound size={13} aria-hidden="true" /> {savingCredential ? 'Saving...' : 'Save to Keyring'}
              </button>
            </div>
          )}
          {credFeedback && (
            <div
              role={credFeedback.kind === 'error' ? 'alert' : 'status'}
              aria-live={credFeedback.kind === 'error' ? 'assertive' : 'polite'}
              className={`fp-alert ${
                credFeedback.kind === 'error'
                  ? 'fp-alert--danger'
                  : credFeedback.kind === 'warn'
                    ? 'fp-alert--warn'
                    : ''
              }`}
            >
              {credFeedback.text}
            </div>
          )}
        </form>
      </div>

      {connections.recent_documents.length > 0 && (
        <div className="fp-card">
          <h3 className="fp-card-title">Recent Ingested Documents & Provenance</h3>
          <div className="fp-table-wrap">
            <table className="fp-table">
              <thead>
                <tr>
                  <th>File</th>
                  <th>Source</th>
                  <th>Parser</th>
                  <th>Status</th>
                  <th>Ingested</th>
                  <th>Link</th>
                </tr>
              </thead>
              <tbody>
                {connections.recent_documents.map((doc) => (
                  <tr key={doc.id}>
                    <td>{doc.filename}</td>
                    <td>{doc.source_type}</td>
                    <td><code>{doc.parser_used || 'pending'}</code></td>
                    <td>
                      <span className={`fp-badge ${doc.status === 'parsed' ? 'fp-badge--ok' : 'fp-badge--warn'}`}>
                        {doc.status}
                      </span>
                    </td>
                    <td className="fp-muted">{doc.ingested_at.slice(0, 16)}</td>
                    <td>
                      {doc.source_url && bridge.canOpenLinks ? (
                        <button type="button" className="fp-btn" onClick={() => handleOpenExternal(doc.source_url!)}>
                          <ExternalLink size={12} aria-hidden="true" /> Open
                        </button>
                      ) : (
                        '—'
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </>
  );
};
