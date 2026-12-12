/**
 * State and handlers for the Connections tab's Add / Edit Institution form, moved verbatim from
 * ConnectionsTab: the form fields, the edit prefill from an institution's config, the save through
 * `app_add_institution` (a create, or an update that sends only changed config keys), and the
 * linking guide's setup-link opener. ConnectionsTab still closes the other panels and clears its
 * banner when an edit starts, resets the form when the edited institution is deleted, leaves edit
 * mode after a backup restore, and clears the guide link error on data-mode switches.
 */
import React, { useRef, useState, type RefObject } from 'react';
import { errMsg } from '../../lib/format';
import type { HostBridge, InstitutionItem } from '../../types';
import type { ConnectionsFeedback } from './types';

export interface UseInstitutionFormOptions {
  bridge: HostBridge;
  mountedRef: RefObject<boolean>;
  /** ConnectionsTab's top-level feedback banner: cleared when a save starts, then set to its outcome. */
  setFeedback: (feedback: ConnectionsFeedback | null) => void;
  onRefresh: () => Promise<void>;
}

export function useInstitutionForm({ bridge, mountedRef, setFeedback, onRefresh }: UseInstitutionFormOptions) {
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

  const loadInstitutionForEdit = (inst: InstitutionItem) => {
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
    setEditingInstId,
    editingInstIdRef,
    savingInst,
    instId,
    setInstId,
    instName,
    setInstName,
    instConnector,
    setInstConnector,
    instCountry,
    setInstCountry,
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
    instEnableAspspName,
    setInstEnableAspspName,
    instEnableAspspCountry,
    setInstEnableAspspCountry,
    instEnableRedirectUrl,
    setInstEnableRedirectUrl,
    instPlaidEnv,
    setInstPlaidEnv,
    guideLinkError,
    setGuideLinkError,
    guideLinkSeqRef,
    instNameInputRef,
    resetInstitutionForm,
    loadInstitutionForEdit,
    handleAddInstitution,
    handleOpenGuideLink,
  };
}

export type InstitutionFormState = ReturnType<typeof useInstitutionForm>;
