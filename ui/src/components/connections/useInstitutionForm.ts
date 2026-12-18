/**
 * State and handlers for the Connections tab's Add / Edit Institution form, moved from
 * ConnectionsTab: the form fields (including the masked Enable Banking `session_id` toggle),
 * the edit prefill from an institution's config, the save through `app_add_institution`
 * (a create, or an update that sends only changed config keys, gated on mount and `dataModeRef`),
 * and the linking guide's setup-link opener. Coupled state/ref transitions stay encapsulated
 * behind semantic helpers (`resetInstitutionForm`, `resetForDataModeSwitch`,
 * `resetInstitutionFormIfEditing`, `leaveEditMode`, `loadInstitutionForEdit`,
 * `handleConnectorChange`, `handleCountryChange`). ConnectionsTab still closes the other panels
 * and clears its banner when an edit starts, resets the form on data-mode switch or when the
 * edited institution is deleted, and exits edit mode after a backup restore.
 */
import React, { useCallback, useRef, useState, type RefObject } from 'react';
import { errMsg } from '../../lib/format';
import { isValidIsoCountryCode } from '../../lib/isoCountries';
import type { HostBridge, InstitutionItem } from '../../types';
import type { ConnectionsFeedback } from './types';

export const OTHER_COUNTRY_OPTION = '__OTHER__';

export function getPresetCountryOptions(
  countryGroups?: Record<string, unknown> | null,
): string[] {
  const configured = Object.keys(countryGroups || {})
    .map((c) => c.trim().toUpperCase())
    .filter((c) => Boolean(c) && c !== 'EU' && (c === 'GLOBAL' || isValidIsoCountryCode(c)));
  return Array.from(new Set(['US', 'ES', 'GLOBAL', ...configured]));
}

export interface UseInstitutionFormOptions {
  bridge: HostBridge;
  mountedRef: RefObject<boolean>;
  dataModeRef: RefObject<'demo' | 'live'>;
  modeSwitchingRef?: RefObject<boolean>;
  /** ConnectionsTab's top-level feedback banner: cleared when a save starts, then set to its outcome. */
  setFeedback: (feedback: ConnectionsFeedback | null) => void;
  onRefresh: () => Promise<void>;
}

export function useInstitutionForm({
  bridge,
  mountedRef,
  dataModeRef,
  modeSwitchingRef,
  setFeedback,
  onRefresh,
}: UseInstitutionFormOptions) {
  const [editingInstId, setEditingInstId] = useState<string | null>(null);
  const editingInstIdRef = useRef<string | null>(null);
  const [savingInst, setSavingInst] = useState(false);
  const savingInstRef = useRef(false);
  const saveSeqRef = useRef(0);
  const instFormSeqRef = useRef(0);
  const [editingInitialCfg, setEditingInitialCfg] = useState<{
    application_id: string;
    aspsp_name: string;
    aspsp_country: string;
    redirect_url: string;
    tx_lookback_days: string;
    query_id: string;
    mcp_url: string;
    environment: string;
  }>({
    application_id: '',
    aspsp_name: '',
    aspsp_country: '',
    redirect_url: '',
    tx_lookback_days: '',
    query_id: '',
    mcp_url: '',
    environment: 'production',
  });
  const [instId, setInstId] = useState('');
  const [instName, setInstName] = useState('');
  const [instConnector, setInstConnector] = useState('ibkr_flex');
  const [instCountrySelect, setInstCountrySelect] = useState('US');
  const instCountrySelectRef = useRef('US');
  const [instCustomCountry, setInstCustomCountry] = useState('');
  const [instInitialCountry, setInstInitialCountry] = useState('');
  const [countryError, setCountryError] = useState<string | null>(null);
  const [instVpn, setInstVpn] = useState(true);
  const [instPortal, setInstPortal] = useState('');
  const [instExtraConfig, setInstExtraConfig] = useState('');
  const [instEnableAppId, setInstEnableAppId] = useState('');
  const [instEnableSessionId, setInstEnableSessionId] = useState('');
  const [showEnableSessionId, setShowEnableSessionId] = useState(false);
  const [instEnableAspspName, setInstEnableAspspName] = useState('');
  const [instEnableAspspCountry, setInstEnableAspspCountry] = useState('');
  const [instEnableRedirectUrl, setInstEnableRedirectUrl] = useState('');
  const [instEnableLookbackDays, setInstEnableLookbackDays] = useState('');
  const [instPlaidEnv, setInstPlaidEnv] = useState<'production' | 'sandbox'>('production');
  const [guideLinkError, setGuideLinkError] = useState<string | null>(null);
  const guideLinkSeqRef = useRef(0);
  const instNameInputRef = useRef<HTMLInputElement | null>(null);

  const clearGuideLinkError = useCallback(() => {
    guideLinkSeqRef.current += 1;
    setGuideLinkError(null);
  }, []);

  const resetInstitutionForm = useCallback(() => {
    instFormSeqRef.current += 1;
    editingInstIdRef.current = null;
    setEditingInstId(null);
    setEditingInitialCfg({
      application_id: '',
      aspsp_name: '',
      aspsp_country: '',
      redirect_url: '',
      tx_lookback_days: '',
      query_id: '',
      mcp_url: '',
      environment: 'production',
    });
    setInstId('');
    setInstName('');
    setInstConnector('ibkr_flex');
    instCountrySelectRef.current = 'US';
    setInstCountrySelect('US');
    setInstCustomCountry('');
    setInstInitialCountry('');
    setCountryError(null);
    setInstVpn(true);
    setInstPortal('');
    setInstExtraConfig('');
    setInstEnableAppId('');
    setInstEnableSessionId('');
    setShowEnableSessionId(false);
    setInstEnableAspspName('');
    setInstEnableAspspCountry('');
    setInstEnableRedirectUrl('');
    setInstEnableLookbackDays('');
    setInstPlaidEnv('production');
    clearGuideLinkError();
  }, [clearGuideLinkError]);

  const resetForDataModeSwitch = useCallback(() => {
    saveSeqRef.current += 1;
    savingInstRef.current = false;
    setSavingInst(false);
    resetInstitutionForm();
  }, [resetInstitutionForm]);

  const resetInstitutionFormIfEditing = useCallback(
    (institutionId: string) => {
      if (editingInstIdRef.current === institutionId) {
        resetInstitutionForm();
      }
    },
    [resetInstitutionForm],
  );

  const remaskEnableSessionId = useCallback(() => {
    setShowEnableSessionId(false);
  }, []);

  const leaveEditMode = useCallback(() => {
    instFormSeqRef.current += 1;
    editingInstIdRef.current = null;
    setEditingInstId(null);
    setInstInitialCountry('');
    setCountryError(null);
    const curSelect = instCountrySelectRef.current;
    if (curSelect !== 'US' && curSelect !== 'ES' && curSelect !== 'GLOBAL' && curSelect !== OTHER_COUNTRY_OPTION) {
      if (isValidIsoCountryCode(curSelect)) {
        instCountrySelectRef.current = OTHER_COUNTRY_OPTION;
        setInstCountrySelect(OTHER_COUNTRY_OPTION);
        setInstCustomCountry(curSelect);
      } else {
        instCountrySelectRef.current = 'US';
        setInstCountrySelect('US');
        setInstCustomCountry('');
        setInstVpn(true);
      }
    }
    setInstEnableSessionId('');
    setShowEnableSessionId(false);
  }, []);

  const handleConnectorChange = useCallback(
    (nextConnector: string) => {
      setInstConnector(nextConnector);
      setInstExtraConfig('');
      setInstEnableAppId('');
      setInstEnableSessionId('');
      setShowEnableSessionId(false);
      setInstEnableAspspName('');
      setInstEnableAspspCountry('');
      setInstEnableRedirectUrl('');
      setInstEnableLookbackDays('');
      setInstPlaidEnv('production');
      clearGuideLinkError();
    },
    [clearGuideLinkError],
  );

  const handleCountryChange = useCallback((nextCountry: string) => {
    instCountrySelectRef.current = nextCountry;
    setInstCountrySelect(nextCountry);
    setCountryError(null);
    if (nextCountry !== OTHER_COUNTRY_OPTION) {
      setInstCustomCountry('');
    }
    setInstVpn(nextCountry !== 'GLOBAL');
  }, []);

  const handleCustomCountryChange = useCallback((rawValue: string) => {
    const cleaned = rawValue.replace(/[^a-zA-Z]/g, '').slice(0, 2).toUpperCase();
    setInstCustomCountry(cleaned);
    if (cleaned.length === 2 && !isValidIsoCountryCode(cleaned)) {
      setCountryError('Enter a valid 2-letter ISO country code (e.g. DE, FR, GB).');
    } else {
      setCountryError(null);
    }
  }, []);

  const instCountry =
    instCountrySelect === OTHER_COUNTRY_OPTION
      ? instCustomCountry.trim().toUpperCase()
      : instCountrySelect;

  const loadInstitutionForEdit = useCallback(
    (inst: InstitutionItem, presetCountryCodes?: ReadonlyArray<string>) => {
      const cfg = inst.config || {};
      const initAppId = String(cfg.application_id || cfg.app_id || '').trim();
      const initAspspName = String(cfg.aspsp_name || '').trim();
      const initAspspCountry = String(cfg.aspsp_country || '').trim().toUpperCase();
      const initRedirectUrl = String(cfg.redirect_url || '').trim();
      const rawLookback = cfg.tx_lookback_days;
      const parsedLookback =
        typeof rawLookback === 'number'
          ? rawLookback
          : typeof rawLookback === 'string' && /^\d+$/.test(rawLookback.trim())
            ? Number(rawLookback.trim())
            : Number.NaN;
      const initLookbackDays =
        Number.isFinite(parsedLookback) && parsedLookback >= 1 ? String(Math.trunc(parsedLookback)) : '';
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
        tx_lookback_days: initLookbackDays,
        query_id: initQueryId,
        mcp_url: initMcpUrl,
        environment: initEnv,
      });
      const normalizedCountry = (inst.country_group || 'GLOBAL').trim().toUpperCase() || 'GLOBAL';
      const presets = presetCountryCodes ?? ['US', 'ES', 'GLOBAL'];
      setInstId(inst.id);
      setInstName(inst.name);
      setInstConnector(inst.connector_type);
      setInstInitialCountry(normalizedCountry);
      setCountryError(null);
      if (presets.includes(normalizedCountry) || !isValidIsoCountryCode(normalizedCountry)) {
        instCountrySelectRef.current = normalizedCountry;
        setInstCountrySelect(normalizedCountry);
        setInstCustomCountry('');
      } else {
        instCountrySelectRef.current = OTHER_COUNTRY_OPTION;
        setInstCountrySelect(OTHER_COUNTRY_OPTION);
        setInstCustomCountry(normalizedCountry);
      }
      setInstVpn(normalizedCountry === 'GLOBAL' ? false : inst.require_vpn_match);
      setInstPortal(inst.portal_url || '');
      setInstEnableSessionId('');
      setShowEnableSessionId(false);
      setInstPlaidEnv(initEnv);
      if (inst.connector_type === 'enable_banking') {
        setInstExtraConfig('');
        setInstEnableAppId(initAppId);
        setInstEnableAspspName(initAspspName);
        setInstEnableAspspCountry(initAspspCountry);
        setInstEnableRedirectUrl(initRedirectUrl);
        setInstEnableLookbackDays(initLookbackDays);
      } else {
        setInstEnableAppId('');
        setInstEnableAspspName('');
        setInstEnableAspspCountry('');
        setInstEnableRedirectUrl('');
        setInstEnableLookbackDays('');
        if (inst.connector_type === 'ibkr_flex') {
          setInstExtraConfig(initQueryId);
        } else if (inst.connector_type.endsWith('_mcp')) {
          setInstExtraConfig(initMcpUrl);
        } else {
          setInstExtraConfig('');
        }
      }
      clearGuideLinkError();
      queueMicrotask(() => instNameInputRef.current?.focus());
    },
    [clearGuideLinkError],
  );

  const isSavingInstitution = useCallback(() => savingInstRef.current, []);

  const handleAddInstitution = async (e: React.FormEvent) => {
    e.preventDefault();
    if (savingInstRef.current || modeSwitchingRef?.current || !instId.trim() || !instName.trim()) return;
    const isEditing = editingInstIdRef.current !== null;
    if (
      instCountrySelect === OTHER_COUNTRY_OPTION &&
      !isValidIsoCountryCode(instCountry) &&
      !(isEditing && instCountry === instInitialCountry)
    ) {
      setCountryError('Enter a valid 2-letter ISO country code (e.g. DE, FR, GB).');
      return;
    }
    const formSeq = instFormSeqRef.current;
    const startMode = dataModeRef.current;
    const saveSeq = ++saveSeqRef.current;
    const savedName = instName.trim();
    savingInstRef.current = true;
    setSavingInst(true);
    setFeedback(null);
    let shouldRefresh = false;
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
          const nextLookbackDays = instEnableLookbackDays.trim();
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
          if (nextLookbackDays !== editingInitialCfg.tx_lookback_days) {
            extraCfg.tx_lookback_days = nextLookbackDays ? Number(nextLookbackDays) : null;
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
        if (instEnableLookbackDays.trim()) extraCfg.tx_lookback_days = Number(instEnableLookbackDays.trim());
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
      if (!mountedRef.current || saveSeqRef.current !== saveSeq || dataModeRef.current !== startMode) return;
      shouldRefresh = true;
      // Only reset the form if the user did not switch to editing another institution mid-save
      if (instFormSeqRef.current === formSeq) {
        resetInstitutionForm();
      } else {
        setShowEnableSessionId(false);
      }
      setFeedback({
        kind: 'status',
        text: isEditing
          ? `Institution '${savedName}' updated in local ledger.`
          : 'Institution saved to local ledger.',
      });
    } catch (err) {
      if (!mountedRef.current || saveSeqRef.current !== saveSeq || dataModeRef.current !== startMode) return;
      setFeedback({ kind: 'error', text: `Could not save institution: ${errMsg(err)}` });
    } finally {
      if (!shouldRefresh && saveSeqRef.current === saveSeq) {
        savingInstRef.current = false;
        if (mountedRef.current) setSavingInst(false);
      }
    }

    if (shouldRefresh) {
      try {
        if (mountedRef.current && saveSeqRef.current === saveSeq && dataModeRef.current === startMode) {
          await onRefresh();
        }
      } finally {
        if (saveSeqRef.current === saveSeq) {
          savingInstRef.current = false;
          if (mountedRef.current) setSavingInst(false);
        }
      }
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

  return {
    editingInstId,
    savingInst,
    instId,
    setInstId,
    instName,
    setInstName,
    instConnector,
    handleConnectorChange,
    instCountry,
    instCountrySelect,
    instCustomCountry,
    instInitialCountry,
    countryError,
    handleCountryChange,
    handleCustomCountryChange,
    instVpn,
    setInstVpn,
    instPortal,
    setInstPortal,
    instExtraConfig,
    setInstExtraConfig,
    instEnableAppId,
    setInstEnableAppId,
    instEnableSessionId,
    setInstEnableSessionId,
    showEnableSessionId,
    setShowEnableSessionId,
    instEnableAspspName,
    setInstEnableAspspName,
    instEnableAspspCountry,
    setInstEnableAspspCountry,
    instEnableRedirectUrl,
    setInstEnableRedirectUrl,
    instEnableLookbackDays,
    setInstEnableLookbackDays,
    initialEnableLookbackDays: editingInitialCfg.tx_lookback_days,
    instPlaidEnv,
    setInstPlaidEnv,
    guideLinkError,
    instNameInputRef,
    resetInstitutionForm,
    resetForDataModeSwitch,
    resetInstitutionFormIfEditing,
    remaskEnableSessionId,
    isSavingInstitution,
    leaveEditMode,
    loadInstitutionForEdit,
    handleAddInstitution,
    handleOpenGuideLink,
  };
}

export type InstitutionFormState = ReturnType<typeof useInstitutionForm>;
