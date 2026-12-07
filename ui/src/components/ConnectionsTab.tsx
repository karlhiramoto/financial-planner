import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  CheckCircle2,
  Copy,
  ExternalLink,
  Eye,
  EyeOff,
  FileText,
  FolderPlus,
  Globe,
  Info,
  KeyRound,
  Link2,
  Pencil,
  Plus,
  RefreshCw,
  RotateCcw,
  Shield,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import {
  ConnectionsPayload,
  CredentialChecklistItem,
  HostBridge,
  InstitutionItem,
  isSafeHttpUrl,
} from '../types';
import { BackupRestoreCard } from './BackupRestoreCard';
import {
  CONNECTOR_TYPE_OPTIONS,
  GuideSegment,
  KeyringShortcut,
  RESERVED_SHARED_SLUGS,
  buildBrowserSyncPrompt,
  buildDriveSyncPrompt,
  getInstitutionLinkingGuide,
  normalizeInstitutionSlugPreview,
  resolveKeyringShortcutSlug,
} from './institutionGuides';
import {
  CONSENT_WARN_DAYS,
  DEFAULT_INSTITUTION_SORT,
  INSTITUTION_SORT_COLUMNS,
  InstitutionSortState,
  daysUntilConsentExpiry,
  formatInstitutionFreshnessLabel,
  getNextInstitutionSort,
  normalizeInstitutionStatus,
  sortInstitutions,
} from './institutionTableSort';

const MAX_SECRET_UTF8_BYTES = 256 * 1024;
const DISALLOWED_CONTROL_RE = /[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F-\u009F]/;
const PEM_BEGIN_LINE_RE = /^-----BEGIN ([A-Z0-9][A-Z0-9 .-]*)-----$/;
const PEM_END_LINE_RE = /^-----END ([A-Z0-9][A-Z0-9 .-]*)-----$/;
const PEM_PROC_TYPE_ENCRYPTED_RE = /^Proc-Type:\s*4,\s*ENCRYPTED\b/i;
const CUSTOM_FIELD_OPTION = '__custom__';
const NON_ASPSP_COUNTRY_GROUPS = new Set(['EU', 'US', 'GLOBAL']);
const NON_SYNCABLE_CONNECTOR_TYPES = new Set(['manual', 'sheets_bootstrap', 'teller']);

export type RowSyncMode = 'automated' | 'browser' | 'gdrive' | 'none';

export function getRowSyncMode(connectorType: string): RowSyncMode {
  const normalized = connectorType.trim().toLowerCase();
  if (normalized === 'browser_fallback') return 'browser';
  if (normalized === 'gdrive_folder') return 'gdrive';
  if (NON_SYNCABLE_CONNECTOR_TYPES.has(normalized)) return 'none';
  return 'automated';
}

const CREDENTIAL_FIELD_OPTIONS: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'token', label: 'token (API / Flex Token)' },
  { value: 'private_key_pem', label: 'private_key_pem (Enable Banking RSA PEM)' },
  { value: 'app_id', label: 'app_id (Enable Banking App ID)' },
  { value: 'redirect_url', label: 'redirect_url (Enable Banking Redirect URL)' },
  { value: 'session_id', label: 'session_id (Enable Banking Session ID)' },
  { value: 'client_id', label: 'client_id (Plaid / OAuth Client ID)' },
  { value: 'secret', label: 'secret (Plaid API Secret)' },
  { value: 'sandbox_secret', label: 'sandbox_secret (Plaid Sandbox Secret)' },
  { value: 'access_token', label: 'access_token (Plaid / Legacy Teller Access Token)' },
  { value: 'access_url', label: 'access_url (SimpleFIN Access URL)' },
  { value: 'setup_token', label: 'setup_token (SimpleFIN Setup Token)' },
  { value: 'client_secret', label: 'client_secret (Schwab Client Secret)' },
  { value: 'oauth_token_json', label: 'oauth_token_json (OAuth Token JSON)' },
  { value: 'token_json', label: 'token_json (Drive OAuth JSON)' },
  { value: 'cert_pem', label: 'cert_pem (Legacy Teller — Discontinued)' },
  { value: 'key_pem', label: 'key_pem (Legacy Teller — Discontinued)' },
];

function renderGuideSegments(segments: ReadonlyArray<GuideSegment>): React.ReactNode {
  return segments.map((seg, idx) => {
    if (typeof seg === 'string') return <React.Fragment key={idx}>{seg}</React.Fragment>;
    if ('code' in seg) return <code key={idx}>{seg.code}</code>;
    return <strong key={idx}>{seg.strong}</strong>;
  });
}

function isPemCredentialField(field: string): boolean {
  return field.trim().toLowerCase().endsWith('_pem');
}

function normalizePemText(raw: string): string {
  return raw.replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n');
}

function formatByteSize(bytes: number): string {
  return bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KB`;
}

/** O(n) linear PEM block inspector (zero regex backtracking) with encrypted-key detection. */
function inspectPemBlocks(text: string): { hasValidBlock: boolean; isEncrypted: boolean } {
  const lines = text.split('\n');
  let openLabel: string | null = null;
  let bodyLines = 0;
  let hasValidBlock = false;
  let isEncrypted = false;

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) continue;
    if (PEM_PROC_TYPE_ENCRYPTED_RE.test(line)) {
      isEncrypted = true;
    }
    const beginMatch = PEM_BEGIN_LINE_RE.exec(line);
    if (beginMatch) {
      openLabel = beginMatch[1];
      bodyLines = 0;
      if (openLabel.includes('ENCRYPTED')) {
        isEncrypted = true;
      }
      continue;
    }
    if (openLabel !== null) {
      const endMatch = PEM_END_LINE_RE.exec(line);
      if (endMatch) {
        if (endMatch[1] === openLabel && bodyLines > 0) {
          hasValidBlock = true;
        }
        openLabel = null;
        bodyLines = 0;
      } else {
        bodyLines += 1;
      }
    }
  }
  return { hasValidBlock, isEncrypted };
}

/** Heuristic for BOM-less UTF-16 ASCII text (alternating 0x00 and printable ASCII bytes). */
function looksLikeBomlessUtf16(bytes: Uint8Array): boolean {
  if (bytes.length < 8) return false;
  const sampleLen = Math.min(bytes.length, 512) & ~1;
  const pairs = sampleLen / 2;
  if (pairs < 4) return false;
  let evenNull = 0;
  let oddNull = 0;
  let evenAscii = 0;
  let oddAscii = 0;
  for (let i = 0; i < sampleLen; i += 2) {
    const b0 = bytes[i];
    const b1 = bytes[i + 1];
    if (b0 === 0) evenNull += 1;
    if (b1 === 0) oddNull += 1;
    if ((b0 >= 0x20 && b0 <= 0x7e) || b0 === 0x09 || b0 === 0x0a || b0 === 0x0d) evenAscii += 1;
    if ((b1 >= 0x20 && b1 <= 0x7e) || b1 === 0x09 || b1 === 0x0a || b1 === 0x0d) oddAscii += 1;
  }
  const leLike = oddNull / pairs >= 0.7 && evenAscii / pairs >= 0.7;
  const beLike = evenNull / pairs >= 0.7 && oddAscii / pairs >= 0.7;
  return leLike || beLike;
}

function readFileBytes(
  file: File,
  onReaderCreated?: (reader: FileReader | null) => void,
): Promise<Uint8Array> {
  if (typeof file.arrayBuffer === 'function') {
    onReaderCreated?.(null);
    return file.arrayBuffer().then((buf) => new Uint8Array(buf));
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    onReaderCreated?.(reader);
    reader.onload = () => {
      onReaderCreated?.(null);
      if (reader.result instanceof ArrayBuffer) {
        resolve(new Uint8Array(reader.result));
      } else {
        reject(new Error('Could not read file bytes.'));
      }
    };
    reader.onerror = () => {
      onReaderCreated?.(null);
      reject(reader.error ?? new Error('Could not read file.'));
    };
    reader.onabort = () => {
      onReaderCreated?.(null);
      reject(new DOMException('File read aborted.', 'AbortError'));
    };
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
  canSync: boolean;
  syncPending: boolean;
  syncingCountry: string | null;
  syncingInstitutionId?: string | null;
  browserSyncPendingId?: string | null;
  onStartBrowserSync?: (
    institutionId: string,
  ) => Promise<{ ok: boolean; name?: string; error?: string; ignored?: boolean }>;
  onSyncCountry: (
    country: string,
    force: boolean,
    triggerEl?: HTMLButtonElement | null,
  ) => Promise<void>;
  onSyncInstitution?: (
    institutionId: string,
    force: boolean,
    triggerEl?: HTMLButtonElement | null,
  ) => Promise<void>;
  onRefresh: () => Promise<void>;
  onBackupImported?: (mode: 'full' | 'connections_only' | 'credentials_only') => Promise<void>;
  onLoadDemo: () => Promise<void>;
  onSwitchToLive: () => Promise<void>;
}

export const ConnectionsTab: React.FC<Props> = ({
  connections,
  bridge,
  canSync,
  syncPending,
  syncingCountry,
  syncingInstitutionId = null,
  browserSyncPendingId = null,
  onStartBrowserSync,
  onSyncCountry,
  onSyncInstitution,
  onRefresh,
  onBackupImported,
  onLoadDemo,
  onSwitchToLive,
}) => {
  const [feedback, setFeedback] = useState<{ kind: 'status' | 'warn' | 'error'; text: string } | null>(null);
  const feedbackRef = useRef<HTMLDivElement | null>(null);
  const [forceSync, setForceSync] = useState(false);
  const [busyAction, setBusyAction] = useState(false);
  const [instSort, setInstSort] = useState<InstitutionSortState>(DEFAULT_INSTITUTION_SORT);

  // Add Google Drive Folder form state
  const [folderInput, setFolderInput] = useState('');
  const [folderLabel, setFolderLabel] = useState('');
  const [parserHint, setParserHint] = useState('auto');

  // Add / Edit Institution form state
  const [editingInstId, setEditingInstId] = useState<string | null>(null);
  const editingInstIdRef = useRef<string | null>(null);
  const [savingInst, setSavingInst] = useState(false);
  const savingInstRef = useRef(false);
  const instFormSeqRef = useRef(0);
  const [editingInitialCfg, setEditingInitialCfg] = useState<{
    application_id: string;
    aspsp_name: string;
    aspsp_country: string;
    redirect_url: string;
    query_id: string;
    mcp_url: string;
    environment: string;
  }>({
    application_id: '',
    aspsp_name: '',
    aspsp_country: '',
    redirect_url: '',
    query_id: '',
    mcp_url: '',
    environment: 'production',
  });
  const [instId, setInstId] = useState('');
  const [instName, setInstName] = useState('');
  const [instConnector, setInstConnector] = useState('ibkr_flex');
  const [instCountry, setInstCountry] = useState('US');
  const [instVpn, setInstVpn] = useState(true);
  const [instPortal, setInstPortal] = useState('');
  const [instExtraConfig, setInstExtraConfig] = useState('');
  const [instEnableAppId, setInstEnableAppId] = useState('');
  const [instEnableSessionId, setInstEnableSessionId] = useState('');
  const [instEnableAspspName, setInstEnableAspspName] = useState('');
  const [instEnableAspspCountry, setInstEnableAspspCountry] = useState('');
  const [instEnableRedirectUrl, setInstEnableRedirectUrl] = useState('');
  const [instPlaidEnv, setInstPlaidEnv] = useState<'production' | 'sandbox'>('production');
  const [guideLinkError, setGuideLinkError] = useState<string | null>(null);
  const guideLinkSeqRef = useRef(0);
  const instNameInputRef = useRef<HTMLInputElement | null>(null);

  // Inline Delete Institution confirmation state (never uses window.confirm)
  const [confirmDeleteInst, setConfirmDeleteInst] = useState<InstitutionItem | null>(null);
  const [deleteCredsToo, setDeleteCredsToo] = useState(false);
  const [deletingInst, setDeletingInst] = useState(false);
  const deletingInstRef = useRef(false);
  const deletePanelHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const deleteTriggerRef = useRef<HTMLButtonElement | null>(null);

  // Inline Enable Banking AIS SCA Authorization panel state
  const [authTargetInst, setAuthTargetInst] = useState<InstitutionItem | null>(null);
  const authTargetIdRef = useRef<string | null>(null);
  const authLoadSeqRef = useRef(0);
  const authStartSeqRef = useRef(0);
  const authCompleteSeqRef = useRef(0);
  const [authAspspName, setAuthAspspName] = useState('');
  const [authAspspCountry, setAuthAspspCountry] = useState('ES');
  const [authRedirectUrl, setAuthRedirectUrl] = useState('');
  const [authValidDays, setAuthValidDays] = useState('180');
  const [authAvailableAspsps, setAuthAvailableAspsps] = useState<
    Array<{ name: string; country: string; maximum_consent_validity_days: number | null }>
  >([]);
  const [loadingAspsps, setLoadingAspsps] = useState(false);
  const loadingAspspsRef = useRef(false);
  const [startingAuth, setStartingAuth] = useState(false);
  const startingAuthRef = useRef(false);
  const [completingAuth, setCompletingAuth] = useState(false);
  const completingAuthRef = useRef(false);
  const [authLinkData, setAuthLinkData] = useState<{
    auth_url: string;
    aspsp_name: string;
    valid_until: string;
    effective_valid_days: number;
    max_consent_days: number | null;
  } | null>(null);
  const [authCallbackInput, setAuthCallbackInput] = useState('');
  const [authFeedback, setAuthFeedback] = useState<{ kind: 'status' | 'warn' | 'error'; text: string } | null>(null);
  const authPanelHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const authTriggerRef = useRef<HTMLButtonElement | null>(null);
  const ebAspspListId = useId();

  // Inline Robinhood Official MCP OAuth 2.1 PKCE + DCR panel state
  const [rhAuthTargetInst, setRhAuthTargetInst] = useState<InstitutionItem | null>(null);
  const rhAuthTargetIdRef = useRef<string | null>(null);
  const rhAuthStartSeqRef = useRef(0);
  const rhAuthCompleteSeqRef = useRef(0);
  const rhOpenLinkSeqRef = useRef(0);
  const [rhRedirectUrl, setRhRedirectUrl] = useState('http://localhost:8766/callback');
  const [rhStartingAuth, setRhStartingAuth] = useState(false);
  const rhStartingAuthRef = useRef(false);
  const [rhCompletingAuth, setRhCompletingAuth] = useState(false);
  const rhCompletingAuthRef = useRef(false);
  const [rhAuthLinkData, setRhAuthLinkData] = useState<{
    auth_url: string;
    redirect_uri: string;
    mcp_url: string;
    registered_new_client: boolean;
    safety_reminder: string;
  } | null>(null);
  const [rhCallbackInput, setRhCallbackInput] = useState('');
  const [rhAuthFeedback, setRhAuthFeedback] = useState<{ kind: 'status' | 'warn' | 'error'; text: string } | null>(null);
  const rhAuthPanelHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const rhAuthTriggerRef = useRef<HTMLButtonElement | null>(null);

  // Inline Plaid Hosted Link panel state
  const [plaidTargetInst, setPlaidTargetInst] = useState<InstitutionItem | null>(null);
  const plaidTargetIdRef = useRef<string | null>(null);
  const plaidStartSeqRef = useRef(0);
  const plaidCompleteSeqRef = useRef(0);
  const plaidOpenLinkSeqRef = useRef(0);
  const [plaidEnv, setPlaidEnv] = useState<'production' | 'sandbox'>('production');
  const [plaidUpdateMode, setPlaidUpdateMode] = useState(false);
  const [plaidStarting, setPlaidStarting] = useState(false);
  const plaidStartingRef = useRef(false);
  const [plaidCompleting, setPlaidCompleting] = useState(false);
  const plaidCompletingRef = useRef(false);
  const [plaidLinkData, setPlaidLinkData] = useState<{
    hosted_link_url: string;
    environment: string;
    update_mode: boolean;
    expiration: string | null;
    optional_products_skipped: boolean;
  } | null>(null);
  const [plaidManualToken, setPlaidManualToken] = useState('');
  const [plaidFeedback, setPlaidFeedback] = useState<{ kind: 'status' | 'warn' | 'error'; text: string } | null>(null);
  const plaidPanelHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const plaidTriggerRef = useRef<HTMLButtonElement | null>(null);

  // Inline /browser & Drive sync command helper state (used in global view when canMessage is false)
  const [syncHelperTarget, setSyncHelperTarget] = useState<{
    inst: InstitutionItem;
    mode: 'browser' | 'gdrive';
  } | null>(null);
  const [syncHelperCopyNotice, setSyncHelperCopyNotice] = useState<string | null>(null);
  const syncHelperHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const syncHelperTriggerRef = useRef<HTMLButtonElement | null>(null);
  const syncHelperTextareaRef = useRef<HTMLTextAreaElement | null>(null);
  const syncHelperCopySeqRef = useRef(0);
  const [driveSyncPending, setDriveSyncPending] = useState(false);
  const driveSyncPendingRef = useRef(false);
  const driveSyncSeqRef = useRef(0);
  const dataModeRef = useRef<'demo' | 'live'>(connections?.data_mode ?? 'live');
  dataModeRef.current = connections?.data_mode ?? 'live';

  // OS Keyring secret form state (goes directly via app-only tool, never via LLM)
  const [credInst, setCredInst] = useState('');
  const [credFieldMode, setCredFieldMode] = useState('token');
  const [customFieldDraft, setCustomFieldDraft] = useState('');
  const [committedCustomField, setCommittedCustomField] = useState('');
  const [credValue, setCredValue] = useState('');
  const [showCredSecret, setShowCredSecret] = useState(false);
  const [previousPemValue, setPreviousPemValue] = useState<string | null>(null);
  const [pemFileMeta, setPemFileMeta] = useState<{ name: string; bytes: number } | null>(null);
  const [readingPemFile, setReadingPemFile] = useState(false);
  const [savingCredential, setSavingCredential] = useState(false);
  const [credFeedback, setCredFeedback] = useState<{ kind: 'status' | 'warn' | 'error'; text: string } | null>(null);
  const pemFileInputRef = useRef<HTMLInputElement | null>(null);
  const credInstInputRef = useRef<HTMLInputElement | null>(null);
  const credValueInputRef = useRef<HTMLInputElement | null>(null);
  const credPemTextareaRef = useRef<HTMLTextAreaElement | null>(null);
  const [credFocusRequest, setCredFocusRequest] = useState<{
    target: 'slug' | 'secret' | 'pem';
    seq: number;
  } | null>(null);
  const activeReaderRef = useRef<FileReader | null>(null);
  const pemReadSeqRef = useRef(0);
  const mountedRef = useRef(true);
  const linkingGuideHeadingId = useId();
  const credValueInputId = useId();
  const credStatusId = useId();
  const credErrorId = useId();

  const resetSyncHelperState = () => {
    syncHelperCopySeqRef.current += 1;
    setSyncHelperTarget(null);
    setSyncHelperCopyNotice(null);
    syncHelperTriggerRef.current = null;
  };

  useEffect(() => {
    setShowCredSecret(false);
    guideLinkSeqRef.current += 1;
    setGuideLinkError(null);
    // Reset mode-scoped OAuth panels when switching Live <-> Demo mode
    authTargetIdRef.current = null;
    authLoadSeqRef.current += 1;
    authStartSeqRef.current += 1;
    authCompleteSeqRef.current += 1;
    loadingAspspsRef.current = false;
    startingAuthRef.current = false;
    completingAuthRef.current = false;
    setLoadingAspsps(false);
    setStartingAuth(false);
    setCompletingAuth(false);
    setAuthTargetInst(null);
    setAuthLinkData(null);
    setAuthFeedback(null);
    setAuthAvailableAspsps([]);
    rhAuthTargetIdRef.current = null;
    rhAuthStartSeqRef.current += 1;
    rhAuthCompleteSeqRef.current += 1;
    rhOpenLinkSeqRef.current += 1;
    rhStartingAuthRef.current = false;
    rhCompletingAuthRef.current = false;
    setRhStartingAuth(false);
    setRhCompletingAuth(false);
    setRhAuthTargetInst(null);
    setRhAuthLinkData(null);
    setRhCallbackInput('');
    setRhAuthFeedback(null);
    rhAuthTriggerRef.current = null;
    plaidTargetIdRef.current = null;
    plaidStartSeqRef.current += 1;
    plaidCompleteSeqRef.current += 1;
    plaidOpenLinkSeqRef.current += 1;
    plaidStartingRef.current = false;
    plaidCompletingRef.current = false;
    setPlaidStarting(false);
    setPlaidCompleting(false);
    setPlaidTargetInst(null);
    setPlaidLinkData(null);
    setPlaidManualToken('');
    setPlaidFeedback(null);
    plaidTriggerRef.current = null;
    resetSyncHelperState();
    driveSyncSeqRef.current += 1;
    driveSyncPendingRef.current = false;
    setDriveSyncPending(false);
  }, [connections?.data_mode]);

  const activeSyncHelperInst = useMemo(() => {
    if (!syncHelperTarget || !connections) return null;
    const live = connections.institutions.find((i) => i.id === syncHelperTarget.inst.id);
    if (!live || !live.enabled) return null;
    if (getRowSyncMode(live.connector_type) !== syncHelperTarget.mode) return null;
    return live;
  }, [connections, syncHelperTarget]);

  useEffect(() => {
    if (syncHelperTarget && !activeSyncHelperInst) {
      resetSyncHelperState();
    }
  }, [syncHelperTarget, activeSyncHelperInst]);

  const activePlaidTargetInst = useMemo(() => {
    if (!plaidTargetInst || !connections) return null;
    return connections.institutions.find((i) => i.id === plaidTargetInst.id) ?? null;
  }, [connections, plaidTargetInst]);

  useEffect(() => {
    if (!plaidTargetInst || !connections) return;
    const live = connections.institutions.find((i) => i.id === plaidTargetInst.id);
    if (!live) {
      plaidTargetIdRef.current = null;
      plaidStartSeqRef.current += 1;
      plaidCompleteSeqRef.current += 1;
      plaidOpenLinkSeqRef.current += 1;
      plaidStartingRef.current = false;
      plaidCompletingRef.current = false;
      setPlaidStarting(false);
      setPlaidCompleting(false);
      setPlaidTargetInst(null);
      setPlaidLinkData(null);
      setPlaidManualToken('');
      setPlaidFeedback(null);
      plaidTriggerRef.current = null;
      return;
    }
    if (!live.has_credentials) {
      if (plaidUpdateMode) {
        setPlaidUpdateMode(false);
        if (plaidStartingRef.current) {
          plaidStartSeqRef.current += 1;
          plaidStartingRef.current = false;
          setPlaidStarting(false);
        }
      }
      if (plaidLinkData?.update_mode) {
        plaidStartSeqRef.current += 1;
        plaidOpenLinkSeqRef.current += 1;
        plaidStartingRef.current = false;
        setPlaidStarting(false);
        setPlaidLinkData(null);
        setPlaidFeedback(null);
      }
    }
  }, [connections, plaidTargetInst, plaidUpdateMode, plaidLinkData?.update_mode]);

  useEffect(() => {
    if (!credFocusRequest) return;
    if (credFocusRequest.target === 'slug') {
      credInstInputRef.current?.focus();
    } else if (credFocusRequest.target === 'pem') {
      credPemTextareaRef.current?.focus();
    } else {
      credValueInputRef.current?.focus();
    }
  }, [credFocusRequest]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      pemReadSeqRef.current += 1;
      activeReaderRef.current?.abort();
      activeReaderRef.current = null;
    };
  }, []);

  const { sortedInstitutions, sortReferenceNowMs } = useMemo(() => {
    const nowMs = Date.now();
    return {
      sortedInstitutions: sortInstitutions(connections?.institutions ?? [], instSort, nowMs),
      sortReferenceNowMs: nowMs,
    };
  }, [connections?.institutions, instSort]);

  if (!connections) {
    return (
      <div className="fp-card">
        <p className="fp-muted">Loading connections & sync status...</p>
      </div>
    );
  }

  const errMsg = (err: unknown) => (err instanceof Error ? err.message : String(err));

  const runCountrySync = async (country: string, triggerEl: HTMLButtonElement | null) => {
    setFeedback(null);
    await onSyncCountry(country, forceSync, triggerEl);
  };

  const runInstitutionSync = async (institutionId: string, triggerEl: HTMLButtonElement | null) => {
    if (!onSyncInstitution) return;
    setFeedback(null);
    await onSyncInstitution(institutionId, forceSync, triggerEl);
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

  const resetInstitutionForm = () => {
    instFormSeqRef.current += 1;
    editingInstIdRef.current = null;
    setEditingInstId(null);
    setEditingInitialCfg({
      application_id: '',
      aspsp_name: '',
      aspsp_country: '',
      redirect_url: '',
      query_id: '',
      mcp_url: '',
      environment: 'production',
    });
    setInstId('');
    setInstName('');
    setInstConnector('ibkr_flex');
    setInstCountry('US');
    setInstVpn(true);
    setInstPortal('');
    setInstExtraConfig('');
    setInstEnableAppId('');
    setInstEnableSessionId('');
    setInstEnableAspspName('');
    setInstEnableAspspCountry('');
    setInstEnableRedirectUrl('');
    setInstPlaidEnv('production');
    guideLinkSeqRef.current += 1;
    setGuideLinkError(null);
  };

  const startEditInstitution = (inst: InstitutionItem) => {
    const cfg = inst.config || {};
    const initAppId = String(cfg.application_id || cfg.app_id || '').trim();
    const initAspspName = String(cfg.aspsp_name || '').trim();
    const initAspspCountry = String(cfg.aspsp_country || '').trim().toUpperCase();
    const initRedirectUrl = String(cfg.redirect_url || '').trim();
    const initQueryId = String(cfg.query_id || '').trim();
    const initMcpUrl = String(cfg.mcp_url || '').trim();
    const initEnv = String(cfg.environment || '').trim().toLowerCase() === 'sandbox' ? 'sandbox' : 'production';

    instFormSeqRef.current += 1;
    editingInstIdRef.current = inst.id;
    setEditingInstId(inst.id);
    setEditingInitialCfg({
      application_id: initAppId,
      aspsp_name: initAspspName,
      aspsp_country: initAspspCountry,
      redirect_url: initRedirectUrl,
      query_id: initQueryId,
      mcp_url: initMcpUrl,
      environment: initEnv,
    });
    setInstId(inst.id);
    setInstName(inst.name);
    setInstConnector(inst.connector_type);
    setInstCountry(inst.country_group);
    setInstVpn(inst.country_group === 'GLOBAL' ? false : inst.require_vpn_match);
    setInstPortal(inst.portal_url || '');
    setInstEnableSessionId('');
    setInstPlaidEnv(initEnv);
    if (inst.connector_type === 'enable_banking') {
      setInstExtraConfig('');
      setInstEnableAppId(initAppId);
      setInstEnableAspspName(initAspspName);
      setInstEnableAspspCountry(initAspspCountry);
      setInstEnableRedirectUrl(initRedirectUrl);
    } else {
      setInstEnableAppId('');
      setInstEnableAspspName('');
      setInstEnableAspspCountry('');
      setInstEnableRedirectUrl('');
      if (inst.connector_type === 'ibkr_flex') {
        setInstExtraConfig(initQueryId);
      } else if (inst.connector_type.endsWith('_mcp')) {
        setInstExtraConfig(initMcpUrl);
      } else {
        setInstExtraConfig('');
      }
    }
    setConfirmDeleteInst(null);
    authTargetIdRef.current = null;
    authLoadSeqRef.current += 1;
    authStartSeqRef.current += 1;
    authCompleteSeqRef.current += 1;
    loadingAspspsRef.current = false;
    startingAuthRef.current = false;
    completingAuthRef.current = false;
    setLoadingAspsps(false);
    setStartingAuth(false);
    setCompletingAuth(false);
    setAuthTargetInst(null);
    setAuthLinkData(null);
    setAuthFeedback(null);
    setAuthAvailableAspsps([]);
    resetRobinhoodAuthState();
    resetPlaidLinkState();
    resetSyncHelperState();
    setFeedback(null);
    guideLinkSeqRef.current += 1;
    setGuideLinkError(null);
    queueMicrotask(() => instNameInputRef.current?.focus());
  };

  const handleAddInstitution = async (e: React.FormEvent) => {
    e.preventDefault();
    if (savingInstRef.current || !instId.trim() || !instName.trim()) return;
    const isEditing = editingInstIdRef.current !== null;
    const formSeq = instFormSeqRef.current;
    const savedName = instName.trim();
    savingInstRef.current = true;
    setSavingInst(true);
    setFeedback(null);
    try {
      const extraCfg: Record<string, unknown> = {};
      if (isEditing) {
        // On edits, only transmit changed config keys so concurrent server-side updates
        // (e.g. from start_auth) are merged cleanly rather than overwritten with stale copies.
        if (instConnector === 'enable_banking') {
          const nextAppId = instEnableAppId.trim();
          const nextAspspName = instEnableAspspName.trim();
          const nextAspspCountry = instEnableAspspCountry.trim().toUpperCase();
          const nextRedirect = instEnableRedirectUrl.trim();
          if (nextAppId !== editingInitialCfg.application_id) {
            extraCfg.application_id = nextAppId;
            extraCfg.app_id = null;
          }
          if (nextAspspName !== editingInitialCfg.aspsp_name) {
            extraCfg.aspsp_name = nextAspspName;
          }
          if (nextAspspCountry !== editingInitialCfg.aspsp_country) {
            extraCfg.aspsp_country = nextAspspCountry;
          }
          if (nextRedirect !== editingInitialCfg.redirect_url) {
            extraCfg.redirect_url = nextRedirect;
          }
          if (instEnableSessionId.trim()) {
            extraCfg.session_id = instEnableSessionId.trim();
          }
        } else if (instConnector === 'ibkr_flex') {
          const nextQ = instExtraConfig.trim();
          if (nextQ !== editingInitialCfg.query_id) {
            extraCfg.query_id = nextQ;
          }
        } else if (instConnector.endsWith('_mcp')) {
          const nextMcp = instExtraConfig.trim();
          if (nextMcp !== editingInitialCfg.mcp_url) {
            extraCfg.mcp_url = nextMcp;
          }
        } else if (instConnector === 'plaid') {
          if (instPlaidEnv !== editingInitialCfg.environment) {
            extraCfg.environment = instPlaidEnv;
          }
        }
      } else if (instConnector === 'enable_banking') {
        if (instEnableAppId.trim()) extraCfg.application_id = instEnableAppId.trim();
        if (instEnableSessionId.trim()) extraCfg.session_id = instEnableSessionId.trim();
        if (instEnableAspspName.trim()) extraCfg.aspsp_name = instEnableAspspName.trim();
        if (instEnableAspspCountry.trim()) extraCfg.aspsp_country = instEnableAspspCountry.trim().toUpperCase();
        if (instEnableRedirectUrl.trim()) extraCfg.redirect_url = instEnableRedirectUrl.trim();
      } else if (instConnector === 'plaid') {
        extraCfg.environment = instPlaidEnv;
      } else if (instExtraConfig.trim()) {
        if (instConnector === 'ibkr_flex') {
          extraCfg.query_id = instExtraConfig.trim();
        } else if (instConnector.endsWith('_mcp')) {
          extraCfg.mcp_url = instExtraConfig.trim();
        }
      }

      const payload: Record<string, unknown> = {
        mode: isEditing ? 'update' : 'create',
        id: instId.trim(),
        name: savedName,
        connector_type: instConnector,
        country_group: instCountry,
        require_vpn_match: instCountry === 'GLOBAL' ? false : instVpn,
        portal_url: instPortal.trim() || null,
        config: extraCfg,
      };
      await bridge.callServerTool('app_add_institution', { payload });
      if (!mountedRef.current) return;
      // Only reset the form if the user did not switch to editing another institution mid-save
      if (instFormSeqRef.current === formSeq) {
        resetInstitutionForm();
      }
      setFeedback({
        kind: 'status',
        text: isEditing
          ? `Institution '${savedName}' updated in local ledger.`
          : 'Institution saved to local ledger.',
      });
      await onRefresh();
    } catch (err) {
      if (!mountedRef.current) return;
      setFeedback({ kind: 'error', text: `Could not save institution: ${errMsg(err)}` });
    } finally {
      savingInstRef.current = false;
      if (mountedRef.current) setSavingInst(false);
    }
  };

  const resetEnableBankingAuthState = () => {
    authTargetIdRef.current = null;
    authLoadSeqRef.current += 1;
    authStartSeqRef.current += 1;
    authCompleteSeqRef.current += 1;
    loadingAspspsRef.current = false;
    startingAuthRef.current = false;
    completingAuthRef.current = false;
    setLoadingAspsps(false);
    setStartingAuth(false);
    setCompletingAuth(false);
    setAuthTargetInst(null);
    setAuthLinkData(null);
    setAuthCallbackInput('');
    setAuthFeedback(null);
    setAuthAvailableAspsps([]);
    authTriggerRef.current = null;
  };

  const resetRobinhoodAuthState = () => {
    rhAuthTargetIdRef.current = null;
    rhAuthStartSeqRef.current += 1;
    rhAuthCompleteSeqRef.current += 1;
    rhOpenLinkSeqRef.current += 1;
    rhStartingAuthRef.current = false;
    rhCompletingAuthRef.current = false;
    setRhStartingAuth(false);
    setRhCompletingAuth(false);
    setRhAuthTargetInst(null);
    setRhAuthLinkData(null);
    setRhCallbackInput('');
    setRhAuthFeedback(null);
    rhAuthTriggerRef.current = null;
  };

  const resetPlaidLinkState = () => {
    plaidTargetIdRef.current = null;
    plaidStartSeqRef.current += 1;
    plaidCompleteSeqRef.current += 1;
    plaidOpenLinkSeqRef.current += 1;
    plaidStartingRef.current = false;
    plaidCompletingRef.current = false;
    setPlaidStarting(false);
    setPlaidCompleting(false);
    setPlaidTargetInst(null);
    setPlaidLinkData(null);
    setPlaidManualToken('');
    setPlaidFeedback(null);
    plaidTriggerRef.current = null;
  };

  const openDeleteConfirm = (inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
    deleteTriggerRef.current = triggerEl;
    setConfirmDeleteInst(inst);
    setDeleteCredsToo(false);
    authTargetIdRef.current = null;
    authLoadSeqRef.current += 1;
    authStartSeqRef.current += 1;
    authCompleteSeqRef.current += 1;
    setAuthTargetInst(null);
    resetRobinhoodAuthState();
    resetPlaidLinkState();
    resetSyncHelperState();
    queueMicrotask(() => deletePanelHeadingRef.current?.focus());
  };

  const closeDeleteConfirm = () => {
    setConfirmDeleteInst(null);
    setDeleteCredsToo(false);
    queueMicrotask(() => {
      deleteTriggerRef.current?.focus();
      deleteTriggerRef.current = null;
    });
  };

  const handleConfirmDeleteInstitution = async () => {
    if (!confirmDeleteInst || deletingInstRef.current) return;
    const target = confirmDeleteInst;
    deletingInstRef.current = true;
    setDeletingInst(true);
    setFeedback(null);
    try {
      const res = await bridge.callServerTool('app_delete_institution', {
        institution_id: target.id,
        delete_credentials: deleteCredsToo,
      });
      if (!mountedRef.current) return;
      if (editingInstIdRef.current === target.id) resetInstitutionForm();
      if (authTargetIdRef.current === target.id) {
        authTargetIdRef.current = null;
        authLoadSeqRef.current += 1;
        authStartSeqRef.current += 1;
        authCompleteSeqRef.current += 1;
        setAuthTargetInst(null);
        setAuthLinkData(null);
        setAuthFeedback(null);
        setAuthAvailableAspsps([]);
      }
      if (rhAuthTargetIdRef.current === target.id) {
        resetRobinhoodAuthState();
      }
      if (plaidTargetIdRef.current === target.id) {
        resetPlaidLinkState();
      }
      setConfirmDeleteInst(null);
      setDeleteCredsToo(false);
      deleteTriggerRef.current = null;

      if (res.status === 'not_found') {
        setFeedback({
          kind: 'warn',
          text: `Institution '${target.name}' (${target.id}) was already deleted.`,
        });
      } else {
        const removedAccts = Number(res.deleted_accounts || 0);
        const resWarnings = Array.isArray(res.warnings)
          ? res.warnings.map((w) => String(w)).filter(Boolean)
          : [];
        const credsDeleted = Boolean(res.credentials_deleted);
        const sessionCleared = res.session_cleared !== false;
        const baseText =
          `Deleted institution '${target.name}' (${target.id})` +
          (removedAccts > 0 ? ` and ${removedAccts} linked account(s).` : '.');
        if (resWarnings.length > 0) {
          setFeedback({
            kind: 'warn',
            text: `${baseText} Warnings: ${resWarnings.join('; ')}`,
          });
        } else {
          setFeedback({
            kind: 'status',
            text:
              baseText +
              (credsDeleted
                ? ' Standard OS Keyring credentials for this slug were also removed (custom-named fields, if any, must be cleared manually).'
                : sessionCleared
                  ? ' Any stored session_id for this slug was cleared.'
                  : ''),
          });
        }
      }
      queueMicrotask(() => feedbackRef.current?.focus());
      await onRefresh();
    } catch (err) {
      if (!mountedRef.current) return;
      setFeedback({ kind: 'error', text: `Could not delete institution: ${errMsg(err)}` });
    } finally {
      deletingInstRef.current = false;
      if (mountedRef.current) setDeletingInst(false);
    }
  };

  const openEnableBankingAuth = (inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
    const cfg = inst.config || {};
    const cg = inst.country_group.trim().toUpperCase();
    const defaultCc =
      String(cfg.aspsp_country || '').trim().toUpperCase() ||
      (cg.length === 2 && /^[A-Z]{2}$/.test(cg) && !NON_ASPSP_COUNTRY_GROUPS.has(cg) ? cg : 'ES');
    authTriggerRef.current = triggerEl;
    authTargetIdRef.current = inst.id;
    // Invalidate any in-flight auth requests belonging to a previous institution
    authLoadSeqRef.current += 1;
    authStartSeqRef.current += 1;
    authCompleteSeqRef.current += 1;
    loadingAspspsRef.current = false;
    startingAuthRef.current = false;
    completingAuthRef.current = false;
    setLoadingAspsps(false);
    setStartingAuth(false);
    setCompletingAuth(false);
    setAuthTargetInst(inst);
    setAuthAspspName(String(cfg.aspsp_name || ''));
    setAuthAspspCountry(defaultCc);
    setAuthRedirectUrl(String(cfg.redirect_url || ''));
    setAuthValidDays('180');
    setAuthAvailableAspsps([]);
    setAuthLinkData(null);
    setAuthCallbackInput('');
    setAuthFeedback(null);
    setConfirmDeleteInst(null);
    resetRobinhoodAuthState();
    resetPlaidLinkState();
    resetSyncHelperState();
    queueMicrotask(() => authPanelHeadingRef.current?.focus());
  };

  const closeEnableBankingAuth = () => {
    authTargetIdRef.current = null;
    authLoadSeqRef.current += 1;
    authStartSeqRef.current += 1;
    authCompleteSeqRef.current += 1;
    loadingAspspsRef.current = false;
    startingAuthRef.current = false;
    completingAuthRef.current = false;
    setLoadingAspsps(false);
    setStartingAuth(false);
    setCompletingAuth(false);
    setAuthTargetInst(null);
    setAuthLinkData(null);
    setAuthFeedback(null);
    setAuthAvailableAspsps([]);
    queueMicrotask(() => {
      authTriggerRef.current?.focus();
      authTriggerRef.current = null;
    });
  };

  const handleLoadAspsps = async () => {
    if (!authTargetInst || loadingAspspsRef.current) return;
    const reqInstId = authTargetInst.id;
    const reqCountry = authAspspCountry.trim().toUpperCase() || 'ES';
    const seq = ++authLoadSeqRef.current;
    loadingAspspsRef.current = true;
    setLoadingAspsps(true);
    setAuthFeedback(null);
    try {
      const res = await bridge.callServerTool('app_enable_banking_list_aspsps', {
        country: reqCountry,
        institution_id: reqInstId,
      });
      if (!mountedRef.current || authTargetIdRef.current !== reqInstId || authLoadSeqRef.current !== seq) return;
      const list = Array.isArray(res.aspsps)
        ? (res.aspsps as Array<{ name: string; country: string; maximum_consent_validity_days: number | null }>)
        : [];
      setAuthAvailableAspsps(list);
      setAuthFeedback({
        kind: 'status',
        text: `Loaded ${list.length} bank(s) for ${String(res.country || reqCountry).toUpperCase()}. Pick or type the bank name below.`,
      });
    } catch (err) {
      if (!mountedRef.current || authTargetIdRef.current !== reqInstId || authLoadSeqRef.current !== seq) return;
      setAuthFeedback({ kind: 'error', text: `Could not load banks: ${errMsg(err)}` });
    } finally {
      if (authLoadSeqRef.current === seq) {
        loadingAspspsRef.current = false;
        if (mountedRef.current) setLoadingAspsps(false);
      }
    }
  };

  const handleStartEnableBankingAuth = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!authTargetInst || startingAuthRef.current) return;
    const daysNum = Number.parseInt(authValidDays, 10);
    if (!Number.isFinite(daysNum) || daysNum < 1 || daysNum > 180) {
      setAuthFeedback({ kind: 'error', text: 'Consent days must be an integer between 1 and 180.' });
      return;
    }
    const reqInstId = authTargetInst.id;
    const reqAspsp = authAspspName.trim();
    const seq = ++authStartSeqRef.current;
    startingAuthRef.current = true;
    setStartingAuth(true);
    setAuthFeedback(null);
    try {
      const res = await bridge.callServerTool('app_enable_banking_start_auth', {
        institution_id: reqInstId,
        aspsp_name: reqAspsp,
        aspsp_country: authAspspCountry.trim().toUpperCase(),
        redirect_url: authRedirectUrl.trim() || null,
        valid_days: daysNum,
      });
      if (!mountedRef.current || authTargetIdRef.current !== reqInstId || authStartSeqRef.current !== seq) return;
      const linkInfo = {
        auth_url: String(res.auth_url || ''),
        aspsp_name: String(res.aspsp_name || reqAspsp),
        valid_until: String(res.valid_until || ''),
        effective_valid_days: Number(res.effective_valid_days || daysNum),
        max_consent_days:
          typeof res.max_consent_days === 'number' ? res.max_consent_days : null,
      };
      setAuthLinkData(linkInfo);
      setAuthAspspName(linkInfo.aspsp_name);
      setAuthFeedback({
        kind: 'status',
        text:
          `Bank login link ready for ${linkInfo.aspsp_name} (${linkInfo.effective_valid_days}d consent until ${linkInfo.valid_until.slice(0, 10)}). ` +
          `Complete SCA in your browser, then paste the final redirect URL below.`,
      });
    } catch (err) {
      if (!mountedRef.current || authTargetIdRef.current !== reqInstId || authStartSeqRef.current !== seq) return;
      setAuthFeedback({ kind: 'error', text: `Could not start bank authorization: ${errMsg(err)}` });
    } finally {
      if (authStartSeqRef.current === seq) {
        startingAuthRef.current = false;
        if (mountedRef.current) setStartingAuth(false);
      }
    }
  };

  const handleCompleteEnableBankingAuth = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!authTargetInst || completingAuthRef.current || !authCallbackInput.trim()) return;
    const reqInstId = authTargetInst.id;
    const reqInstName = authTargetInst.name;
    const seq = ++authCompleteSeqRef.current;
    completingAuthRef.current = true;
    setCompletingAuth(true);
    setAuthFeedback(null);
    try {
      const res = await bridge.callServerTool('app_enable_banking_complete_auth', {
        institution_id: reqInstId,
        callback_url_or_code: authCallbackInput.trim(),
      });
      if (!mountedRef.current || authTargetIdRef.current !== reqInstId || authCompleteSeqRef.current !== seq) return;
      const acctCount = Number(res.accounts_authorized || 0);
      const exp = res.consent_expires_at ? String(res.consent_expires_at).slice(0, 10) : 'up to 180d';
      authTargetIdRef.current = null;
      setAuthCallbackInput('');
      setAuthLinkData(null);
      setAuthAvailableAspsps([]);
      authTriggerRef.current = null;
      setFeedback({
        kind: 'status',
        text: `Authorized '${reqInstName}' (${acctCount} account(s); consent valid until ${exp}). Session saved securely in OS Keyring.`,
      });
      setAuthTargetInst(null);
      queueMicrotask(() => feedbackRef.current?.focus());
      await onRefresh();
    } catch (err) {
      if (!mountedRef.current || authTargetIdRef.current !== reqInstId || authCompleteSeqRef.current !== seq) return;
      setAuthFeedback({ kind: 'error', text: `Could not complete authorization: ${errMsg(err)}` });
    } finally {
      if (authCompleteSeqRef.current === seq) {
        completingAuthRef.current = false;
        if (mountedRef.current) setCompletingAuth(false);
      }
    }
  };

  const openRobinhoodAuth = (inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
    const cfg = inst.config || {};
    const defaultRedirect = String(cfg.redirect_url || '').trim() || 'http://localhost:8766/callback';
    rhAuthTriggerRef.current = triggerEl;
    rhAuthTargetIdRef.current = inst.id;
    rhAuthStartSeqRef.current += 1;
    rhAuthCompleteSeqRef.current += 1;
    rhOpenLinkSeqRef.current += 1;
    rhStartingAuthRef.current = false;
    rhCompletingAuthRef.current = false;
    setRhStartingAuth(false);
    setRhCompletingAuth(false);
    setRhAuthTargetInst(inst);
    setRhRedirectUrl(defaultRedirect);
    setRhAuthLinkData(null);
    setRhCallbackInput('');
    setRhAuthFeedback(null);
    setConfirmDeleteInst(null);
    authTargetIdRef.current = null;
    authLoadSeqRef.current += 1;
    authStartSeqRef.current += 1;
    authCompleteSeqRef.current += 1;
    loadingAspspsRef.current = false;
    startingAuthRef.current = false;
    completingAuthRef.current = false;
    setLoadingAspsps(false);
    setStartingAuth(false);
    setCompletingAuth(false);
    setAuthTargetInst(null);
    resetPlaidLinkState();
    resetSyncHelperState();
    queueMicrotask(() => rhAuthPanelHeadingRef.current?.focus());
  };

  const closeRobinhoodAuth = () => {
    const triggerToRestore = rhAuthTriggerRef.current;
    resetRobinhoodAuthState();
    queueMicrotask(() => {
      triggerToRestore?.focus();
    });
  };

  const handleStartRobinhoodAuth = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!rhAuthTargetInst || rhStartingAuthRef.current) return;
    const reqInstId = rhAuthTargetInst.id;
    const seq = ++rhAuthStartSeqRef.current;
    rhStartingAuthRef.current = true;
    setRhStartingAuth(true);
    setRhAuthFeedback(null);
    try {
      const res = await bridge.callServerTool('app_robinhood_start_auth', {
        institution_id: reqInstId,
        redirect_url: rhRedirectUrl.trim() || null,
      });
      if (!mountedRef.current || rhAuthTargetIdRef.current !== reqInstId || rhAuthStartSeqRef.current !== seq) return;
      const linkInfo = {
        auth_url: String(res.auth_url || ''),
        redirect_uri: String(res.redirect_uri || rhRedirectUrl.trim() || 'http://localhost:8766/callback'),
        mcp_url: String(res.mcp_url || 'https://agent.robinhood.com/mcp/trading'),
        registered_new_client: Boolean(res.registered_new_client),
        safety_reminder: String(res.safety_reminder || ''),
      };
      setRhAuthLinkData(linkInfo);
      setRhRedirectUrl(linkInfo.redirect_uri);
      setRhCallbackInput('');
      setRhAuthFeedback({
        kind: 'status',
        text:
          `Robinhood OAuth PKCE link ready (redirect: ${linkInfo.redirect_uri}). ` +
          `Sign in, approve 2FA in the Robinhood app, then copy the full redirect URL from your browser address bar and paste it in Step 2 below.`,
      });
    } catch (err) {
      if (!mountedRef.current || rhAuthTargetIdRef.current !== reqInstId || rhAuthStartSeqRef.current !== seq) return;
      setRhAuthFeedback({ kind: 'error', text: `Could not start Robinhood authorization: ${errMsg(err)}` });
    } finally {
      if (rhAuthStartSeqRef.current === seq) {
        rhStartingAuthRef.current = false;
        if (mountedRef.current) setRhStartingAuth(false);
      }
    }
  };

  const handleCompleteRobinhoodAuth = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!rhAuthTargetInst || rhCompletingAuthRef.current || !rhCallbackInput.trim()) return;
    const reqInstId = rhAuthTargetInst.id;
    const reqInstName = rhAuthTargetInst.name;
    const reqCountry = (rhAuthTargetInst.country_group || 'US').trim().toUpperCase();
    const seq = ++rhAuthCompleteSeqRef.current;
    rhCompletingAuthRef.current = true;
    setRhCompletingAuth(true);
    setRhAuthFeedback(null);
    try {
      const res = await bridge.callServerTool('app_robinhood_complete_auth', {
        institution_id: reqInstId,
        callback_url: rhCallbackInput.trim(),
      });
      if (!mountedRef.current || rhAuthTargetIdRef.current !== reqInstId || rhAuthCompleteSeqRef.current !== seq) return;
      const hasRefresh = Boolean(res.has_refresh_token);
      resetRobinhoodAuthState();
      setFeedback({
        kind: 'status',
        text:
          `Authorized '${reqInstName}' via Robinhood Official MCP OAuth 2.1 PKCE` +
          (hasRefresh ? ' (auto-refresh enabled).' : '.') +
          ` Tokens saved securely in OS Keyring. Connect your matching VPN (if enabled) and click Sync ${reqCountry}.`,
      });
      queueMicrotask(() => feedbackRef.current?.focus());
      await onRefresh();
    } catch (err) {
      if (!mountedRef.current || rhAuthTargetIdRef.current !== reqInstId || rhAuthCompleteSeqRef.current !== seq) return;
      setRhAuthFeedback({ kind: 'error', text: `Could not complete Robinhood authorization: ${errMsg(err)}` });
    } finally {
      if (rhAuthCompleteSeqRef.current === seq) {
        rhCompletingAuthRef.current = false;
        if (mountedRef.current) setRhCompletingAuth(false);
      }
    }
  };

  const handleOpenRobinhoodLogin = async (url: string) => {
    const reqInstId = rhAuthTargetIdRef.current;
    const seq = ++rhOpenLinkSeqRef.current;
    try {
      await bridge.openLink(url);
    } catch (err) {
      if (!mountedRef.current || rhAuthTargetIdRef.current !== reqInstId || rhOpenLinkSeqRef.current !== seq) return;
      setRhAuthFeedback({ kind: 'error', text: `Could not open Robinhood login link: ${errMsg(err)}` });
    }
  };

  const openPlaidLink = (inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
    const cfg = inst.config || {};
    const defaultEnv: 'production' | 'sandbox' =
      String(cfg.environment || '').trim().toLowerCase() === 'sandbox' ? 'sandbox' : 'production';
    plaidTriggerRef.current = triggerEl;
    plaidTargetIdRef.current = inst.id;
    plaidStartSeqRef.current += 1;
    plaidCompleteSeqRef.current += 1;
    plaidOpenLinkSeqRef.current += 1;
    plaidStartingRef.current = false;
    plaidCompletingRef.current = false;
    setPlaidStarting(false);
    setPlaidCompleting(false);
    setPlaidTargetInst(inst);
    setPlaidEnv(defaultEnv);
    setPlaidUpdateMode(Boolean(inst.has_credentials));
    setPlaidLinkData(null);
    setPlaidManualToken('');
    setPlaidFeedback(null);
    setConfirmDeleteInst(null);
    authTargetIdRef.current = null;
    authLoadSeqRef.current += 1;
    authStartSeqRef.current += 1;
    authCompleteSeqRef.current += 1;
    loadingAspspsRef.current = false;
    startingAuthRef.current = false;
    completingAuthRef.current = false;
    setLoadingAspsps(false);
    setStartingAuth(false);
    setCompletingAuth(false);
    setAuthTargetInst(null);
    resetRobinhoodAuthState();
    resetSyncHelperState();
    queueMicrotask(() => plaidPanelHeadingRef.current?.focus());
  };

  const closePlaidLink = () => {
    const triggerToRestore = plaidTriggerRef.current;
    resetPlaidLinkState();
    queueMicrotask(() => {
      triggerToRestore?.focus();
    });
  };

  const handleStartPlaidLink = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!activePlaidTargetInst || plaidStartingRef.current || plaidCompletingRef.current) return;
    const reqInstId = activePlaidTargetInst.id;
    const reqEnv = plaidEnv;
    const reqUpdate = Boolean(plaidUpdateMode && activePlaidTargetInst.has_credentials);
    const seq = ++plaidStartSeqRef.current;
    plaidOpenLinkSeqRef.current += 1;
    plaidStartingRef.current = true;
    setPlaidStarting(true);
    setPlaidFeedback(null);
    try {
      const res = await bridge.callServerTool('app_plaid_start_link', {
        institution_id: reqInstId,
        environment: reqEnv,
        update_mode: reqUpdate,
      });
      if (!mountedRef.current || plaidTargetIdRef.current !== reqInstId || plaidStartSeqRef.current !== seq) return;
      const hostedUrl = String(res.hosted_link_url || '').trim();
      if (!hostedUrl) {
        setPlaidLinkData(null);
        setPlaidFeedback({
          kind: 'error',
          text: 'Could not start Plaid Link: server returned an incomplete response (missing hosted_link_url).',
        });
        return;
      }
      const linkInfo = {
        hosted_link_url: hostedUrl,
        environment: String(res.environment || reqEnv),
        update_mode: Boolean(res.update_mode),
        expiration: res.expiration ? String(res.expiration) : null,
        optional_products_skipped: Boolean(res.optional_products_skipped),
      };
      setPlaidLinkData(linkInfo);
      setPlaidManualToken('');
      const completeBtnLabel = linkInfo.update_mode ? '2. Complete Repair' : '2. Complete Link';
      setPlaidFeedback({
        kind: 'status',
        text:
          (linkInfo.update_mode
            ? `Plaid Update Mode link ready (${linkInfo.environment}) — repairs existing login without using another Trial Item slot.`
            : `Plaid Hosted Link ready (${linkInfo.environment}).`) +
          (linkInfo.optional_products_skipped
            ? ' Optional investments/liabilities products were not enabled on this Plaid plan; linking with Transactions + Balances.'
            : '') +
          ` Open the link in your browser, finish bank sign-in, then click "${completeBtnLabel}" below.`,
      });
    } catch (err) {
      if (!mountedRef.current || plaidTargetIdRef.current !== reqInstId || plaidStartSeqRef.current !== seq) return;
      setPlaidFeedback({ kind: 'error', text: `Could not start Plaid Link: ${errMsg(err)}` });
    } finally {
      if (plaidStartSeqRef.current === seq) {
        plaidStartingRef.current = false;
        if (mountedRef.current) setPlaidStarting(false);
      }
    }
  };

  const handleCompletePlaidLink = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!activePlaidTargetInst || plaidStartingRef.current || plaidCompletingRef.current) return;
    const isEffectiveUpdateMode = Boolean(
      plaidLinkData ? plaidLinkData.update_mode : plaidUpdateMode && activePlaidTargetInst.has_credentials,
    );
    const manualTok = isEffectiveUpdateMode ? '' : plaidManualToken.trim();
    if (!plaidLinkData && !manualTok) {
      setPlaidFeedback({
        kind: 'error',
        text: isEffectiveUpdateMode
          ? 'Generate a Plaid Repair Link in Step 1 first.'
          : 'Generate a Plaid Hosted Link in Step 1 first (or enter a manual public_token below).',
      });
      return;
    }
    const reqInstId = activePlaidTargetInst.id;
    const reqInstName = activePlaidTargetInst.name;
    const reqCountry = (activePlaidTargetInst.country_group || 'US').trim().toUpperCase();
    const seq = ++plaidCompleteSeqRef.current;
    plaidOpenLinkSeqRef.current += 1;
    plaidCompletingRef.current = true;
    setPlaidCompleting(true);
    setPlaidFeedback(null);
    try {
      const res = await bridge.callServerTool('app_plaid_complete_link', {
        institution_id: reqInstId,
        public_token: manualTok || null,
      });
      if (!mountedRef.current || plaidTargetIdRef.current !== reqInstId || plaidCompleteSeqRef.current !== seq) return;
      const wasUpdate = Boolean(res.update_mode);
      const bankName = res.plaid_institution_name ? String(res.plaid_institution_name) : null;
      const acctsLinked = Number(res.accounts_linked || 0);
      resetPlaidLinkState();
      setFeedback({
        kind: 'status',
        text: wasUpdate
          ? `Repaired Plaid login for '${reqInstName}' in Update Mode (existing access_token preserved; no Trial slot consumed). Click Sync ${reqCountry} to refresh.`
          : `Linked '${reqInstName}'${bankName ? ` (${bankName})` : ''} via Plaid${
              acctsLinked > 0 ? ` (${acctsLinked} account(s))` : ''
            }. Access token stored securely in OS Keyring. Connect your matching VPN (if enabled) and click Sync ${reqCountry}.`,
      });
      queueMicrotask(() => feedbackRef.current?.focus());
      await onRefresh();
    } catch (err) {
      if (!mountedRef.current || plaidTargetIdRef.current !== reqInstId || plaidCompleteSeqRef.current !== seq) return;
      setPlaidFeedback({ kind: 'error', text: `Could not complete Plaid Link: ${errMsg(err)}` });
    } finally {
      if (plaidCompleteSeqRef.current === seq) {
        plaidCompletingRef.current = false;
        if (mountedRef.current) setPlaidCompleting(false);
      }
    }
  };

  const handleOpenPlaidHostedLink = async (url: string) => {
    const reqInstId = plaidTargetIdRef.current;
    const seq = ++plaidOpenLinkSeqRef.current;
    try {
      await bridge.openLink(url);
    } catch (err) {
      if (!mountedRef.current || plaidTargetIdRef.current !== reqInstId || plaidOpenLinkSeqRef.current !== seq) return;
      setPlaidFeedback({ kind: 'error', text: `Could not open Plaid Hosted Link: ${errMsg(err)}` });
    }
  };

  const effectiveCommittedField = credFieldMode === CUSTOM_FIELD_OPTION ? committedCustomField : credFieldMode;
  const isPemField = isPemCredentialField(effectiveCommittedField);

  const cancelInFlightPemRead = () => {
    pemReadSeqRef.current += 1;
    activeReaderRef.current?.abort();
    activeReaderRef.current = null;
    setReadingPemFile(false);
  };

  const applyFieldTransition = (clearValue: boolean) => {
    cancelInFlightPemRead();
    setShowCredSecret(false);
    setPemFileMeta(null);
    setPreviousPemValue(null);
    setCredFeedback(null);
    if (pemFileInputRef.current) {
      pemFileInputRef.current.value = '';
    }
    if (clearValue) {
      setCredValue('');
    }
  };

  const handleCredFieldSelectChange = (nextMode: string) => {
    if (savingCredential || nextMode === credFieldMode) return;
    setCredFieldMode(nextMode);
    // Switching credential fields clears the secret value to prevent cross-field accidents
    // (e.g. revealing a password token in plaintext textarea or saving cert_pem as key_pem).
    applyFieldTransition(true);
  };

  const commitCustomField = () => {
    if (savingCredential || credFieldMode !== CUSTOM_FIELD_OPTION) return;
    const trimmed = customFieldDraft.trim();
    if (trimmed === committedCustomField) return;
    const wasPem = isPemCredentialField(committedCustomField);
    const nextIsPem = isPemCredentialField(trimmed);
    setCommittedCustomField(trimmed);
    setShowCredSecret(false);
    if (wasPem !== nextIsPem || pemFileMeta !== null) {
      applyFieldTransition(true);
    }
  };

  const handlePreFillKeyring = (shortcut: KeyringShortcut) => {
    if (savingCredential) return;
    const targetSlug = resolveKeyringShortcutSlug(shortcut, instId, editingInstId !== null);
    const isKnownOption = CREDENTIAL_FIELD_OPTIONS.some((opt) => opt.value === shortcut.field);
    const prevSlug = credInst.trim();
    const prevIsReservedForInstShortcut =
      shortcut.slugMode === 'institution' &&
      editingInstId === null &&
      !targetSlug &&
      Boolean(prevSlug) &&
      RESERVED_SHARED_SLUGS.has(normalizeInstitutionSlugPreview(prevSlug));
    const prevField =
      credFieldMode === CUSTOM_FIELD_OPTION
        ? customFieldDraft.trim() || committedCustomField.trim()
        : credFieldMode.trim();
    const slugChanged =
      prevIsReservedForInstShortcut || (Boolean(targetSlug) && targetSlug !== prevSlug);
    const modeChanged = credFieldMode === CUSTOM_FIELD_OPTION && isKnownOption;
    const customCommittedMismatch =
      credFieldMode === CUSTOM_FIELD_OPTION && shortcut.field !== committedCustomField.trim();
    const fieldChanged = shortcut.field !== prevField || modeChanged || customCommittedMismatch;

    if (targetSlug) {
      setCredInst(targetSlug);
    } else if (prevIsReservedForInstShortcut) {
      setCredInst('');
    }
    const effectiveSlug = targetSlug || (prevIsReservedForInstShortcut ? '' : prevSlug);

    if (isKnownOption) {
      setCredFieldMode(shortcut.field);
      setCustomFieldDraft('');
      setCommittedCustomField('');
    } else {
      setCredFieldMode(CUSTOM_FIELD_OPTION);
      setCustomFieldDraft(shortcut.field);
      setCommittedCustomField(shortcut.field);
    }

    if (slugChanged || fieldChanged) {
      applyFieldTransition(true);
    }

    const hintText = effectiveSlug
      ? `Pre-filled OS Keyring for '${effectiveSlug}' (${shortcut.field}). Enter or select the secret value and click Save to Keyring.`
      : `Pre-filled field '${shortcut.field}'. Enter your institution slug (matching Add Institution) and secret value, then click Save to Keyring.`;
    if (slugChanged || fieldChanged || (!credValue.trim() && !credFeedback)) {
      setCredFeedback({ kind: 'status', text: hintText });
    }

    const focusTarget: 'slug' | 'secret' | 'pem' = !effectiveSlug
      ? 'slug'
      : isPemCredentialField(shortcut.field)
        ? 'pem'
        : 'secret';
    setCredFocusRequest((prev) => ({ target: focusTarget, seq: (prev?.seq ?? 0) + 1 }));
  };

  const handleChecklistAction = (item: CredentialChecklistItem) => {
    if (!connections) return;
    if (item.action_type === 'prefill_keyring') {
      if (savingCredential) return;
      const isKnownOption = CREDENTIAL_FIELD_OPTIONS.some((opt) => opt.value === item.field);
      setCredInst(item.secret_id);
      if (isKnownOption) {
        setCredFieldMode(item.field);
        setCustomFieldDraft('');
        setCommittedCustomField('');
      } else {
        setCredFieldMode(CUSTOM_FIELD_OPTION);
        setCustomFieldDraft(item.field);
        setCommittedCustomField(item.field);
      }
      applyFieldTransition(true);
      setCredFeedback({
        kind: 'status',
        text: `Pre-filled OS Keyring for '${item.secret_id}' (${item.field}). Enter or select the value and click Save to Keyring.`,
      });
      const focusTarget: 'secret' | 'pem' = isPemCredentialField(item.field) ? 'pem' : 'secret';
      setCredFocusRequest((prev) => ({ target: focusTarget, seq: (prev?.seq ?? 0) + 1 }));
      return;
    }

    const targetInst = connections.institutions.find((i) => i.id === item.secret_id);
    if (!targetInst) return;
    if (item.action_type === 'enable_banking_sca') {
      openEnableBankingAuth(targetInst, null);
    } else if (item.action_type === 'robinhood_oauth') {
      openRobinhoodAuth(targetInst, null);
    } else if (item.action_type === 'plaid_link') {
      openPlaidLink(targetInst, null);
    } else if (item.action_type === 'edit_institution') {
      startEditInstitution(targetInst);
    }
  };

  const handlePemFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    // Reset input immediately so re-selecting the same file still fires onChange.
    e.target.value = '';
    if (!file || savingCredential) return;

    if (file.size === 0) {
      setCredFeedback({ kind: 'error', text: `Selected file '${file.name}' is empty.` });
      return;
    }
    if (file.size > MAX_SECRET_UTF8_BYTES) {
      setCredFeedback({
        kind: 'error',
        text: `Selected file '${file.name}' exceeds the 256 KB limit for PEM credentials.`,
      });
      return;
    }

    cancelInFlightPemRead();
    const seq = ++pemReadSeqRef.current;
    setReadingPemFile(true);
    setCredFeedback(null);
    try {
      const bytes = await readFileBytes(file, (reader) => {
        if (pemReadSeqRef.current === seq) {
          activeReaderRef.current = reader;
        }
      });
      if (!mountedRef.current || pemReadSeqRef.current !== seq) return;

      const hasUtf16Bom =
        bytes.length >= 2 &&
        ((bytes[0] === 0xff && bytes[1] === 0xfe) || (bytes[0] === 0xfe && bytes[1] === 0xff));
      if (!hasUtf16Bom && looksLikeBomlessUtf16(bytes)) {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' appears to be UTF-16 without a BOM. Re-save it as UTF-8 (or UTF-16 with BOM) and try again.`,
        });
        return;
      }

      let decodedText: string;
      try {
        decodedText = decodePemBytes(bytes);
      } catch {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' appears to be binary or invalid text (not a UTF-8/UTF-16 PEM file). If this is a DER-encoded certificate, convert it first (openssl x509 -inform der -in cert.cer -out cert.pem).`,
        });
        return;
      }

      if (DISALLOWED_CONTROL_RE.test(decodedText)) {
        setCredFeedback({
          kind: 'error',
          text: `Selected file '${file.name}' appears to be binary (not a text PEM file). If this is a DER-encoded certificate, convert it first (openssl x509 -inform der -in cert.cer -out cert.pem).`,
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

      const replacedPrior = credValue.trim().length > 0 ? credValue : null;
      setPreviousPemValue(replacedPrior);
      setCredValue(normalized);
      setPemFileMeta({ name: file.name, bytes: file.size });

      const { hasValidBlock, isEncrypted } = inspectPemBlocks(normalized);
      if (isEncrypted) {
        setCredFeedback({
          kind: 'warn',
          text: `Loaded '${file.name}', but it appears to be an encrypted PEM key. Financial Planner does not prompt for key passphrases — decrypt it first (e.g. openssl pkey -in key.pem -out key-decrypted.pem) before saving.`,
        });
      } else if (!hasValidBlock) {
        setCredFeedback({
          kind: 'warn',
          text: `Loaded '${file.name}', but it does not contain matching -----BEGIN ...----- / -----END ...----- PEM markers. Verify the contents before saving.`,
        });
      } else {
        setCredFeedback({
          kind: 'status',
          text: replacedPrior
            ? `Replaced previous PEM text with '${file.name}' (${formatByteSize(file.size)}) locally. Click Save to Keyring to store it, or Undo to restore.`
            : `Loaded '${file.name}' (${formatByteSize(file.size)}) locally. Click Save to Keyring to store it securely.`,
        });
      }
    } catch (err) {
      if (!mountedRef.current || pemReadSeqRef.current !== seq) return;
      if (err instanceof DOMException && err.name === 'AbortError') return;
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
    if (savingCredential) return;
    cancelInFlightPemRead();
    const nextVal = e.target.value;
    setCredValue(nextVal);
    if (pemFileMeta) setPemFileMeta(null);
    if (previousPemValue !== null) setPreviousPemValue(null);

    if (!nextVal.trim()) {
      setCredFeedback(null);
      return;
    }
    if (DISALLOWED_CONTROL_RE.test(nextVal)) {
      setCredFeedback({
        kind: 'error',
        text: 'Pasted PEM contains binary or disallowed control characters.',
      });
      return;
    }
    const { hasValidBlock, isEncrypted } = inspectPemBlocks(normalizePemText(nextVal));
    if (isEncrypted) {
      setCredFeedback({
        kind: 'warn',
        text: 'Encrypted PEM key detected. Financial Planner does not prompt for key passphrases — decrypt it first (e.g. openssl pkey -in key.pem -out key-decrypted.pem) before saving.',
      });
    } else if (!hasValidBlock) {
      setCredFeedback({
        kind: 'warn',
        text: 'Pasted text does not contain matching -----BEGIN ...----- / -----END ...----- PEM markers. Verify the contents before saving.',
      });
    } else {
      setCredFeedback(null);
    }
  };

  const handleClearPem = () => {
    if (savingCredential) return;
    cancelInFlightPemRead();
    setCredValue('');
    setPemFileMeta(null);
    setPreviousPemValue(null);
    setCredFeedback(null);
    if (pemFileInputRef.current) {
      pemFileInputRef.current.value = '';
    }
  };

  const handleUndoPemReplace = () => {
    if (savingCredential || previousPemValue === null) return;
    cancelInFlightPemRead();
    const restored = previousPemValue;
    setCredValue(restored);
    setPemFileMeta(null);
    setPreviousPemValue(null);
    setCredFeedback({ kind: 'status', text: 'Restored previous PEM text.' });
  };

  const handleStoreCredential = async (e: React.FormEvent) => {
    e.preventDefault();
    if (readingPemFile || savingCredential) return;
    const trimmedInst = credInst.trim();
    const trimmedField =
      credFieldMode === CUSTOM_FIELD_OPTION ? customFieldDraft.trim() : credFieldMode.trim();
    if (credFieldMode === CUSTOM_FIELD_OPTION && trimmedField !== committedCustomField) {
      setCommittedCustomField(trimmedField);
    }
    const targetIsPem = isPemCredentialField(trimmedField);
    const rawCandidate = targetIsPem ? normalizePemText(credValue).trim() : credValue.trim();

    if (!trimmedInst || !trimmedField || !rawCandidate) {
      setCredFeedback({
        kind: 'error',
        text: 'Institution slug, field name, and a non-empty secret value are all required.',
      });
      return;
    }
    if (targetIsPem && DISALLOWED_CONTROL_RE.test(rawCandidate)) {
      setCredFeedback({
        kind: 'error',
        text: 'PEM secret contains binary or disallowed control characters.',
      });
      return;
    }
    if (new TextEncoder().encode(rawCandidate).length > MAX_SECRET_UTF8_BYTES) {
      setCredFeedback({
        kind: 'error',
        text: 'Secret value exceeds the 256 KB maximum supported size.',
      });
      return;
    }

    cancelInFlightPemRead();
    setSavingCredential(true);
    setFeedback(null);
    setCredFeedback(null);
    let stored = false;
    try {
      await bridge.callServerTool('app_store_credential', {
        connector_id: trimmedInst,
        field: trimmedField,
        value: rawCandidate,
      });
      stored = true;
      if (!mountedRef.current) return;
      setCredValue('');
      setShowCredSecret(false);
      setPemFileMeta(null);
      setPreviousPemValue(null);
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
      // App.tsx's onRefresh (fetchTabState) handles refresh errors in its own top-level alert banner.
      try {
        await onRefresh();
      } finally {
        if (mountedRef.current) {
          setSavingCredential(false);
        }
      }
      return;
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
    setShowCredSecret(false);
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
    setShowCredSecret(false);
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

  const handleOpenGuideLink = async (url: string) => {
    const seq = ++guideLinkSeqRef.current;
    setGuideLinkError(null);
    try {
      await bridge.openLink(url);
    } catch (err) {
      if (!mountedRef.current || guideLinkSeqRef.current !== seq) return;
      setGuideLinkError(`Could not open link: ${errMsg(err)}`);
    }
  };

  const handleTriggerDriveSyncChat = async () => {
    if (!bridge.canMessage || driveSyncPendingRef.current) return;
    const seq = ++driveSyncSeqRef.current;
    const startMode = dataModeRef.current;
    driveSyncPendingRef.current = true;
    setDriveSyncPending(true);
    setFeedback(null);
    try {
      await bridge.sendMessage(buildDriveSyncPrompt());
      if (!mountedRef.current || driveSyncSeqRef.current !== seq || dataModeRef.current !== startMode) return;
      setFeedback({
        kind: 'status',
        text: 'Requested Google Drive statement sync in chat.',
      });
    } catch (err) {
      if (!mountedRef.current || driveSyncSeqRef.current !== seq || dataModeRef.current !== startMode) return;
      setFeedback({ kind: 'error', text: `Could not trigger chat sync: ${errMsg(err)}` });
    } finally {
      if (driveSyncSeqRef.current === seq) {
        driveSyncPendingRef.current = false;
        if (mountedRef.current) setDriveSyncPending(false);
      }
    }
  };

  const openSyncHelper = (
    inst: InstitutionItem,
    mode: 'browser' | 'gdrive',
    triggerEl: HTMLButtonElement | null,
  ) => {
    syncHelperTriggerRef.current = triggerEl;
    syncHelperCopySeqRef.current += 1;
    setSyncHelperCopyNotice(null);
    setSyncHelperTarget({ inst, mode });
    setConfirmDeleteInst(null);
    authTargetIdRef.current = null;
    authLoadSeqRef.current += 1;
    authStartSeqRef.current += 1;
    authCompleteSeqRef.current += 1;
    loadingAspspsRef.current = false;
    startingAuthRef.current = false;
    completingAuthRef.current = false;
    setLoadingAspsps(false);
    setStartingAuth(false);
    setCompletingAuth(false);
    setAuthTargetInst(null);
    resetRobinhoodAuthState();
    resetPlaidLinkState();
    queueMicrotask(() => syncHelperHeadingRef.current?.focus());
  };

  const closeSyncHelper = () => {
    const triggerToRestore = syncHelperTriggerRef.current;
    resetSyncHelperState();
    queueMicrotask(() => {
      if (triggerToRestore && triggerToRestore.isConnected && !triggerToRestore.disabled) {
        triggerToRestore.focus();
      }
    });
  };

  const handleCopySyncCommand = async (promptText: string, mode: 'browser' | 'gdrive') => {
    const seq = ++syncHelperCopySeqRef.current;
    const startMode = dataModeRef.current;
    const label = mode === 'browser' ? '/browser sync command' : 'Drive sync command';
    const clipboardPolicyBlocked = (() => {
      if (typeof document === 'undefined') return false;
      const doc = document as Document & {
        featurePolicy?: { allowsFeature?: (feature: string) => boolean };
        permissionsPolicy?: { allowsFeature?: (feature: string) => boolean };
      };
      const policy = doc.permissionsPolicy ?? doc.featurePolicy;
      try {
        return policy?.allowsFeature?.('clipboard-write') === false;
      } catch {
        return false;
      }
    })();

    if (!clipboardPolicyBlocked) {
      try {
        if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
          await navigator.clipboard.writeText(promptText);
          if (!mountedRef.current || syncHelperCopySeqRef.current !== seq || dataModeRef.current !== startMode) return;
          setSyncHelperCopyNotice(`Copied ${label} to clipboard. Paste it into any Antigravity chat to run.`);
          return;
        }
      } catch {
        // Fall through to execCommand('copy') or manual copy guidance
      }
    }

    if (!mountedRef.current || syncHelperCopySeqRef.current !== seq || dataModeRef.current !== startMode) return;

    try {
      const ta = syncHelperTextareaRef.current;
      if (ta && typeof document !== 'undefined' && typeof document.execCommand === 'function') {
        ta.focus();
        ta.select();
        if (document.execCommand('copy')) {
          if (!mountedRef.current || syncHelperCopySeqRef.current !== seq || dataModeRef.current !== startMode) return;
          setSyncHelperCopyNotice(`Copied ${label} to clipboard. Paste it into any Antigravity chat to run.`);
          return;
        }
      }
    } catch {
      // Fallback below when sandboxed iframe blocks all clipboard writes
    }

    if (!mountedRef.current || syncHelperCopySeqRef.current !== seq || dataModeRef.current !== startMode) return;
    setSyncHelperCopyNotice(`Clipboard restricted in sandbox — copy the ${label} from the selectable box above.`);
  };

  const handleTriggerBrowserSyncChat = async (inst: InstitutionItem) => {
    if (!bridge.canMessage || !inst.enabled || !onStartBrowserSync) return;
    if (browserSyncPendingId !== null) return;
    const res = await onStartBrowserSync(inst.id);
    if (!mountedRef.current || res.ignored) return;
    if (res.ok) {
      setFeedback({
        kind: 'status',
        text: `Requested guided browser sync for ${inst.name} in chat.`,
      });
    } else {
      setFeedback({
        kind: 'error',
        text: `Could not trigger browser sync: ${res.error || 'Unknown error'}`,
      });
    }
  };

  const linkingGuide = getInstitutionLinkingGuide(instConnector, {
    slug: instId,
    countryGroup: instCountry,
    countryGroupCodes: Object.keys(connections.country_groups),
    isEditing: editingInstId !== null,
    sharedEnableBanking: connections.shared_enable_banking,
    sharedPlaid: connections.shared_plaid,
    gdriveStandaloneOauthConfigured: connections.gdrive_standalone_oauth_configured,
    importsDir: connections.imports_dir,
  });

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
          {Object.entries(connections.country_groups).map(([code, grp]) => {
            const isSyncingThis =
              syncingCountry !== null &&
              syncingCountry.trim().toUpperCase() === code.trim().toUpperCase();
            return (
              <button
                key={code}
                type="button"
                className={`fp-btn ${code === 'GLOBAL' ? 'fp-btn--primary' : ''}`}
                disabled={!canSync || syncPending || syncingCountry !== null || syncingInstitutionId !== null}
                aria-busy={isSyncingThis || undefined}
                title={
                  !canSync
                    ? 'Sync unavailable: host server tools are not connected.'
                    : syncingInstitutionId !== null || (syncingCountry !== null && !isSyncingThis)
                      ? 'Waiting for the current sync request to finish.'
                      : syncPending && syncingCountry === null
                        ? 'Waiting for the previous sync request to finish.'
                        : undefined
                }
                onClick={(e) => runCountrySync(code, e.currentTarget)}
              >
                {isSyncingThis ? (
                  <RefreshCw size={13} aria-hidden="true" className="fp-spin" />
                ) : (
                  <Globe size={13} aria-hidden="true" />
                )}{' '}
                {isSyncingThis ? `Syncing ${code}...` : `Sync ${code} (${grp.label})`}
              </button>
            );
          })}
          <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <input type="checkbox" checked={forceSync} onChange={(e) => setForceSync(e.target.checked)} />
            Force refresh (&lt;24h)
          </label>
        </div>
        {syncPending && syncingCountry === null && syncingInstitutionId === null && (
          <p className="fp-kpi-sub" role="status" style={{ margin: 0 }}>
            Waiting for the previous sync request to finish…
          </p>
        )}
        {feedback && (
          <div
            ref={feedbackRef}
            tabIndex={-1}
            role={feedback.kind === 'error' ? 'alert' : 'status'}
            aria-live={feedback.kind === 'error' ? undefined : 'polite'}
            className={`fp-alert ${
              feedback.kind === 'error'
                ? 'fp-alert--danger'
                : feedback.kind === 'warn'
                  ? 'fp-alert--warn'
                  : ''
            }`}
          >
            {feedback.text}
          </div>
        )}
      </div>

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">Linked Google Drive Statement Folders (GLOBAL — No VPN)</h3>
          {bridge.canMessage && (
            <button
              type="button"
              className="fp-btn fp-btn--primary"
              aria-busy={driveSyncPending || undefined}
              aria-disabled={driveSyncPending || undefined}
              onClick={handleTriggerDriveSyncChat}
            >
              <RefreshCw size={13} aria-hidden="true" className={driveSyncPending ? 'fp-spin' : undefined} />{' '}
              {driveSyncPending ? 'Sending…' : 'Sync Drive Statements'}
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
            <option value="mortgage_pdf">Mortgage Statement PDF / CSV</option>
            <option value="hoa_statement">HOA Statement / Ledger (PDF / CSV)</option>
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
            {connections.shared_enable_banking && (
              <span
                className={`fp-badge ${connections.shared_enable_banking.ready ? 'fp-badge--ok' : 'fp-badge--warn'}`}
                title="Store private_key_pem and app_id once under slug 'enable_banking' to share across all EU PSD2 banks."
              >
                Shared Enable Banking Key: {connections.shared_enable_banking.ready ? 'Ready' : 'Not Set'}
              </span>
            )}
            {connections.shared_plaid && (() => {
              const sp = connections.shared_plaid;
              const hasAnyStored = sp.has_client_id || sp.has_secret || sp.has_sandbox_secret;
              const hasInvalidStored =
                (sp.has_client_id && sp.client_id_valid === false) ||
                (sp.has_secret && sp.secret_valid === false) ||
                (sp.has_sandbox_secret && sp.sandbox_secret_valid === false);
              const badgeClass = sp.ready
                ? 'fp-badge--ok'
                : !sp.sandbox_ready && hasAnyStored && hasInvalidStored
                  ? 'fp-badge--danger'
                  : 'fp-badge--warn';
              const badgeLabel = sp.ready
                ? 'Ready'
                : sp.sandbox_ready
                  ? 'Sandbox Only'
                  : hasAnyStored && hasInvalidStored
                    ? 'Invalid Format'
                    : 'Not Set';
              return (
                <span
                  className={`fp-badge ${badgeClass}`}
                  title="Store client_id and secret once under slug 'plaid' to share across all US/CA Plaid banks."
                >
                  Shared Plaid Key: {badgeLabel}
                </span>
              );
            })()}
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
          <table className="fp-table" aria-label="Linked Financial Institutions">
            <thead>
              <tr>
                {INSTITUTION_SORT_COLUMNS.map((col) => {
                  const isActive = instSort.key === col.key;
                  const ariaSort = isActive
                    ? instSort.direction === 'asc'
                      ? 'ascending'
                      : 'descending'
                    : 'none';
                  const nextDir = isActive && instSort.direction === 'asc' ? 'descending' : 'ascending';
                  return (
                    <th key={col.key} scope="col" aria-sort={ariaSort} className="fp-th-sortable">
                      <button
                        type="button"
                        className={`fp-sort-btn${isActive ? ' fp-sort-btn--active' : ''}`}
                        title={`Sort by ${col.label} (${nextDir})`}
                        onClick={() => setInstSort((prev) => getNextInstitutionSort(prev, col.key))}
                      >
                        <span>{col.label}</span>
                        {isActive ? (
                          instSort.direction === 'asc' ? (
                            <ArrowUp size={12} aria-hidden="true" className="fp-sort-icon fp-sort-icon--active" />
                          ) : (
                            <ArrowDown size={12} aria-hidden="true" className="fp-sort-icon fp-sort-icon--active" />
                          )
                        ) : (
                          <ArrowUpDown size={12} aria-hidden="true" className="fp-sort-icon" />
                        )}
                      </button>
                    </th>
                  );
                })}
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {sortedInstitutions.map((inst) => {
                const consentDays = daysUntilConsentExpiry(inst.consent_expires_at, sortReferenceNowMs);
                const statusLabel = normalizeInstitutionStatus(inst.last_sync_status);
                const isBuiltInMarketData = inst.id === 'market_data_global';
                return (
                  <tr key={inst.id}>
                    <td><span className="fp-badge">{inst.country_group}</span></td>
                    <td>
                      <strong>{inst.name}</strong>
                      <div className="fp-kpi-sub">
                        <code>{inst.id}</code>
                        {typeof inst.accounts_count === 'number' && inst.accounts_count > 0
                          ? ` · ${inst.accounts_count} acct${inst.accounts_count === 1 ? '' : 's'}`
                          : ''}
                      </div>
                      {inst.last_sync_error && <div className="fp-error-inline">{inst.last_sync_error}</div>}
                    </td>
                    <td>
                      <code>{inst.connector_type}</code>
                      {inst.connector_type === 'teller' && (
                        <div>
                          <span
                            className="fp-badge fp-badge--warn"
                            title="Teller.io shut down its API in July 2026. Migrate to Plaid or SimpleFIN Bridge."
                          >
                            Discontinued
                          </span>
                        </div>
                      )}
                    </td>
                    <td>
                      <span
                        className={`fp-badge ${
                          statusLabel === 'ok'
                            ? 'fp-badge--ok'
                            : statusLabel === 'needs_consent'
                              ? 'fp-badge--warn'
                              : statusLabel === 'error' || statusLabel === 'vpn_mismatch'
                                ? 'fp-badge--danger'
                                : ''
                        }`}
                      >
                        {statusLabel}
                      </span>
                    </td>
                    <td className="fp-muted">
                      <div>{formatInstitutionFreshnessLabel(inst)}</div>
                      {consentDays !== null && (
                        <span className={`fp-badge ${consentDays < CONSENT_WARN_DAYS ? 'fp-badge--warn' : ''}`}>
                          Consent: {consentDays > 0 ? `${consentDays}d left` : 'Expired'}
                        </span>
                      )}
                    </td>
                    <td>
                      <span className={`fp-badge ${inst.has_credentials ? 'fp-badge--ok' : 'fp-badge--warn'}`}>
                        {inst.has_credentials ? 'Ready' : 'Needs Setup'}
                      </span>
                    </td>
                    <td style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                      {(() => {
                        const syncMode = getRowSyncMode(inst.connector_type);
                        if (syncMode === 'automated' && onSyncInstitution) {
                          const isSyncingThis = syncingInstitutionId === inst.id;
                          const anySyncBusy =
                            syncPending || syncingCountry !== null || syncingInstitutionId !== null;
                          const syncDisabled = !inst.enabled || !canSync || anySyncBusy;
                          return (
                            <button
                              type="button"
                              className="fp-btn"
                              disabled={syncDisabled}
                              aria-label={`Sync ${inst.name}`}
                              aria-busy={isSyncingThis || undefined}
                              title={
                                !inst.enabled
                                  ? `Enable ${inst.name} to sync.`
                                  : !canSync
                                    ? 'Sync unavailable: host server tools are not connected.'
                                    : anySyncBusy && !isSyncingThis
                                      ? syncingCountry === null && syncingInstitutionId === null
                                        ? 'Waiting for the previous sync request to finish.'
                                        : 'Waiting for the current sync request to finish.'
                                      : `Sync ${inst.name}${forceSync ? ' (force refresh)' : ''}`
                              }
                              onClick={(e) => runInstitutionSync(inst.id, e.currentTarget)}
                            >
                              <RefreshCw
                                size={12}
                                aria-hidden="true"
                                className={isSyncingThis ? 'fp-spin' : undefined}
                              />{' '}
                              {isSyncingThis ? 'Syncing…' : 'Sync'}
                            </button>
                          );
                        }
                        if (syncMode === 'browser') {
                          const isChatLaunch = Boolean(bridge.canMessage && onStartBrowserSync);
                          const isSendingThis = isChatLaunch && browserSyncPendingId === inst.id;
                          const isAnySending = isChatLaunch && browserSyncPendingId !== null;
                          return (
                            <button
                              type="button"
                              className="fp-btn fp-btn--primary"
                              disabled={!inst.enabled}
                              aria-label={`Browser Sync for ${inst.name}`}
                              aria-busy={isSendingThis || undefined}
                              aria-disabled={(inst.enabled && isAnySending) || undefined}
                              title={
                                !inst.enabled
                                  ? `Enable ${inst.name} to start Browser Sync.`
                                  : isAnySending
                                    ? 'Waiting for browser sync prompt to finish.'
                                    : isChatLaunch
                                      ? `Send /browser sync workflow for ${inst.name} to chat`
                                      : `Show /browser sync command and portal launcher for ${inst.name}`
                              }
                              onClick={(e) => {
                                if (isChatLaunch) {
                                  void handleTriggerBrowserSyncChat(inst);
                                } else {
                                  openSyncHelper(inst, 'browser', e.currentTarget);
                                }
                              }}
                            >
                              <Globe size={12} aria-hidden="true" />{' '}
                              {isSendingThis ? 'Sending…' : 'Browser Sync'}
                            </button>
                          );
                        }
                        if (syncMode === 'gdrive') {
                          const isChatLaunch = Boolean(bridge.canMessage);
                          const isSendingDrive = isChatLaunch && driveSyncPending;
                          return (
                            <button
                              type="button"
                              className="fp-btn fp-btn--primary"
                              disabled={!inst.enabled}
                              aria-label={`Sync ${inst.name}`}
                              aria-busy={isSendingDrive || undefined}
                              aria-disabled={(inst.enabled && isSendingDrive) || undefined}
                              title={
                                !inst.enabled
                                  ? `Enable ${inst.name} to sync.`
                                  : isSendingDrive
                                    ? 'Waiting for Drive sync prompt to finish.'
                                    : isChatLaunch
                                      ? 'Send Google Drive statement sync request to chat'
                                      : 'Show Google Drive statement sync command for chat'
                              }
                              onClick={(e) => {
                                if (isChatLaunch) {
                                  void handleTriggerDriveSyncChat();
                                } else {
                                  openSyncHelper(inst, 'gdrive', e.currentTarget);
                                }
                              }}
                            >
                              <RefreshCw
                                size={12}
                                aria-hidden="true"
                                className={isSendingDrive ? 'fp-spin' : undefined}
                              />{' '}
                              {isSendingDrive ? 'Sending…' : 'Sync'}
                            </button>
                          );
                        }
                        return null;
                      })()}
                      {inst.connector_type === 'enable_banking' && (
                        <button
                          type="button"
                          className="fp-btn fp-btn--primary"
                          aria-label={`${inst.has_credentials ? 'Renew' : 'Authorize'} SCA for ${inst.name}`}
                          onClick={(e) => openEnableBankingAuth(inst, e.currentTarget)}
                        >
                          <Link2 size={12} aria-hidden="true" /> {inst.has_credentials ? 'Renew SCA' : 'Authorize SCA'}
                        </button>
                      )}
                      {inst.connector_type === 'robinhood_mcp' && (
                        <button
                          type="button"
                          className="fp-btn fp-btn--primary"
                          aria-label={`${inst.has_credentials ? 'Re-authorize' : 'Authorize'} Robinhood OAuth for ${inst.name}`}
                          onClick={(e) => openRobinhoodAuth(inst, e.currentTarget)}
                        >
                          <Link2 size={12} aria-hidden="true" /> {inst.has_credentials ? 'Re-Authorize' : 'Authorize OAuth'}
                        </button>
                      )}
                      {inst.connector_type === 'plaid' && (
                        <button
                          type="button"
                          className="fp-btn fp-btn--primary"
                          aria-label={`${inst.has_credentials ? 'Repair or re-link' : 'Connect'} Plaid Link for ${inst.name}`}
                          onClick={(e) => openPlaidLink(inst, e.currentTarget)}
                        >
                          <Link2 size={12} aria-hidden="true" /> {inst.has_credentials ? 'Repair / Re-Link' : 'Connect Plaid'}
                        </button>
                      )}
                      {!isBuiltInMarketData && (
                        <button
                          type="button"
                          className="fp-btn"
                          aria-label={`Edit ${inst.name}`}
                          onClick={() => startEditInstitution(inst)}
                        >
                          <Pencil size={12} aria-hidden="true" /> Edit
                        </button>
                      )}
                      <button type="button" className="fp-btn" onClick={() => handleToggleInst(inst.id, !inst.enabled)}>
                        {inst.enabled ? 'Disable' : 'Enable'}
                      </button>
                      {!isBuiltInMarketData && (
                        <button
                          type="button"
                          className="fp-btn fp-btn--danger"
                          aria-label={`Delete ${inst.name}`}
                          onClick={(e) => openDeleteConfirm(inst, e.currentTarget)}
                        >
                          <Trash2 size={12} aria-hidden="true" /> Delete
                        </button>
                      )}
                      {inst.portal_url && isSafeHttpUrl(inst.portal_url) && bridge.canOpenLinks && (
                        <button
                          type="button"
                          className="fp-btn"
                          onClick={() => handleOpenExternal(inst.portal_url!.trim())}
                        >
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

        {confirmDeleteInst && (
          <div
            role="region"
            aria-label="Confirm Institution Deletion"
            aria-busy={deletingInst || undefined}
            className="fp-subpanel"
            style={{ borderColor: 'var(--fp-danger)' }}
          >
            <div className="fp-card-header">
              <h4
                ref={deletePanelHeadingRef}
                tabIndex={-1}
                className="fp-card-title"
                style={{ margin: 0 }}
              >
                Delete &ldquo;{confirmDeleteInst.name}&rdquo; (<code>{confirmDeleteInst.id}</code>)?
              </h4>
              <button
                type="button"
                className="fp-btn"
                aria-label="Cancel deletion"
                onClick={closeDeleteConfirm}
              >
                <X size={12} aria-hidden="true" /> Cancel
              </button>
            </div>
            <p className="fp-muted" style={{ margin: 0 }}>
              {(confirmDeleteInst.accounts_count ?? 0) > 0
                ? `This permanently deletes ${confirmDeleteInst.accounts_count} linked account(s) and their synced holdings/transactions from the local SQLite ledger.`
                : 'No synced accounts are linked to this institution.'}{' '}
              Any stored <code>{confirmDeleteInst.id}:session_id</code> is always cleared so re-adding this slug will not inherit a prior session.
            </p>
            <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <input
                type="checkbox"
                checked={deleteCredsToo}
                onChange={(e) => setDeleteCredsToo(e.target.checked)}
              />
              Also delete standard OS Keyring credentials for <code>{confirmDeleteInst.id}</code>{' '}
              {confirmDeleteInst.id === 'enable_banking' || confirmDeleteInst.id === 'plaid' ? (
                <span style={{ color: 'var(--fp-warning)' }}>
                  (Keep unchecked if other banks share the &apos;{confirmDeleteInst.id}&apos; OS Keyring credentials!)
                </span>
              ) : (
                <span>
                  (Other slugs never touch shared <code>enable_banking</code> or <code>plaid</code> keys; custom-named keyring fields are not auto-enumerated.)
                </span>
              )}
            </label>
            <div className="fp-form-row">
              <button
                type="button"
                className="fp-btn fp-btn--danger"
                disabled={deletingInst}
                onClick={handleConfirmDeleteInstitution}
              >
                <Trash2 size={12} aria-hidden="true" /> {deletingInst ? 'Deleting...' : 'Confirm Delete'}
              </button>
              <button type="button" className="fp-btn" disabled={deletingInst} onClick={closeDeleteConfirm}>
                Keep Institution
              </button>
            </div>
          </div>
        )}

        {authTargetInst && (
          <div
            role="region"
            aria-label="Enable Banking AIS Authorization"
            aria-busy={(loadingAspsps || startingAuth || completingAuth) || undefined}
            className="fp-subpanel"
          >
            <div className="fp-card-header">
              <h4
                ref={authPanelHeadingRef}
                tabIndex={-1}
                className="fp-card-title"
                style={{ margin: 0 }}
              >
                Enable Banking AIS Consent (Read-Only): {authTargetInst.name} (<code>{authTargetInst.id}</code>)
              </h4>
              <button
                type="button"
                className="fp-btn"
                aria-label="Close authorization panel"
                onClick={closeEnableBankingAuth}
              >
                <X size={12} aria-hidden="true" /> Close
              </button>
            </div>
            <p className="fp-kpi-sub" style={{ margin: 0 }}>
              Strictly Account Information Services (balances + transactions only — zero payments). Uses{' '}
              <code>{authTargetInst.id}</code> credentials or falls back automatically to shared{' '}
              <code>enable_banking</code> OS Keyring credentials.
            </p>
            <form className="fp-form-row" onSubmit={handleStartEnableBankingAuth}>
              <input
                aria-label="ASPSP Country"
                required
                maxLength={2}
                className="fp-input"
                style={{ width: 70 }}
                placeholder="ES"
                value={authAspspCountry}
                onChange={(e) => {
                  const nextCc = e.target.value.toUpperCase();
                  setAuthAspspCountry(nextCc);
                  setAuthAvailableAspsps([]);
                }}
              />
              <button
                type="button"
                className="fp-btn"
                disabled={loadingAspsps}
                onClick={handleLoadAspsps}
              >
                {loadingAspsps ? 'Loading...' : 'Load Banks'}
              </button>
              <input
                aria-label="ASPSP Bank Name"
                list={ebAspspListId}
                required
                className="fp-input"
                style={{ flex: '1 1 160px' }}
                placeholder="Bank name (e.g. Openbank, Kutxabank, Revolut, N26, ING)"
                value={authAspspName}
                onChange={(e) => setAuthAspspName(e.target.value)}
              />
              <datalist id={ebAspspListId}>
                {authAvailableAspsps.map((b) => (
                  <option key={`${b.country}:${b.name}`} value={b.name} />
                ))}
              </datalist>
              <input
                aria-label="Allowed Redirect URL"
                className="fp-input"
                style={{ flex: '1 1 200px' }}
                placeholder="Allowed Redirect URL (https://...)"
                value={authRedirectUrl}
                onChange={(e) => setAuthRedirectUrl(e.target.value)}
              />
              <input
                type="number"
                aria-label="Consent Days"
                min={1}
                max={180}
                className="fp-input"
                style={{ width: 80 }}
                value={authValidDays}
                onChange={(e) => setAuthValidDays(e.target.value)}
              />
              <button
                type="submit"
                className="fp-btn fp-btn--primary"
                disabled={startingAuth}
              >
                <Link2 size={13} aria-hidden="true" />{' '}
                {startingAuth ? 'Generating...' : '1. Generate Bank Login Link'}
              </button>
            </form>

            {authLinkData && (
              <div className="fp-form-row">
                {bridge.canOpenLinks && (
                  <button
                    type="button"
                    className="fp-btn fp-btn--primary"
                    onClick={() => handleOpenExternal(authLinkData.auth_url)}
                  >
                    <ExternalLink size={13} aria-hidden="true" /> Open Bank Login
                  </button>
                )}
                <input
                  type="text"
                  readOnly
                  aria-label="Bank Authorization URL"
                  className="fp-input"
                  style={{ flex: 1, fontFamily: 'monospace' }}
                  value={authLinkData.auth_url}
                />
              </div>
            )}

            <form className="fp-form-row" onSubmit={handleCompleteEnableBankingAuth}>
              <input
                type="text"
                aria-label="Enable Banking Callback URL"
                required
                autoComplete="off"
                className="fp-input"
                style={{ flex: 1 }}
                placeholder="2. After approving at your bank, paste the full redirect URL (https://.../?code=...&state=...)"
                value={authCallbackInput}
                onChange={(e) => setAuthCallbackInput(e.target.value)}
              />
              <button
                type="submit"
                className="fp-btn fp-btn--primary"
                disabled={completingAuth}
              >
                <KeyRound size={13} aria-hidden="true" />{' '}
                {completingAuth ? 'Saving Session...' : '2. Complete Authorization'}
              </button>
            </form>

            <div role="status" aria-atomic="true">
              {authFeedback && authFeedback.kind !== 'error' && (
                <div className={`fp-alert ${authFeedback.kind === 'warn' ? 'fp-alert--warn' : ''}`}>
                  {authFeedback.text}
                </div>
              )}
            </div>
            {authFeedback && authFeedback.kind === 'error' && (
              <div role="alert" className="fp-alert fp-alert--danger">
                {authFeedback.text}
              </div>
            )}
          </div>
        )}

        {rhAuthTargetInst && (
          <div
            role="region"
            aria-label="Robinhood Official MCP OAuth Authorization"
            aria-busy={(rhStartingAuth || rhCompletingAuth) || undefined}
            className="fp-subpanel"
          >
            <div className="fp-card-header">
              <h4
                ref={rhAuthPanelHeadingRef}
                tabIndex={-1}
                className="fp-card-title"
                style={{ margin: 0 }}
              >
                Robinhood Official MCP OAuth (Read-Only): {rhAuthTargetInst.name} (<code>{rhAuthTargetInst.id}</code>)
              </h4>
              <button
                type="button"
                className="fp-btn"
                aria-label="Close Robinhood authorization panel"
                onClick={closeRobinhoodAuth}
              >
                <X size={12} aria-hidden="true" /> Close
              </button>
            </div>
            <p className="fp-guide-note fp-guide-note--warn" style={{ margin: 0 }}>
              <strong>Safety checklist:</strong> Financial Planner enforces a strict read-only tool allowlist (zero
              order/trade calls). If Robinhood prompts you to open a dedicated MCP / Agentic sub-account during login,
              keep it <strong>unfunded ($0)</strong> and toggle <strong>Trade approvals ON</strong> in the Robinhood app
              (MCP account → Agent Settings → Safety Controls).
            </p>
            <form className="fp-form-row" onSubmit={handleStartRobinhoodAuth}>
              <input
                type="text"
                aria-label="Robinhood OAuth Redirect URL"
                className="fp-input"
                style={{ flex: '1 1 240px', fontFamily: 'monospace' }}
                placeholder="http://localhost:8766/callback"
                value={rhRedirectUrl}
                onChange={(e) => setRhRedirectUrl(e.target.value)}
              />
              <button
                type="submit"
                className="fp-btn fp-btn--primary"
                disabled={rhStartingAuth}
              >
                <Link2 size={13} aria-hidden="true" />{' '}
                {rhStartingAuth ? 'Registering & Generating...' : '1. Generate Robinhood Login Link'}
              </button>
            </form>

            {rhAuthLinkData && (
              <>
                <div className="fp-form-row">
                  {bridge.canOpenLinks && (
                    <button
                      type="button"
                      className="fp-btn fp-btn--primary"
                      onClick={() => handleOpenRobinhoodLogin(rhAuthLinkData.auth_url)}
                    >
                      <ExternalLink size={13} aria-hidden="true" /> Open Robinhood Login
                    </button>
                  )}
                  <input
                    type="text"
                    readOnly
                    aria-label="Robinhood Authorization URL"
                    className="fp-input"
                    style={{ flex: 1, fontFamily: 'monospace' }}
                    value={rhAuthLinkData.auth_url}
                  />
                </div>
                <p className="fp-kpi-sub" style={{ margin: 0 }}>
                  After signing in and approving 2FA in the Robinhood mobile app, your browser will redirect to{' '}
                  <code>{rhAuthLinkData.redirect_uri}?code=...&amp;state=...</code> (a &ldquo;site can&rsquo;t be
                  reached&rdquo; page is normal). Copy the full URL from your browser&rsquo;s address bar and paste it
                  below.
                </p>
              </>
            )}

            <form className="fp-form-row" onSubmit={handleCompleteRobinhoodAuth}>
              <input
                type="text"
                aria-label="Robinhood OAuth Callback URL"
                required
                autoComplete="off"
                className="fp-input"
                style={{ flex: 1 }}
                placeholder="2. Paste the full redirect URL (http://localhost:8766/callback?code=...&state=...)"
                value={rhCallbackInput}
                onChange={(e) => setRhCallbackInput(e.target.value)}
              />
              <button
                type="submit"
                className="fp-btn fp-btn--primary"
                disabled={rhCompletingAuth}
              >
                <KeyRound size={13} aria-hidden="true" />{' '}
                {rhCompletingAuth ? 'Exchanging Tokens...' : '2. Complete Authorization'}
              </button>
            </form>

            <div role="status" aria-atomic="true">
              {rhAuthFeedback && rhAuthFeedback.kind !== 'error' && (
                <div className={`fp-alert ${rhAuthFeedback.kind === 'warn' ? 'fp-alert--warn' : ''}`}>
                  {rhAuthFeedback.text}
                </div>
              )}
            </div>
            {rhAuthFeedback && rhAuthFeedback.kind === 'error' && (
              <div role="alert" className="fp-alert fp-alert--danger">
                {rhAuthFeedback.text}
              </div>
            )}
          </div>
        )}

        {activePlaidTargetInst && (() => {
          const isPlaidUpdateMode = Boolean(
            plaidLinkData
              ? plaidLinkData.update_mode
              : plaidUpdateMode && activePlaidTargetInst.has_credentials,
          );
          const plaidInstLinkedEnv: 'production' | 'sandbox' =
            String(activePlaidTargetInst.config?.environment || '').trim().toLowerCase() === 'sandbox'
              ? 'sandbox'
              : 'production';
          return (
            <div
              role="region"
              aria-label="Plaid Hosted Link Authorization"
              className="fp-subpanel"
            >
              <div className="fp-card-header">
                <h4
                  ref={plaidPanelHeadingRef}
                  tabIndex={-1}
                  className="fp-card-title"
                  style={{ margin: 0 }}
                >
                  Plaid Hosted Link (Read-Only): {activePlaidTargetInst.name} (<code>{activePlaidTargetInst.id}</code>)
                </h4>
                <button
                  type="button"
                  className="fp-btn"
                  aria-label="Close Plaid Link panel"
                  onClick={closePlaidLink}
                >
                  <X size={12} aria-hidden="true" /> Close
                </button>
              </div>
              <p className="fp-kpi-sub" style={{ margin: 0 }}>
                Strictly read-only (balances, incremental transactions sync, and optional investment holdings — zero
                transfers or payments). Uses shared <code>plaid:client_id</code> + <code>plaid:secret</code> from OS
                Keyring (or per-institution overrides) and Plaid Hosted Link so bank OAuth redirects work natively without
                a local HTTPS server.
              </p>
              <div
                aria-busy={(plaidStarting || plaidCompleting) || undefined}
                style={{ display: 'flex', flexDirection: 'column', gap: 8 }}
              >
                <form className="fp-form-row" onSubmit={handleStartPlaidLink}>
                  <select
                    aria-label="Plaid Link Environment"
                    className="fp-select"
                    disabled={plaidStarting || plaidCompleting}
                    value={plaidEnv}
                    onChange={(e) => {
                      if (plaidStartingRef.current || plaidCompletingRef.current) return;
                      const nextEnv = e.target.value === 'sandbox' ? 'sandbox' : 'production';
                      plaidStartSeqRef.current += 1;
                      plaidOpenLinkSeqRef.current += 1;
                      setPlaidEnv(nextEnv);
                      if (plaidUpdateMode && nextEnv !== plaidInstLinkedEnv) {
                        setPlaidUpdateMode(false);
                      }
                      setPlaidLinkData(null);
                      setPlaidFeedback(null);
                    }}
                  >
                    <option value="production">Environment: Production (Live &amp; Free Trial)</option>
                    <option value="sandbox">Environment: Sandbox (Mock Data)</option>
                  </select>
                  {activePlaidTargetInst.has_credentials && (
                    <label
                      className="fp-kpi-sub"
                      style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
                      title="Update Mode repairs ITEM_LOGIN_REQUIRED on the existing Plaid Item without using another slot of Plaid's 10-Item Trial cap."
                    >
                      <input
                        type="checkbox"
                        disabled={plaidStarting || plaidCompleting}
                        checked={plaidUpdateMode}
                        onChange={(e) => {
                          if (plaidStartingRef.current || plaidCompletingRef.current) return;
                          const nextUpdate = e.target.checked;
                          plaidStartSeqRef.current += 1;
                          plaidOpenLinkSeqRef.current += 1;
                          setPlaidUpdateMode(nextUpdate);
                          if (nextUpdate) {
                            setPlaidEnv(plaidInstLinkedEnv);
                            setPlaidManualToken('');
                          }
                          setPlaidLinkData(null);
                          setPlaidFeedback(null);
                        }}
                      />
                      Repair Login (Update Mode — preserves Trial slot)
                    </label>
                  )}
                  <button
                    type="submit"
                    className="fp-btn fp-btn--primary"
                    disabled={plaidStarting || plaidCompleting}
                  >
                    <Link2 size={13} aria-hidden="true" />{' '}
                    {plaidStarting
                      ? 'Creating Link...'
                      : plaidUpdateMode && activePlaidTargetInst.has_credentials
                        ? '1. Generate Repair Link'
                        : '1. Generate Plaid Link'}
                  </button>
                </form>

                {plaidLinkData && (
                  <>
                    <div className="fp-form-row">
                      {bridge.canOpenLinks && (
                        <button
                          type="button"
                          className="fp-btn fp-btn--primary"
                          disabled={plaidStarting || plaidCompleting}
                          onClick={() => handleOpenPlaidHostedLink(plaidLinkData.hosted_link_url)}
                        >
                          <ExternalLink size={13} aria-hidden="true" /> Open Plaid Link
                        </button>
                      )}
                      <input
                        type="text"
                        readOnly
                        aria-label="Plaid Hosted Link URL"
                        className="fp-input"
                        style={{ flex: 1, fontFamily: 'monospace' }}
                        value={plaidLinkData.hosted_link_url}
                      />
                    </div>
                    <p className="fp-kpi-sub" style={{ margin: 0 }}>
                      Complete bank sign-in and OAuth approval in the opened Plaid window, then return here and click{' '}
                      <strong>{plaidLinkData.update_mode ? '2. Complete Repair' : '2. Complete Link'}</strong> — no
                      redirect URL copy-paste needed.
                      {plaidLinkData.expiration ? ` (Link expires ${plaidLinkData.expiration}.)` : ''}
                    </p>
                  </>
                )}

                <form className="fp-form-row" onSubmit={handleCompletePlaidLink}>
                  <input
                    type="text"
                    aria-label="Optional Manual Plaid Public Token"
                    autoComplete="off"
                    autoCapitalize="off"
                    autoCorrect="off"
                    spellCheck={false}
                    disabled={plaidStarting || plaidCompleting || isPlaidUpdateMode}
                    className="fp-input"
                    style={{ flex: 1, fontFamily: 'monospace' }}
                    placeholder={
                      isPlaidUpdateMode
                        ? 'Disabled in Update Mode — uncheck Repair Login above to link a new Item with a manual public_token'
                        : `Optional: leave blank for Hosted Link (or paste manual public-${plaidEnv}-... token)`
                    }
                    value={plaidManualToken}
                    onChange={(e) => setPlaidManualToken(e.target.value)}
                  />
                  <button
                    type="submit"
                    className="fp-btn fp-btn--primary"
                    disabled={plaidStarting || plaidCompleting}
                  >
                    <KeyRound size={13} aria-hidden="true" />{' '}
                    {plaidCompleting
                      ? isPlaidUpdateMode
                        ? 'Completing Repair...'
                        : 'Completing Link...'
                      : isPlaidUpdateMode
                        ? '2. Complete Repair'
                        : '2. Complete Link'}
                  </button>
                </form>
              </div>

              <div role="status" aria-atomic="true">
                {plaidFeedback && plaidFeedback.kind !== 'error' && (
                  <div className={`fp-alert ${plaidFeedback.kind === 'warn' ? 'fp-alert--warn' : ''}`}>
                    {plaidFeedback.text}
                  </div>
                )}
              </div>
              {plaidFeedback && plaidFeedback.kind === 'error' && (
                <div role="alert" className="fp-alert fp-alert--danger">
                  {plaidFeedback.text}
                </div>
              )}
            </div>
          );
        })()}

        {activeSyncHelperInst && syncHelperTarget && (() => {
          const helperMode = syncHelperTarget.mode;
          const promptText =
            helperMode === 'browser'
              ? buildBrowserSyncPrompt(activeSyncHelperInst, connections.imports_dir)
              : buildDriveSyncPrompt();
          const portalUrl =
            helperMode === 'browser' &&
            activeSyncHelperInst.portal_url &&
            isSafeHttpUrl(activeSyncHelperInst.portal_url) &&
            bridge.canOpenLinks
              ? activeSyncHelperInst.portal_url.trim()
              : null;
          return (
            <div
              role="region"
              aria-label={
                helperMode === 'browser'
                  ? `Browser Sync Command for ${activeSyncHelperInst.name}`
                  : `Drive Sync Command for ${activeSyncHelperInst.name}`
              }
              className="fp-subpanel"
              data-testid="sync-helper-panel"
              onKeyDown={(e) => {
                if (e.key === 'Escape') {
                  e.stopPropagation();
                  closeSyncHelper();
                }
              }}
            >
              <div className="fp-card-header">
                <h4
                  ref={syncHelperHeadingRef}
                  tabIndex={-1}
                  className="fp-card-title"
                  style={{ margin: 0 }}
                >
                  {helperMode === 'browser' ? (
                    <>
                      <Globe size={13} aria-hidden="true" /> Guided <code>/browser</code> Sync:{' '}
                      {activeSyncHelperInst.name} (<code>{activeSyncHelperInst.id}</code>)
                    </>
                  ) : (
                    <>
                      <RefreshCw size={13} aria-hidden="true" /> Google Drive Statement Sync:{' '}
                      {activeSyncHelperInst.name}
                    </>
                  )}
                </h4>
                <button
                  type="button"
                  className="fp-btn"
                  aria-label="Close sync command helper"
                  onClick={closeSyncHelper}
                >
                  <X size={12} aria-hidden="true" /> Close
                </button>
              </div>
              <p className="fp-kpi-sub" style={{ margin: 0 }}>
                Full-screen view has no attached chat conversation. Copy this command into any Antigravity chat (or
                open Financial Planner in the chat side pane for 1-click launch).
              </p>
              {activeSyncHelperInst.require_vpn_match && (
                <div>
                  <span className="fp-badge fp-badge--warn">
                    <Shield size={11} aria-hidden="true" /> Verify {activeSyncHelperInst.country_group} VPN first
                  </span>
                </div>
              )}
              <textarea
                ref={syncHelperTextareaRef}
                readOnly
                rows={3}
                aria-label={
                  helperMode === 'browser' ? '/browser sync command' : 'Google Drive sync command'
                }
                className="fp-input"
                style={{ width: '100%', fontFamily: 'monospace', fontSize: 11, resize: 'vertical' }}
                value={promptText}
                onFocus={(e) => e.currentTarget.select()}
              />
              <div className="fp-form-row">
                <button
                  type="button"
                  className="fp-btn fp-btn--primary"
                  onClick={() => void handleCopySyncCommand(promptText, helperMode)}
                >
                  <Copy size={12} aria-hidden="true" />{' '}
                  {helperMode === 'browser' ? 'Copy /browser Command' : 'Copy Sync Command'}
                </button>
                {portalUrl && (
                  <button
                    type="button"
                    className="fp-btn"
                    onClick={() => void handleOpenExternal(portalUrl)}
                  >
                    <ExternalLink size={12} aria-hidden="true" /> Open Portal
                  </button>
                )}
              </div>
              <div role="status" aria-atomic="true">
                {syncHelperCopyNotice && <div className="fp-alert">{syncHelperCopyNotice}</div>}
              </div>
            </div>
          );
        })()}
      </div>

      <div className="fp-grid-2">
        <form
          className="fp-card"
          aria-label={editingInstId ? 'Edit Institution' : 'Add Institution'}
          onSubmit={handleAddInstitution}
        >
          <div className="fp-card-header">
            <h3 className="fp-card-title">
              {editingInstId ? `Edit Institution (${editingInstId})` : 'Add Institution'}
            </h3>
            {editingInstId && (
              <button type="button" className="fp-btn" onClick={resetInstitutionForm}>
                <X size={12} aria-hidden="true" /> Cancel Edit
              </button>
            )}
          </div>
          <div className="fp-form-row">
            <input
              aria-label="Institution Slug"
              required
              readOnly={editingInstId !== null}
              className="fp-input"
              placeholder="Slug (e.g. openbank_es)"
              value={instId}
              onChange={(e) => setInstId(e.target.value)}
            />
            <input
              ref={instNameInputRef}
              aria-label="Institution Display Name"
              required
              className="fp-input"
              style={{ flex: 1 }}
              placeholder="Display Name (e.g. Openbank Spain)"
              value={instName}
              onChange={(e) => setInstName(e.target.value)}
            />
          </div>
          <div className="fp-form-row">
            <select
              aria-label="Connector Type"
              disabled={editingInstId !== null}
              className="fp-select"
              value={instConnector}
              onChange={(e) => {
                setInstConnector(e.target.value);
                setInstExtraConfig('');
                setInstEnableAppId('');
                setInstEnableSessionId('');
                setInstEnableAspspName('');
                setInstEnableAspspCountry('');
                setInstEnableRedirectUrl('');
                setInstPlaidEnv('production');
                guideLinkSeqRef.current += 1;
                setGuideLinkError(null);
              }}
            >
              {CONNECTOR_TYPE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
              {!CONNECTOR_TYPE_OPTIONS.some((opt) => opt.value === instConnector) && (
                <option value={instConnector}>
                  {instConnector === 'teller'
                    ? 'Teller.io (Discontinued — API Shut Down July 2026)'
                    : instConnector}
                </option>
              )}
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
              {Array.from(
                new Set([
                  'US',
                  'ES',
                  'EU',
                  'GLOBAL',
                  ...Object.keys(connections.country_groups).map((c) => c.trim().toUpperCase()),
                  instCountry,
                ].filter(Boolean)),
              ).map((code) => (
                <option key={code} value={code}>
                  Country: {code}
                </option>
              ))}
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
            <>
              <div className="fp-form-row">
                <input
                  aria-label="Enable Banking Bank Name"
                  className="fp-input"
                  style={{ flex: '1 1 150px' }}
                  placeholder="Optional Bank / ASPSP Name (e.g. Openbank)"
                  value={instEnableAspspName}
                  onChange={(e) => setInstEnableAspspName(e.target.value)}
                />
                <input
                  aria-label="Enable Banking Bank Country"
                  maxLength={2}
                  className="fp-input"
                  style={{ width: 88 }}
                  placeholder="Country (ES)"
                  value={instEnableAspspCountry}
                  onChange={(e) => setInstEnableAspspCountry(e.target.value.toUpperCase())}
                />
                <input
                  aria-label="Enable Banking Redirect URL"
                  className="fp-input"
                  style={{ flex: '1 1 180px' }}
                  placeholder="Optional Redirect URL (https://...)"
                  value={instEnableRedirectUrl}
                  onChange={(e) => setInstEnableRedirectUrl(e.target.value)}
                />
              </div>
              <div className="fp-form-row">
                <input
                  aria-label="Enable Banking Application ID"
                  className="fp-input"
                  style={{ flex: 1 }}
                  placeholder="Optional App ID (leave blank to use shared enable_banking:app_id)"
                  value={instEnableAppId}
                  onChange={(e) => setInstEnableAppId(e.target.value)}
                />
                <input
                  aria-label="Enable Banking Session ID"
                  className="fp-input"
                  style={{ flex: 1 }}
                  placeholder="Optional Session ID (or click Authorize SCA after saving)"
                  value={instEnableSessionId}
                  onChange={(e) => setInstEnableSessionId(e.target.value)}
                />
              </div>
            </>
          )}
          {instConnector === 'plaid' && (
            <div className="fp-form-row">
              <select
                aria-label="Plaid Environment"
                className="fp-select"
                style={{ flex: 1 }}
                value={instPlaidEnv}
                onChange={(e) => setInstPlaidEnv(e.target.value === 'sandbox' ? 'sandbox' : 'production')}
              >
                <option value="production">Plaid Environment: Production (Live &amp; Free Trial Plan)</option>
                <option value="sandbox">Plaid Environment: Sandbox (Mock Test Data)</option>
              </select>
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
            <button type="submit" className="fp-btn fp-btn--primary" disabled={savingInst}>
              <Plus size={13} aria-hidden="true" />{' '}
              {savingInst ? 'Saving...' : editingInstId ? 'Save Changes' : 'Save'}
            </button>
          </div>
          <section
            aria-labelledby={linkingGuideHeadingId}
            className="fp-subpanel fp-linking-guide"
          >
            <div className="fp-card-header fp-guide-header">
              <h4 id={linkingGuideHeadingId} className="fp-guide-heading">
                <Info size={13} aria-hidden="true" /> Next Steps to Link: {linkingGuide.title}
              </h4>
              <span className="fp-badge fp-badge--readonly">{linkingGuide.postureBadge}</span>
            </div>
            <p className="fp-kpi-sub" style={{ margin: 0 }}>
              {linkingGuide.summary}
            </p>
            {linkingGuide.reservedSlugWarning && (
              <p className="fp-guide-note fp-guide-note--warn">
                {renderGuideSegments(linkingGuide.reservedSlugWarning)}
              </p>
            )}
            {linkingGuide.countryHint && (
              <p className="fp-guide-note">
                {renderGuideSegments(linkingGuide.countryHint)}
              </p>
            )}
            <ol className="fp-guide-steps">
              {linkingGuide.steps.map((step, idx) => (
                <li key={idx}>{renderGuideSegments(step)}</li>
              ))}
            </ol>
            {linkingGuide.safetyNote && (
              <p
                className={`fp-guide-note ${
                  linkingGuide.safetyNote.tone === 'warn' ? 'fp-guide-note--warn' : ''
                }`}
              >
                {renderGuideSegments(linkingGuide.safetyNote.segments)}
              </p>
            )}
            {(linkingGuide.keyringShortcuts.length > 0 ||
              (linkingGuide.setupLink && bridge.canOpenLinks)) && (
              <div className="fp-form-row fp-guide-actions">
                {linkingGuide.keyringShortcuts.map((sc) => {
                  const targetSlug = resolveKeyringShortcutSlug(sc, instId, editingInstId !== null);
                  const ariaTarget = targetSlug
                    ? `${targetSlug} field ${sc.field}`
                    : `field ${sc.field}`;
                  const ariaStatus =
                    sc.status === 'set'
                      ? ' (already set)'
                      : sc.status === 'stored'
                        ? ' (stored)'
                        : sc.optional
                          ? ' (optional)'
                          : '';
                  const visibleStatus =
                    sc.status === 'set'
                      ? ' (set)'
                      : sc.status === 'stored'
                        ? ' (stored)'
                        : sc.optional
                          ? ' (optional)'
                          : '';
                  return (
                    <button
                      key={`${sc.slugMode}:${sc.field}`}
                      type="button"
                      className="fp-btn"
                      aria-disabled={savingCredential || undefined}
                      aria-label={`Pre-fill OS Keyring for ${ariaTarget}${ariaStatus}`}
                      onClick={() => handlePreFillKeyring(sc)}
                    >
                      {sc.status === 'set' ? (
                        <CheckCircle2 size={12} aria-hidden="true" />
                      ) : (
                        <KeyRound size={12} aria-hidden="true" />
                      )}{' '}
                      Pre-fill: {sc.label}
                      {visibleStatus}
                    </button>
                  );
                })}
                {linkingGuide.setupLink && bridge.canOpenLinks && (
                  <button
                    type="button"
                    className="fp-btn"
                    onClick={() => handleOpenGuideLink(linkingGuide.setupLink!.url)}
                  >
                    <ExternalLink size={12} aria-hidden="true" /> {linkingGuide.setupLink.label}
                  </button>
                )}
              </div>
            )}
            {guideLinkError && linkingGuide.setupLink && bridge.canOpenLinks && (
              <div role="alert" className="fp-alert fp-alert--danger">
                {guideLinkError}
              </div>
            )}
          </section>
        </form>

        <form className="fp-card" aria-label="Store Credential in OS Keyring" onSubmit={handleStoreCredential}>
          <h3 className="fp-card-title">Store API Token in OS Keyring (Bypasses LLM)</h3>
          <p className="fp-kpi-sub" style={{ margin: 0 }}>
            Tokens and PEM keys entered or selected here go straight from this UI to your local OS Keyring via an app-only tool. The AI model never sees them. Choose a <code>*_pem</code> field (e.g. <code>private_key_pem</code>) to paste PEM text or select a <code>.pem</code> file.
          </p>
          <div className="fp-form-row">
            <input
              ref={credInstInputRef}
              aria-label="Credential Institution Slug"
              required
              readOnly={savingCredential}
              className="fp-input"
              placeholder="Institution slug (e.g. openbank_es)"
              value={credInst}
              onChange={(e) => setCredInst(e.target.value)}
            />
            <select
              aria-label="Credential Field Name"
              className="fp-select"
              value={credFieldMode}
              onChange={(e) => handleCredFieldSelectChange(e.target.value)}
            >
              {CREDENTIAL_FIELD_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
              <option value={CUSTOM_FIELD_OPTION}>Custom field...</option>
            </select>
            {credFieldMode === CUSTOM_FIELD_OPTION && (
              <input
                aria-label="Custom Credential Field Name"
                required
                readOnly={savingCredential}
                className="fp-input"
                placeholder="Custom field name (end with _pem for PEM mode)"
                value={customFieldDraft}
                onChange={(e) => setCustomFieldDraft(e.target.value)}
                onBlur={commitCustomField}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') commitCustomField();
                }}
              />
            )}
          </div>
          {isPemField ? (
            <>
              <div className="fp-form-row">
                <label
                  aria-busy={readingPemFile || undefined}
                  className={`fp-btn fp-file-btn${readingPemFile || savingCredential ? ' fp-file-btn--disabled' : ''}`}
                >
                  <input
                    ref={pemFileInputRef}
                    type="file"
                    accept=".pem,.key,.crt,.txt"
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
                {previousPemValue !== null && (
                  <button
                    type="button"
                    className="fp-btn"
                    aria-label="Undo PEM file replacement"
                    aria-disabled={savingCredential || undefined}
                    onClick={handleUndoPemReplace}
                  >
                    <RotateCcw size={12} aria-hidden="true" /> Undo
                  </button>
                )}
                {(credValue || pemFileMeta) && (
                  <button
                    type="button"
                    className="fp-btn"
                    aria-label="Clear PEM value"
                    aria-disabled={savingCredential || undefined}
                    onClick={handleClearPem}
                  >
                    <X size={12} aria-hidden="true" /> Clear
                  </button>
                )}
              </div>
              <div className="fp-form-row">
                <textarea
                  ref={credPemTextareaRef}
                  aria-label="Secret Value"
                  aria-invalid={credFeedback?.kind === 'error' ? true : undefined}
                  aria-describedby={
                    credFeedback?.kind === 'error'
                      ? credErrorId
                      : credFeedback
                        ? credStatusId
                        : undefined
                  }
                  required
                  readOnly={savingCredential}
                  rows={4}
                  autoComplete="off"
                  autoCapitalize="off"
                  autoCorrect="off"
                  spellCheck={false}
                  className="fp-input fp-input--mono"
                  style={{ flex: 1 }}
                  placeholder="Paste multi-line PEM block here, or click Select PEM File above (newlines preserved)"
                  value={credValue}
                  onChange={handlePemTextChange}
                />
                <button
                  type="submit"
                  className="fp-btn fp-btn--primary"
                  aria-disabled={readingPemFile || savingCredential || undefined}
                >
                  <KeyRound size={13} aria-hidden="true" /> {savingCredential ? 'Saving...' : 'Save to Keyring'}
                </button>
              </div>
            </>
          ) : (
            <div className="fp-form-row">
              <div className="fp-secret-input-wrap">
                <input
                  ref={credValueInputRef}
                  id={credValueInputId}
                  type={showCredSecret ? 'text' : 'password'}
                  aria-label="Secret Value"
                  aria-invalid={credFeedback?.kind === 'error' ? true : undefined}
                  aria-describedby={
                    credFeedback?.kind === 'error'
                      ? credErrorId
                      : credFeedback
                        ? credStatusId
                        : undefined
                  }
                  required
                  readOnly={savingCredential}
                  autoComplete="new-password"
                  autoCapitalize="off"
                  autoCorrect="off"
                  spellCheck={false}
                  data-1p-ignore="true"
                  data-lpignore="true"
                  className="fp-input fp-input--mono"
                  style={{ flex: 1, minWidth: 0 }}
                  placeholder="Secret token / URL"
                  value={credValue}
                  onChange={(e) => {
                    setCredValue(e.target.value);
                    if (credFeedback) setCredFeedback(null);
                  }}
                />
                <button
                  type="button"
                  className="fp-btn fp-btn--icon"
                  aria-label="Show secret"
                  aria-pressed={showCredSecret}
                  aria-controls={credValueInputId}
                  aria-disabled={savingCredential || undefined}
                  title="Show secret"
                  onClick={() => {
                    if (savingCredential) return;
                    setShowCredSecret((v) => !v);
                  }}
                >
                  {showCredSecret ? (
                    <EyeOff size={14} aria-hidden="true" />
                  ) : (
                    <Eye size={14} aria-hidden="true" />
                  )}
                </button>
              </div>
              <button
                type="submit"
                className="fp-btn fp-btn--primary"
                aria-disabled={savingCredential || undefined}
              >
                <KeyRound size={13} aria-hidden="true" /> {savingCredential ? 'Saving...' : 'Save to Keyring'}
              </button>
            </div>
          )}
          <div id={credStatusId} role="status" aria-atomic="true">
            {credFeedback && credFeedback.kind !== 'error' && (
              <div className={`fp-alert ${credFeedback.kind === 'warn' ? 'fp-alert--warn' : ''}`}>
                {credFeedback.text}
              </div>
            )}
          </div>
          {credFeedback && credFeedback.kind === 'error' && (
            <div id={credErrorId} role="alert" className="fp-alert fp-alert--danger">
              {credFeedback.text}
            </div>
          )}
        </form>
      </div>

      <BackupRestoreCard
        connections={connections}
        bridge={bridge}
        onRefresh={onRefresh}
        onBackupImported={async (mode) => {
          // Server clears pending OAuth/SCA/Plaid auth leases on all backup/credential imports,
          // so fully reset all interactive auth dialogs, seq refs, in-flight locks, and pasted inputs.
          resetEnableBankingAuthState();
          resetRobinhoodAuthState();
          resetPlaidLinkState();
          if (mode === 'full' || mode === 'connections_only') {
            setEditingInstId(null);
            editingInstIdRef.current = null;
            setConfirmDeleteInst(null);
            resetSyncHelperState();
          }
          if (onBackupImported) {
            await onBackupImported(mode);
          } else {
            await onRefresh();
          }
        }}
        onChecklistAction={handleChecklistAction}
      />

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
