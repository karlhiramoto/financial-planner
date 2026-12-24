import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  Copy,
  ExternalLink,
  Globe,
  Link2,
  Lock,
  Pencil,
  RefreshCw,
  Shield,
  Trash2,
  X,
} from 'lucide-react';
import {
  ConnectionsPayload,
  CredentialChecklistItem,
  HostBridge,
  InstitutionItem,
  PluginUpdateStatus,
  isSafeHttpUrl,
} from '../types';
import { errMsg } from '../lib/format';
import { getIsoCountryName } from '../lib/isoCountries';
import { BackupRestoreCard } from './BackupRestoreCard';
import { PluginUpdatesCard } from './PluginUpdatesCard';
import { CredentialForm } from './connections/CredentialForm';
import { DriveFoldersCard } from './connections/DriveFoldersCard';
import { EnableBankingAuthPanel } from './connections/EnableBankingAuthPanel';
import { IngestedDocumentsCard } from './connections/IngestedDocumentsCard';
import { InstitutionForm } from './connections/InstitutionForm';
import { PlaidLinkPanel } from './connections/PlaidLinkPanel';
import { RobinhoodAuthPanel } from './connections/RobinhoodAuthPanel';
import { useCredentialForm } from './connections/useCredentialForm';
import { useEnableBankingAuth } from './connections/useEnableBankingAuth';
import { getPresetCountryOptions, useInstitutionForm } from './connections/useInstitutionForm';
import { usePlaidLink } from './connections/usePlaidLink';
import { useRobinhoodAuth } from './connections/useRobinhoodAuth';
import type { ConnectionsFeedback } from './connections/types';
import { buildBrowserSyncPrompt, buildDriveSyncPrompt } from './institutionGuides';
import {
  CONSENT_WARN_DAYS,
  DEFAULT_INSTITUTION_SORT,
  INSTITUTION_SORT_COLUMNS,
  InstitutionSortState,
  daysUntilConsentExpiry,
  formatInstitutionAuthLabel,
  formatInstitutionFreshnessLabel,
  getNextInstitutionSort,
  normalizeInstitutionStatus,
  sortInstitutions,
} from './institutionTableSort';
import { LoadingCard } from './LoadingCard';

const NON_SYNCABLE_CONNECTOR_TYPES = new Set(['manual', 'sheets_bootstrap', 'teller']);

export type RowSyncMode = 'automated' | 'browser' | 'gdrive' | 'none';

export function getRowSyncMode(connectorType: string): RowSyncMode {
  const normalized = connectorType.trim().toLowerCase();
  if (normalized === 'browser_fallback') return 'browser';
  if (normalized === 'gdrive_folder') return 'gdrive';
  if (NON_SYNCABLE_CONNECTOR_TYPES.has(normalized)) return 'none';
  return 'automated';
}

interface Props {
  connections: ConnectionsPayload | null;
  bridge: HostBridge;
  /** Authoritative active data mode from App (updates immediately when switch_data_mode/load_demo_data succeeds). */
  dataMode?: 'demo' | 'live';
  /** Monotonic counter incremented by App whenever a mode switch or demo-to-demo reload succeeds on the server. */
  dataModeResetSeq?: number;
  /** True while App's switchDataMode (including top-level Retry) is in flight. */
  modeSwitching?: boolean;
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
  onRefresh: (options?: { recheckKeyring?: boolean }) => Promise<boolean | void>;
  onBackupImported?: (mode: 'full' | 'connections_only' | 'credentials_only') => Promise<void>;
  onPluginUpdateChange?: (next: PluginUpdateStatus) => void;
  onLoadDemo: () => Promise<void>;
  onSwitchToLive: () => Promise<void>;
}

export const ConnectionsTab: React.FC<Props> = ({
  connections,
  bridge,
  dataMode,
  dataModeResetSeq = 0,
  modeSwitching = false,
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
  onPluginUpdateChange,
  onLoadDemo,
  onSwitchToLive,
}) => {
  const [feedback, setFeedback] = useState<ConnectionsFeedback | null>(null);
  const feedbackRef = useRef<HTMLDivElement | null>(null);
  const [forceSync, setForceSync] = useState(false);
  const [busyAction, setBusyAction] = useState(false);
  const [instSort, setInstSort] = useState<InstitutionSortState>(DEFAULT_INSTITUTION_SORT);

  // Inline Delete Institution confirmation state (never uses window.confirm)
  const [confirmDeleteInst, setConfirmDeleteInst] = useState<InstitutionItem | null>(null);
  const [deleteCredsToo, setDeleteCredsToo] = useState(false);
  const [deletingInst, setDeletingInst] = useState(false);
  const deletingInstRef = useRef(false);
  const deletePanelHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const deleteTriggerRef = useRef<HTMLButtonElement | null>(null);

  // Inline Browser Sync & Drive sync command helper state (used in global view when canMessage is false)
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
  const [recheckingKeyring, setRecheckingKeyring] = useState(false);
  const recheckingKeyringRef = useRef(false);
  const recheckKeyringSeqRef = useRef(0);
  const pendingRecheckFocusRef = useRef<{
    seq: number;
    startMode: 'demo' | 'live';
    prevConnections: ConnectionsPayload | null;
  } | null>(null);
  const refreshConnectionsVoid = async () => {
    await onRefresh();
  };
  const effectiveDataMode: 'demo' | 'live' = dataMode ?? connections?.data_mode ?? 'live';
  const dataModeRef = useRef<'demo' | 'live'>(effectiveDataMode);
  dataModeRef.current = effectiveDataMode;
  const isModeSwitching = busyAction || modeSwitching;
  const modeSwitchingRef = useRef(false);
  modeSwitchingRef.current = isModeSwitching;

  const mountedRef = useRef(true);
  const institutionForm = useInstitutionForm({
    bridge,
    mountedRef,
    dataModeRef,
    modeSwitchingRef,
    setFeedback,
    onRefresh: refreshConnectionsVoid,
  });
  const {
    editingInstId,
    savingInst,
    instId,
    resetForDataModeSwitch,
    resetInstitutionFormIfEditing,
    remaskEnableSessionId,
    isSavingInstitution,
    leaveEditMode,
    loadInstitutionForEdit,
  } = institutionForm;

  const credentialForm = useCredentialForm({
    bridge,
    mountedRef,
    setFeedback,
    onRefresh: refreshConnectionsVoid,
    instId,
    editingInstId,
  });
  const { savingCredential, setShowCredSecret, handlePreFillKeyring, prefillCredentialFromChecklist } = credentialForm;
  const enableBankingAuth = useEnableBankingAuth({
    bridge,
    mountedRef,
    setFeedback,
    feedbackRef,
    onRefresh: refreshConnectionsVoid,
  });
  const { authTargetIdRef, authPanelHeadingRef, resetEnableBankingAuthState, openEnableBankingAuthPanel } =
    enableBankingAuth;
  const robinhoodAuth = useRobinhoodAuth({
    bridge,
    mountedRef,
    setFeedback,
    feedbackRef,
    onRefresh: refreshConnectionsVoid,
  });
  const { rhAuthTargetIdRef, rhAuthPanelHeadingRef, resetRobinhoodAuthState, openRobinhoodAuthPanel } =
    robinhoodAuth;
  const plaidLink = usePlaidLink({
    bridge,
    connections,
    mountedRef,
    setFeedback,
    feedbackRef,
    onRefresh: refreshConnectionsVoid,
  });
  const { plaidTargetIdRef, plaidPanelHeadingRef, resetPlaidLinkState, openPlaidLinkPanel } = plaidLink;

  const resetSyncHelperState = () => {
    syncHelperCopySeqRef.current += 1;
    setSyncHelperTarget(null);
    setSyncHelperCopyNotice(null);
    syncHelperTriggerRef.current = null;
  };

  useEffect(() => {
    setShowCredSecret(false);
    // Reset mode-scoped forms and OAuth panels when switching Live <-> Demo mode or reloading Demo
    resetForDataModeSwitch();
    resetEnableBankingAuthState();
    resetRobinhoodAuthState();
    resetPlaidLinkState();
    resetSyncHelperState();
    driveSyncSeqRef.current += 1;
    driveSyncPendingRef.current = false;
    setDriveSyncPending(false);
    recheckKeyringSeqRef.current += 1;
    recheckingKeyringRef.current = false;
    pendingRecheckFocusRef.current = null;
    setRecheckingKeyring(false);
  }, [
    effectiveDataMode,
    dataModeResetSeq,
    setShowCredSecret,
    resetForDataModeSwitch,
    resetEnableBankingAuthState,
    resetRobinhoodAuthState,
    resetPlaidLinkState,
  ]);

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

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const keyringStatus = connections?.keyring_status ?? null;
  const keyringUnavailable =
    effectiveDataMode === 'live' && Boolean(keyringStatus && !keyringStatus.available);
  const isKeyringLocked = keyringUnavailable && keyringStatus?.state === 'locked';
  const keyringUnavailableState: 'locked' | 'unavailable' | false = keyringUnavailable
    ? isKeyringLocked
      ? 'locked'
      : 'unavailable'
    : false;
  const keyringUnavailableBadgeLabel = isKeyringLocked ? 'Keyring Locked' : 'Keyring Unavailable';

  // Post-commit focus handoff after Re-check Keyring unlocks and unmounts the warning banner:
  // Only restore focus to the status banner if focus was actually dropped on unmount (never steal focus
  // from another control the user moved to during a slow check, and disarm if a refresh commits still locked).
  useEffect(() => {
    const intent = pendingRecheckFocusRef.current;
    if (!intent) return;
    if (
      recheckKeyringSeqRef.current !== intent.seq ||
      dataModeRef.current !== intent.startMode ||
      !feedback
    ) {
      pendingRecheckFocusRef.current = null;
      return;
    }
    if (!keyringUnavailable) {
      pendingRecheckFocusRef.current = null;
      if (document.activeElement === document.body || document.activeElement === null) {
        feedbackRef.current?.focus();
      }
    } else if (connections !== intent.prevConnections) {
      pendingRecheckFocusRef.current = null;
    }
  }, [feedback, keyringUnavailable, connections]);

  const { sortedInstitutions, sortReferenceNowMs } = useMemo(() => {
    const nowMs = Date.now();
    return {
      sortedInstitutions: sortInstitutions(
        connections?.institutions ?? [],
        instSort,
        nowMs,
        keyringUnavailableState,
      ),
      sortReferenceNowMs: nowMs,
    };
  }, [connections?.institutions, instSort, keyringUnavailableState]);

  const visibleSyncCountries = useMemo(() => {
    const institutions = connections?.institutions ?? [];
    const activeCodes = new Set<string>();
    for (const inst of institutions) {
      const code = (inst.country_group || '').trim().toUpperCase();
      if (code) activeCodes.add(code);
    }
    if (syncingCountry) {
      const inFlight = syncingCountry.trim().toUpperCase();
      if (inFlight) activeCodes.add(inFlight);
    }
    if (activeCodes.size === 0) return [];

    const configuredEntries = Object.entries(connections?.country_groups ?? {});
    const configuredLabelByCode = new Map<string, string>();
    const ordered: Array<{ code: string; label: string | null }> = [];
    const seen = new Set<string>();

    for (const [rawCode, grp] of configuredEntries) {
      const code = rawCode.trim().toUpperCase();
      if (!code) continue;
      const lbl = (grp?.label || '').trim();
      if (lbl && !configuredLabelByCode.has(code)) {
        configuredLabelByCode.set(code, lbl);
      }
      if (activeCodes.has(code) && !seen.has(code)) {
        seen.add(code);
        ordered.push({
          code,
          label: lbl || getIsoCountryName(code),
        });
      }
    }

    const extraCodes = Array.from(activeCodes)
      .filter((code) => !seen.has(code))
      .sort((a, b) => a.localeCompare(b));
    for (const code of extraCodes) {
      seen.add(code);
      ordered.push({
        code,
        label: configuredLabelByCode.get(code) || getIsoCountryName(code),
      });
    }
    return ordered;
  }, [connections?.institutions, connections?.country_groups, syncingCountry]);

  if (!connections) {
    return <LoadingCard message="Loading connections & sync status..." />;
  }

  const handleRecheckKeyring = async () => {
    if (!canSync || recheckingKeyringRef.current || modeSwitchingRef.current) return;
    const seq = ++recheckKeyringSeqRef.current;
    const startMode = dataModeRef.current;
    const prevConnections = connections;
    recheckingKeyringRef.current = true;
    pendingRecheckFocusRef.current = null;
    setRecheckingKeyring(true);
    setFeedback(null);
    try {
      const refreshed = await onRefresh({ recheckKeyring: true });
      if (
        refreshed !== false &&
        mountedRef.current &&
        recheckKeyringSeqRef.current === seq &&
        dataModeRef.current === startMode
      ) {
        pendingRecheckFocusRef.current = { seq, startMode, prevConnections };
        setFeedback({ kind: 'status', text: 'Re-checked OS Keyring status.' });
      }
    } catch (err) {
      if (mountedRef.current && recheckKeyringSeqRef.current === seq && dataModeRef.current === startMode) {
        setFeedback({ kind: 'error', text: `Could not re-check OS Keyring: ${errMsg(err)}` });
      }
    } finally {
      if (recheckKeyringSeqRef.current === seq) {
        recheckingKeyringRef.current = false;
        if (mountedRef.current) setRecheckingKeyring(false);
      }
    }
  };

  const runCountrySync = async (country: string, triggerEl: HTMLButtonElement | null) => {
    setFeedback(null);
    await onSyncCountry(country, forceSync, triggerEl);
  };

  const runInstitutionSync = async (institutionId: string, triggerEl: HTMLButtonElement | null) => {
    if (!onSyncInstitution) return;
    setFeedback(null);
    await onSyncInstitution(institutionId, forceSync, triggerEl);
  };

  const startEditInstitution = (inst: InstitutionItem) => {
    loadInstitutionForEdit(inst, getPresetCountryOptions(connections?.country_groups));
    setConfirmDeleteInst(null);
    resetEnableBankingAuthState();
    resetRobinhoodAuthState();
    resetPlaidLinkState();
    resetSyncHelperState();
    setFeedback(null);
  };

  const openDeleteConfirm = (inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
    deleteTriggerRef.current = triggerEl;
    setConfirmDeleteInst(inst);
    setDeleteCredsToo(false);
    resetEnableBankingAuthState();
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
      resetInstitutionFormIfEditing(target.id);
      if (authTargetIdRef.current === target.id) {
        resetEnableBankingAuthState();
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
    openEnableBankingAuthPanel(inst, triggerEl);
    setConfirmDeleteInst(null);
    resetRobinhoodAuthState();
    resetPlaidLinkState();
    resetSyncHelperState();
    queueMicrotask(() => authPanelHeadingRef.current?.focus());
  };

  const openRobinhoodAuth = (inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
    openRobinhoodAuthPanel(inst, triggerEl);
    setConfirmDeleteInst(null);
    resetEnableBankingAuthState();
    resetPlaidLinkState();
    resetSyncHelperState();
    queueMicrotask(() => rhAuthPanelHeadingRef.current?.focus());
  };

  const openPlaidLink = (inst: InstitutionItem, triggerEl: HTMLButtonElement | null) => {
    openPlaidLinkPanel(inst, triggerEl);
    setConfirmDeleteInst(null);
    resetEnableBankingAuthState();
    resetRobinhoodAuthState();
    resetSyncHelperState();
    queueMicrotask(() => plaidPanelHeadingRef.current?.focus());
  };

  const handleChecklistAction = (item: CredentialChecklistItem) => {
    if (!connections) return;
    if (item.action_type === 'prefill_keyring') {
      prefillCredentialFromChecklist(item);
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
    if (modeSwitchingRef.current || isSavingInstitution()) return;
    modeSwitchingRef.current = true;
    setShowCredSecret(false);
    remaskEnableSessionId();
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
      modeSwitchingRef.current = modeSwitching;
      setBusyAction(false);
    }
  };

  const handleLiveSwitch = async () => {
    if (modeSwitchingRef.current || isSavingInstitution()) return;
    modeSwitchingRef.current = true;
    setShowCredSecret(false);
    remaskEnableSessionId();
    setBusyAction(true);
    setFeedback(null);
    try {
      await onSwitchToLive();
      setFeedback({ kind: 'status', text: 'Switched back to your private live ledger.' });
    } catch (err) {
      setFeedback({ kind: 'error', text: `Live switch failed: ${errMsg(err)}` });
    } finally {
      modeSwitchingRef.current = modeSwitching;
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
    resetEnableBankingAuthState();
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
    const label = mode === 'browser' ? 'Browser sync command' : 'Drive sync command';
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

  return (
    <>
      {keyringUnavailable && keyringStatus && (
        <div
          data-testid="keyring-status-banner"
          className="fp-alert fp-alert--warn fp-alert--row"
        >
          <div
            role="alert"
            aria-atomic="true"
            className="fp-alert-body"
            style={{ flex: '1 1 200px', minWidth: 0 }}
          >
            <Lock size={15} aria-hidden="true" className="fp-alert-icon" />
            <div>
              <div style={{ fontWeight: 600 }}>
                {isKeyringLocked ? 'OS Keyring Locked' : 'OS Keyring Unavailable'} ({keyringStatus.backend})
              </div>
              <div>
                {keyringStatus.reason ||
                  (isKeyringLocked
                    ? 'Saved bank and broker credentials cannot be read or saved until your OS Keyring is unlocked.'
                    : 'Saved bank and broker credentials cannot be read or saved while your OS Keyring service is unavailable.')}{' '}
                Local ledger analytics, statement imports, and Demo Mode remain available.
              </div>
              {keyringStatus.unlock_hint && (
                <div className="fp-kpi-sub" style={{ marginTop: 4 }}>
                  {keyringStatus.unlock_hint}
                </div>
              )}
            </div>
          </div>
          <div className="fp-controls">
            <button
              type="button"
              className="fp-btn"
              disabled={!canSync || isModeSwitching}
              aria-disabled={recheckingKeyring ? 'true' : undefined}
              aria-busy={recheckingKeyring || undefined}
              title={
                !canSync
                  ? 'Server tools are unavailable in this host — refresh from chat or reconnect the MCP server.'
                  : isModeSwitching
                    ? 'Switching data mode — please wait.'
                    : recheckingKeyring
                      ? 'Re-checking OS Keyring status…'
                      : undefined
              }
              onClick={() => void handleRecheckKeyring()}
            >
              <RefreshCw size={12} aria-hidden="true" className={recheckingKeyring ? 'fp-spin' : undefined} />{' '}
              {recheckingKeyring ? 'Checking…' : 'Re-check Keyring'}
            </button>
          </div>
        </div>
      )}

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
          {visibleSyncCountries.length === 0 ? (
            <span className="fp-kpi-sub">
              No institutions configured yet. Add an institution below to enable country sync.
            </span>
          ) : (
            <>
              {visibleSyncCountries.map(({ code, label }) => {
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
                    {isSyncingThis
                      ? `Syncing ${code}...`
                      : label
                        ? `Sync ${code} (${label})`
                        : `Sync ${code}`}
                  </button>
                );
              })}
              <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <input type="checkbox" checked={forceSync} onChange={(e) => setForceSync(e.target.checked)} />
                Force refresh (&lt;24h)
              </label>
            </>
          )}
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

      <DriveFoldersCard
        folders={connections.gdrive_folders}
        bridge={bridge}
        driveSyncPending={driveSyncPending}
        onSyncDriveStatements={handleTriggerDriveSyncChat}
        setFeedback={setFeedback}
        onRefresh={refreshConnectionsVoid}
      />

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">Linked Financial Institutions ({connections.institutions.length})</h3>
          <div className="fp-form-row">
            {connections.shared_enable_banking && (
              <span
                className={`fp-badge ${connections.shared_enable_banking.ready ? 'fp-badge--ok' : 'fp-badge--warn'}`}
                title={
                  keyringUnavailable && !connections.shared_enable_banking.ready
                    ? isKeyringLocked
                      ? 'OS Keyring is locked — unlock your system keyring to verify shared Enable Banking credentials.'
                      : 'OS Keyring is unavailable — start or configure your OS keyring service to verify shared Enable Banking credentials.'
                    : "Store private_key_pem and app_id once under slug 'enable_banking' to share across all EU PSD2 banks."
                }
              >
                Shared Enable Banking Key:{' '}
                {connections.shared_enable_banking.ready
                  ? 'Ready'
                  : keyringUnavailable
                    ? keyringUnavailableBadgeLabel
                    : 'Not Set'}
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
                    : keyringUnavailable
                      ? keyringUnavailableBadgeLabel
                      : 'Not Set';
              return (
                <span
                  className={`fp-badge ${badgeClass}`}
                  title={
                    keyringUnavailable && !sp.ready && !sp.sandbox_ready && !(hasAnyStored && hasInvalidStored)
                      ? isKeyringLocked
                        ? 'OS Keyring is locked — unlock your system keyring to verify shared Plaid credentials.'
                        : 'OS Keyring is unavailable — start or configure your OS keyring service to verify shared Plaid credentials.'
                      : "Store client_id and secret once under slug 'plaid' to share across all US/CA Plaid banks."
                  }
                >
                  Shared Plaid Key: {badgeLabel}
                </span>
              );
            })()}
            {connections.data_mode === 'demo' && (
              <button
                type="button"
                className="fp-btn fp-btn--primary"
                disabled={isModeSwitching || savingInst}
                onClick={handleLiveSwitch}
              >
                Switch to Live Ledger
              </button>
            )}
            <button
              type="button"
              className="fp-btn"
              disabled={isModeSwitching || savingInst}
              onClick={handleDemoSwitch}
            >
              {isModeSwitching ? 'Switching...' : 'Load Isolated Demo Data'}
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
                      <span
                        className={`fp-badge ${
                          inst.has_credentials
                            ? 'fp-badge--ok'
                            : inst.connector_type === 'gdrive_folder' && keyringUnavailable
                              ? ''
                              : 'fp-badge--warn'
                        }`}
                        title={
                          !inst.has_credentials && keyringUnavailable
                            ? inst.connector_type === 'gdrive_folder'
                              ? isKeyringLocked
                                ? 'Google Drive plugin sync remains available; unlock your system keyring to verify optional standalone Drive OAuth credentials.'
                                : 'Google Drive plugin sync remains available; start or configure your OS keyring service to verify optional standalone Drive OAuth credentials.'
                              : isKeyringLocked
                                ? 'OS Keyring is locked — unlock your system keyring to verify saved credentials.'
                                : 'OS Keyring is unavailable — start or configure your OS keyring service to verify saved credentials.'
                            : undefined
                        }
                      >
                        {formatInstitutionAuthLabel(inst, keyringUnavailableState)}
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
                                      ? `Send browser sync workflow for ${inst.name} to chat`
                                      : `Show browser sync command and portal launcher for ${inst.name}`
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

        <EnableBankingAuthPanel
          auth={enableBankingAuth}
          canOpenLinks={bridge.canOpenLinks}
          onOpenExternal={handleOpenExternal}
        />

        <RobinhoodAuthPanel auth={robinhoodAuth} canOpenLinks={bridge.canOpenLinks} />

        <PlaidLinkPanel link={plaidLink} canOpenLinks={bridge.canOpenLinks} />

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
                      <Globe size={13} aria-hidden="true" /> Guided Browser Sync:{' '}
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
                  helperMode === 'browser' ? 'Browser sync command' : 'Google Drive sync command'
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
                  {helperMode === 'browser' ? 'Copy Browser Sync Command' : 'Copy Sync Command'}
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
        <InstitutionForm
          form={institutionForm}
          connections={connections}
          canOpenLinks={bridge.canOpenLinks}
          modeSwitching={isModeSwitching}
          savingCredential={savingCredential}
          keyringUnavailableState={keyringUnavailableState}
          handlePreFillKeyring={handlePreFillKeyring}
        />

        <CredentialForm
          form={credentialForm}
          keyringStatus={keyringStatus}
          dataMode={effectiveDataMode}
        />
      </div>

      <BackupRestoreCard
        connections={connections}
        dataMode={effectiveDataMode}
        bridge={bridge}
        onRefresh={refreshConnectionsVoid}
        onBackupImported={async (mode) => {
          // Server clears pending OAuth/SCA/Plaid auth leases on all backup/credential imports,
          // so fully reset all interactive auth dialogs, seq refs, in-flight locks, and pasted inputs.
          resetEnableBankingAuthState();
          resetRobinhoodAuthState();
          resetPlaidLinkState();
          remaskEnableSessionId();
          if (mode === 'full' || mode === 'connections_only') {
            leaveEditMode();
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

      <IngestedDocumentsCard
        documents={connections.recent_documents}
        statusCounts={connections.document_status_counts}
        bridge={bridge}
        canCallServerTools={canSync}
        dataModeResetSeq={dataModeResetSeq}
        modeSwitching={isModeSwitching}
        canOpenLinks={bridge.canOpenLinks}
        onOpenExternal={handleOpenExternal}
        onRefresh={refreshConnectionsVoid}
      />

      <PluginUpdatesCard
        pluginUpdate={connections.plugin_update}
        bridge={bridge}
        dataMode={dataMode ?? connections.data_mode}
        dataModeResetSeq={dataModeResetSeq}
        modeSwitching={isModeSwitching}
        canCallServerTools={canSync}
        syncPending={syncPending || syncingCountry !== null || syncingInstitutionId !== null}
        onOpenExternal={handleOpenExternal}
        onUpdateStatusChange={onPluginUpdateChange}
      />
    </>
  );
};
