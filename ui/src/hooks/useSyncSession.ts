/**
 * Sync session state for the dashboard: the sticky Sync Status drawer, country and
 * single-institution `sync_sources` runs, the pending-request gate, and guided Browser Sync
 * handoffs to chat. Moved verbatim from `App.tsx`; App passes in the refs it shares with
 * other features (connection, data mode, currency, active tab, tab fetcher).
 */
import { useCallback, useMemo, useRef, useState, type RefObject } from 'react';
import { buildBrowserSyncPrompt } from '../components/institutionGuides';
import { parseSyncResponse } from '../components/SyncStatusDrawer';
import { errMsg } from '../lib/format';
import type {
  ConnectionsPayload,
  CurrencyCode,
  HostBridge,
  SyncSessionState,
  SyncTargetPreview,
  TabId,
} from '../types';

export interface UseSyncSessionOptions {
  bridge: HostBridge;
  connections: ConnectionsPayload | null;
  mountedRef: RefObject<boolean>;
  connectedRef: RefObject<boolean>;
  serverToolsAvailableRef: RefObject<boolean>;
  dataModeRef: RefObject<'demo' | 'live'>;
  currencyRef: RefObject<CurrencyCode>;
  currencyInitializedRef: RefObject<boolean>;
  activeTabRef: RefObject<TabId>;
  connectionsRef: RefObject<ConnectionsPayload | null>;
  /** App's current tab fetcher; called after a sync to reload the active tab. */
  fetchTabStateRef: RefObject<(tab: TabId, ccy: CurrencyCode | null) => Promise<unknown>>;
  /** Focus target when the drawer is dismissed after its Sync trigger has left the page. */
  refreshButtonRef: RefObject<HTMLButtonElement | null>;
  /** Shows drawer Browser Sync failures in App's action error banner. */
  setErrorBanner: (banner: { message: string; source: 'action' }) => void;
}

export function useSyncSession({
  bridge,
  connections,
  mountedRef,
  connectedRef,
  serverToolsAvailableRef,
  dataModeRef,
  currencyRef,
  currencyInitializedRef,
  activeTabRef,
  connectionsRef,
  fetchTabStateRef,
  refreshButtonRef,
  setErrorBanner,
}: UseSyncSessionOptions) {
  const [syncSession, setSyncSession] = useState<SyncSessionState | null>(null);
  const [syncDrawerExpanded, setSyncDrawerExpanded] = useState<boolean>(true);
  const [isSyncRequestPending, setIsSyncRequestPending] = useState<boolean>(false);
  const [browserSyncPendingId, setBrowserSyncPendingId] = useState<string | null>(null);
  const [drawerBrowserSyncNotice, setDrawerBrowserSyncNotice] = useState<string | null>(null);
  const browserSyncPendingRef = useRef<string | null>(null);
  const browserSyncSeqRef = useRef<number>(0);
  const syncSeqRef = useRef<number>(0);
  const syncSessionRunningRef = useRef<boolean>(false);
  const pendingSyncCountRef = useRef<number>(0);
  const syncTriggerRef = useRef<HTMLButtonElement | null>(null);

  const clearSyncSession = useCallback(() => {
    syncSeqRef.current += 1;
    syncSessionRunningRef.current = false;
    syncTriggerRef.current = null;
    browserSyncSeqRef.current += 1;
    browserSyncPendingRef.current = null;
    if (mountedRef.current) {
      setSyncSession(null);
      setBrowserSyncPendingId(null);
      setDrawerBrowserSyncNotice(null);
    }
  }, [mountedRef]);

  const executeSyncRequest = useCallback(
    async ({
      scopeType,
      country,
      countryLabel,
      institutionId,
      institutionName,
      force,
      ipPreflightEnabled,
      targets,
      toolArgs,
      triggerEl,
    }: {
      scopeType: 'country' | 'institution';
      country: string;
      countryLabel: string;
      institutionId: string | null;
      institutionName: string | null;
      force: boolean;
      ipPreflightEnabled: boolean;
      targets: SyncTargetPreview[];
      toolArgs: Record<string, unknown>;
      triggerEl?: HTMLButtonElement | null;
    }) => {
      if (!connectedRef.current || !serverToolsAvailableRef.current) {
        const now = Date.now();
        const seq = ++syncSeqRef.current;
        syncSessionRunningRef.current = false;
        syncTriggerRef.current = triggerEl ?? null;
        setSyncSession({
          id: seq,
          phase: 'error',
          scopeType,
          country,
          countryLabel,
          institutionId,
          institutionName,
          force,
          ipPreflightEnabled,
          startedAtMs: now,
          finishedAtMs: now,
          targets: [],
          overallStatus: null,
          detectedIpCountry: null,
          results: [],
          errorMessage: !connectedRef.current
            ? 'Sync unavailable: dashboard is not connected to the MCP host.'
            : 'Sync unavailable: host server tools are disabled.',
        });
        setSyncDrawerExpanded(true);
        return;
      }

      const seq = ++syncSeqRef.current;
      const startMode = dataModeRef.current;
      const startedAtMs = Date.now();
      let shouldRefresh = false;

      pendingSyncCountRef.current += 1;
      try {
        setIsSyncRequestPending(true);
        setDrawerBrowserSyncNotice(null);
        syncSessionRunningRef.current = true;
        syncTriggerRef.current = triggerEl ?? null;

        setSyncSession({
          id: seq,
          phase: 'running',
          scopeType,
          country,
          countryLabel,
          institutionId,
          institutionName,
          force,
          ipPreflightEnabled,
          startedAtMs,
          finishedAtMs: null,
          targets,
          overallStatus: null,
          detectedIpCountry: null,
          results: [],
          errorMessage: null,
        });
        setSyncDrawerExpanded(true);

        const res = await bridge.callServerTool('sync_sources', toolArgs);
        if (!mountedRef.current || syncSeqRef.current !== seq || dataModeRef.current !== startMode) {
          return;
        }
        // The server call resolved and may have already mutated the local ledger even if
        // the response payload is incomplete/prose-only, so always refresh the active tab.
        shouldRefresh = true;
        const parsed = parseSyncResponse(res);
        const finishedAtMs = Date.now();
        syncSessionRunningRef.current = false;
        setSyncSession((prev) =>
          prev && prev.id === seq
            ? {
                ...prev,
                phase: 'completed',
                finishedAtMs,
                overallStatus: parsed.overallStatus,
                detectedIpCountry: parsed.detectedIpCountry,
                results: parsed.results,
                errorMessage: null,
              }
            : prev,
        );
      } catch (err) {
        if (!mountedRef.current || syncSeqRef.current !== seq || dataModeRef.current !== startMode) {
          return;
        }
        const finishedAtMs = Date.now();
        syncSessionRunningRef.current = false;
        setSyncSession((prev) =>
          prev && prev.id === seq
            ? {
                ...prev,
                phase: 'error',
                finishedAtMs,
                errorMessage: errMsg(err),
              }
            : prev,
        );
      } finally {
        pendingSyncCountRef.current = Math.max(0, pendingSyncCountRef.current - 1);
        if (pendingSyncCountRef.current === 0 && mountedRef.current) {
          setIsSyncRequestPending(false);
        }
        if (syncSeqRef.current === seq) {
          syncSessionRunningRef.current = false;
        }
      }

      if (
        shouldRefresh &&
        mountedRef.current &&
        syncSeqRef.current === seq &&
        dataModeRef.current === startMode
      ) {
        const effectiveCcy = currencyInitializedRef.current ? currencyRef.current : null;
        await fetchTabStateRef.current(activeTabRef.current, effectiveCcy);
      }
    },
    [
      bridge,
      mountedRef,
      connectedRef,
      serverToolsAvailableRef,
      dataModeRef,
      currencyRef,
      currencyInitializedRef,
      activeTabRef,
      fetchTabStateRef,
    ],
  );

  const handleRunCountrySync = useCallback(
    async (country: string, force: boolean, triggerEl?: HTMLButtonElement | null) => {
      if (pendingSyncCountRef.current > 0) {
        return;
      }
      const conn = connectionsRef.current;
      const countryCode = country.trim();
      const countryUpper = countryCode.toUpperCase();
      const matchedGroupEntry = Object.entries(conn?.country_groups ?? {}).find(
        ([code]) => code.trim().toUpperCase() === countryUpper,
      );
      const countryLabel = matchedGroupEntry?.[1]?.label ?? countryCode;
      const ipPreflightEnabled = Boolean(conn?.ip_preflight_enabled);
      const targets: SyncTargetPreview[] = (conn?.institutions ?? [])
        .filter((inst) => inst.enabled && inst.country_group.trim().toUpperCase() === countryUpper)
        .map((inst) => ({
          institution_id: inst.id,
          name: inst.name,
          connector_type: inst.connector_type,
          is_fresh_24h: inst.is_fresh_24h,
          require_vpn_match: inst.require_vpn_match,
          has_credentials: inst.has_credentials,
        }));

      await executeSyncRequest({
        scopeType: 'country',
        country: countryCode,
        countryLabel,
        institutionId: null,
        institutionName: null,
        force,
        ipPreflightEnabled,
        targets,
        toolArgs: { country: countryCode, force },
        triggerEl,
      });
    },
    [connectionsRef, executeSyncRequest],
  );

  const handleRunInstitutionSync = useCallback(
    async (institutionId: string, force: boolean, triggerEl?: HTMLButtonElement | null) => {
      if (pendingSyncCountRef.current > 0) {
        return;
      }
      const conn = connectionsRef.current;
      const inst = conn?.institutions.find((item) => item.id === institutionId);
      if (!inst || !inst.enabled) {
        return;
      }
      const countryCode = inst.country_group.trim();
      const countryUpper = countryCode.toUpperCase();
      const matchedGroupEntry = Object.entries(conn?.country_groups ?? {}).find(
        ([code]) => code.trim().toUpperCase() === countryUpper,
      );
      const countryLabel = matchedGroupEntry?.[1]?.label ?? countryCode;
      const ipPreflightEnabled = Boolean(conn?.ip_preflight_enabled);
      const targets: SyncTargetPreview[] = [
        {
          institution_id: inst.id,
          name: inst.name,
          connector_type: inst.connector_type,
          is_fresh_24h: inst.is_fresh_24h,
          require_vpn_match: inst.require_vpn_match,
          has_credentials: inst.has_credentials,
        },
      ];

      await executeSyncRequest({
        scopeType: 'institution',
        country: countryCode,
        countryLabel,
        institutionId: inst.id,
        institutionName: inst.name,
        force,
        ipPreflightEnabled,
        targets,
        toolArgs: { institution_ids: [inst.id], force },
        triggerEl,
      });
    },
    [connectionsRef, executeSyncRequest],
  );

  const handleDismissSyncDrawer = useCallback(() => {
    if (syncSessionRunningRef.current) return;
    setSyncSession(null);
    setDrawerBrowserSyncNotice(null);
    const trigger = syncTriggerRef.current;
    syncTriggerRef.current = null;
    queueMicrotask(() => {
      if (trigger && trigger.isConnected && !trigger.disabled) {
        trigger.focus();
      } else {
        refreshButtonRef.current?.focus();
      }
    });
  }, [refreshButtonRef]);

  const handleStartBrowserSync = useCallback(
    async (
      institutionId: string,
    ): Promise<{ ok: boolean; name?: string; error?: string; ignored?: boolean }> => {
      if (!bridge.canMessage) return { ok: false, ignored: true };
      if (browserSyncPendingRef.current !== null) return { ok: false, ignored: true };
      const conn = connectionsRef.current;
      const inst = conn?.institutions.find((item) => item.id === institutionId);
      if (!inst || !inst.enabled || inst.connector_type !== 'browser_fallback') {
        return {
          ok: false,
          name: inst?.name,
          error: 'Institution is disabled or no longer configured for Browser Sync.',
        };
      }
      const seq = ++browserSyncSeqRef.current;
      const startMode = dataModeRef.current;
      browserSyncPendingRef.current = inst.id;
      setBrowserSyncPendingId(inst.id);
      setDrawerBrowserSyncNotice(null);
      try {
        await bridge.sendMessage(buildBrowserSyncPrompt(inst, conn?.imports_dir));
        if (!mountedRef.current || browserSyncSeqRef.current !== seq || dataModeRef.current !== startMode) {
          return { ok: false, ignored: true };
        }
        return { ok: true, name: inst.name };
      } catch (err) {
        if (!mountedRef.current || browserSyncSeqRef.current !== seq || dataModeRef.current !== startMode) {
          return { ok: false, ignored: true };
        }
        return {
          ok: false,
          name: inst.name,
          error: errMsg(err),
        };
      } finally {
        if (browserSyncSeqRef.current === seq) {
          browserSyncPendingRef.current = null;
          if (mountedRef.current) {
            setBrowserSyncPendingId(null);
          }
        }
      }
    },
    [bridge, connectionsRef, dataModeRef, mountedRef],
  );

  const handleDrawerBrowserSync = useCallback(
    async (institutionId: string) => {
      const res = await handleStartBrowserSync(institutionId);
      if (res.ignored) return;
      if (res.ok) {
        setDrawerBrowserSyncNotice(`Requested guided browser sync for ${res.name} in chat.`);
      } else {
        setErrorBanner({
          message: res.name
            ? `Could not trigger browser sync for ${res.name}: ${res.error}`
            : `Could not trigger browser sync: ${res.error}`,
          source: 'action',
        });
      }
    },
    [handleStartBrowserSync, setErrorBanner],
  );

  const browserSyncEligibleIds = useMemo<ReadonlySet<string>>(() => {
    const ids = new Set<string>();
    for (const inst of connections?.institutions ?? []) {
      if (inst.enabled && inst.connector_type === 'browser_fallback') {
        ids.add(inst.id);
      }
    }
    return ids;
  }, [connections]);

  const institutionNames = useMemo<Record<string, string>>(() => {
    const map: Record<string, string> = {};
    for (const inst of connections?.institutions ?? []) {
      map[inst.id] = inst.name;
    }
    return map;
  }, [connections]);

  const institutionConnectors = useMemo<Record<string, string>>(() => {
    const map: Record<string, string> = {};
    for (const inst of connections?.institutions ?? []) {
      map[inst.id] = inst.connector_type;
    }
    return map;
  }, [connections]);

  return {
    syncSession,
    syncDrawerExpanded,
    setSyncDrawerExpanded,
    isSyncRequestPending,
    browserSyncPendingId,
    drawerBrowserSyncNotice,
    clearSyncSession,
    handleRunCountrySync,
    handleRunInstitutionSync,
    handleDismissSyncDrawer,
    handleStartBrowserSync,
    handleDrawerBrowserSync,
    browserSyncEligibleIds,
    institutionNames,
    institutionConnectors,
  };
}
